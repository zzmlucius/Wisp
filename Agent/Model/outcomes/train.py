"""Fit a grouped outcome model on already audited Wisp windows. No workloads run."""
import argparse
from collections import defaultdict
from dataclasses import asdict
from importlib import import_module
import json
from pathlib import Path
from statistics import mean
from math import sqrt

import joblib
import sklearn

from ..data.records import read_csv, write_csv
from ..features import POLICIES, read_json, write_json
from ..predictor import PolicyPredictor
from ..Switcher.mapping import MappingConfig, action_gains, choose_outcome, describe
from .dataset import load_examples
from .models import MODELS


def score(model, rows):
    return model.score_many([r.current for r in rows], [r.vector for r in rows])


def validate(rows, folds, fit, config, *, audit=None):
    """Split before any model fitting or aggregation of historical prototypes."""
    predictions = []
    for fold in sorted(set(folds.values())):
        train = [r for r in rows if folds[r.config_id] != fold]
        held = [r for r in rows if folds[r.config_id] == fold]
        if not train or not held:
            raise ValueError("Empty training or held-out partition")
        fitted = fit(train)
        for row, actions in zip(held, score(fitted, held), strict=True):
            gains = action_gains(row.current, actions, config)
            target, reason = choose_outcome(row.current, actions, config, gains=gains)
            if audit is not None:
                for candidate, label in row.targets.items():
                    estimate = actions[candidate]
                    audit.append(dict(run_id=row.run_id, config_id=row.config_id, fold=fold,
                                      current=row.current, candidate=candidate,
                                      front_gain=label.front_gain, log_gain=label.log_gain,
                                      hold_score=estimate.hold_score if estimate else None,
                                      candidate_score=estimate.candidate_score if estimate else None,
                                      predicted_front_gain=estimate.front_gain if estimate else None,
                                      predicted_log_gain=estimate.log_gain if estimate else None,
                                      net_front=gains[candidate]["front"] if gains[candidate] else None,
                                      net_back=gains[candidate]["back"] if gains[candidate] else None))
            outcome = row.targets.get(target)
            passed = row.passed if target == row.current else (
                bool(outcome.rescue or outcome.both_pass) if outcome else None)
            predictions.append(dict(run_id=row.run_id, config_id=row.config_id, fold=fold,
                                    current=row.current, target=target, reason=reason,
                                    complete=len(row.targets) == len(POLICIES) - 1,
                                    before=row.passed, after=passed,
                                    outside=",".join(fitted.outside(row.current, row.vector)),
                                    estimates=json.dumps(describe(actions), allow_nan=False)))
    return predictions


def summary(predictions):
    # Fixed denominator for comparisons. Never interpret a missing result as a loss.
    complete = [p for p in predictions if p["complete"]]
    report = {"windows": len(predictions), "missing_target": sum(p["after"] is None for p in predictions)}
    for name in POLICIES:
        starts = [p for p in complete if p["current"] == name]
        by_config = defaultdict(list)
        for p in starts:
            by_config[p["config_id"]].append(p)
        report[name] = dict(windows=len(starts), configs=len(by_config),
                            outside=sum(bool(p["outside"]) for p in starts),
                            switches=sum(p["target"] != name for p in starts),
                            rescues=sum(p["after"] and not p["before"] for p in starts),
                            harms=sum(p["before"] and not p["after"] for p in starts))
        for key in ("before", "after"):
            report[name][key] = (mean(mean(p[key] for p in group) for group in by_config.values())
                                 if by_config else None)
    return report


def gain_error(audit):
    """Compare with zero gain on exactly the same supported directions."""
    result = {}
    for key in ("front_gain", "log_gain"):
        grouped = defaultdict(list)
        for row in audit:
            actual, estimate = row[key], row["predicted_" + key]
            if actual is not None and estimate is not None:
                grouped[row["config_id"]].append((actual, estimate))
        if grouped:
            errors = [mean((y - pred)**2 for y, pred in rows) for rows in grouped.values()]
            zero = [mean(y**2 for y, _ in rows) for rows in grouped.values()]
            result[key] = dict(pairs=sum(map(len, grouped.values())), configs=len(grouped),
                               rmse=sqrt(mean(errors)), zero_rmse=sqrt(mean(zero)))
    return result


def period_folds(dataset, split):
    """Diagnostic only. Never split observations from one configuration across periods."""
    groups = {}
    for row in read_csv(dataset / "run_evidence.csv"):
        if row["case"] == "mixed":
            late = row["queue"] >= split
            if groups.setdefault(row["config_id"], late) != late:
                raise ValueError("A configuration spans both periods")
    return groups


def train(dataset, output, name="outcome-forest", view="main", features="pressure", period_split=None,
          mapping=MappingConfig()):
    dataset, output = dataset.resolve(), output.resolve()
    if output.is_relative_to(dataset) or dataset.is_relative_to(output):
        raise ValueError("Choose separate dataset and model directories")
    if name == "pressure-lookup" and features != "pressure":
        raise ValueError("Pressure lookup only uses pressure features")
    obs, env, rows = load_examples(dataset, view, pressure_only=features == "pressure")
    folds = read_json(dataset / "folds.json")["mixed"]

    def fit(examples):
        return MODELS[name](examples, obs["feature_names"], len(env["cpus"]))

    audit = []
    predictions = validate(rows, folds, fit, mapping, audit=audit)
    report = summary(predictions)
    report["gain_error"] = gain_error(audit)
    if period_split:
        periods = period_folds(dataset, period_split)
        period_audit = []
        checks = validate(rows, periods, fit, mapping, audit=period_audit)
        report["period_check"] = dict(split=period_split, gain_error=gain_error(period_audit), **summary(checks))
    model = fit(rows)
    output.mkdir(parents=True, exist_ok=True)
    joblib.dump(model, output / "model.joblib")
    write_json(output / "feature_schema.json", dict(task="outcomes", version=1, observation=obs))
    backend = getattr(model, "backend", None)
    backend_version = import_module(backend).__version__ if backend in ("xgboost", "lightgbm") else None
    write_json(output / "model_metadata.json", dict(
        backend_version=backend_version,
        task="outcomes", model_name=name, scikit_learn_version=sklearn.__version__, environment=env,
        view=view, features=features, training_rows=len(rows), training_configs=len({r.config_id for r in rows}),
        comparable_targets=sum(len(r.targets) for r in rows)))
    loaded = PolicyPredictor.load(output)
    if score(loaded.model, rows) != score(model, rows):
        raise RuntimeError("Reloaded model changed outcome estimates")
    write_csv(output / "heldout_actions.csv", list(audit[0]), audit)
    write_csv(output / "heldout.csv", list(predictions[0]), predictions)
    write_json(output / "validation.json", dict(
        scope="Static first windows; per-policy rates use complete rounds, equal configuration weight",
        mapping=asdict(mapping), **report))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-dir", type=Path, default=Path("Agent/Model/results/pairwise/dataset"))
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--model", choices=MODELS, default="outcome-forest")
    parser.add_argument("--view", choices=("main", "cgroup"), default="main")
    parser.add_argument("--features", choices=("pressure", "full"), default="pressure")
    parser.add_argument("--period-split", help="Also hold out queues before/after this UTC queue prefix")
    parser.add_argument("--mapping", type=Path, help="Use the same JSON settings as the online mapper")
    args = parser.parse_args()
    mapping = MappingConfig(**read_json(args.mapping)) if args.mapping else MappingConfig()
    report = train(args.dataset_dir, args.output_dir, args.model, args.view, args.features,
                   args.period_split, mapping)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
