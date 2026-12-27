"""Fit probability corrections only on predictions from inner held-out runs."""
# Probability corrections must be learned from out-of-fold predictions to avoid optimistic scores.
from collections import defaultdict
from dataclasses import dataclass, replace
from math import fsum

from .partitions import utc_split


MIN_CONFIGS = 3


@dataclass(frozen=True)
class Correction:
    configs: int
    pairs: int
    periods: int
    slope: float = 1.
    offset: float = 0.

    def __post_init__(self):
        if not (0 <= self.slope <= 1 and 0 <= self.offset <= 1 and self.slope + self.offset <= 1):
            raise ValueError("Invalid probability correction")

    def apply(self, outcome):
        if self.slope == 1 and self.offset == 0:
            return outcome
        # Mix the original four events with "both pass" and "both fail".
        # Thus BOTH marginals transform as f(p) = slope * p + offset,
        # including a joint model's shared HOLD across different candidates.
        a = self.slope
        return replace(outcome, rescue=a * outcome.rescue, harm=a * outcome.harm,
                       both_pass=a * outcome.both_pass + self.offset, raw_harm=outcome.risk,
                       front_floor=None if outcome.front_floor is None else a * outcome.front_floor)


def inner_splits(rows):
    """Cross configurations with time groups. Purge both from each inner fit."""
    configs = sorted({r.config_id for r in rows})
    periods = sorted({r.period for r in rows})
    if len(configs) < 2:
        return
    # Config IDs are content hashes. Group adjacent periods to bound training cost.
    cfg_fold = {cid: i % 3 for i, cid in enumerate(configs)}
    time_fold = {p: 2 * i // len(periods) for i, p in enumerate(periods)}
    groups = defaultdict(list)
    for row in rows:
        groups[cfg_fold[row.config_id], time_fold[row.period]].append(row)
    for (cfg, period), held in sorted(groups.items()):
        train = [r for r in rows if cfg_fold[r.config_id] != cfg
                 and (len(periods) == 1 or time_fold[r.period] != period)]
        if train:
            yield train, held


@dataclass(frozen=True)
class BrierMoments:
    """Aggregates for scoring a new affine map without retaining training samples."""
    p: float
    y: float
    pp: float
    py: float

    def loss(self, correction):
        a, b = correction.slope, correction.offset
        # E[(a*p+b-y)^2], where the observed pass indicator y is binary.
        return a*a*self.pp + 2*a*(b*self.p - self.py) + b*b + (1 - 2*b)*self.y


def period_moments(groups):
    """Equal configuration weight within each training period, separately for both scores."""
    buckets = defaultdict(list)
    for group in groups.values():
        for period, pairs in group.items():
            for side in ("hold_score", "candidate_score"):
                points = [(getattr(o, side), getattr(label, side)) for o, label in pairs]
                buckets[f"{period}/{side}"].append((
                    fsum(p for p, y in points) / len(points), fsum(y for p, y in points) / len(points),
                    fsum(p*p for p, y in points) / len(points), fsum(p*y for p, y in points) / len(points)))
    return {key: BrierMoments(*(fsum(column) / len(values) for column in zip(*values)))
            for key, values in buckets.items()}


def fit_correction(groups):
    """Monotone least squares on the probability interval, with an identity prior."""
    n = len(groups)
    periods = {period for group in groups.values() for period in group}
    pairs = sum(len(items) for group in groups.values() for items in group.values())
    base = Correction(n, pairs, len(periods))
    if n < MIN_CONFIGS:
        return base
    # One configuration's weight anchors the two endpoints to the identity.
    points = [(0., 0., .5), (1., 1., .5)]
    for group in groups.values():
        for items in group.values():
            weight = 1 / (2 * len(group) * len(items))
            for prediction, label in items:
                points.append((prediction.hold_score, label.hold_score, weight))
                points.append((prediction.candidate_score, label.candidate_score, weight))

    # The constrained minimum lies in the interior or on one of the three
    # edges of a >= 0, b >= 0, a+b <= 1. Solve each one-dimensional fit.
    def clip(x):
        return max(0., min(1., x))

    w = fsum(t for _, _, t in points)
    x = fsum(t*p for p, _, t in points)
    y = fsum(t*q for _, q, t in points)
    xx = fsum(t*p*p for p, _, t in points)
    xy = fsum(t*p*q for p, q, t in points)
    slope = (w*xy - x*y) / (w*xx - x*x)
    offset = (y - slope*x) / w
    upper = clip((w - x - y + xy) / (w - 2*x + xx))
    candidates = [(0., clip(y/w)), (clip(xy/xx), 0.), (upper, 1-upper), (1., 0.)]
    if slope >= 0 and offset >= 0 and slope + offset <= 1:
        candidates.append((slope, offset))

    def loss(params):
        a, b = params
        return fsum(t*(a*p + b - q)**2 for p, q, t in points)

    slope, offset = min(candidates, key=loss)
    return replace(base, slope=slope, offset=offset)


@dataclass(frozen=True)
class Calibration:
    folds: int
    training_periods: int
    sources: dict[str, Correction]
    reference: dict[str, dict[str, BrierMoments]]
    proposed: dict[str, Correction] | None = None
    selection: dict[str, str] | None = None

    def apply(self, predictions):
        return [{p: self.sources[o.source].apply(o) if o is not None else None
                 for p, o in actions.items()} for actions in predictions]

    def checked(self, proposal):
        """Only accept if neither marginal regresses on any original training period."""
        selected = dict(self.sources)
        reasons = {}
        for key, trial in proposal.sources.items():
            previous = self.sources[key]
            if min(previous.configs, trial.configs) < MIN_CONFIGS or not self.reference[key]:
                reasons[key] = "insufficient_configurations"
            elif any(m.loss(trial) > m.loss(previous) + 1e-12 for m in self.reference[key].values()):
                reasons[key] = "training_brier_regression"
            else:
                selected[key] = trial
                reasons[key] = "accepted"
        return replace(self, sources=selected, proposed=proposal.sources, selection=reasons)


def fit_calibration(rows, fit_base):
    """Never use the final model's own training predictions as calibration data."""
    partitions = ((fit_base(train), held) for train, held in inner_splits(rows))
    proposal = fit_predictions(partitions, len({r.period for r in rows}))
    identity = {key: replace(c, slope=1., offset=0.) for key, c in proposal.sources.items()}
    return replace(proposal, sources=identity).checked(proposal)


def temporal_check(model, rows, split):
    """Use only the earlier portion of another archive for recalibration."""
    earlier, later = utc_split(rows, split)
    reserved = {r.config_id for r in later}
    fit = [r for r in earlier if r.config_id not in reserved]
    if not fit:
        raise ValueError("Need disjoint calibration and evaluation configurations across the time split")
    correction = fit_predictions([(model, fit)], len({r.period for r in fit}))
    return correction, later, dict(cutoff=split, calibration_configs=len({r.config_id for r in fit}),
                                   calibration_windows=len(fit), purged_windows=len(earlier) - len(fit))


def fit_predictions(partitions, periods):
    sources = {key: defaultdict(lambda: defaultdict(list)) for key in ("model", "pressure_tail")}
    count = 0
    for model, held in partitions:
        count += 1
        # Always fit from raw outcomes, never stack a correction on another one.
        _, estimates = model.score_with_reference([r.current for r in held], [r.vector for r in held])
        for row, actions in zip(held, estimates, strict=True):
            for target, label in row.targets.items():
                prediction = actions[target]
                if prediction is not None:
                    sources[prediction.source][row.config_id][row.period].append((prediction, label))
    return Calibration(count, periods, {key: fit_correction(groups) for key, groups in sources.items()},
                       {key: period_moments(groups) for key, groups in sources.items()})
