"""Fold-local foreground evidence for CPU contention above the observed PSI range."""
# Tail evidence is learned within each training fold and must not absorb held-out outcomes.
from collections import defaultdict
from dataclasses import dataclass
from math import ceil, isfinite, ulp
from statistics import mean, median

from ..features import POLICIES
from ..scoring import Outcome


PRESSURE = ("cpu_usage_mean", "runnable_per_cpu", "cpu_psi_some_pct")


def cpu_boundary(value):
    """A time-weighted window of 100% readings can land one float either side."""
    return 100.0 if abs(value - 100.0) <= ulp(100.0) else value


def _action(groups, target):
    # Even an incomplete round can provide evidence of harm. Use the same
    # complete rounds for every candidate below to preserve one HOLD score.
    if any(r.targets[target].harm for group in groups for r in group if target in r.targets):
        return None
    rescues, both = [], []
    for group in groups:
        labels = [r.targets[target] for r in group if len(r.targets) == len(POLICIES) - 1]
        if labels:
            rescues.append(mean(t.rescue for t in labels))
            both.append(mean(t.both_pass for t in labels))
    if sum(value > 0 for value in rescues) < 3:
        return None

    # Equal weight per configuration. Half a pseudo-count in each of the
    # four cells avoids inferring zero risk from a small harm-free sample.
    n = len(rescues)
    total = sum(rescues)
    # Worst smoothed gain after dropping one configuration. A sensitivity
    # check, not a statistical confidence interval or a guarantee on new loads.
    floor = (total - max(rescues)) / (n - 1 + 2)
    return Outcome((total + .5) / (n + 2), .5 / (n + 2), (sum(both) + .5) / (n + 2),
                   n, source="pressure_tail", front_floor=floor)


@dataclass(frozen=True)
class PressureTail:
    psi_cut: float
    min_cpu: float
    min_runnable: float
    actions: dict[str, Outcome | None]

    @classmethod
    def fit(cls, rows, current):
        grouped = defaultdict(list)
        for r in rows:
            if r.current == current:
                grouped[r.config_id].append(r)
        if not grouped:
            return None
        # A long run or extra repetitions cannot move the cut by receiving
        # more votes. Use a single median per configuration and keep ties.
        psi = {k: median(r.vector[2] for r in group) for k, group in grouped.items()}
        cut = sorted(psi.values(), reverse=True)[ceil(len(psi) / 4) - 1]
        if cut <= 0 or cut == min(psi.values()):
            return None
        groups = [group for k, group in grouped.items() if psi[k] >= cut]
        actions = {}
        for p in POLICIES:
            if p != current:
                # Preserve the joint model's requirement for observations of
                # both branches of a direction somewhere in the training fold.
                branches = {r.passed for group in grouped.values() for r in group if p in r.targets}
                actions[p] = _action(groups, p) if len(branches) == 2 else None
        if not any(actions.values()):
            return None
        return cls(cut, min(median(r.vector[0] for r in g) for g in groups),
                   min(median(r.vector[1] for r in g) for g in groups), actions)

    def accepts(self, vector, ranges):
        cpu, runnable, psi = vector[:3]
        if not all(map(isfinite, (cpu, runnable, psi))):
            return False
        # Neither an isolated utilization spike nor lower-side extrapolation
        # qualifies. Cap overshoot at one observed span, including for runqueue.
        cpu = cpu_boundary(cpu)
        if not (max(0., cpu_boundary(self.min_cpu)) <= cpu <= 100
                and runnable >= max(1., self.min_runnable)
                and ranges[2][1] < psi <= 100):
            return False
        for i, (low, high) in ranges.items():
            if i == 0:
                low, high = map(cpu_boundary, (low, high))
            if not low <= (cpu if i == 0 else vector[i]) <= high + (high - low):
                return False
        return True
