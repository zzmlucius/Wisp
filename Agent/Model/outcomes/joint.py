"""Shared HOLD estimate and directional pair supervision for all scheduler actions."""
# Shared HOLD estimates prevent contradictory absolute pass scores across candidate pairs.
from collections import Counter, defaultdict
from dataclasses import dataclass

from ..features import POLICIES
from ..pairwise.rules import candidate_vector
from ..scoring import Outcome
from .base import SupportedModel
from .dataset import Example


@dataclass(frozen=True)
class Pair:
    source: Example
    target: str
    outcome: Outcome

    @property
    def vector(self):
        # The target contributes only its identity, never its window or measurements.
        return candidate_vector(self.source.vector, self.target)


def pairs(rows):
    return [Pair(row, target, label) for row in rows for target, label in row.targets.items()]


def weights(items):
    """Balance configurations, directions and repeats before splitting a run's weight."""
    keys = [(r.source.config_id, r.source.current, r.target) if isinstance(r, Pair)
            else (r.config_id, r.current, r.current) for r in items]
    mass = [(r.source if isinstance(r, Pair) else r).window_weight for r in items]
    repeats = Counter()
    for key, weight in zip(keys, mass, strict=True):
        repeats[key] += weight
    directions = Counter(k[0] for k in repeats)
    # Keep total mass at the number of source examples, even with multiple windows.
    scale = sum(mass) / len(directions)
    return [scale * weight / (directions[k[0]] * repeats[k]) for k, weight in zip(keys, mass, strict=True)]


def fit(backend, items, labels, *, regression=False):
    if not items:
        return None
    if len(set(labels)) == 1:
        return float(labels[0])
    import numpy as np

    params = dict(n_estimators=100, random_state=42, n_jobs=1, max_depth=4)
    if backend == "lightgbm":
        from lightgbm import LGBMClassifier, LGBMRegressor
        cls = LGBMRegressor if regression else LGBMClassifier
        params.update(learning_rate=.05, num_leaves=12, min_child_samples=15, verbosity=-1)
    elif backend == "xgboost":
        from xgboost import XGBClassifier, XGBRegressor
        cls = XGBRegressor if regression else XGBClassifier
        params.update(tree_method="hist", learning_rate=.05, min_child_weight=4)
    else:
        from sklearn.ensemble import RandomForestClassifier, RandomForestRegressor
        cls = RandomForestRegressor if regression else RandomForestClassifier
        params.update(max_depth=5, min_samples_leaf=10, max_features="sqrt")
    return cls(**params).fit(np.asarray([r.vector for r in items]), np.asarray(labels),
                             sample_weight=np.asarray(weights(items)))


def predict(model, x, *, regression=False):
    if model is None or isinstance(model, float):
        return [model] * len(x)
    import numpy as np

    values = model.predict(np.asarray(x)) if regression else model.predict_proba(np.asarray(x))[:, 1]
    return values.tolist()


def fit_progress(backend, actions):
    measured = [p for p in actions if p.outcome.log_gain is not None]
    return fit(backend, measured, [p.outcome.log_gain for p in measured], regression=True)


def direction_support(actions):
    groups = defaultdict(list)
    for pair in actions:
        groups[pair.source.current, pair.target].append(pair)
    support = {}
    for direction, group in groups.items():
        # A missing conditional branch is unknown, not zero risk.
        if len({p.source.passed for p in group}) == 2:
            support[direction] = (
                len({p.source.config_id for p in group}),
                len({p.source.config_id for p in group if p.outcome.log_gain is not None}),
            )
    return support


class JointModel(SupportedModel):
    """Estimate P(A passes) once, then condition the candidate scores on A's outcome."""

    shared_hold = True

    def __init__(self, rows, names, cpu_count):
        super().__init__(rows, names, range(len(names) - len(POLICIES)))
        actions = pairs(rows)
        failed = [p for p in actions if not p.source.passed]
        passed = [p for p in actions if p.source.passed]
        self.hold = fit(self.backend, rows, [int(r.passed) for r in rows])
        self.rescue = fit(self.backend, failed, [int(p.outcome.rescue) for p in failed])
        self.harm = fit(self.backend, passed, [int(p.outcome.harm) for p in passed])
        self.progress = fit_progress(self.backend, actions)

        self.support = direction_support(actions)

    def estimate(self, policies, vectors):
        results = [dict.fromkeys(p for p in POLICIES if p != current) for current in policies]
        requests = [(i, p) for i, current in enumerate(policies) for p in POLICIES
                    if (current, p) in self.support]
        if not requests:
            return results
        held = predict(self.hold, vectors)
        x = [candidate_vector(vectors[i], p) for i, p in requests]
        predictions = zip(requests, predict(self.rescue, x), predict(self.harm, x),
                          predict(self.progress, x, regression=True), strict=True)
        for (i, target), rescue, harm, gain in predictions:
            count, gains = self.support[policies[i], target]
            q = held[i]
            results[i][target] = Outcome((1-q)*rescue, q*harm, q*(1-harm), count,
                                         gain if gains else None, gains)
        return results


class JointForest(JointModel):
    backend = "forest"


class JointLightGBM(JointModel):
    backend = "lightgbm"


class JointXGBoost(JointModel):
    backend = "xgboost"
