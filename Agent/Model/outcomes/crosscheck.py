"""Replay a fixed Wisp model on disjoint configurations, optionally testing earlier calibration data."""
# Keep the evaluation configurations separate from the model's training population.
import argparse
from copy import copy
from dataclasses import asdict, replace
from math import isfinite
from pathlib import Path

from ..data.evidence import boolean
from ..data.records import read_csv
from ..features import POLICIES, read_json, write_json
from ..predictor import PolicyPredictor
from Agent.Switcher.mapping import MappingConfig
from .calibration import temporal_check
from .dataset import load_examples
from .mapping_study import MappingStudy, paired, reciprocal_pairs
from .replay import load_traces
from .validation import absolute_scores, evaluate_partition, export, gain_error, report_for, round_measurements


def paired_scores(reference, audit):
    """Compare absolute scores and action gains on their respective common directions."""
    def key(r):
        return r["run_id"], r["config_id"], r["current"], r["candidate"]

    original = read_csv(reference / "heldout_actions.csv")
    index = {key(r): r for r in original}
    if (len(index) != len(original) or len(index) != len(audit)
            or set(index) != {key(r) for r in audit}):
        raise ValueError("Reference must contain the same unique evaluation directions")
    common, old_gains, new_gains = [], [], []
    for row in audit:
        other = index[key(row)]
        if any(boolean(other[k]) != row[k] for k in ("hold_passed", "candidate_passed")):
            raise ValueError("Reference labels disagree with evaluation data")
        old, new = {}, {}
        for field in ("front_gain", "log_gain"):
            predicted = "predicted_" + field
            actual = float(other[field]) if other.get(field) else None
            if actual != row.get(field):
                raise ValueError("Reference gain labels disagree with evaluation data")
            available = row.get(predicted) is not None and other.get(predicted)
            old[predicted] = float(other[predicted]) if available else None
            new[predicted] = row[predicted] if available else None
            old[field] = new[field] = actual
        old_gains.append(dict(old, config_id=row["config_id"]))
        new_gains.append(dict(new, config_id=row["config_id"]))
        if row["candidate_score"] is None or not other["candidate_score"]:
            continue
        common.append(dict(row, ref_hold_score=float(other["hold_score"]),
                           ref_candidate_score=float(other["candidate_score"])))
    return dict(reference_dir=str(reference), observed=len(audit), common=len(common),
                reference=absolute_scores(common, prefix="ref_"), current=absolute_scores(common),
                gains=dict(reference=gain_error(old_gains), current=gain_error(new_gains)))


def paired_replay(reference, replay, periods, rates, round_ids):
    """Compare first actions, retaining HOLD when a model has no supported observation."""
    records = read_csv(reference / "heldout_gate.csv")
    original = {r["run_id"]: r for r in records}
    if (len(records) != len(original) or len(original) != len(replay)
            or set(original) != {r["run_id"] for r in replay}):
        raise ValueError("Reference must contain the same unique replay runs")
    baseline = {}
    for r in replay:
        uid = r["run_id"]
        old = original[uid]
        if (any(old[k] != r[k] for k in ("config_id", "current", "passing"))
                or any(boolean(old[k]) != r[k] for k in ("before", "complete"))
                or old["target"] not in POLICIES):
            raise ValueError(f"Reference replay labels disagree for {uid}")
        delay = float(old["first_ready_s"]) if old["first_ready_s"] else None
        if ((delay is None) != (old["target"] == r["current"])
                or delay is not None and (not isfinite(delay) or delay < 0)):
            raise ValueError(f"Invalid first action in reference for {uid}")
        passed = old["target"] in r["passing"].split(",")
        if r["complete"] and boolean(old["after"]) != passed:
            raise ValueError(f"Reference result disagrees for {uid}")
        baseline[uid] = dict(run_id=uid, current=r["current"], target=old["target"], complete=r["complete"],
                             after=passed, first_ready_s=delay, scored_windows=int(old["scored_windows"]),
                             unsupported_windows=int(old["unsupported_windows"]))

    def compare(starts):
        stats = paired(starts, baseline, rates)
        coverage = [(baseline[r["run_id"]], r) for r in starts if r["complete"]]

        def supported(item):
            return item["scored_windows"] > item["unsupported_windows"]

        stats.update(new_support=sum(not supported(a) and supported(b) for a, b in coverage),
                     lost_support=sum(supported(a) and not supported(b) for a, b in coverage))
        return stats

    report = dict(reference_dir=str(reference),
                  reference_reciprocal_pairs=reciprocal_pairs(baseline.values(), round_ids),
                  reciprocal_pairs=reciprocal_pairs(replay, round_ids))
    for policy in POLICIES:
        starts = [r for r in replay if r["current"] == policy]
        report[policy] = compare(starts)
        report[policy]["by_period"] = {
            p: compare([r for r in starts if periods[r["run_id"]] == p])
            for p in sorted({periods[r["run_id"]] for r in starts})}
    return report


def crosscheck(model_dir, dataset, output, replay_archive=None, *, calibration_before=None, reference=None,
               mapping_study=False):
    if mapping_study and replay_archive is None:
        raise ValueError("Mapping comparison needs a development --replay-archive")
    model_dir, dataset, output = model_dir.resolve(), dataset.resolve(), output.resolve()
    inputs = [model_dir, dataset] + ([reference.resolve()] if reference else [])
    if any(output.is_relative_to(p) or p.is_relative_to(output) for p in inputs):
        raise ValueError("Choose a separate cross-check directory")
    meta = read_json(model_dir / "model_metadata.json")
    ids = meta.get("training_config_ids")
    if (meta["task"] != "outcomes" or not ids or not isinstance(ids, list)
            or len(set(ids)) != meta["training_configs"]):
        raise ValueError("Require an outcome model with its training configuration IDs")
    predictor = PolicyPredictor.load(model_dir)
    mapping = MappingConfig(**read_json(model_dir / "validation.json")["mapping"])
    obs, env, rows = load_examples(dataset, meta["view"], features=meta["features"])
    if env != predictor.environment or obs != predictor.schema["observation"]:
        raise ValueError("Model and archive environments or feature schemas differ")
    training = set(ids)
    # Keep the evaluation cohort fixed when comparing a time subset with the full archive.
    reserved = set(meta.get("archive_config_ids", ids))
    if not training <= reserved or (meta.get("train_since") and "archive_config_ids" not in meta):
        raise ValueError("Missing or inconsistent archive configuration IDs")
    held = [row for row in rows if row.config_id not in reserved]
    if not held:
        raise ValueError("No unseen development configurations")
    excluded = len(rows) - len(held)
    adjustment = direct_report = trial = None
    model = predictor.model
    calibration = getattr(model, "calibration", None)
    if calibration_before is not None:
        if calibration is None:
            raise ValueError("Temporal calibration needs a model fitted with --calibrate")
        trial, held, adjustment = temporal_check(model, held, calibration_before)
        # Decide before observing later labels or evaluation scores.
        model = copy(model)
        model.calibration = calibration.checked(trial)
        adjustment.update(selection=model.calibration.selection, proposal=asdict(trial))
    elif calibration and calibration.proposed and calibration.proposed != calibration.sources:
        trial = replace(calibration, sources=calibration.proposed)
    traces = load_traces(replay_archive, dataset, held, obs, meta["view"]) if replay_archive else None
    throughput, round_ids = round_measurements(dataset)
    output.mkdir(parents=True, exist_ok=True)
    if trial is not None:
        # Replay the unguarded proposal separately, without mutating the frozen model.
        unguarded = copy(model)
        unguarded.calibration = trial
        direct = evaluate_partition(unguarded, held, "external", mapping, traces=traces)
        export(output, "_direct", *direct)
        direct_report = report_for(*direct, throughput)
    study = MappingStudy(mapping) if mapping_study else None
    tables = evaluate_partition(model, held, "external", mapping, traces=traces, compare=study)
    report = report_for(*tables, throughput)
    if study is not None:
        study.export(output, tables[2], throughput, round_ids)
        report["mapping_study"] = "mapping_study.json"
    if reference is not None:
        report["paired_scores"] = paired_scores(reference, tables[1])
        if tables[2] and (reference / "heldout_gate.csv").is_file():
            report["paired_gate"] = paired_replay(reference, tables[2], {r.run_id: r.period for r in held},
                                                   throughput, round_ids)
    report.update(model=meta["model_name"], features=meta["features"], train_since=meta.get("train_since"),
                  pressure_tail=meta["pressure_tail"], training_windows=meta.get("training_windows"),
                  calibrated=calibration is not None, temporal_calibration=adjustment,
                  unguarded=direct_report,
                  excluded_configs=len(reserved.intersection(r.config_id for r in rows)),
                  training_overlap=len(training.intersection(r.config_id for r in rows)),
                  excluded_windows=excluded, unseen_configs=len({r.config_id for r in held}))
    export(output, "", *tables)
    write_json(output / "validation.json", report)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--dataset-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--replay-archive", type=Path)
    parser.add_argument("--mapping-study", action="store_true",
                        help="Replay one mapping change at a time on the same development scores")
    parser.add_argument("--reference-dir", type=Path,
                        help="Also compare supported first-window scores on identical held-out directions")
    parser.add_argument("--calibration-before", metavar="YYYYMMDDTHHMMSS",
                        help="Reserve earlier UTC queues for calibration and evaluate only later configurations")
    args = parser.parse_args()
    crosscheck(args.model_dir, args.dataset_dir, args.output_dir, args.replay_archive,
               calibration_before=args.calibration_before, reference=args.reference_dir,
               mapping_study=args.mapping_study)
