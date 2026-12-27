"""Model output for one observation. No scheduler authority or switching thresholds."""
# Joint outcomes retain both absolute pass probabilities and gains relative to the current policy.
from dataclasses import dataclass
from typing import Literal

from .features import PolicyName


# Derive absolute pass probabilities from the same joint events used to estimate relative gains.
@dataclass(frozen=True)
class Outcome:
    """Joint foreground outcomes relative to HOLD, on comparable runs only."""
    rescue: float         # current fails, candidate passes
    harm: float           # current passes, candidate fails
    both_pass: float
    support: int          # distinct configurations for this direction
    log_gain: float | None = None  # conditional on both passing with positive throughput
    gain_support: int = 0
    source: Literal["model", "pressure_tail"] = "model"
    front_floor: float | None = None  # worst gain after dropping one supporting configuration
    raw_harm: float | None = None  # retain the risk veto before probability calibration

    @property
    def risk(self):
        return self.harm if self.raw_harm is None else max(self.harm, self.raw_harm)

    @property
    def hold_score(self):
        return self.harm + self.both_pass

    @property
    def candidate_score(self):
        return self.rescue + self.both_pass

    @property
    def front_gain(self):
        return self.rescue - self.harm


@dataclass(frozen=True)
class ScoredWindow:
    current: PolicyName
    start_ns: int
    end_ns: int
    kind: Literal["pairwise", "outcomes"]
    # The current policy has zero gain. None masks an unsupported candidate.
    actions: dict[PolicyName, float | Outcome | None]
    shared_hold: bool = False
    history_s: int | None = None

    @property
    def source(self):
        if self.kind != "outcomes":
            return self.kind
        return next((o.source for o in self.actions.values() if o is not None), "unsupported")

    def policy_scores(self):
        """Raw feasibility for all four policies when the model shares a HOLD baseline."""
        if not self.shared_hold:
            return None
        estimates = {p: o.candidate_score if o else None for p, o in self.actions.items()}
        estimates[self.current] = next((o.hold_score for o in self.actions.values() if o), None)
        return estimates
