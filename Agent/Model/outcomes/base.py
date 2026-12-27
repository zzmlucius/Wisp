"""Shared inference domain for candidate outcome estimators."""
# Keep feature selection and estimator support checks consistent across candidate models.
from ..features import POLICIES
from .pressure_tail import PRESSURE, PressureTail, cpu_boundary


class SupportedModel:
    """Keep the base estimator within its per-policy training ranges."""

    def __init__(self, rows, names, columns):
        self.names = names
        self.ranges = {}
        for current in POLICIES:
            vectors = [r.vector for r in rows if r.current == current]
            if vectors:
                self.ranges[current] = {i: (min(v[i] for v in vectors), max(v[i] for v in vectors))
                                        for i in columns}

    def fit_pressure_tail(self, rows):
        if self.names != [*PRESSURE, *(f"policy_{p}" for p in POLICIES)]:
            raise ValueError("Pressure tail requires the three system pressure metrics")
        self.pressure_tails = {p: tail for p in self.ranges
                               if (tail := PressureTail.fit(rows, p)) is not None}

    def outside(self, current, vector):
        if current not in self.ranges:
            return ["current_policy"]
        outside = []
        for i, (low, high) in self.ranges[current].items():
            value = vector[i]
            # Keep historical vectors and model inputs byte-for-byte intact.
            if self.names[i] == "cpu_usage_mean":
                low, value, high = map(cpu_boundary, (low, value, high))
            if not low <= value <= high:
                outside.append(self.names[i])
        return outside

    def score_many(self, policies, vectors):
        return self.score_with_reference(policies, vectors)[0]

    def score_with_reference(self, policies, vectors):
        """Return operational and uncalibrated scores from one inference pass."""
        results = [dict.fromkeys(p for p in POLICIES if p != current) for current in policies]
        known = []
        tails = getattr(self, "pressure_tails", {})
        for i, (current, x) in enumerate(zip(policies, vectors, strict=True)):
            if not self.outside(current, x):
                known.append(i)
            elif current in tails and tails[current].accepts(x, self.ranges[current]):
                results[i] = tails[current].actions.copy()
        if known:
            estimates = self.estimate([policies[i] for i in known], [vectors[i] for i in known])
            for i, values in zip(known, estimates, strict=True):
                results[i] = values
        if hasattr(self, "calibration"):
            return self.calibration.apply(results), results
        return results, results
