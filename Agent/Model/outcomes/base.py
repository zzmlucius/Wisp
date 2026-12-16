"""Shared inference domain for candidate outcome estimators."""
from ..features import POLICIES


class SupportedModel:
    """Abstain on extrapolation. Fit ranges on the training fold and source policy only."""

    def __init__(self, rows, names, columns):
        self.names = names
        self.ranges = {}
        for current in POLICIES:
            vectors = [r.vector for r in rows if r.current == current]
            if vectors:
                self.ranges[current] = {i: (min(v[i] for v in vectors), max(v[i] for v in vectors))
                                        for i in columns}

    def outside(self, current, vector):
        if current not in self.ranges:
            return ["current_policy"]
        return [self.names[i] for i, (low, high) in self.ranges[current].items()
                if not low <= vector[i] <= high]

    def score_many(self, policies, vectors):
        results = [dict.fromkeys(p for p in POLICIES if p != current) for current in policies]
        known = [i for i, (current, x) in enumerate(zip(policies, vectors, strict=True))
                 if not self.outside(current, x)]
        if known:
            estimates = self.estimate([policies[i] for i in known], [vectors[i] for i in known])
            for i, values in zip(known, estimates, strict=True):
                results[i] = values
        return results
