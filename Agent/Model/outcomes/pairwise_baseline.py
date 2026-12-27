"""Re-fit Pairwise S where a fold holds out complete configurations."""
# Split configurations before fitting pairwise labels so reciprocal pairs stay in one fold.
import argparse
from pathlib import Path

from ..data.evidence import load_features
from ..data.records import write_csv
from ..features import read_json, write_json
from ..pairwise.rules import recommendation, validate_pair_schema
from ..pairwise.train_pairwise import fit, score_windows
from .dataset import load_examples
from .partitions import group_folds
from .validation import decision, round_throughputs, summary


def replay(rows, pairs, schema, folds):
    # S labels aggregate votes across repeats. Never train on a configuration
    # for which even one vote comes from the test set.
    groups = {}
    for row in rows:
        fold = folds[row.run_id]
        if groups.setdefault(row.config_id, fold) != fold:
            raise ValueError("Pairwise S requires whole configurations in a single fold")
    held = []
    for fold in sorted(set(groups.values())):
        test = [r for r in rows if groups[r.config_id] == fold]
        train = [p for p in pairs if groups[p["config_id"]] != fold]
        if not train:
            raise ValueError(f"No training preferences for fold {fold}")
        model = fit(train, schema, "forest")
        scores = score_windows(model, [dict(run_id=r.run_id, current_policy=r.current, vector=r.vector)
                                       for r in test])
        for r in test:
            target, reason = recommendation(r.current, scores[r.run_id])
            held.append(decision(r, fold, target, reason, outside=""))
    return held


def evaluate(dataset, output):
    dataset, output = dataset.resolve(), output.resolve()
    if output.is_relative_to(dataset) or dataset.is_relative_to(output):
        raise ValueError("Choose separate dataset and model directories")
    _, _, rows = load_examples(dataset, "main", pressure_only=False)
    schema = read_json(dataset / "main/feature_schema.json")
    validate_pair_schema(schema)
    raw = load_features(dataset / "main/pairs.csv", schema["feature_names"])
    pairs = [p for p in raw if p["case"] == "mixed" and p["tier"] == "S"]
    configs = read_json(dataset / "folds.json")["mixed"]
    throughput = round_throughputs(dataset)
    output.mkdir(parents=True, exist_ok=True)
    for name, assignments in (("config", {r.run_id: configs[r.config_id] for r in rows}),
                              ("threads", group_folds(dataset, "threads"))):
        held = replay(rows, pairs, schema, assignments)
        write_csv(output / f"heldout_{name}.csv", list(held[0]), held)
        write_json(output / f"validation_{name}.json", summary(held, throughput))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    evaluate(args.dataset_dir, args.output_dir)
