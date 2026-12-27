"""Pure action selection and per-policy temporal state. No kernel operations."""
# Temporal filtering and gain selection are pure logic; kernel operations belong to the controller.
from dataclasses import asdict, dataclass, field, replace
import math

from Agent.Model.features import POLICIES, UnusableWindow
from Agent.Model.pairwise.rules import SWITCH_THRESHOLD, recommendation
from Agent.Model.scoring import Outcome, ScoredWindow

NS = 10**9
MAX_WINDOW_AGE_NS = 1_500_000_000


@dataclass(frozen=True)
class MappingConfig:
    alpha: float = 0.4
    residence_s: float = 30
    pair_threshold: float = SWITCH_THRESHOLD
    min_configs: int = 3
    front_margin: float = 0.10
    max_harm: float = 0.10
    min_both_pass: float = 0.80
    min_gain: float = 0.05
    horizon_s: float = 30
    switch_costs: dict[str, dict[str, float]] = field(default_factory=dict)
    confirmations: int = 2
    back_front_tolerance: float = 0.

    def __post_init__(self):
        if type(self.confirmations) is not int or self.confirmations < 1:
            raise ValueError("confirmations must be a positive integer")
        costs = self.switch_costs
        directions = {f"{a}->{b}" for a in POLICIES for b in POLICIES if a != b}
        if not isinstance(costs, dict) or not costs.keys() <= directions:
            raise ValueError("Invalid switch cost direction")
        for direction, loss in costs.items():
            if (not isinstance(loss, dict) or set(loss) != {"front_loss_s", "back_loss_s"}
                    or any(type(x) not in (int, float) or not math.isfinite(x) or x < 0 for x in loss.values())):
                raise ValueError(f"Invalid equivalent loss times for {direction}")
        for key, value in asdict(self).items():
            if key in ("switch_costs", "confirmations"):
                continue
            if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
                raise ValueError(f"Invalid mapping setting: {key}")
            if key not in ("residence_s", "min_configs", "min_gain", "horizon_s") and value > 1:
                raise ValueError(f"Expected a fraction: {key}")
        if self.back_front_tolerance > self.max_harm:
            raise ValueError("Foreground tolerance cannot exceed the harm limit")
        if not self.horizon_s:
            raise ValueError("Require a positive payoff horizon")
        if not self.alpha or type(self.min_configs) is not int or self.min_configs < 1:
            raise ValueError("Require positive alpha and a positive integer min_configs")


def probability(x):
    return type(x) in (int, float) and 0 <= x <= 1


def validate(window):
    if (window.current not in POLICIES or window.kind not in ("outcomes", "pairwise")
            or set(window.actions) != set(POLICIES) - {window.current}):
        raise ValueError("Unexpected action set")
    if window.shared_hold and window.kind != "outcomes":
        raise ValueError("Shared HOLD requires outcome estimates")
    source = None
    for value in window.actions.values():
        if value is None:
            continue
        if window.kind == "pairwise":
            if not probability(value):
                raise ValueError("Invalid pairwise score")
            continue
        if not isinstance(value, Outcome):
            raise ValueError("Expected joint outcomes")
        if source is not None and value.source != source:
            raise ValueError("Mixed outcome sources")
        source = value.source
        joint = value.rescue, value.harm, value.both_pass
        if (not all(map(probability, joint)) or sum(joint) > 1 + 1e-10
                or value.raw_harm is not None and not probability(value.raw_harm)
                or type(value.support) is not int or value.support < 1
                or type(value.gain_support) is not int or not 0 <= value.gain_support <= value.support
                or (value.log_gain is None) != (value.gain_support == 0)
                or value.log_gain is not None and (
                    type(value.log_gain) not in (float, int) or not math.isfinite(value.log_gain) or value.log_gain > 700)):
            raise ValueError("Invalid outcome or support")
        if source == "pressure_tail":
            if (not probability(value.front_floor) or value.front_floor > value.front_gain + 1e-10
                    or value.log_gain is not None):
                raise ValueError("Invalid high-pressure estimate")
        elif source != "model" or value.front_floor is not None:
            raise ValueError("Invalid outcome source")


# Convert measured work losses into fractions of the prediction horizon before subtracting them.
def action_gains(current, actions, cfg):
    """Fractional gains over HOLD. Losses are equivalent work seconds, not startup time."""
    gains = {current: {"front": 0., "back": 0.}}
    for name, o in actions.items():
        cost = cfg.switch_costs.get(f"{current}->{name}")
        if o is None or (cfg.switch_costs and cost is None):
            gains[name] = None
            continue
        front_loss = cost["front_loss_s"] if cost else 0.
        back_loss = cost["back_loss_s"] if cost else 0.
        progress = None
        if o.gain_support >= cfg.min_configs and o.log_gain is not None:
            progress = math.expm1(o.log_gain) - back_loss / cfg.horizon_s
        front = o.front_gain if o.front_floor is None else o.front_floor
        gains[name] = {"front": front - front_loss / cfg.horizon_s, "back": progress}
    return gains


# Apply risk and support vetoes before giving priority to foreground rescue.
def outcome_route(o, gain, cfg):
    """First veto or eligible branch for a single candidate, before ranking."""
    if o is None or o.support < cfg.min_configs:
        return "insufficient_support"
    if gain is None:
        return "missing_switch_cost"
    if o.risk > cfg.max_harm:
        return "harm_risk"
    if gain["front"] > cfg.front_margin + 1e-10:
        return "foreground_rescue"
    if gain["front"] < -cfg.back_front_tolerance:
        return "negative_front"
    if o.both_pass < cfg.min_both_pass:
        return "low_joint_pass"
    if gain["back"] is None:
        return "missing_gain"
    if gain["back"] <= cfg.min_gain + 1e-10:
        return "small_gain"
    return "background_gain"


# A tie or absent safe gain preserves the current scheduler.
def choose_outcome(current, actions, cfg, *, gains=None):
    """HOLD has zero gain. Compare progress only when both options look feasible."""
    if all(o is None for o in actions.values()):
        return current, "no_training_support"
    if gains is None:
        gains = action_gains(current, actions, cfg)
    front, back = {}, {}
    for name, o in actions.items():
        route = outcome_route(o, gains[name], cfg)
        if route == "foreground_rescue":
            front[name] = gains[name]["front"]
        elif route == "background_gain":
            back[name] = gains[name]["back"]
    choices = front or back
    if not choices:
        return current, "no_safe_improvement"
    best = max(choices.values())
    winners = [name for name, score in choices.items() if math.isclose(score, best, abs_tol=1e-10)]
    if len(winners) != 1:
        return current, "tied_best_score"
    return winners[0], "foreground_rescue" if front else "background_gain"


def select(window, cfg=MappingConfig()):
    """Map a single scored window to a v1 reply, without temporal filtering."""
    validate(window)
    extra = {}
    if window.kind == "pairwise":
        scores = window.actions
        target, reason = recommendation(window.current, scores, cfg.pair_threshold)
        if cfg.switch_costs:
            target, reason = window.current, "no_gain_estimate"
    else:
        extra["estimate_source"] = window.source
        scores = {p: None if o is None else min(1., o.candidate_score)
                  for p, o in window.actions.items()}
        gains = action_gains(window.current, window.actions, cfg)
        extra["gains"] = gains
        target, reason = choose_outcome(window.current, window.actions, cfg, gains=gains)
    return dict(predicted_policy=target, reason=reason, scores=scores,
                window_start_ns=window.start_ns, window_end_ns=window.end_ns, **extra)


# Use EMA for noisy estimates, but let current risk and missing support veto stale optimism.
def smooth(window, previous, cfg):
    def blend(new, old):
        if new is None or old is None:
            return new
        return cfg.alpha * new + (1 - cfg.alpha) * old

    filtered = {}
    for p, new in window.actions.items():
        old = previous.get(p)
        if isinstance(new, Outcome):
            # Never carry an unsupported or newly risky direction through the filter.
            if new.support < cfg.min_configs or new.risk > cfg.max_harm:
                filtered[p] = None
                continue
            if new.gain_support < cfg.min_configs:
                new = replace(new, log_gain=None, gain_support=0)
            if old is not None:
                new = replace(new, **{k: blend(getattr(new, k), getattr(old, k))
                                      for k in ("rescue", "harm", "both_pass", "log_gain")})
            filtered[p] = new
        else:
            filtered[p] = blend(new, old)
    return replace(window, actions=filtered, shared_hold=False)


def describe(actions):
    return {p: asdict(value) if isinstance(value, Outcome) else value for p, value in actions.items()}


def infer(predictor, current, samples, bounds):
    """Never let a broken tail cause the model to score an older window."""
    schema = getattr(predictor, "schema", None)
    size = schema.get("observation", schema)["window"]["samples"] if isinstance(schema, dict) else 5
    method = predictor.score_actions if hasattr(type(predictor), "score_actions") else predictor.predict_policy
    try:
        return method(current, list(samples)[-size:], bounds=bounds)
    except UnusableWindow as exc:
        return dict(predicted_policy=None, reason=str(exc))


def prediction_error(pred):
    """Validate the model's reply before using it for decisions or logging."""
    if not isinstance(pred, dict) or 'predicted_policy' not in pred:
        return 'expected a dictionary with predicted_policy'
    target = pred['predicted_policy']
    if target is not None:
        if not isinstance(target, str) or target not in POLICIES:
            return 'unknown policy'
        start, end = pred.get('window_start_ns'), pred.get('window_end_ns')
        if type(start) is not int or type(end) is not int or not 0 <= start < end:
            return 'invalid or missing window timestamps'
    if 'reason' in pred and not isinstance(pred['reason'], str):
        return 'invalid reason'
    scores = pred.get('scores', {})
    if not isinstance(scores, dict) or any(
        k not in POLICIES or (v is not None and not probability(v))
        for k, v in scores.items()
    ):
        return 'invalid scores'
    return None


class Gate:
    """Require consecutive, distinct fresh windows. A policy epoch owns its filter."""

    def __init__(self, config=MappingConfig(), *, initial=True):
        self.config = config
        self.initial = initial
        self.epoch = self.last_end = None
        self.reset()

    def reset(self):
        # Do not allow a bad or duplicate observation to rewind the high-water mark.
        self.pending = None
        self.pending_count = 0
        self.previous = {}
        self.kind = None

    def check(self, prediction, current, since, now):
        return self.evaluate(prediction, current, since, now)[0]

    # Reset evidence across gaps or regime changes, then enforce confirmation and residence.
    def evaluate(self, prediction, current, since, now, *, confirmed_ns=None):
        # A workload phase can start after the policy was confirmed.
        confirmed = since if confirmed_ns is None else confirmed_ns
        if self.epoch != (current, confirmed):
            self.initial = self.initial and self.epoch is None and current == "default"
            self.epoch, self.last_end = (current, confirmed), None
            self.reset()

        scored = isinstance(prediction, ScoredWindow)
        if scored:
            start, end = prediction.start_ns, prediction.end_ns
            try:
                validate(prediction)
                if (prediction.current != current or type(start) is not int or type(end) is not int):
                    raise ValueError("Policy or timestamps do not match")
            except (ValueError, TypeError, AttributeError) as exc:
                self.reset()
                return "discard", dict(predicted_policy=None, reason="invalid_prediction: " + str(exc))
        else:
            error = prediction_error(prediction)
            if error:
                self.reset()
                return "discard", dict(predicted_policy=None, reason="invalid_prediction: " + error)
            reply = {k: prediction[k] for k in ("predicted_policy", "reason", "scores") if k in prediction}
            if reply["predicted_policy"] is None:
                self.reset()
                return "no_recommendation", reply
            start, end = prediction["window_start_ns"], prediction["window_end_ns"]
            reply.update(window_start_ns=start, window_end_ns=end)
            if self.config.switch_costs:
                reply.update(predicted_policy=current, reason="no_gain_estimate")

        if (not max(since, confirmed) <= start < end <= now or now - end > MAX_WINDOW_AGE_NS
                or self.last_end is not None and end <= self.last_end):
            self.reset()
            return "discard", dict(predicted_policy=None, reason="stale_or_duplicate_window")
        # A change in the source of evidence must start its own EMA and confirmation.
        kind = (prediction.kind, prediction.source, prediction.history_s) if scored else "legacy"
        if (self.kind != kind or self.last_end is None
                or not NS // 2 <= end - self.last_end <= MAX_WINDOW_AGE_NS):
            self.reset()
        self.last_end, self.kind = end, kind
        if scored:
            filtered = smooth(prediction, self.previous, self.config)
            self.previous = filtered.actions
            reply = select(filtered, self.config)
            if prediction.history_s is not None:
                reply["history_s"] = prediction.history_s
            if prediction.kind == "outcomes":
                reply["estimate_source"] = prediction.source
            if reply["reason"] == "no_training_support" and any(prediction.actions.values()):
                reply["reason"] = "risk_or_support_veto"
            if prediction.shared_hold:
                reply["raw_scores"] = prediction.policy_scores()
            reply.update(raw=describe(prediction.actions), filtered=describe(filtered.actions))
        target = reply["predicted_policy"]
        if target == current:
            self.pending = None
            self.pending_count = 0
            return "unchanged", reply
        if target != self.pending:
            self.pending = target
            self.pending_count = 0
        required = self.config.confirmations
        self.pending_count = min(required, self.pending_count + 1)
        reply.update(confirmation_count=self.pending_count, confirmations=required)
        if self.pending_count < required:
            return ("wait_second" if required == 2 else "wait_confirmation"), reply
        if not self.initial and now - confirmed < self.config.residence_s * NS:
            return "cooldown", reply
        return "ready", reply
