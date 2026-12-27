# Recheck kernel ownership before acting and invalidate samples after every policy transition.
import logging
from collections.abc import Mapping
from collections import deque
from time import monotonic_ns

from Tests.Bench.Compile.compilebench_runner.policy import PolicyError

from Agent.Model.features import POLICIES
from .mapping import Gate, MappingConfig, MAX_WINDOW_AGE_NS, infer

LOG = logging.getLogger(__name__)


class Switcher:
    def __init__(self, controller, log_path, *, mapping=MappingConfig()):
        self.controller = controller
        self.log_path = log_path
        self.samples = deque(maxlen=10)
        self.mapping = mapping

        state = controller.initial()
        if state["state"] != "disabled":
            raise PolicyError("Switcher's initial state must be default")
        self._record("default", state, initial=True)

    # Start a fresh observation epoch only after the new kernel state has been confirmed.
    def _record(self, policy, state, *, initial=False):
        self.gate = Gate(self.mapping, initial=initial)
        self.policy = policy
        self.state = state
        self.confirmed_ns = monotonic_ns()
        self.samples.clear()

    # Treat fallback as successful only after the kernel reports a verified default state.
    def _fallback_to_default(self):
        if self.controller.active:
            unexpected = self.controller.stop()
            if unexpected:
                LOG.warning("Scheduler stopped unexpectedly: %s", unexpected)
        state = self.controller.initial()
        if (state["state"] != "disabled" or state["ops"] is not None
                or state["switch_all"] != "0"):
            raise PolicyError("Could not confirm fallback to default")
        self.controller.verify(state)
        self._record("default", state)

    def _still_current(self):
        try:
            self.controller.verify(self.state)
        except (OSError, RuntimeError) as exc:
            # PolicyError and ControlError inherit RuntimeError under either
            # import path used by the benchmark entry points.
            self.samples.clear()
            self.confirmed_ns = None
            LOG.warning("Discarded observation: %s", exc)
            try:
                state = self.controller.initial()
                if state["state"] == "disabled":
                    self._fallback_to_default()
            except (OSError, RuntimeError, ValueError):
                LOG.exception("Could not recover a confirmed default state")
            return False

        if self.confirmed_ns is None:
            self._record(self.policy, self.state)
        return True

    def decide(self, predictor):
        if not self._still_current():
            return "stale"

        try:
            prediction = infer(predictor, self.policy, self.samples, (self.confirmed_ns, monotonic_ns()))
        except Exception:
            self.gate.reset()
            LOG.exception("Policy prediction failed")
            return "prediction_error"
        if not self._still_current():
            return "stale"
        action, reply = self.gate.evaluate(prediction, self.policy, self.confirmed_ns, monotonic_ns())
        if action != "ready":
            return action
        return self.apply(reply, expires_ns=reply["window_end_ns"] + MAX_WINDOW_AGE_NS)

    # Revalidate ownership and freshness immediately before issuing an irreversible kernel handoff.
    def apply(self, prediction, *, expires_ns=None):
        # Recheck the kernel after prediction, immediately before acting.
        if not self._still_current():
            return "stale"

        if not isinstance(prediction, Mapping) or "predicted_policy" not in prediction:
            LOG.warning("Invalid prediction result: %r", prediction)
            return "invalid_prediction"
        target = prediction["predicted_policy"]
        if target is None:
            LOG.info("No recommendation: %s", prediction.get("reason"))
            return "no_recommendation"
        if target not in POLICIES:
            LOG.warning("Unknown policy: %r", target)
            return "invalid_policy"
        start = prediction.get("window_start_ns")
        end = prediction.get("window_end_ns")
        if type(start) is not int or type(end) is not int or not 0 <= start < end:
            LOG.warning("Invalid prediction window: %r, %r", start, end)
            return "invalid_prediction"
        if start < self.confirmed_ns or end > monotonic_ns():
            LOG.warning("Discarded recommendation outside the current policy period")
            return "stale"
        if target == self.policy:
            return "unchanged"

        # Verification above can block while the scheduler supervisor responds.
        deadline = end + MAX_WINDOW_AGE_NS
        if expires_ns is not None:
            deadline = min(deadline, expires_ns)
        self.action_started_ns = monotonic_ns()
        if self.action_started_ns > deadline:
            return "expired"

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
            self._fallback_to_default()
            return "fallback"

        field = "disabled_observed_ns" if target == "default" else "first_observed_ns"
        self.first_observed_ns = getattr(self.controller, field, None)
        self._record(target, state)
        return "switched"
