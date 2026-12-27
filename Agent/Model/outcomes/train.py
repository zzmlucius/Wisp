"""Fit a grouped outcome model on already audited Wisp windows. No workloads run."""
# Training consumes audited archives; evaluation workloads are not launched by this module.
import argparse
from dataclasses import asdict
from importlib import import_module
import json
from pathlib import Path

import joblib
import sklearn

from ..data.records import write_csv
from ..features import FEATURE_PROFILES, read_json, write_json
from ..predictor import PRESSURE_FORMAT, PolicyPredictor
from Agent.Switcher.mapping import MappingConfig
from .calibration import fit_calibration
from .dataset import load_examples
from .models import MODELS
from .partitions import group_folds, period_folds, utc_split
from .replay import expand_training, load_traces, training_windows
from .validation import export, matched_windows, report_for, round_throughputs, score, summary, validate


def save_estimator(output, model, name, rows, obs, env, *, view, features, archive_ids, window_info,
                   train_since=None):
    """Write the same inference contract for grouped training and local development studies."""
    portable = name == "local-pressure" and not hasattr(model, "calibration") and not hasattr(model, "pressure_tails")
    if portable:
        write_json(output / "model.json", model.to_portable())
    else:
        joblib.dump(model, output / "model.joblib")
    write_json(output / "feature_schema.json", dict(task="outcomes", version=1, observation=obs))
    backend = getattr(model, "backend", None)
    backend_version = import_module(backend).__version__ if backend in ("xgboost", "lightgbm") else None
    write_json(output / "model_metadata.json", dict(
        **({"serialization": PRESSURE_FORMAT} if portable else {}),
        backend_version=backend_version,
        train_since=train_since, archive_config_ids=archive_ids, training_windows=window_info,
        pressure_tail=hasattr(model, "pressure_tails"), training_config_ids=sorted({r.config_id for r in rows}),
        calibration=asdict(model.calibration) if hasattr(model, "calibration") else None,
        tail_evidence={p: asdict(tail) for p, tail in getattr(model, "pressure_tails", {}).items()},
        task="outcomes", model_name=name, scikit_learn_version=sklearn.__version__, environment=env,
        view=view, features=features, training_rows=len(rows), training_configs=len({r.config_id for r in rows}),
        comparable_targets=sum(len(r.targets) for r in rows)))
    loaded = PolicyPredictor.load(output)
    if score(loaded.model, rows) != score(model, rows):
        raise RuntimeError("Reloaded model changed outcome estimates")


def train(dataset, output, name="outcome-forest", view="main", features="pressure", period_split=None,
          mapping=MappingConfig(), *, group_checks=(), replay_archive=None, pressure_tail=False,
          calibrate=False, train_since=None, train_windows=1):
    dataset, output = dataset.resolve(), output.resolve()
    if output.is_relative_to(dataset) or dataset.is_relative_to(output):
        raise ValueError("Choose separate dataset and model directories")
    if name in ("pressure-lookup", "local-pressure") and features != "pressure":
        raise ValueError("Pressure lookup only uses pressure features")
    if pressure_tail and (view, features) != ("main", "pressure"):
        raise ValueError("Pressure tail requires --view main --features pressure")
    if type(train_windows) is not int or train_windows < 1:
        raise ValueError("Expected a positive --train-windows count")
    if train_windows > 1 and replay_archive is None:
        raise ValueError("Multiple training windows require --replay-archive")
    obs, env, rows = load_examples(dataset, view, features=features)
    archive_ids = sorted({r.config_id for r in rows})
    if train_since is not None:
        if period_split is not None:
            raise ValueError("Use separate runs for --train-since and --period-split")
        _, rows = utc_split(rows, train_since)
    partitions = {key: group_folds(dataset, key) for key in group_checks}
    folds = read_json(dataset / "folds.json")["mixed"]
    if train_since is not None:
        # Restrict both the inner fits and all reported folds to the selected period.
        folds = {r.config_id: folds[r.config_id] for r in rows}
        partitions = {key: {r.run_id: assignments[r.run_id] for r in rows}
                      for key, assignments in partitions.items()}

    traces = load_traces(replay_archive, dataset, rows, obs, view) if replay_archive else None
    selected = None
    if train_windows > 1:
        selected = {r.run_id: training_windows(r, traces[r.run_id], train_windows) for r in rows}

    def fit_base(examples):
        learning = expand_training(examples, selected) if selected else examples
        model = MODELS[name](learning, obs["feature_names"], len(env["cpus"]))
        if pressure_tail:
            # The tail rule counts evidence per configuration using audited anchors only.
            model.fit_pressure_tail(examples)
        return model

    def fit(examples):
        model = fit_base(examples)
        if calibrate:
            model.calibration = fit_calibration(examples, fit_base)
        return model

    throughput = round_throughputs(dataset)
    exports = []

    def evaluate(assignments, suffix="", *, by_run=False):
        corrections = {}
        held, audit, replay = validate(rows, assignments, fit, mapping, by_run=by_run,
                                       traces=traces, corrections=corrections)
        check = report_for(held, audit, replay, throughput)
        if corrections:
            check["calibration_by_fold"] = corrections
        exports.append((suffix, held, audit, replay))
        return check, held

    report, _ = evaluate(folds)
    for key, assignments in partitions.items():
        check, held = evaluate(assignments, "_" + key, by_run=True)
        groups = sorted(set(assignments.values()))
        check["folds"] = {str(f): summary([p for p in held if p["fold"] == f]) for f in groups}
        if key == "block":
            # Missing results need not have the same distribution in different blocks.
            matched = matched_windows(held, set(groups))
            check["matched"] = summary(matched)
            check["matched"]["folds"] = {
                str(f): summary([p for p in matched if p["fold"] == f]) for f in groups
            }
        report[key + "_check"] = check
    if period_split:
        periods = period_folds(dataset, period_split)
        check, _ = evaluate(periods, "_period")
        report["period_check"] = dict(split=period_split, **check)
    model = fit(rows)
    output.mkdir(parents=True, exist_ok=True)
    window_info = dict(max_per_run=train_windows, windows=len(rows), source_runs=len(rows))
    if selected:
        manifest = [dict(run_id=r.run_id, config_id=r.config_id, index=index,
                         window_start_ns=start, window_end_ns=end, weight=1 / len(selected[r.run_id]))
                    for r in rows for index, (_, (start, end)) in enumerate(selected[r.run_id], 1)]
        window_info.update(windows=len(manifest), manifest="training_windows.csv")
        write_csv(output / window_info["manifest"], list(manifest[0]), manifest)
    save_estimator(output, model, name, rows, obs, env, view=view, features=features,
                   archive_ids=archive_ids, window_info=window_info, train_since=train_since)
    for tables in exports:
        export(output, *tables)
    write_json(output / "validation.json", dict(
        scope="Static first windows; per-policy rates use complete rounds, equal configuration weight",
        mapping=asdict(mapping), pressure_tail=pressure_tail, calibrated=calibrate,
        features=features, train_since=train_since, training_windows=window_info, **report))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-dir", type=Path, default=Path("TestData/models/pairwise/dataset"))
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--model", choices=MODELS, default="outcome-forest")
    parser.add_argument("--view", choices=("main", "cgroup"), default="main")
    parser.add_argument("--features", choices=FEATURE_PROFILES, default="pressure")
    parser.add_argument("--train-since", metavar="YYYYMMDDTHHMMSS",
                        help="Fit only from this UTC queue prefix, retaining all archive IDs for exclusion")
    parser.add_argument("--pressure-tail", action="store_true",
                        help="Fit an experimental foreground-only rule for above-range system CPU PSI")
    parser.add_argument("--calibrate", action="store_true",
                        help="Fit separate probability corrections on grouped inner held-out predictions")
    parser.add_argument("--period-split", help="Also hold out queues before/after this UTC queue prefix")
    parser.add_argument("--group-checks", nargs="+", choices=("block", "threads"), default=(),
                        help="Also leave out whole numbered blocks or foreground/background thread pairs")
    parser.add_argument("--replay-archive", type=Path,
                        help="Also replay the audited Collector streams to the first confirmed recommendation")
    parser.add_argument("--train-windows", type=int, default=1,
                        help="Maximum disjoint windows per training run, sharing one unit of weight")
    parser.add_argument("--mapping", type=Path, help="Use the same JSON settings as the online mapper")
    args = parser.parse_args()
    mapping = MappingConfig(**read_json(args.mapping)) if args.mapping else MappingConfig()
    report = train(args.dataset_dir, args.output_dir, args.model, args.view, args.features,
                   args.period_split, mapping, group_checks=args.group_checks, replay_archive=args.replay_archive,
                   pressure_tail=args.pressure_tail, calibrate=args.calibrate, train_since=args.train_since,
                   train_windows=args.train_windows)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
