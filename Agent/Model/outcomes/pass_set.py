"""Fit the distribution of observed passing sets from the current policy's state."""
# Model joint passing sets so candidate scores remain consistent with a shared current state.
from math import fsum

from ..features import POLICIES
from ..pairwise.rules import candidate_vector
from ..scoring import Outcome
from .base import SupportedModel
from .joint import direction_support, fit_progress, pairs, predict, weights


def pattern(row):
    observed = {p: bool(label.candidate_score) for p, label in row.targets.items()}
    observed[row.current] = row.passed
    return "".join("?" if p not in observed else "+" if observed[p] else "-" for p in POLICIES)


def marginals(current, distribution):
    """Use all known HOLD mass. Within each branch, omit unmeasured candidates."""
    i = POLICIES.index(current)
    branches = {state: [(label, mass) for label, mass in distribution if label[i] == state and mass > 0]
                for state in "+-"}
    yes, no = (fsum(v for _, v in branches[state]) for state in "+-")
    if yes + no == 0:
        return {}
    hold = yes / (yes + no)
    result = {}
    for j, target in enumerate(POLICIES):
        if i == j:
            continue
        # Normalize separately so every supported candidate shares exactly the same HOLD score.
        def conditional(source, wanted):
            entries = branches[source]
            if not entries:
                return 0.
            known = fsum(v for label, v in entries if label[j] != "?")
            return fsum(v for label, v in entries if label[j] == wanted) / known if known else None

        harm, rescue = conditional("+", "-"), conditional("-", "+")
        if harm is not None and rescue is not None:
            result[target] = (1-hold)*rescue, hold*harm, hold*(1-harm)
    return result


class PassSetForest(SupportedModel):
    """One foreground forest for the round, one conditional XGBoost regressor for all directions."""
    shared_hold = True
    backend = "xgboost"

    def __init__(self, rows, names, cpu_count):
        from sklearn.ensemble import RandomForestClassifier
        from ..multiclass.train_tree import FOREST_PARAMS

        super().__init__(rows, names, range(len(names) - len(POLICIES)))
        self.front = RandomForestClassifier(**{**FOREST_PARAMS, "n_jobs": 1})
        self.front.fit([r.vector for r in rows], [pattern(r) for r in rows], sample_weight=weights(rows))
        actions = pairs(rows)
        self.support = direction_support(actions)
        self.back = fit_progress(self.backend, actions)

    def estimate(self, policies, vectors):
        results, requests = [], []
        probabilities = self.front.predict_proba(vectors)
        labels = self.front.classes_.tolist()
        for i, (current, scores) in enumerate(zip(policies, probabilities, strict=True)):
            estimates = marginals(current, list(zip(labels, scores.tolist(), strict=True)))
            results.append(dict.fromkeys(p for p in POLICIES if p != current))
            for target, values in estimates.items():
                if (current, target) in self.support:
                    requests.append((i, target, values))
        if requests:
            x = [candidate_vector(vectors[i], target) for i, target, _ in requests]
            for (i, target, values), gain in zip(requests, predict(self.back, x, regression=True), strict=True):
                count, paired = self.support[policies[i], target]
                results[i][target] = Outcome(*values, count, gain if paired else None, paired)
        return results
