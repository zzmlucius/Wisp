"""Portable paired-outcome estimator with an independent short rescue window."""
# The short head accelerates foreground rescue; throughput optimization still uses the long head.
from ..features import POLICIES, UnusableWindow, observation_contract, window_vector
from ..predictor import ActionPredictor
from ..scoring import ScoredWindow
from Agent.Switcher.mapping import validate
from .models import LocalPressure


# Require two fresh ticks from one policy epoch before considering accelerated rescue.
def short_vector(policy, samples, obs, bounds):
    """Use exactly the latest two ticks from one observed policy epoch."""
    chunk = list(samples)[-2:]
    if len(chunk) != 2 or not 1.5 <= sum(s.dt_s for s in chunk) <= 2.5:
        raise UnusableWindow("Need two fresh pressure ticks")
    schema = dict(obs, window=dict(obs["window"], samples=2, duration_s=2))
    return window_vector(policy, chunk, schema, bounds=bounds)


class PressureHead(LocalPressure):
    """Allow bounded run-queue jitter only when CPU and PSI support the point."""

    def __init__(self, rows, names, cpu_count):
        super().__init__(rows, names, cpu_count)
        self.cpu_count = cpu_count

    def outside(self, current, vector):
        missing = super().outside(current, vector)
        if not missing or current == "default":
            return missing
        # A sampled run queue is instantaneous. Allow at most two runnable
        # threads of jitter, with a tighter CPU/PSI match. Keep ranking intact.
        cpu, rq, psi = [vector[i] / scale for i, scale in self.columns]
        for (u, r, p), _ in self.history[current]:
            if (abs(rq - r) <= 2 / self.cpu_count and
                    (cpu-u)**2 + (psi-p)**2 <= (self.radius[current] / 2)**2):
                return []
        return missing


class DualPressure(ActionPredictor):
    model_name = "dual-pressure"
    artifact = "model.json"

    def __init__(self, short, long, schema, environment):
        self.short, self.long = short, long
        self.schema, self.environment = schema, environment

    @classmethod
    def from_portable(cls, payload, schema, metadata):
        obs = observation_contract(profile="pressure")
        env = metadata["environment"]
        if (schema.get("version") != 1 or schema.get("task") != "outcomes"
                or schema.get("observation") != obs or metadata["view"] != "main"
                or metadata["features"] != "pressure" or metadata.get("calibration")
                or metadata.get("pressure_tail") or set(payload) != {"short", "long"}
                or not env["cpus"]):
            raise ValueError("Invalid dual-pressure schema")
        heads = [PressureHead.from_portable(payload[k], obs["feature_names"], len(env["cpus"]))
                 for k in ("short", "long")]
        for p in POLICIES:
            a, b = [h.history[p] for h in heads]
            if not a or len(a) != len(set(metadata["training_config_ids"])):
                raise ValueError("Missing paired training configurations")
            for (_, actions), (_, others) in zip(a, b, strict=True):
                if actions != others or set(actions) != set(POLICIES) - {p}:
                    raise ValueError("Inconsistent paired supervision across windows")
                validate(ScoredWindow(p, 0, 1, "outcomes", actions))
        return cls(*heads, schema, env)

    def to_portable(self):
        return dict(short=self.short.to_portable(), long=self.long.to_portable())

    # Try urgent foreground rescue first; fall back to the full five-tick gain estimate.
    def score_actions(self, current_policy, samples, *, bounds=None):
        obs = self.schema["observation"]
        try:
            v, (start, end) = short_vector(current_policy, samples, obs, bounds)
        except UnusableWindow:
            pass
        else:
            actions = self.short.score_many([current_policy], [v])[0]
            # Never accelerate speculative throughput gains. The normal mapping
            # still enforces support, risk, net gain, confirmation and residence.
            urgent = {p: o if o and o.front_gain >= .5 and o.risk <= .1 else None
                      for p, o in actions.items()}
            if any(urgent.values()):
                return ScoredWindow(current_policy, start, end, "outcomes", urgent, history_s=2)
        v, (start, end) = window_vector(current_policy, list(samples)[-5:], obs,
                                        bounds=bounds, skip_unusable=True)
        actions = self.long.score_many([current_policy], [v])[0]
        return ScoredWindow(current_policy, start, end, "outcomes", actions, history_s=5)
