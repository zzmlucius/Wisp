"""Paired mapping sensitivity on fixed-policy development traces. No fitting or selection."""
# Replay parameter alternatives on observed trajectories without claiming unmeasured performance.
from collections import Counter
from dataclasses import asdict
from math import log1p
from statistics import median

from ..data.records import write_csv
from ..features import POLICIES, write_json
from Agent.Switcher.mapping import action_gains, outcome_route
from Agent.Switcher.shadow import variants
from .replay import first_action
from .validation import decision, summary


def paired(rows, baseline, rates):
    """Only compare latency for the same non-HOLD action, and EPS when both pass."""
    pairs = [(baseline[r["run_id"]], r) for r in rows if r["complete"]]
    delays, progress = [], []
    for a, b in pairs:
        if a["target"] == b["target"] and a["first_ready_s"] is not None and b["first_ready_s"] is not None:
            delays.append(b["first_ready_s"] - a["first_ready_s"])
        if a["after"] and b["after"]:
            group = rates[b["run_id"]]
            old, new = group[a["target"]], group[b["target"]]
            if old > 0 and new > 0:
                progress.append(float(new / old - 1))
    return dict(pairs=len(pairs), changed=sum(a["target"] != b["target"] for a, b in pairs),
                added=sum(not a["after"] and b["after"] for a, b in pairs),
                lost=sum(a["after"] and not b["after"] for a, b in pairs),
                same_switches=len(delays), median_delay_delta_s=median(delays) if delays else None,
                both_pass=len(progress), median_back_delta=median(progress) if progress else None,
                back_above_5pct=sum(v > .05 for v in progress), back_below_minus_5pct=sum(v < -.05 for v in progress))


def triggers(rows):
    return dict(Counter(r["reason"] for r in rows if r["complete"] and r["target"] != r["current"]))


def reciprocal_pairs(rows, round_ids):
    """Flag A→B and B→A on matching fixed runs. This cannot measure live oscillation."""
    starts = {}
    for r in rows:
        if r["complete"]:
            key = round_ids[r["run_id"]], r["current"]
            if key in starts:
                raise ValueError("Duplicate policy in a matched round")
            starts[key] = r
    pairs = []
    for (group, current), row in starts.items():
        target = row["target"]
        other = starts.get((group, target))
        if current < target and other and other["target"] == current:
            pairs.append([row["run_id"], other["run_id"]])
    return pairs


class MappingStudy:
    """Each alternative sees the original timeline, even past the baseline's first action."""

    def __init__(self, base):
        self.base = base
        self.settings = dict(variants(base))
        self.runs = {name: [] for name in self.settings}
        self.opportunities = {}

    def __call__(self, row, trace, actions):
        for name, cfg in self.settings.items():
            choice = first_action(row.current, trace, actions, cfg)
            if not actions:
                choice["reason"] = "missing_window"
            self.runs[name].append(decision(row, row.period, **choice))
        # Reveal matched measurements only after scoring every alternative.
        # These are first-window routes, not necessarily confirmed switches.
        if row.passed and len(row.targets) == len(POLICIES) - 1:
            gains = action_gains(row.current, actions[0], self.base) if actions else None
            for name, label in row.targets.items():
                if label.both_pass and label.log_gain is not None and label.log_gain > log1p(.05) + 1e-10:
                    route = outcome_route(actions[0][name], gains[name], self.base) if actions else "missing_window"
                    self.opportunities.setdefault(row.run_id, {})[name] = route

    def export(self, output, original, rates, round_ids):
        baseline = {r["run_id"]: r for r in original}
        if not original or len(baseline) != len(original):
            raise ValueError("Expected distinct baseline runs")
        routes = Counter(route for group in self.opportunities.values() for route in group.values())
        report = dict(scope="Static first action, already resident. No live transitions or cost calibration.",
                      baseline=asdict(self.base), baseline_triggers=triggers(original),
                      baseline_reciprocal_pairs=reciprocal_pairs(original, round_ids),
                      observed_back_above_5pct=dict(
                          starts=len(self.opportunities), directions=sum(routes.values()),
                          baseline_first_window_routes=dict(routes),
                          baseline_chosen=sum(baseline[uid]["target"] in group
                                              for uid, group in self.opportunities.items())),
                      results={})
        details = []
        for name, rows in self.runs.items():
            if [r["run_id"] for r in rows] != list(baseline):
                raise ValueError("Mapping comparison requires identical runs in the same order")
            for r in rows:
                ref = baseline[r["run_id"]]
                details.append(dict(setting=name, run_id=r["run_id"], config_id=r["config_id"], period=r["fold"],
                                    current=r["current"], complete=r["complete"], before=r["before"],
                                    baseline_target=ref["target"], baseline_passed=ref["after"],
                                    baseline_ready_s=ref["first_ready_s"], target=r["target"], after=r["after"],
                                    first_ready_s=r["first_ready_s"], reason=r["reason"]))
            stats = summary(rows)
            stats["triggers"] = triggers(rows)
            stats["reciprocal_pairs"] = reciprocal_pairs(rows, round_ids)
            stats["chosen_back_above_5pct"] = sum(
                r["target"] in self.opportunities.get(r["run_id"], {}) for r in rows)
            for policy in POLICIES:
                starts = [r for r in rows if r["current"] == policy]
                stats[policy]["vs_baseline"] = paired(starts, baseline, rates)
                stats[policy]["by_period"] = {
                    period: paired([r for r in starts if r["fold"] == period], baseline, rates)
                    for period in sorted({r["fold"] for r in starts})}
            report["results"][name] = stats
        write_csv(output / "mapping_study.csv", list(details[0]), details)
        write_json(output / "mapping_study.json", report)
        return report
