"""Compare tree and forest predictions on identical held-out records."""
import argparse
from pathlib import Path
from statistics import mean

if __package__:
    from .features import IDS, read_json, write_json
    from .records import read_csv
else:
    from features import IDS, read_json, write_json
    from records import read_csv

METHODS = ("current", "decision-tree", "random-forest")


def pair_performance(rows, left, right):
    comparable = [row for row in rows if row[left][0] and row[right][0]]
    both_pass = [row for row in comparable if row[left][0] == row[right][0] == "True"]
    return {
        "comparable_records": len(comparable),
        "both_pass_records": len(both_pass),
        "front_pass_rate": {
            name: mean(row[name][0] == "True" for row in comparable) if comparable else None
            for name in (left, right)
        },
        "back_events_s_mean_both_pass": {
            name: mean(float(row[name][1]) for row in both_pass) if both_pass else None
            for name in (left, right)
        },
    }


def summarize(rows):
    comparable = [row for row in rows if all(row[name][0] for name in METHODS)]
    all_pass = [row for row in comparable if all(row[name][0] == "True" for name in METHODS)]
    hits = {name: sum(row[name][2] == row["target_policy"] for row in rows) for name in METHODS}
    return {
        "configs": len({row["config_id"] for row in rows}),
        "records": len(rows),
        "accuracy_correct": hits,
        "accuracy": {name: count / len(rows) for name, count in hits.items()},
        "shared_performance": {
            "comparable_records": len(comparable),
            "all_pass_records": len(all_pass),
            "front_pass_rate": {
                name: mean(row[name][0] == "True" for row in comparable) if comparable else None
                for name in METHODS
            },
            "back_events_s_mean_all_pass": {
                name: mean(float(row[name][1]) for row in all_pass) if all_pass else None
                for name in METHODS
            },
        },
        "pairwise_performance": {
            f"{left}_vs_{right}": pair_performance(rows, left, right)
            for left, right in (("current", "decision-tree"), ("current", "random-forest"),
                                ("decision-tree", "random-forest"))
        },
    }


def compare(tree, forest):
    tree_report = read_json(tree / "validation.json")
    forest_report = read_json(forest / "validation.json")
    if (tree_report["model"]["model_name"], forest_report["model"]["model_name"]) != METHODS[1:]:
        raise ValueError("Expected decision-tree and random-forest reports in that order")
    if tree_report["data_sha256"] != forest_report["data_sha256"]:
        raise ValueError("The two models did not use the same dataset, schema and measured evidence")
    tree_rows = read_csv(tree / "predictions.csv")
    forest_rows = read_csv(forest / "predictions.csv")
    by_run = {row["run_id"]: row for row in forest_rows}
    if not tree_rows or len(by_run) != len(forest_rows) or len(tree_rows) != len(by_run):
        raise ValueError("The two models do not have the same number of unique predictions")
    rows, by_method, seen = [], {}, set()
    for tree_row in tree_rows:
        run_id = tree_row["run_id"]
        other = by_run.get(run_id)
        keys = (*IDS, "fold", "label_method", "current_front_met", "current_back_events_s")
        if run_id in seen or other is None or any(tree_row[key] != other[key] for key in keys):
            raise ValueError(f"Different records, fold assignment or current-policy evidence: {run_id}")
        seen.add(run_id)
        row = {
            "config_id": tree_row["config_id"], "target_policy": tree_row["target_policy"],
            "current": (tree_row["current_front_met"], tree_row["current_back_events_s"], tree_row["current_policy"]),
            "decision-tree": (tree_row["predicted_front_met"], tree_row["predicted_back_events_s"],
                              tree_row["predicted_policy"]),
            "random-forest": (other["predicted_front_met"], other["predicted_back_events_s"],
                              other["predicted_policy"]),
        }
        rows.append(row)
        by_method.setdefault(tree_row["label_method"], []).append(row)
    return {
        "data_sha256": tree_report["data_sha256"],
        "models": {name: report["model"] for name, report in zip(METHODS[1:],
                   (tree_report, forest_report), strict=True)},
        "data_coverage": tree_report["data_coverage"],
        "performance_basis": "Original RPS and p99 limits on same-batch, same-round measurements. "
                             "Throughput uses only records where every policy in the comparison passes.",
        "overall": summarize(rows),
        "by_label_method": {name: summarize(group) for name, group in by_method.items()},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tree-dir", type=Path, required=True)
    parser.add_argument("--forest-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        report = compare(args.tree_dir, args.forest_dir)
        write_json(args.output, report)
    except (OSError, KeyError, ValueError) as exc:
        parser.exit(2, f"Comparison failed: {exc}\n")


if __name__ == "__main__":
    main()
