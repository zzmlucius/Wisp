"""Held-out decisions, fixed-policy baselines and gain diagnostics."""
# Keep missing evidence distinct from a measured failure when comparing held-out decisions.
from collections import defaultdict
from dataclasses import asdict
import json
from math import expm1, sqrt
from statistics import mean, median

from ..data.evidence import read_evidence
from ..data.records import write_csv
from ..features import POLICIES
from Agent.Switcher.mapping import action_gains, choose_outcome, describe
from .replay import first_actions


def score(model, rows):
    return model.score_many([r.current for r in rows], [r.vector for r in rows])


def decision(row, fold, target, reason, **details):
    # Only reveal the measured alternatives after making the decision.
    results = {p: bool(t.rescue or t.both_pass) for p, t in row.targets.items()}
    results[row.current] = row.passed
    passing = [p for p in POLICIES if results.get(p)]
    passed = results.get(target)
    if "strict_target" in details:
        details["strict_passed"] = results.get(details["strict_target"])
    if "uncalibrated_target" in details:
        details["uncalibrated_passed"] = results.get(details["uncalibrated_target"])
    progress = None
    if row.passed and passed:
        if target == row.current:
            progress = 0.0
        elif row.targets[target].log_gain is not None:
            progress = expm1(row.targets[target].log_gain)
    return dict(run_id=row.run_id, config_id=row.config_id, fold=fold,
                current=row.current, target=target, reason=reason,
                complete=len(row.targets) == len(POLICIES) - 1,
                before=row.passed, after=passed,
                passing=",".join(passing), recoverable=not row.passed and bool(passing),
                back_gain=progress, **details)


def validate(rows, folds, fit, config, *, by_run=False, traces=None, corrections=None):
    """Split before any model fitting or aggregation of historical prototypes."""
    def assignment(row):
        return folds[row.run_id if by_run else row.config_id]

    predictions, audit, replay = [], [], []
    for fold in sorted(set(folds.values())):
        train = [r for r in rows if assignment(r) != fold]
        held = [r for r in rows if assignment(r) == fold]
        if not train or not held:
            raise ValueError("Empty training or held-out partition")
        fitted = fit(train)
        if corrections is not None and hasattr(fitted, "calibration"):
            corrections[str(fold)] = asdict(fitted.calibration)
        decisions, actions, gated = evaluate_partition(fitted, held, fold, config, traces=traces)
        predictions.extend(decisions)
        audit.extend(actions)
        replay.extend(gated)
    return predictions, audit, replay


def evaluate_partition(fitted, held, fold, config, *, traces=None, compare=None):
    """Use a fitted model without refitting or updating support on held-out inputs."""
    predictions, audit, replay = [], [], []
    if traces is not None:
        for row, choice in zip(held, first_actions(fitted, held, traces, config, compare=compare), strict=True):
            replay.append(decision(row, fold, **choice))
    estimates, original = fitted.score_with_reference([r.current for r in held], [r.vector for r in held])
    for row, actions, raw in zip(held, estimates, original, strict=True):
        gains = action_gains(row.current, actions, config)
        target, reason = choose_outcome(row.current, actions, config, gains=gains)
        comparison = {}
        if hasattr(fitted, "calibration"):
            comparison["uncalibrated_target"] = choose_outcome(row.current, raw, config)[0]
        for candidate, label in row.targets.items():
            estimate = actions[candidate]
            before = raw[candidate]
            audit.append(dict(run_id=row.run_id, config_id=row.config_id, fold=fold,
                              current=row.current, candidate=candidate,
                              source=estimate.source if estimate else "unsupported",
                              support=estimate.support if estimate else 0,
                              front_floor=estimate.front_floor if estimate else None,
                              front_gain=label.front_gain, log_gain=label.log_gain,
                              hold_passed=row.passed, candidate_passed=bool(label.rescue or label.both_pass),
                              hold_score=estimate.hold_score if estimate else None,
                              candidate_score=estimate.candidate_score if estimate else None,
                              raw_hold_score=before.hold_score if before else None,
                              raw_candidate_score=before.candidate_score if before else None,
                              predicted_front_gain=estimate.front_gain if estimate else None,
                              predicted_log_gain=estimate.log_gain if estimate else None,
                              net_front=gains[candidate]["front"] if gains[candidate] else None,
                              net_back=gains[candidate]["back"] if gains[candidate] else None))
        predictions.append(decision(row, fold, target, reason,
                                    estimate_source=next((v.source for v in actions.values() if v), "unsupported"),
                                    outside=",".join(fitted.outside(row.current, row.vector)),
                                    estimates=json.dumps(describe(actions), allow_nan=False), **comparison))
    return predictions, audit, replay


def matched_windows(predictions, folds):
    """Keep the same configurations per start across all periods, including in totals."""
    groups = defaultdict(list)
    for p in predictions:
        if p["complete"]:
            groups[p["config_id"], p["current"]].append(p)
    return [p for group in groups.values() if {s["fold"] for s in group} == folds for p in group]


def round_measurements(dataset):
    """Keep candidate measurements on the evaluation side of the model boundary."""
    rounds = defaultdict(dict)
    index, keys = {}, {}
    for r in read_evidence(dataset).values():
        if r["case"] == "mixed":
            key = r["config_id"], r["batch_id"], r["round"]
            group = rounds[key]
            group[r["scheduler"]] = r["back_events_s"]
            index[r["run_id"]] = group
            keys[r["run_id"]] = key
    return index, keys


def round_throughputs(dataset):
    return round_measurements(dataset)[0]


def compare_fixed(starts, policy, throughput):
    """Compare the recommended action to a fixed policy, even when the source failed."""
    saved = lost = 0
    gains = []
    for p in starts:
        baseline = policy in p["passing"].split(",")
        saved += int(p["after"] and not baseline)
        lost += int(baseline and not p["after"])
        if baseline and p["after"]:
            rates = throughput[p["run_id"]]
            selected, fixed = rates[p["target"]], rates[policy]
            if selected > 0 and fixed > 0:
                gains.append(float(selected / fixed - 1))
    return dict(rescues=saved, harms=lost, back_pairs=len(gains),
                median_back_gain=median(gains) if gains else None,
                above_5pct=sum(g > .05 for g in gains), below_minus_5pct=sum(g < -.05 for g in gains))


def paired_comparison(predictions, starts, name, reference, rate):
    target, passed = reference + "_target", reference + "_passed"
    incomplete = [p for p in predictions if p["current"] == name and not p["complete"]
                  and p[target] != p["target"]]
    known = [p for p in incomplete if None not in (p["after"], p[passed])]
    return {
        "changed": sum(p[target] != p["target"] for p in starts),
        reference + "_passes": sum(p[passed] for p in starts),
        reference + "_rate": rate(lambda p: p[passed]),
        "rescued": sum(p["after"] and not p[passed] for p in starts),
        "harmed": sum(p[passed] and not p["after"] for p in starts),
        "incomplete": dict(changed=len(incomplete), unknown=len(incomplete) - len(known),
                           rescued=sum(p["after"] and not p[passed] for p in known),
                           harmed=sum(p[passed] and not p["after"] for p in known)),
    }


def decision_sources(predictions):
    groups = defaultdict(list)
    for p in predictions:
        groups[p["estimate_source"] or "hold"].append(p)
    result = {}
    for key, group in groups.items():
        complete = [p for p in group if p["complete"]]
        result[key] = dict(windows=len(group), complete=len(complete),
                           missing_target=sum(p["after"] is None for p in group),
                           rescues=sum(p["after"] and not p["before"] for p in complete),
                           harms=sum(p["before"] and not p["after"] for p in complete))
    return result


def summary(predictions, throughput=None):
    # Fixed denominator for comparisons. Never interpret a missing result as a loss.
    complete = [p for p in predictions if p["complete"]]
    report = {"windows": len(predictions), "missing_target": sum(p["after"] is None for p in predictions)}
    for name in POLICIES:
        starts = [p for p in complete if p["current"] == name]
        by_config = defaultdict(list)
        for p in starts:
            by_config[p["config_id"]].append(p)

        def rate(measure):
            if not by_config:
                return None
            return mean(mean(measure(p) for p in group) for group in by_config.values())

        progress = [p["back_gain"] for p in starts if p["back_gain"] is not None]
        report[name] = dict(windows=len(starts), configs=len(by_config),
                            before=rate(lambda p: p["before"]), after=rate(lambda p: p["after"]),
                            passes=sum(p["after"] for p in starts),
                            fixed={k: rate(lambda p: k in p["passing"].split(",")) for k in POLICIES},
                            oracle=rate(lambda p: bool(p["passing"])),
                            oracle_passes=sum(bool(p["passing"]) for p in starts),
                            switches=sum(p["target"] != name for p in starts),
                            at_risk=sum(p["before"] for p in starts),
                            recoverable=sum(p["recoverable"] for p in starts),
                            back_pairs=len(progress), median_back_gain=median(progress) if progress else None,
                            rescues=sum(p["after"] and not p["before"] for p in starts),
                            harms=sum(p["before"] and not p["after"] for p in starts))
        if predictions and "first_ready_s" in predictions[0]:
            times = [p["first_ready_s"] for p in starts if p["first_ready_s"] is not None]
            report[name]["median_first_ready_s"] = median(times) if times else None
            report[name]["fully_unsupported"] = sum(
                p["unsupported_windows"] == p["scored_windows"] > 0 for p in starts)
            report[name]["no_window"] = sum(not p["scored_windows"] for p in starts)
            if "strict_target" in predictions[0]:
                report[name]["vs_strict"] = dict(
                    exposed=sum(p["tail_windows"] > 0 for p in starts),
                    tail_switches=sum(p["estimate_source"] == "pressure_tail" for p in starts),
                    **paired_comparison(predictions, starts, name, "strict", rate))
        else:
            report[name]["outside"] = sum(bool(p["outside"]) for p in starts)
        if predictions and "uncalibrated_target" in predictions[0]:
            report[name]["vs_uncalibrated"] = paired_comparison(predictions, starts, name, "uncalibrated", rate)
        if throughput is not None:
            report[name]["vs_fixed"] = {p: compare_fixed(starts, p, throughput) for p in POLICIES}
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
            bias = [mean(pred - y for y, pred in rows) for rows in grouped.values()]
            result[key] = dict(pairs=sum(map(len, grouped.values())), configs=len(grouped),
                               bias=mean(bias), rmse=sqrt(mean(errors)), zero_rmse=sqrt(mean(zero)))
    return result


def absolute_scores(audit, *, prefix=""):
    """Compare HOLD and candidate scores on the same supported directions."""
    groups = defaultdict(list)
    for row in audit:
        if row[prefix + "hold_score"] is not None and row[prefix + "candidate_score"] is not None:
            groups[row["config_id"]].append(row)
    if not groups:
        return {}

    def average(fn):
        return mean(mean(fn(row) for row in group) for group in groups.values())

    def errors(side):
        def error(row):
            return row[prefix + side + "_score"] - row[side + "_passed"]
        return dict(bias=average(error), brier=average(lambda row: error(row) ** 2))

    return dict(pairs=sum(map(len, groups.values())), configs=len(groups),
                hold=errors("hold"), candidate=errors("candidate"))


def diagnostics(audit):
    by_action = defaultdict(list)
    by_source = defaultdict(list)
    for row in audit:
        by_action[f"{row['current']}->{row['candidate']}"].append(row)
        if row["source"] != "unsupported":
            by_source[row["source"]].append(row)
    return dict(gain_error=gain_error(audit),
                absolute_scores={key: absolute_scores(group) for key, group in by_source.items()},
                raw_absolute_scores={key: absolute_scores(group, prefix="raw_") for key, group in by_source.items()},
                directions={key: dict(observed=len(group), **gain_error(group))
                            for key, group in sorted(by_action.items())})


def report_for(held, audit, replay, throughput):
    report = dict(by_source=decision_sources(held), **summary(held, throughput), **diagnostics(audit))
    if replay:
        report["first_action"] = dict(
            scope="Already resident; first ready target scored by same-round fixed runs, no actual switch",
            by_source=decision_sources(replay), **summary(replay, throughput))
    return report


def export(output, suffix, held, actions, replay):
    if replay:
        write_csv(output / f"heldout_gate{suffix}.csv", list(replay[0]), replay)
    write_csv(output / f"heldout_actions{suffix}.csv", list(actions[0]), actions)
    write_csv(output / f"heldout{suffix}.csv", list(held[0]), held)
