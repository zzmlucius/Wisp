import logging
from collections import deque
from time import monotonic_ns

from Bench.Compile.compilebench_runner.control import POLICIES
from Bench.Compile.compilebench_runner.policy import PolicyError

LOG = logging.getLogger(__name__)


class Switcher:
    def __init__(self, controller, log_path):
        self.controller = controller
        self.log_path = log_path
        self.samples = deque(maxlen=10)

        state = controller.initial()
        if state["state"] != "disabled":
            raise PolicyError("Switcher's initial state must be default")
        self._record("default", state)

    def _record(self, policy, state):
        self.policy = policy
        self.state = state
        self.confirmed_ns = monotonic_ns()
        self.samples.clear()

    def _still_current(self):
        try:
            self.controller.verify(self.state)
        except PolicyError as exc:
            self.samples.clear()
            self.confirmed_ns = None
            LOG.warning("Discarded observation: %s", exc)
            return False

        if self.confirmed_ns is None:
            self._record(self.policy, self.state)
        return True

    def decide(self, predictor):
        if not self._still_current():
            return "stale"

        try:
            prediction = predictor.predict_policy(
                self.policy,
                list(self.samples),
                bounds=(self.confirmed_ns, monotonic_ns()),
            )
        except Exception:
            LOG.exception("Policy prediction failed")
            return "prediction_error"

        return self.apply(prediction)

    def apply(self, prediction):
        # Recheck the kernel after prediction, immediately before acting.
        if not self._still_current():
            return "stale"

        target = prediction["predicted_policy"]
        if target is None:
            LOG.info("No recommendation: %s", prediction.get("reason"))
            return "no_recommendation"
        if target not in POLICIES:
            LOG.warning("Unknown policy: %r", target)
            return "invalid_policy"
        if target == self.policy:
            return "unchanged"

        try:
            if self.controller.active:
                unexpected = self.controller.stop()
                if unexpected:
                    raise PolicyError(unexpected)
            state = self.controller.select(target, self.log_path)
        except (OSError, RuntimeError, ValueError):
            LOG.exception("Switch to %s failed", target)
            self.samples.clear()
            self.confirmed_ns = None
            self.controller.stop()
            state = self.controller.initial()
            if state["state"] != "disabled":
                raise PolicyError("Could not confirm fallback to default")
            self._record("default", state)
            return "fallback"

        self._record(target, state)
        return "switched"
