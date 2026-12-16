"""Read-only Wisp SP3 workload audit and grouped four-action outcome experiment.

Run from Wisp root, using the existing pairwise data. This requires no kernel
actions. Replaying a different fixed-policy run does not estimate switch costs.
"""
import argparse
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean

import numpy as np
from sklearn.ensemble import RandomForestRegressor

from Agent.Model.features import POLICIES, read_json
from Agent.Model.data.records import read_csv
from Agent.Model.pairwise.train_pairwise import (
    PARAMETERS, fit, load_features, read_evidence, score_windows,
)
from Agent.Model.pairwise.rules import recommendation
from .replay import SPLIT, round_key


def audit(rows, complete):
    for case in ("front", "mixed"):
        valid = [r for r in rows if r["case"] == case and r["technical_valid"]]
        counts = Counter()
        for r in valid:
            rate, target = r["actual_rps"], r["target_rps"]
            band = "ok" if abs(rate - target) <= target * r["rps_tolerance"] else ("low" if rate < target else "high")
            counts["p99_ok" if r["request_p99_us"] <= r["latency_limit_us"] else "p99_high", band] += 1
        print(case, len(valid), "technically valid; p99 and RPS band", dict(counts))
        for fg in ("4", "8", "14"):
            all_rows = [r for r in valid if r["front_workers"] == fg]
            print("  workers", fg, "strict passes out of valid by RPS")
            for rate in sorted({r["target_rps"] for r in all_rows}):
                block = [r for r in all_rows if r["target_rps"] == rate]
                print(f'{rate}:{sum(r["strict_front_met"] for r in block)}/{len(block)}', end=" ")
            print()
    mixed = [r for r in rows if r["case"] == "mixed"]
    print("mixed 14-worker grid and period; attempts, technical, strict")
    for late in (False, True):
        for supplemental in (False, True):
            subset = [r for r in mixed if r["front_workers"] == "14" and (r["queue"] >= SPLIT) == late
                      and bool(r["target_rps"] % 250) == supplemental]
            print("late", late, "supplement", supplemental, len(subset),
                  sum(r["technical_valid"] for r in subset), sum(r["strict_front_met"] is True for r in subset))
    for rate in (500, 625, 1500, 1625):
        examples = [r for r in mixed if (r["front_workers"], r["back_threads"], r["target_rps"]) == ("14", "4", rate)]
        print("14 / 4", rate, "attempts, technical, strict", len(examples),
              sum(r["technical_valid"] for r in examples), sum(r["strict_front_met"] is True for r in examples))
    print("number of feasible schedulers per complete round",
          sorted(Counter(sum(r["strict_front_met"] for r in g.values()) for g in complete.values()).items()))
    slots = defaultdict(list)
    for r in mixed:
        if r["strict_front_met"] is not None:
            slots[r["config_id"], r["scheduler"]].append(r["strict_front_met"])
    print("passes over 3 valid repeats per config-policy slot",
          sorted(Counter(sum(a) for a in slots.values() if len(a) == 3).items()))
    for p in POLICIES:
        print("technical failures", p, sum(not r["technical_valid"] for r in mixed if r["scheduler"] == p))
    reduced = [g for g in complete.values() if 0 < sum(r["strict_front_met"] for r in g.values()) < 4]
    print("fully observed rounds with different strict pass outcomes", len(reduced),
          "distinct configs", len({g["default"]["config_id"] for g in reduced}))


def evaluate(name, rows, y, current, predicted):
    # De-duplicate starts by selecting default for the main statistic.
    idx = np.arange(len(current))
    held = (current == 0)
    actual = y[idx, predicted]
    before = y[idx, current]
    by_cfg = defaultdict(list)
    for i in idx[held]:
        by_cfg[rows[i]["config_id"]].append(int(actual[i]))
    all_starts = defaultdict(list)
    for i in idx:
        all_starts[rows[i]["config_id"]].append(int(actual[i]))
    swing = (y.max(axis=1) > y.min(axis=1))
    lavd = (current == POLICIES.index("scx_lavd")) & (before == 0) & swing
    print(name, f"{100 * mean(mean(g) for g in by_cfg.values()):.2f}",
          f"{100 * mean(mean(g) for g in all_starts.values()):.2f}",
          int(actual[held & swing].sum()), int((actual > before).sum()),
          int((actual < before).sum()), int(actual[lavd].sum()), int((predicted != current).sum()))


def retrieve(x, y, current, train, test, config_ids, neighbors):
    """Same-policy lookup of the nearest training configurations.

    The median trace summary is a prototype. Average the feasible actions over
    available complete rounds, preserving multiple winners and all failures.
    """
    out = current.copy()
    for j in range(len(POLICIES)):
        by_cfg = defaultdict(list)
        for i in np.flatnonzero(train & (current == j)):
            by_cfg[config_ids[i]].append(i)
        keys = sorted(by_cfg)
        if len(keys) < neighbors:
            continue
        history = np.array([np.median(x[by_cfg[k]], axis=0) for k in keys])
        values = np.array([y[by_cfg[k]].mean(axis=0) for k in keys])
        for i in np.flatnonzero(test & (current == j)):
            distance = np.mean(np.abs(history - x[i]), axis=1)
            scores = values[np.argsort(distance, kind="stable")[:neighbors]].mean(axis=0)
            best = np.flatnonzero(np.isclose(scores, scores.max(), atol=1e-10, rtol=0))
            if len(best) == 1 and scores[best[0]] - scores[j] > 0.1 + 1e-10:
                out[i] = best[0]
    return out[test]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=Path("Agent/Model/results/pairwise/dataset"))
    ds = parser.parse_args().dataset
    rows = list(read_evidence(ds).values())
    matrix = defaultdict(dict)
    for r in rows:
        if r["case"] == "mixed" and r["strict_front_met"] is not None:
            matrix[round_key(r)][r["scheduler"]] = r
    complete = {k: g for k, g in matrix.items() if set(g) == set(POLICIES)}
    audit(rows, complete)
    schema = read_json(ds / "main/feature_schema.json")
    names = schema["observation"]["feature_names"]
    windows = {w["run_id"]: w for w in load_features(ds / "main/windows.csv", names)}
    pairs = [p for p in load_features(ds / "main/pairs.csv", schema["feature_names"])
             if p["case"] == "mixed" and p["tier"] == "S"]
    obs = [g[p] for g in complete.values() for p in POLICIES]
    x = np.array([windows[r["run_id"]]["vector"] for r in obs])
    # All share 14 vCPUs. Use physical units, no scaling fitted on test data.
    cgroups = {w["run_id"]: w for w in read_csv(ds / "cgroup/windows.csv")}
    reduced = {"cpu_usage_mean": 100, "runnable_per_cpu": 1, "cpu_psi_some_pct": 100,
               "fg_cpu_cores_used": 14, "bg_cpu_cores_used": 14,
               "fg_cpu_psi_some_pct": 100, "bg_cpu_psi_some_pct": 100}
    for r in obs:
        uid = r["run_id"]
        if any(cgroups[uid][k] != windows[uid][k] for k in ("window_start_ns", "window_end_ns")):
            raise ValueError(f"{uid}: compact features do not share the main window")
    compact = np.array([[float(cgroups[r["run_id"]][k]) / d for k, d in reduced.items()] for r in obs])
    compact_policy = np.column_stack([compact, x[:, -len(POLICIES):]])
    y = np.array([[complete[round_key(r)][p]["strict_front_met"] for p in POLICIES] for r in obs], dtype=float)
    current = np.array([POLICIES.index(r["scheduler"]) for r in obs])
    counts = Counter(r["config_id"] for r in obs)
    wt = np.array([1 / counts[r["config_id"]] for r in obs])
    contrast = y - y.mean(axis=1, keepdims=True)
    by_cfg = {r["config_id"]: r for r in rows if r["case"] == "mixed"}
    splits = {
        "config5": read_json(ds / "folds.json")["mixed"],
        "thread_grid9": {k: (v["front_workers"], v["back_threads"]) for k, v in by_cfg.items()},
        "period2": {k: v["queue"] >= SPLIT for k, v in by_cfg.items()},
    }
    for col in ("queue", "front_workers", "back_threads"):
        assert all(r[col] == by_cfg[r["config_id"]][col] for r in obs)
    print("method, default-start macro%, all-start macro%, default chosen passes on",
          int(((current == 0) & (y.max(axis=1) > y.min(axis=1))).sum()), "swing rounds,",
          "rescued / harmed / LAVD rescued / switches across", len(obs), "starts")
    evaluate("keep", obs, y, current, current)
    for j, p in enumerate(POLICIES):
        evaluate(p, obs, y, current, np.full_like(current, j))
    PARAMETERS["forest"]["n_jobs"] = 1
    for test, groups in splits.items():
        print(test)
        picks = {k: np.full_like(current, -1) for k in ("pair_S", "joint", "centered", "centered_no_margin",
                                                        "joint_compact", "lookup3", "lookup5", "lookup7")}
        for fold in sorted(set(groups.values())):
            held = np.array([groups[r["config_id"]] == fold for r in obs])
            if not held.any():
                continue
            idx = np.where(held)[0]
            model = fit([p for p in pairs if groups[p["config_id"]] != fold], schema, "forest")
            scores = score_windows(model, [windows[obs[i]["run_id"]] for i in idx])
            for i in idx:
                r = obs[i]
                winner = recommendation(r["scheduler"], scores[r["run_id"]])[0]
                picks["pair_S"][i] = POLICIES.index(winner)
            for k in (3, 5, 7):
                picks[f"lookup{k}"][held] = retrieve(compact, y, current, ~held, held, [r["config_id"] for r in obs], k)
            for name, targets, features in (("joint", y, x), ("centered", contrast, x),
                                            ("joint_compact", y, compact_policy)):
                model = RandomForestRegressor(**PARAMETERS["forest"])
                model.fit(features[~held], targets[~held], sample_weight=wt[~held])
                pred = model.predict(features[held])
                for i, scores_i in zip(idx, pred, strict=True):
                    best = np.flatnonzero(scores_i == scores_i.max())
                    j = best[0] if len(best) == 1 else current[i]
                    improvement = scores_i[j] - scores_i[current[i]]
                    picks[name][i] = j if improvement > 0.1 else current[i]
                    if name == "centered":
                        picks["centered_no_margin"][i] = j if improvement > 0 else current[i]
        for name, pred in picks.items():
            assert np.all(pred >= 0)
            evaluate(name, obs, y, current, pred)
        if test == "thread_grid9":
            print("held out front/back, configs, default-start macro% (LAVD / pair_S / lookup5)")
            for fold in sorted(set(groups.values())):
                per_config = defaultdict(list)
                for i, r in enumerate(obs):
                    if current[i] == 0 and groups[r["config_id"]] == fold:
                        choices = [POLICIES.index("scx_lavd"), picks["pair_S"][i], picks["lookup5"][i]]
                        per_config[r["config_id"]].append(y[i, choices])
                if per_config:
                    metrics = np.mean([np.mean(v, axis=0) for v in per_config.values()], axis=0)
                    print(fold, len(per_config), np.round(metrics * 100, 2))


if __name__ == "__main__":
    main()
