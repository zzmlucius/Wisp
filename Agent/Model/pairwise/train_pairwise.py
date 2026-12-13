"""Fit and evaluate pairwise policies using shared configuration-held-out folds."""
import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median, mean

import joblib
import numpy as np
import sklearn
from sklearn.ensemble import RandomForestClassifier
from sklearn.tree import DecisionTreeClassifier

from ..features import POLICIES, read_json, write_json
from .rules import (D, SWITCH_THRESHOLD, candidate_vector, eligible, excess, recommendation,
                       validate_pair_schema)
from ..predictor import PolicyPredictor
from .prepare_pairwise import DECIMALS, parse_number, write_table
from ..data.records import read_csv
from ..multiclass.train_tree import FOREST_PARAMS, MODEL_PARAMS

PARAMETERS = {
    "tree": {"max_depth": 3, "min_samples_leaf": 10, "random_state": 42},
    "forest": dict(FOREST_PARAMS),
}
ESTIMATORS = {"tree": DecisionTreeClassifier, "forest": RandomForestClassifier}
LAYERS = ("S", "SM", "SMR")


def group(rows, key):
    groups = defaultdict(list)
    for row in rows:
        groups[key(row)].append(row)
    return groups


def pair_id(row):
    return row["config_id"], row["pair_a"], row["pair_b"]


def direction(row):
    return row["current_policy"], row["candidate_policy"]


def weights(rows):
    by_cfg = group(rows, lambda r: r["config_id"])
    by_pair = group(rows, pair_id)
    by_direction = group(rows, lambda r: (pair_id(r), direction(r)))
    result = []
    for r in rows:
        key = pair_id(r)
        wp = by_pair[key]
        count_pairs = len({pair_id(p) for p in by_cfg[r["config_id"]]})
        assert len({direction(p) for p in wp}) == 2
        result.append(1 / (count_pairs * 2 * len(by_direction[key, direction(r)])))
    scale = len(rows) / len(by_cfg)
    return np.asarray(result) * scale


def fit(rows, schema, kind):
    w = weights(rows)
    y = [int(r["candidate_better"]) for r in rows]
    model = ESTIMATORS[kind](**PARAMETERS[kind])
    model.fit([r["vector"] for r in rows], y, sample_weight=w)
    combos = {direction(r) for r in rows}
    return model, combos


def policy_only(rows):
    totals, wins = Counter(), Counter()
    for r, weight in zip(rows, weights(rows), strict=True):
        combo = direction(r)
        totals[combo] += weight
        wins[combo] += int(r["candidate_better"]) * weight
    return {key: wins[key] / total for key, total in totals.items()}


def load_features(path, names):
    rows = read_csv(path)
    for r in rows:
        r["vector"] = [float(r[name]) for name in names]
        if not np.isfinite(r["vector"]).all():
            raise ValueError(f"{path}: nonfinite features")
    return rows


def fixed_policy(rows):
    def rank(policy):
        configs = group([r for r in rows if r["scheduler"] == policy], lambda r: r["config_id"])
        score = mean(mean(r["strict_front_met"] is True for r in runs) for runs in configs.values())
        back = [mean(float(r["back_events_s"]) for r in runs if r["strict_front_met"] is True)
                for runs in configs.values() if any(r["strict_front_met"] is True for r in runs)]
        return score, mean(back) if back else 0
    return max(POLICIES, key=rank)


def fit_legacy(path, evidence, test_ids, kind):
    rows = read_csv(path / "dataset.csv")
    schema = read_json(path / "feature_schema.json")
    by_suffix = {"/".join(r["run_id"].split("/")[-3:]): r for r in evidence.values() if r["case"] == "mixed"}
    train = [r for r in rows if by_suffix[r["run_id"]]["config_id"] not in test_ids]
    args = {**MODEL_PARAMS, "max_depth": 3} if kind == "tree" else FOREST_PARAMS
    return ESTIMATORS[kind](**args).fit(
        [[float(r[name]) for name in schema["feature_names"]] for r in train],
        [r["target_policy"] for r in train]), schema


def eval_pairs(rows):
    if not rows:
        return {"rows": 0, "accuracy": None}
    w = weights(rows)
    accuracy = lambda x, y: float(np.average(x, weights=y))
    hits = [int(r["candidate_better"]) == (r["score"] > 0.5 if r["score"] is not None else False) for r in rows]
    details = {}
    for pair, items in group(list(range(len(rows))), lambda i: (rows[i]["pair_a"], rows[i]["pair_b"])).items():
        sub = [rows[i] for i in items]
        details["/".join(pair)] = {"rows": len(items), "configs": len({r["config_id"] for r in sub}),
                                  "accuracy": accuracy([hits[i] for i in items], weights(sub))}
    return {"rows": len(rows), "pairs": len({pair_id(r) for r in rows}),
            "configs": len({r["config_id"] for r in rows}),
            "scores_available": sum(r["score"] is not None for r in rows),
            "accuracy": accuracy(hits, w), "by_policy_pair": details}


def replay_row(w, score_map, method, fold, current, picked, reason):
    result = {k: current[k] for k in ("run_id", "config_id", "queue", "round", "target_rps",
                                     "front_workers", "back_threads")}
    result.update(method=method, fold=fold, current_policy=current["scheduler"],
                  recommended_policy=picked["scheduler"], reason=reason,
                  window_start_ns=w["window_start_ns"], window_end_ns=w["window_end_ns"],
                  comparative=eligible(current) and eligible(picked), switched=picked["scheduler"] != current["scheduler"],
                  scores={p: score_map.get(p) for p in POLICIES if p != current["scheduler"]})
    for side, row in (("current", current), ("recommended", picked)):
        for field in ("run_id", "technical_valid", "technical_error", "actual_rps", "request_p99_us",
                      "back_events_s", "strict_front_met"):
            result[side + "_" + field] = row[field]
        result[side + "_eligible"] = eligible(row)
        e = excess(row) if eligible(row) else (None, None)
        result[side + "_rps_excess"], result[side + "_latency_excess"] = e
    return result


def interval(values):
    if not values:
        return None
    samples = np.random.default_rng(42).choice(values, (2000, len(values)), replace=True)
    return np.quantile(samples.mean(axis=1), [0.025, 0.975]).tolist()


def macro(rows, value):
    values = {cid: mean(value(r) for r in runs) for cid, runs in group(rows, lambda r: r["config_id"]).items()}
    return {"rows": len(rows), "configs": len(values), "mean": mean(values.values()) if values else None,
            "ci95_by_config": interval(list(values.values()))}


def delta(r, field):
    return float(r["recommended_" + field] - r["current_" + field])


def back_relative(r):
    return float(r["recommended_back_events_s"] / r["current_back_events_s"] - 1)


def summarize(replay, methods):
    by_method = group(replay, lambda r: r["method"])
    ids = {m: {r["run_id"] for r in by_method[m] if r["comparative"]} for m in methods}
    common = set.intersection(*ids.values())
    all_pass = set.intersection(*({r["run_id"] for r in by_method[m]
                                   if r["run_id"] in common and r["current_strict_front_met"]
                                   and r["recommended_strict_front_met"] and r["current_back_events_s"] > 0}
                                  for m in methods))
    report = {}
    for method in methods:
        all_rows = by_method[method]
        selected = [r for r in all_rows if r["run_id"] in common]
        back = [r for r in all_rows if r["run_id"] in all_pass]
        passing_by_method = [r for r in selected if r["current_strict_front_met"]
                             and r["recommended_strict_front_met"] and r["current_back_events_s"] > 0]
        both_over = [r for r in selected if not r["current_strict_front_met"] and not r["recommended_strict_front_met"]]
        tied_base = [r for r in passing_by_method if r["switched"]]
        near_tie = sum(max(r["current_back_events_s"], r["recommended_back_events_s"])
                       <= D("1.05") * min(r["current_back_events_s"], r["recommended_back_events_s"]) for r in tied_base)
        eligible_current = [r for r in all_rows if r["current_eligible"]]
        cfgs = group(selected, lambda r: r["config_id"])
        deltas = []
        for cid, runs in sorted(cfgs.items()):
            comp = [r for r in runs if r["run_id"] in all_pass]
            fail = [r for r in runs if not r["current_strict_front_met"] and not r["recommended_strict_front_met"]]
            deltas.append({"method": method, "config_id": cid, "common_rows": len(runs),
                           "front_pass_delta": mean(int(r["recommended_strict_front_met"]) - int(r["current_strict_front_met"])
                                                    for r in runs),
                           "shared_back_rows": len(comp),
                           "median_relative_back_delta": median(map(back_relative, comp)) if comp else None,
                           "both_over_rows": len(fail),
                           "mean_rps_excess_delta": mean(delta(r, "rps_excess") for r in fail) if fail else None,
                           "mean_latency_excess_delta": mean(delta(r, "latency_excess") for r in fail) if fail else None})
        report[method] = ({
            "replay_rows": len(all_rows), "comparable": len(ids[method]), "configs": len({r["config_id"] for r in all_rows}),
            "recommendation_missing": sum(not r["recommended_eligible"] for r in eligible_current),
            "recommended_technical_failure": sum(not r["recommended_technical_valid"] for r in eligible_current),
            "recommended_missing_scores": sum(r["recommended_technical_valid"] and not r["recommended_eligible"]
                                              for r in eligible_current),
            "front_pass_rate_missing_as_failure": macro(eligible_current, lambda r: int(r["recommended_strict_front_met"] is True)),
            "front_pass_rate": macro(selected, lambda r: int(r["recommended_strict_front_met"])),
            "current_front_pass_rate": macro(selected, lambda r: int(r["current_strict_front_met"])),
            "front_pass_delta": macro(selected, lambda r: int(r["recommended_strict_front_met"]) - int(r["current_strict_front_met"])),
            "shared_back_delta": {**macro(back, back_relative),
                                  "median_over_rows": median(map(back_relative, back)) if back else None,
                                  "median_over_config_medians": median(d["median_relative_back_delta"] for d in deltas
                                                                      if d["median_relative_back_delta"] is not None) if back else None},
            "pairwise_back_median": median(map(back_relative, passing_by_method)) if passing_by_method else None,
            "pairwise_back_denominator": len(passing_by_method),
            "switch_rate": macro(all_rows, lambda r: int(r["switched"])),
            "passed_to_failed": sum(r["current_strict_front_met"] and not r["recommended_strict_front_met"] for r in selected),
            "switched_both_pass": len(tied_base),
            "switched_both_pass_median_back_delta": median(map(back_relative, tied_base)) if tied_base else None,
            "near_tie_switches": near_tie,
            "near_tie_switch_fraction": near_tie / len(tied_base) if tied_base else None,
            "rps_excess_delta_both_over": macro(both_over, lambda r: delta(r, "rps_excess")),
            "latency_excess_delta_both_over": macro(both_over, lambda r: delta(r, "latency_excess")),
        }, deltas)
    return {"common_comparable_rows": len(common), "common_both_pass_rows": len(all_pass),
            "methods": {k: v[0] for k,v in report.items()}}, [r for _, d in report.values() for r in d]


def export_replay(path, rows):
    write_table(path, [{**r, "scores": json.dumps(r["scores"], sort_keys=True)} for r in rows])


def read_evidence(path):
    rows = read_csv(path / "run_evidence.csv")
    for r in rows:
        r["round"] = int(r["round"])
        for k in DECIMALS:
            r[k] = parse_number(r[k])
        r["technical_valid"] = r["technical_valid"] == "True"
        r["strict_front_met"] = {"True": True, "False": False, "": None}[r["strict_front_met"]]
    return {r["run_id"]: r for r in rows}


def train(dataset, output, legacy=None):
    dataset, output = dataset.resolve(), output.resolve()
    if output.is_relative_to(dataset) or dataset.is_relative_to(output):
        raise ValueError("Choose separate dataset and model directories")
    output.mkdir(parents=True, exist_ok=True)
    schema = read_json(dataset / "main" / "feature_schema.json")
    cgroup_schema = read_json(dataset / "cgroup" / "feature_schema.json")
    validate_pair_schema(schema)
    validate_pair_schema(cgroup_schema)
    folds = read_json(dataset / "folds.json")["mixed"]
    evidence = read_evidence(dataset)
    configurations = read_json(dataset / "configurations.json")
    if set(folds) != {cid for cid, cfg in configurations.items() if cfg["case"] == "mixed"}:
        raise ValueError("Folds must cover all mixed configurations")
    observed = {(r["config_id"], r["batch_id"], r["round"], r["scheduler"]): r for r in evidence.values()}
    pairs = load_features(dataset / "main" / "pairs.csv", schema["feature_names"])
    main = [r for r in pairs if r["case"] == "mixed"]
    front = [r for r in pairs if r["case"] == "front"]
    cgroup = load_features(dataset / "cgroup" / "pairs.csv", cgroup_schema["feature_names"])
    all_windows = load_features(dataset / "main" / "windows.csv", schema["observation"]["feature_names"])
    windows = [r for r in all_windows if r["case"] == "mixed"]
    side_windows = {r["run_id"]: r for r in load_features(dataset / "cgroup" / "windows.csv",
                      cgroup_schema["observation"]["feature_names"])}
    front_folds = {cid: i % 5 + 1 for i,cid in enumerate(sorted(k for k,c in configurations.items() if c["case"] == "front"))}
    if legacy:
        if read_json(legacy / "feature_schema.json")["feature_names"] != cgroup_schema["observation"]["feature_names"]:
            raise ValueError("Legacy features do not match the cgroup ablation")
    replay, classifications, support = [], defaultdict(list), []
    core_methods = ["keep", "fixed"] + [f"{kind}_{layer}" for layer in LAYERS for kind in ("tree", "forest", "policy")]
    for fold in sorted(set(folds.values())):
        test_ids = {cid for cid, f in folds.items() if f == fold}
        tr = [r for r in main if r["config_id"] not in test_ids]
        te = [r for r in main if r["config_id"] in test_ids]
        replay_windows = [r for r in windows if r["config_id"] in test_ids]
        tr_e = [r for r in evidence.values() if r["case"] == "mixed" and r["config_id"] not in test_ids]
        fixed = fixed_policy(tr_e)
        models = {}
        for layer in LAYERS:
            subset = [r for r in tr if r["tier"] in layer]
            history = policy_only(subset)
            for kind in ("tree", "forest", "policy"):
                method = f"{kind}_{layer}"
                models[method] = history if kind == "policy" else fit(subset, schema, kind)
                classify(te, method, models[method], classifications[method], fold)
                support.append({"method": method, "fold": fold, "rows": len(subset),
                                "pairs": len({pair_id(r) for r in subset}),
                                "configs": len({r["config_id"] for r in subset})})
        tr_side = [r for r in cgroup if r["config_id"] not in test_ids]
        tr_front = [r for r in front if front_folds[r["config_id"]] != fold]
        te_front = [r for r in front if front_folds[r["config_id"]] == fold]
        for kind in ("tree", "forest"):
            by_side = fit(tr_side, cgroup_schema, kind)
            extended = fit(tr + tr_front, schema, kind)
            models[f"{kind}_SMR_cgroup"] = by_side
            models[f"{kind}_SMR_plus_front"] = extended
            classify(te, f"{kind}_SMR_plus_front", extended, classifications[f"{kind}_SMR_plus_front"], fold)
            classify(te_front, f"{kind}_front_extension", extended, classifications[f"{kind}_front_extension"], fold)
            if legacy:
                models[f"{kind}_multiclass"] = fit_legacy(legacy, evidence, test_ids, kind)
        score_tables, legacy_predictions = {}, {}
        current_side_windows = [side_windows[w["run_id"]] for w in replay_windows if w["run_id"] in side_windows]
        for method, lookup in models.items():
            if method.endswith("_multiclass"):
                if current_side_windows:
                    predictions = lookup[0].predict([w["vector"] for w in current_side_windows])
                    legacy_predictions[method] = dict(zip((w["run_id"] for w in current_side_windows),
                                                          map(str, predictions), strict=True))
                else:
                    legacy_predictions[method] = {}
            else:
                score_tables[method] = score_windows(lookup, current_side_windows if method.endswith("_cgroup")
                                                     else replay_windows)
        for w in replay_windows:
            c = evidence[w["run_id"]]
            policy = c["scheduler"]
            for method in ["keep", "fixed", *models]:
                scores = {}
                if method == "keep":
                    picked, reason = policy, "keep_current"
                elif method == "fixed":
                    picked, reason = fixed, "best_fixed_on_training_fold"
                elif method.endswith("_multiclass"):
                    side = side_windows.get(w["run_id"])
                    picked, reason = (legacy_predictions[method][w["run_id"]], "legacy_multiclass") if side else (
                        policy, "missing_cgroup_window")
                else:
                    side = side_windows.get(w["run_id"]) if method.endswith("_cgroup") else w
                    if side:
                        scores = score_tables[method][w["run_id"]]
                        picked, reason = recommendation(policy, scores)
                    else:
                        picked, reason = policy, "missing_cgroup_window"
                other = observed[c["config_id"], c["batch_id"], c["round"], picked]
                replay.append(replay_row(side if method.endswith(("_cgroup", "_multiclass")) and side else w,
                                         scores, method, fold, c, other, reason))
        print(f"Completed fold {fold}", flush=True)

    core, deltas = summarize(replay, core_methods)
    classification_report = {method: {level: eval_pairs([r for r in rows if r["tier"] == level])
                                      for level in LAYERS[-1]}
                             for method, rows in classifications.items()}
    select_pool = [f"{kind}_{layer}" for layer in LAYERS for kind in ("tree", "forest")]
    def selection_key(method):
        kind, layer = method.split("_")
        metrics = core["methods"][method]
        back = metrics["shared_back_delta"]["median_over_rows"]
        return (metrics["front_pass_rate"]["mean"], back if back is not None else float("-inf"),
                kind == "tree", -len(layer))
    selected = max(select_pool, key=selection_key)
    # Prefer the simplest setting within one percentage point if its paired throughput is comparable.
    best_front, best_back = selection_key(selected)[:2]
    selected = min((m for m in select_pool if selection_key(m)[0] >= best_front - 0.01
                    and selection_key(m)[1] >= best_back - 0.01),
                   key=lambda m: (m.startswith("forest"), len(m.split("_")[1]), -selection_key(m)[0]))
    comparisons = {"core": core}
    for kind in ("tree", "forest"):
        extras = [f"{kind}_SMR", f"{kind}_SMR_cgroup", f"{kind}_SMR_plus_front"]
        if legacy:
            extras.append(f"{kind}_multiclass")
        comparisons[kind + "_extensions"], detail = summarize(replay, ["keep", *extras])
        deltas.extend(detail)

    # Refit only after the OOF study, with the selected layer and estimator.
    kind, layer = selected.split("_")
    final_rows = [r for r in main if r["tier"] in layer]
    model, supported = fit(final_rows, schema, kind)
    model_directory = {"tree": "decision-tree", "forest": "random-forest"}[kind]
    artifact = output / "models" / model_directory
    artifact.mkdir(parents=True, exist_ok=True)
    joblib.dump(model, artifact / "model.joblib")
    write_json(artifact / "feature_schema.json", schema)
    write_json(artifact / "model_metadata.json", {"task": "pairwise", "model_name": kind,
              "prediction_api_version": 1, "training_tiers": layer, "threshold": SWITCH_THRESHOLD,
              "parameters": model.get_params(), "scikit_learn_version": sklearn.__version__,
              "supported_combinations": sorted(supported), "training_rows": len(final_rows),
              "training_pairs": len({pair_id(r) for r in final_rows}),
              "training_configs": len({r["config_id"] for r in final_rows})})
    restored = PolicyPredictor.load(artifact)
    expected = score_windows((model, supported), windows)
    actual = score_windows((restored.model, restored.supported), windows)
    if any(not same_scores(scores, actual[run_id]) for run_id, scores in expected.items()):
        raise ValueError("Reloaded model scores differ from the fitted model")
    stress = queue_stress(windows, main, schema, evidence, observed, kind, layer)
    write_table(output / "fold_support.csv", support)
    write_table(output / "heldout_pairs.csv", [r for rows in classifications.values() for r in rows])
    export_replay(output / "heldout_replay.csv", replay)
    write_table(output / "config_deltas.csv", deltas)
    write_json(output / "comparison.json", {"basis": "development configuration-held-out replay; no switch cost",
        "classification": classification_report, "replay": comparisons, "selected": selected,
        "queue_stress_selected": stress, "reload_verified_windows": len(windows),
        "selection_rule": "strict frontend pass, then common throughput; within 1 pp / 1% choose simpler"})
    print(f"Selected {selected}; reloaded on {len(windows)} windows.", flush=True)


def score_windows(model, windows):
    scores = {w["run_id"]: dict.fromkeys(p for p in POLICIES if p != w["current_policy"]) for w in windows}
    if isinstance(model, dict):
        for w in windows:
            row = scores[w["run_id"]]
            row.update({p: model.get((w["current_policy"], p), 0.5) for p in row})
        return scores
    estimator, combos = model
    requests = [(w, p) for w in windows for p in scores[w["run_id"]] if (w["current_policy"], p) in combos]
    if requests:
        values = estimator.predict_proba([candidate_vector(w["vector"], p) for w, p in requests])
        for (w, policy), value in zip(requests, values[:, list(estimator.classes_).index(1)], strict=True):
            scores[w["run_id"]][policy] = float(value)
    return scores


def same_scores(a, b):
    return all((a[p] is None and b[p] is None) or (a[p] is not None and b[p] is not None
               and abs(a[p] - b[p]) < 1e-12) for p in a)


def classify(rows, method, model, output, fold):
    if isinstance(model, dict):
        scores = [model.get(direction(r), 0.5) for r in rows]
    else:
        classifier, combos = model
        indexes = [i for i, r in enumerate(rows) if direction(r) in combos]
        scores = [None] * len(rows)
        if indexes:
            probabilities = classifier.predict_proba([rows[i]["vector"] for i in indexes])
            for i, array in zip(indexes, probabilities, strict=True):
                scores[i] = float(array[list(classifier.classes_).index(1)])
    output.extend({k: r[k] for k in ("run_id", "config_id", "case", "tier", "pair_a", "pair_b", "winner",
                                     "current_policy", "candidate_policy", "candidate_better")}
                  | {"method": method, "fold": fold, "score": score}
                  for r, score in zip(rows, scores, strict=True))


def queue_stress(windows, rows, schema, evidence, observed, kind, layer):
    by_queue = group(windows, lambda w: evidence[w["run_id"]]["queue"])
    result = {}
    for queue, held in sorted(by_queue.items()):
        held_ids = {e["config_id"] for e in evidence.values() if e["queue"] == queue}
        tr = [r for r in rows if r["config_id"] not in held_ids and r["tier"] in layer]
        model = fit(tr, schema, kind)
        replay = []
        score_table = score_windows(model, held)
        for w in held:
            c = evidence[w["run_id"]]
            p = c["scheduler"]
            scores = score_table[w["run_id"]]
            selected, reason = recommendation(p, scores)
            r = observed[c["config_id"], c["batch_id"], c["round"], selected]
            replay.append(replay_row(w, scores, "selected", queue, c, r, reason))
            replay.append(replay_row(w, {}, "keep", queue, c, c, "keep_current"))
        result[queue], _ = summarize(replay, ["keep", "selected"])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--legacy-dataset", type=Path)
    args = parser.parse_args()
    train(args.dataset_dir, args.output_dir, args.legacy_dataset)


if __name__ == "__main__":
    main()
