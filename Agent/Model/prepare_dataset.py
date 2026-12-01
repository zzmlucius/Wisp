"""Build the Wisp training dataset from archived mixed workload attempts."""
import argparse
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median

if __package__:
    from .features import IDS, POLICIES, UnusableWindow, feature_schema, window_vector, write_json
    from .records import observation, read_runs, write_csv
else:
    from features import IDS, POLICIES, UnusableWindow, feature_schema, window_vector, write_json
    from records import observation, read_runs, write_csv

REGISTRY = Path(__file__).resolve().parents[1] / "Collector" / "Indicator.def"
STEP_US = 5000
RULE = "majority-round-wins+rps-tolerance+p99-step-5000us+min-median-rps-v2"


def select_label(runs, config):
    rounds = defaultdict(list)
    for run in runs:
        rounds[run.batch_id, run.run].append(run)
    minimum = max(2, len(rounds) // 2 + 1)
    original = config["latency_limit_us"]
    if len(rounds) < minimum or {run.policy for run in runs} != set(POLICIES):
        return None, original, Counter(), "insufficient_round_or_policy_coverage"
    latest = max((run.scores["request_p99_us"] for run in runs if run.comparable),
                 default=original)
    limit = original
    while True:
        wins = Counter()
        for attempts in rounds.values():
            eligible = sorted((run for run in attempts if run.front_met(config, limit)),
                              key=lambda run: run.scores["back_events_s"], reverse=True)
            if eligible and (len(eligible) == 1 or
                             eligible[0].scores["back_events_s"] > eligible[1].scores["back_events_s"]):
                wins[eligible[0].policy] += 1
        winner = next((policy for policy, count in wins.items() if count >= minimum), None)
        if winner:
            return winner, limit, wins, ""
        if limit >= latest:
            return None, limit, wins, "no_unique_round_majority"
        limit += STEP_US


def prepare(results, output, registry=REGISTRY):
    results, output = results.resolve(), output.resolve()
    if output.is_relative_to(results) or results.is_relative_to(output):
        raise ValueError("Choose an output directory separate from the raw results")
    configs, runs = read_runs(results)
    schema = feature_schema(registry)
    by_config = defaultdict(list)
    for run in runs:
        by_config[run.config_id].append(run)
    data, labels, evidence = [], [], []
    counts = Counter()
    for config_id, config_runs in by_config.items():
        config = configs[config_id]
        winner, limit, wins, majority_reason = select_label(config_runs, config)
        by_policy = {policy: [] for policy in POLICIES}
        for run in config_runs:
            by_policy[run.policy].append(run)
        rps_medians = {}
        for policy, attempts in by_policy.items():
            rps = [run.scores["avg_rps"] for run in attempts if run.comparable]
            if rps:
                rps_medians[policy] = median(rps)
        method = "round_majority" if winner else ""
        reason = ""
        if not winner:
            if rps_medians:
                minimum = min(rps_medians.values())
                lowest = [policy for policy, value in rps_medians.items() if value == minimum]
                if len(lowest) == 1:
                    winner, = lowest
                    method = "min_median_actual_rps"
                else:
                    reason = "tied_min_median_actual_rps"
            else:
                reason = "no_comparable_actual_rps"
        for policy, attempts in by_policy.items():
            passed = [run.scores["back_events_s"] for run in attempts if run.front_met(config)]
            relaxed = [run.scores["back_events_s"] for run in attempts if run.front_met(config, limit)]
            labels.append({
                "config_id": config_id, "policy": policy, "rule": RULE,
                "technical_valid_runs": sum(run.technical_valid for run in attempts),
                "comparable_runs": sum(run.comparable for run in attempts),
                "strict_front_met_runs": len(passed), "strict_back_events_s_median": median(passed) if passed else None,
                "label_front_met_runs": len(relaxed),
                "label_back_events_s_median": median(relaxed) if relaxed else None,
                "round_wins_at_label_limit": wins[policy], "original_limit_us": config["latency_limit_us"],
                "label_limit_us": limit if method == "round_majority" else None,
                "majority_search_limit_us": limit, "median_actual_rps": rps_medians.get(policy),
                "label_method": method, "majority_unlabeled_reason": majority_reason,
                "target_policy": winner, "unlabeled_reason": reason,
            })
        for run in config_runs:
            row = dict(zip(IDS, (run.run_id, config_id, run.policy, winner), strict=True))
            skip = ""
            start = end = None
            if not run.technical_valid:
                skip = "technical_invalid"
            elif not run.comparable:
                skip = "scores_unavailable"
            elif winner is None:
                skip = reason
            else:
                try:
                    samples, bounds = observation(run.path, schema)
                    vector, (start, end) = window_vector(run.policy, samples, schema, bounds=bounds, first=True)
                except (UnusableWindow, FileNotFoundError) as exc:
                    skip = f"feature_window_unavailable: {exc}"
                else:
                    data.append({**row, **dict(zip(schema["feature_names"], vector, strict=True))})
            counts[skip or "included"] += 1
            evidence.append({
                **row, "batch_id": run.batch_id, "run": run.run, "technical_valid": run.technical_valid,
                "comparable": run.comparable, "original_valid": run.valid, **run.scores,
                "strict_front_met": run.front_met(config) if run.comparable else None,
                "label_method": method,
                "label_front_met": (run.front_met(config, limit)
                                    if run.comparable and method == "round_majority" else None),
                "window_start_ns": start, "window_end_ns": end, "skip_reason": skip,
            })
    coverage = {
        "source": str(results), "label_rule": RULE,
        "configs": len(by_config), "runs": len(runs),
        "labeled_configs": len({row["config_id"] for row in labels if row["target_policy"]}),
        "label_method_config_counts": {
            method: len({row["config_id"] for row in labels if row["label_method"] == method})
            for method in ("round_majority", "min_median_actual_rps")
        },
        "trainable_configs": len({row["config_id"] for row in data}),
        "trainable_runs": len(data), "run_counts": dict(counts),
    }
    output.mkdir(parents=True, exist_ok=True)
    write_csv(output / "dataset.csv", [*IDS, *schema["feature_names"]], data)
    write_csv(output / "label_evidence.csv", list(labels[0]), labels)
    write_csv(output / "run_evidence.csv", list(evidence[0]), evidence)
    write_json(output / "feature_schema.json", schema)
    write_json(output / "configurations.json", configs)
    write_json(output / "coverage.json", coverage)
    return coverage


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        coverage = prepare(args.results_dir, args.output_dir)
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(2, f"Dataset extraction failed: {exc}\n")
    print(f"{coverage['labeled_configs']}/{coverage['configs']} labeled configurations, "
          f"{coverage['trainable_runs']}/{coverage['runs']} trainable runs")


if __name__ == "__main__":
    main()
