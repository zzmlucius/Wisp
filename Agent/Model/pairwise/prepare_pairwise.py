"""Audit TestData, derive preferences and export pairwise training evidence."""
# Only match scheduler runs from comparable configurations and verify their native evidence.
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import random

from ..features import INDICATOR_REGISTRY, POLICIES, UnusableWindow, read_json, window_vector, write_json
from .rules import (BACK_MARGIN, D, PAIRS, candidate_vector, eligible, excess, front_met,
                       label, pair_schema, vote)
from ..data.evidence import DECIMALS, boolean, parse_number
from ..data.records import observation, read_csv, write_csv

SUMMARY_FIELDS = {"actual_rps": "avg_rps", "request_p99_us": "request_p99_us",
                  "back_events_s": "back_events_s"}


def relative(root, value):
    path = Path(value)
    if not value or path.is_absolute() or ".." in path.parts or not (root / path).resolve().is_relative_to(root):
        raise ValueError(f"Invalid archive-relative path: {value}")
    return root / path


def json_hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
                          .encode()).hexdigest()


def batch_configuration(batch):
    cfg = read_json(batch / "mixtest.json")
    snapshot = read_json(batch / "snapshot.json")
    if snapshot["parameters"] != cfg:
        raise ValueError(f"{batch}: snapshot and effective config differ")
    case = cfg["case"]
    machine = snapshot["machine"]
    hardware = sorted({line.strip() for line in machine["cpuinfo"].splitlines()
                       if line.startswith(("model name", "vendor_id", "microcode", "cpu cores"))})
    config = {name: cfg[name] for name in (
        "case", "front_mode", "runtime_s", "rps", "rps_tolerance", "latency_limit_us",
        "synchronization", "schedulers")}
    for side in ("front", "back"):
        if (case, side) not in {("front", "back"), ("back", "front")}:
            config[side] = {key: value for key, value in cfg[side].items()
                            if key not in {"program", "provenance"}}
    config.update(cpus=sorted(cfg["cpus"]), kernel=machine["uname"], os_release=machine["os_release"],
                  hardware=hardware, online_cpus=snapshot["online_cpus"], power=machine["power"],
                  program_sha256=snapshot["program_sha256"], timing_validation=snapshot["timing_validation"])
    if case not in {"mixed", "front", "back"} or (case == "back") != (cfg["rps"] is None):
        raise ValueError(f"{batch}: invalid case or target RPS")
    if case != "back" and (cfg["front_mode"] != "fixed_rps" or cfg["rps"] <= 0
                          or cfg["latency_limit_us"] <= 0 or cfg["rps_tolerance"] < 0):
        raise ValueError(f"{batch}: invalid foreground configuration")
    scores = {}
    for score in read_csv(batch / "summary.csv"):
        key = int(score["run"]), score["policy"]
        if key in scores or score["policy"] not in POLICIES or key[0] < 1:
            raise ValueError(f"{batch}: duplicate or invalid native result {key}")
        scores[key] = score
    return cfg, config, scores


def read_attempts(root, *, rows=None):
    """Audit the archive index or a candidate index before it is saved."""
    configs, attempts, batches, seen_ids, matched_rows = {}, {}, {}, set(), defaultdict(set)
    if rows is None:
        rows = read_csv(root / "round-results.csv")
    for raw in rows:
        run_id = raw["run_id"]
        path = relative(root, run_id)
        policy, number = raw["scheduler"], int(raw["round"])
        if (run_id in seen_ids or policy not in POLICIES or number < 1 or path.name != policy
                or path.parent.name != f"run-{number:03}"):
            raise ValueError(f"Duplicate or invalid run identity: {run_id}")
        seen_ids.add(run_id)
        batch = path.parents[1]
        if (relative(root, raw["config_path"]) != batch / "mixtest.json"
                or relative(root, raw["summary_path"]) != batch / "summary.csv"):
            raise ValueError(f"{run_id}: inconsistent source paths")
        if batch not in batches:
            batches[batch] = batch_configuration(batch)
        cfg, config, native = batches[batch]
        config_id = json_hash(config)
        configs[config_id] = config
        match_key = number, policy
        base = native[match_key]
        matched_rows[batch].add(match_key)
        att = read_json(path / "attempt.json")
        result = att["result"]
        case = cfg["case"]
        r = {**raw, **{key: parse_number(raw[key]) for key in DECIMALS},
             "round": number, "valid": boolean(raw["valid"]), "technical_valid": boolean(raw["technical_valid"])}
        if (case != raw["case"] or att["case"] != case or att["parameters"] != cfg
                or att["cpu_affinity"] != cfg["cpus"] or result["policy"] != policy or result["run"] != number
                or r["valid"] != result["valid"] or r["valid"] != boolean(base["valid"])
                or r["technical_valid"] != att["technical_valid"]
                or raw["error"] != base["error"]):
            raise ValueError(f"{run_id}: attempt metadata differs from result")
        for field, column in SUMMARY_FIELDS.items():
            if r[field] != parse_number(base[column]) or r[field] != parse_number(result[column]):
                raise ValueError(f"{run_id}: inconsistent {field}")
        for field, expected in (("target_rps", cfg["rps"]),
                                ("latency_limit_us", cfg["latency_limit_us"] if case != "back" else None),
                                ("rps_tolerance", cfg["rps_tolerance"] if case != "back" else None),
                                ("front_workers", cfg["front"]["worker_threads"] if case != "back" else None),
                                ("back_threads", cfg["back"]["threads"] if case != "front" else None)):
            if parse_number(raw[field]) != parse_number(expected):
                raise ValueError(f"{run_id}: {field} differs from effective config")
        if (list(map(int, raw["cpu_range"].split(","))) != cfg["cpus"]
                or (case == "back" and (r["actual_rps"] is not None or r["request_p99_us"] is not None))
                or (case == "front" and r["back_events_s"] is not None)):
            raise ValueError(f"{run_id}: inconsistent CPU or disabled workload metrics")
        sample = path / "finegrain-workload.csv"
        if sample.is_file() != bool(raw["workload_path"]) or (
                raw["workload_path"] and relative(root, raw["workload_path"]) != sample):
            raise ValueError(f"{run_id}: workload path disagrees with archive")
        execution = path / "execution.json"
        if execution.is_file() and read_json(execution)["children"] != att.get("execution", {}).get("children"):
            raise ValueError(f"{run_id}: unexpected execution reference")
        r.update(config_id=config_id, batch_id=batch.relative_to(root).as_posix(), queue=batch.parents[1].name,
                 technical_error=att["technical_error"], strict_front_met=front_met(r),
                 execution_present=execution.is_file(),
                 meta_present=(path / "finegrain-workload-meta.json").is_file(),
                 status_present=(path / "finegrain-workload-status.jsonl").is_file())
        attempts[run_id] = r
    if not attempts or any(set(scores) != matched_rows[batch] for batch, (_, _, scores) in batches.items()):
        raise ValueError("round-results.csv does not cover every referenced native summary")
    return configs, attempts


def observed_window(path, config, schema, *, ablation=None):
    execution = read_json(path / "execution.json")
    enabled = {"front", "back"} if config["case"] == "mixed" else {config["case"]}
    children = execution["children"]
    if set(children) != enabled or not execution["clock"].startswith("CLOCK_MONOTONIC"):
        raise ValueError(f"{path}: unexpected child processes or clock")
    starts = [children[side].get("exec_monotonic_ns") for side in enabled]
    ends = [children[side].get("last_alive_ns") for side in enabled]
    if not all(type(v) is int for v in starts + ends) or not 0 <= max(starts) < min(ends):
        raise UnusableWindow("missing or invalid execution bounds")
    bounds = max(starts), min(ends)
    meta = read_json(path / "finegrain-workload-meta.json")
    cols = meta["columns"]
    if ([col["id"] for col in cols] != list(range(len(cols)))
            or len({col["name"] for col in cols}) != len(cols)
            or not set(schema["metrics"]).issubset(col["name"] for col in cols)
            or meta["sample_status_order"] != ["status", "start_ns", "end_ns"]
            or meta["clock"] != "CLOCK_MONOTONIC"
            or sorted(map(int, meta["cpus"].split(","))) != config["cpus"]
            or meta["sample_file"] != "finegrain-workload.csv"
            or meta["sample_status_file"] != "finegrain-workload-status.jsonl"):
        raise ValueError(f"{path}: malformed Collector schema, status order, or affinity")
    if meta["probes"].get("scheduler") != "attached":
        raise UnusableWindow("scheduler probe is not attached")
    # Decode using column IDs and validate the metadata for both feature sets in one pass.
    samples, reported = observation(path, ablation or schema,
                                    execution_bounds=bounds if config["case"] != "mixed" else None)
    if bounds != reported:
        raise ValueError(f"{path}: execution and Collector bounds differ")
    if meta["collection"]["samples"] != len(samples):
        raise ValueError(f"{path}: declared/sample row count differs")
    if any(sample.values[name] is not None for sample in samples
           for name in ("disk_read_queue", "disk_write_queue", "cpu_runqueue_max")):
        raise ValueError(f"{path}: excluded metrics unexpectedly recorded")
    return samples, bounds


def outcomes(attempts, margin=BACK_MARGIN):
    grouped = defaultdict(lambda: defaultdict(dict))
    for row in attempts.values():
        key = row["batch_id"], row["round"]
        group = grouped[row["config_id"]][key]
        if row["scheduler"] in group:
            raise ValueError("Duplicate policy within a configuration, batch and round")
        group[row["scheduler"]] = row
    preferences, audit = [], []
    for config_id, runs in sorted(grouped.items()):
        for pair in PAIRS:
            evidence = []
            for (batch, number), policies in sorted(runs.items()):
                if set(policies) != set(POLICIES):
                    raise ValueError(f"{batch} round {number}: missing policy runs")
                a, b = (policies[p] for p in pair)
                primary, auxiliary, reason = vote(a, b, margin)
                row = {"config_id": config_id, "pair_a": pair[0], "pair_b": pair[1], "case": a["case"],
                       "batch_id": batch, "queue": a["queue"], "round": number, "target_rps": a["target_rps"],
                       "original_vote": primary, "auxiliary_vote": auxiliary, "vote_reason": reason,
                       "comparable": eligible(a) and eligible(b)}
                for side, source in (("a", a), ("b", b)):
                    for field in ("run_id", "actual_rps", "request_p99_us", "back_events_s", "technical_valid",
                                  "technical_error", "strict_front_met", "window_issue"):
                        row[f"{side}_{field}"] = source.get(field)
                    normalized = excess(source) if eligible(source) and source["case"] != "back" else (None, None)
                    row[f"{side}_rps_excess"], row[f"{side}_latency_excess"] = normalized
                evidence.append(row)
            level, winner, reason = label([(r["original_vote"], r["auxiliary_vote"], r["vote_reason"])
                                          for r in evidence], pair, a["case"])
            pref = {"config_id": config_id, "case": a["case"], "pair_a": pair[0], "pair_b": pair[1],
                    "target_rps": a["target_rps"], "tier": level, "winner": winner, "abstain_reason": reason}
            for side, p in zip(("a", "b"), pair, strict=True):
                for kind in ("original_vote", "auxiliary_vote"):
                    pref[f"{side}_{kind}_count"] = sum(r[kind] == p for r in evidence)
            preferences.append(pref)
            audit.extend({**row, "tier": level, "winner": winner, "abstain_reason": reason} for row in evidence)
    return preferences, audit


def pair_rows(audit, attempts, vectors, schema):
    candidates = defaultdict(lambda: defaultdict(list))
    for row in audit:
        if not row["winner"] or not row["comparable"]:
            continue
        key = row["config_id"], row["pair_a"], row["pair_b"]
        for current, other in (("a", "b"), ("b", "a")):
            run_id, candidate = row[f"{current}_run_id"], row[f"pair_{other}"]
            source = attempts[run_id]
            if run_id in vectors:
                vector = candidate_vector(vectors[run_id], candidate)
                candidates[key][source["scheduler"]].append({
                    **{k: row[k] for k in ("config_id", "case", "tier", "pair_a", "pair_b", "winner")},
                    "run_id": run_id, "queue": row["queue"], "round": row["round"],
                    "current_policy": source["scheduler"], "candidate_policy": candidate,
                    "candidate_better": int(candidate == row["winner"]),
                    **dict(zip(schema["feature_names"], vector, strict=True)),
                })
    rows = [row for sides in candidates.values() if len(sides) == 2 for side in sides.values() for row in side]
    complete_keys = {key for key, sides in candidates.items() if len(sides) == 2}
    return rows, complete_keys, {key for key, sides in candidates.items() if len(sides) == 1}


def counts_by_layer(preferences):
    result = {}
    for case in ("mixed", "front", "back"):
        result[case] = {}
        for tier in ("S", "M", "R", "abstain"):
            items = [p for p in preferences if p["case"] == case and p["tier"] == tier]
            result[case][tier] = {"pairs": len(items), "configs": len({p["config_id"] for p in items}),
                                  "winners": dict(Counter(p["winner"] for p in items if p["winner"]))}
    return result


def write_table(path, rows):
    if not rows:
        raise ValueError(f"No data for {path}")
    write_csv(path, list(rows[0]), rows)


def prepare(root, output):
    root, output = root.resolve(), output.resolve()
    if output.is_relative_to(root) or root.is_relative_to(output):
        raise ValueError("Choose an output directory separate from TestData")
    output.mkdir(parents=True, exist_ok=True)
    configs, attempts = read_attempts(root)
    schemas = {"main": pair_schema(INDICATOR_REGISTRY), "cgroup": pair_schema(INDICATOR_REGISTRY, include_cgroup=True)}
    vectors = {name: {} for name in schemas}
    for run_id, row in attempts.items():
        trial = root / run_id
        for name in schemas:
            row.update({name + "_window_start_ns": None, name + "_window_end_ns": None,
                        name + "_window_issue": ""})
        if not row["technical_valid"]:
            issue = "technical_failure"
        else:
            try:
                samples, bounds = observed_window(trial, configs[row["config_id"]], schemas["main"]["observation"],
                                                  ablation=(schemas["cgroup"]["observation"]
                                                            if row["case"] == "mixed" else None))
            except (FileNotFoundError, UnusableWindow) as exc:
                issue = str(exc)
            else:
                issue = ""
        for name, schema in schemas.items():
            error = issue or ("requires both cgroups" if name == "cgroup" and row["case"] != "mixed" else "")
            if not error:
                try:
                    vector, (start, end) = window_vector(row["scheduler"], samples, schema["observation"],
                                                         bounds=bounds, first=True, skip_unusable=True)
                    # Verify the exact selected interval with the online aggregation path.
                    if window_vector(row["scheduler"], samples, schema["observation"], bounds=(start, end),
                                     skip_unusable=True) != (vector, (start, end)):
                        raise ValueError(f"{run_id}: training/online window mismatch")
                except UnusableWindow as exc:
                    error = str(exc)
                else:
                    vectors[name][run_id] = vector
                    row.update({name + "_window_start_ns": start, name + "_window_end_ns": end})
            row[name + "_window_issue"] = error
        row["window_issue"] = row["main_window_issue"]

    preferences, audit = outcomes(attempts)
    counts = counts_by_layer(preferences)
    queue_rps = defaultdict(Counter)
    coverage = defaultdict(Counter)
    for r in attempts.values():
        if r["case"] == "mixed":
            queue_rps[r["queue"]][str(r["target_rps"])] += 1
        for dimension, key in (("case", r["case"]), ("queue", r["queue"]), ("policy", r["scheduler"]),
                               ("rps", f'{r["case"]}:{r["target_rps"]}'),
                               ("threads", f'{r["case"]}:{r["front_workers"]}/{r["back_threads"]}')):
            counter = coverage[dimension, key]
            counter.update(attempts=1, technical_valid=int(r["technical_valid"]), original_valid=int(r["valid"]),
                           strict_front_met=int(r["strict_front_met"] is True),
                           window_usable=int(not r["window_issue"]),
                           missing_collector_csv=int(not r["workload_path"]),
                           missing_execution=int(not r["execution_present"]),
                           missing_collector_meta=int(not r["meta_present"]),
                           missing_collector_status=int(not r["status_present"]))
            if not r["technical_valid"]:
                counter["failure: " + (r["technical_error"] or r["error"] or "unspecified")] += 1
            if r["window_issue"]:
                counter["window: " + r["window_issue"]] += 1
    provenance = {r["batch_id"]: r["config_id"] for r in attempts.values()}
    ids = sorted(cid for cid, c in configs.items() if c["case"] == "mixed")
    if len(ids) < 5:
        raise ValueError("At least five mixed configurations are needed")
    random.Random(42).shuffle(ids)
    folds = {config_id: i % 5 + 1 for i, config_id in enumerate(ids)}
    write_json(output / "folds.json", {"seed": 42, "folds": 5, "mixed": folds})
    write_json(output / "configurations.json", configs)
    write_json(output / "batches.json", provenance)
    write_json(output / "queue_rps.json", queue_rps)
    write_json(output / "coverage.json", {d: {k: v for (axis, k), v in sorted(coverage.items()) if axis == d}
                                         for d in sorted({axis for axis, _ in coverage})})
    covered = {}
    for name, schema in schemas.items():
        rows, pairs, missing_side = pair_rows(audit, attempts, vectors[name], schema)
        prefix = output / name
        prefix.mkdir(exist_ok=True)
        write_json(prefix / "feature_schema.json", schema)
        # A single block can supervise action outcomes before repeated votes
        # establish any stable pairwise winners. Keep a valid empty CSV then.
        pair_fields = ["config_id", "case", "tier", "pair_a", "pair_b", "winner", "run_id",
                       "queue", "round", "current_policy", "candidate_policy", "candidate_better",
                       *schema["feature_names"]]
        write_csv(prefix / "pairs.csv", pair_fields, rows)
        window_rows = []
        for run_id, vector in vectors[name].items():
            row = attempts[run_id]
            window_rows.append({"run_id": run_id, "config_id": row["config_id"], "case": row["case"],
                                "current_policy": row["scheduler"], "window_start_ns": row[name + "_window_start_ns"],
                                "window_end_ns": row[name + "_window_end_ns"],
                                **dict(zip(schema["observation"]["feature_names"], vector, strict=True))})
        write_table(prefix / "windows.csv", window_rows)
        covered[name] = {}
        for case in ("mixed", "front", "back"):
            subset = [p for p in preferences if p["case"] == case and p["winner"]]
            covered[name][case] = {
                tier: {
                    "pairs": sum((p["config_id"], p["pair_a"], p["pair_b"]) in pairs
                                 for p in subset if p["tier"] == tier),
                    "configs": len({p["config_id"] for p in subset if p["tier"] == tier
                                    and (p["config_id"], p["pair_a"], p["pair_b"]) in pairs}),
                    "one_direction": sum((p["config_id"], p["pair_a"], p["pair_b"]) in missing_side
                                         for p in subset if p["tier"] == tier),
                    "no_direction": sum((p["config_id"], p["pair_a"], p["pair_b"]) not in pairs | missing_side
                                        for p in subset if p["tier"] == tier),
                    "rows": sum(r["case"] == case and r["tier"] == tier for r in rows),
                } for tier in ("S", "M", "R")}
    write_table(output / "run_evidence.csv", list(attempts.values()))
    write_table(output / "round_votes.csv", audit)
    write_table(output / "preferences.csv", preferences)
    raw_by_rps = defaultdict(Counter)
    vote_reasons = defaultdict(Counter)
    for preference in preferences:
        if preference["case"] == "mixed":
            raw_by_rps[str(preference["target_rps"])][preference["tier"]] += 1
    for row in audit:
        vote_reasons[row["case"]][row["vote_reason"]] += 1
    cumulative = {
        levels: {"pairs": sum(p["case"] == "mixed" and p["tier"] in levels for p in preferences),
                 "configs": len({p["config_id"] for p in preferences if p["case"] == "mixed"
                                 and p["tier"] in levels})}
        for levels in ("S", "SM", "SMR")
    }
    report = {"raw": counts, "mixed_cumulative": cumulative, "mixed_by_rps": raw_by_rps,
              "round_vote_reasons": vote_reasons, "after_windows": covered, "sensitivity": {
                  str(margin): counts_by_layer(outcomes(attempts, margin)[0]) for margin in (D("0.02"), D("0.10"))}}
    write_json(output / "label_statistics.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    report = prepare(args.results_dir, args.output_dir)
    print(json.dumps(report["raw"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
