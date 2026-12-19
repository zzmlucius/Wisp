"""Interchangeable estimators for the same grouped, partially observed outcomes."""
from collections import Counter, defaultdict
from statistics import mean, median

from ..features import POLICIES
from ..pairwise.rules import candidate_vector
from ..scoring import Outcome
from .base import SupportedModel
from .joint import JointForest, JointLightGBM, JointXGBoost, fit_progress, pairs, predict
from .pass_set import PassSetForest


def support(rows):
    return {p: len({r.config_id for r in rows if r.current == p}) for p in POLICIES}


def head_weights(rows):
    counts = Counter()
    for row in rows:
        counts[row.config_id] += row.window_weight
    return [r.window_weight / counts[r.config_id] for r in rows]


def fit_head(rows, labels):
    from sklearn.ensemble import RandomForestRegressor
    from ..multiclass.train_tree import FOREST_PARAMS

    model = RandomForestRegressor(**{**FOREST_PARAMS, "n_jobs": 1})
    return model.fit([r.vector for r in rows], labels, sample_weight=head_weights(rows))


class OutcomeForest(SupportedModel):
    """Mask missing targets per head. Every head sees only the source window."""

    backend = None

    @staticmethod
    def front_labels(rows, target):
        labels = [r.targets[target] for r in rows]
        return [[y.rescue, y.harm, y.both_pass] for y in labels]

    def __init__(self, rows, names, cpu_count):
        super().__init__(rows, names, range(len(names) - len(POLICIES)))
        if self.backend:
            self.progress = fit_progress(self.backend, pairs(rows))
        self.heads = {}
        for target in POLICIES:
            known = [r for r in rows if target in r.targets]
            if not known:
                continue
            front = fit_head(known, self.front_labels(known, target))
            paired = [r for r in known if r.targets[target].log_gain is not None]
            back = None
            if paired and not self.backend:
                back = fit_head(paired, [r.targets[target].log_gain for r in paired])
            self.heads[target] = front, support(known), back, support(paired)

    def estimate(self, policies, vectors):
        results = [dict.fromkeys(p for p in POLICIES if p != current) for current in policies]
        for target, (front, counts, back, gains) in self.heads.items():
            ids = [i for i, current in enumerate(policies) if current != target and counts[current]]
            if not ids:
                continue
            x = [vectors[i] for i in ids]
            if self.backend:
                progress = predict(self.progress, [candidate_vector(v, target) for v in x], regression=True)
            else:
                progress = back.predict(x) if back else [None] * len(x)
            for i, joint, gain in zip(ids, front.predict(x), progress, strict=True):
                current = policies[i]
                rescue, harm, both = map(float, joint)
                results[i][target] = Outcome(rescue, harm, both, counts[current],
                                             float(gain) if gains[current] else None, gains[current])
        return results


class ForestXGBoost(OutcomeForest):
    """Keep the original candidate forests and share only the conditional log-gain model."""

    backend = "xgboost"


class RepeatForest(OutcomeForest):
    """Pool noisy candidate outcomes only within the training fold and the same HOLD outcome."""

    @staticmethod
    def front_labels(rows, target):
        def key(r):
            return r.config_id, r.period, r.batch_id or r.run_id, r.current, r.passed

        # A longer run can supply more input windows but only one label per direction.
        groups = defaultdict(dict)
        for r in rows:
            groups[key(r)][r.run_id] = r.targets[target].candidate_score
        labels = {}
        for group, values in groups.items():
            rate = mean(values.values())
            labels[group] = [0., 1 - rate, rate] if group[-1] else [rate, 0., 0.]
        return [labels[key(r)] for r in rows]


def average(outcomes):
    """One vote per configuration at lookup, irrespective of its repeat count."""
    gains = [o.log_gain for o in outcomes if o.log_gain is not None]
    return Outcome(mean(o.rescue for o in outcomes), mean(o.harm for o in outcomes),
                   mean(o.both_pass for o in outcomes), len(outcomes),
                   mean(gains) if gains else None, len(gains))


class PressureLookup(SupportedModel):
    """Retrieve distinct same-policy configurations by normalized CPU pressure."""

    def __init__(self, rows, names, cpu_count, neighbors=5):
        self.neighbors = neighbors
        scales = {"cpu_usage_mean": 100, "runnable_per_cpu": 1, "cpu_psi_some_pct": 100,
                  "fg_cpu_cores_used": cpu_count, "bg_cpu_cores_used": cpu_count,
                  "fg_cpu_psi_some_pct": 100, "bg_cpu_psi_some_pct": 100}
        self.columns = [(names.index(k), scale) for k, scale in scales.items() if k in names]
        super().__init__(rows, names, [i for i, _ in self.columns])
        self.history = {p: [] for p in POLICIES}
        groups = defaultdict(lambda: defaultdict(list))
        for row in rows:
            groups[row.current, row.config_id][row.run_id].append(row)
        for (current, _), runs in sorted(groups.items()):
            prototype = [median(median(r.vector[i] for r in run) for run in runs.values()) / scale
                         for i, scale in self.columns]
            by_target = defaultdict(list)
            for run in runs.values():
                for target, outcome in run[0].targets.items():
                    by_target[target].append(outcome)
            self.history[current].append((prototype, {k: average(v) for k, v in by_target.items()}))

    def lookup(self, current, vector):
        point = [vector[i] / scale for i, scale in self.columns]

        def distance(entry):
            return sum(abs(a - b) for a, b in zip(point, entry[0], strict=True))

        closest = sorted(self.history[current], key=distance)[:self.neighbors]
        result = {}
        for target in POLICIES:
            if current != target:
                known = [actions[target] for _, actions in closest if target in actions]
                result[target] = average(known) if known else None
        return result

    def estimate(self, policies, vectors):
        return [self.lookup(p, x) for p, x in zip(policies, vectors, strict=True)]


MODELS = {
    "pass-set-forest": PassSetForest,
    "forest-xgboost": ForestXGBoost,
    "outcome-forest": OutcomeForest, "repeat-forest": RepeatForest, "pressure-lookup": PressureLookup,
    "joint-forest": JointForest, "joint-lightgbm": JointLightGBM, "joint-xgboost": JointXGBoost,
}
