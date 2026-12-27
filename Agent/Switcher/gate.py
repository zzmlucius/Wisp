"""Price a switch from pre-action pressure only, for both live and replay gates."""
# Use only pre-action pressure to price a switch, avoiding information from its future outcome.
from dataclasses import replace
from math import dist, isclose, isfinite
from statistics import median

from Agent.Model.features import POLICIES, window_vector
from Agent.Model.scoring import ScoredWindow
from Agent.Switcher.switcher import Switcher
from Agent.Switcher.voting import VoteGate

PROFILES = ('steady', 'background', 'foreground')
SCALES = {'cpu_usage_mean': 100, 'runnable_per_cpu': 1, 'cpu_psi_some_pct': 100}


def pressure(vector, schema):
    return [vector[schema['feature_names'].index(k)] / scale for k, scale in SCALES.items()]


def center(points):
    return [median(column) for column in zip(*points, strict=True)]


def validate_profiles(profiles, mapping):
    if set(profiles) != set(PROFILES):
        raise ValueError('需要三种开发压力的成本表')
    for profile in profiles.values():
        centers, costs = profile['centers'], profile['costs']
        if (set(centers) != set(POLICIES) or set(costs) != set(mapping.switch_costs)
                or any(len(v) != len(SCALES) or any(type(x) not in (int, float)
                       or not isfinite(x) or x < 0 for x in v) for v in centers.values())):
            raise ValueError('压力中心或切换方向不完整')
        replace(mapping, switch_costs=costs)  # Apply the same finite, nonnegative cost contract.


# Use the cross-load median when pressure cannot distinguish two calibration centers.
def nearest(profiles, current, observed):
    ranked = sorted((dist(observed, p['centers'][current]), key) for key, p in profiles.items())
    # If two loads cannot be distinguished, use the cross-load median.
    return 'median' if isclose(ranked[0][0], ranked[1][0], abs_tol=1e-10) else ranked[0][1]


class PressureGate(VoteGate):
    def __init__(self, config, predictor, samples, *, initial):
        super().__init__(config, predictor, samples, initial=initial)
        self.profiles = getattr(predictor, 'cost_profiles', None)
        self.tables = {'median': config}
        for name, profile in (self.profiles or {}).items():
            self.tables[name] = replace(config, switch_costs=profile['costs'])
        self.profile = None

    # Price the action with the exact same observation span that produced its prediction.
    def evaluate(self, prediction, current, since, now, *, confirmed_ns=None):
        if not self.profiles or not isinstance(prediction, ScoredWindow):
            return super().evaluate(prediction, current, since, now, confirmed_ns=confirmed_ns)
        # Reuse the exact two or five ticks that produced the recommendation.
        schema = self.predictor.schema['observation']
        n = prediction.history_s
        obs = dict(schema, window=dict(schema['window'], samples=n, duration_s=n))
        vector, span = window_vector(current, list(self.samples)[-n:], obs,
                                     bounds=(since, now), skip_unusable=n == 5)
        if span != (prediction.start_ns, prediction.end_ns):
            raise ValueError('成本选择与预测窗口不符')
        selected = nearest(self.profiles, current, pressure(vector, obs))
        if self.profile != selected:
            self.reset()  # Never confirm a pending switch across two cost regimes.
            self.profile = selected
        self.config = self.tables[selected]
        action, reply = super().evaluate(prediction, current, since, now, confirmed_ns=confirmed_ns)
        reply['cost_profile'] = selected
        return action, reply


class FourSwitcher(Switcher):
    def __init__(self, controller, log_path, *, mapping, predictor):
        self.predictor = predictor
        super().__init__(controller, log_path, mapping=mapping)

    def _record(self, policy, state, *, initial=False):
        super()._record(policy, state, initial=initial)
        self.gate = PressureGate(self.mapping, self.predictor, self.samples, initial=initial)
