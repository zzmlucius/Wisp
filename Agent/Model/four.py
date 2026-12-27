"""Portable four-way policy. Keep RC1 snapshots and their replay code immutable."""
# All candidates for one observation must use consistent neighbors and the same HOLD estimate.
from dataclasses import dataclass, replace
from math import isclose
from pathlib import Path

from Agent.Model.features import POLICIES, read_json, window_vector
from Agent.Model.scoring import ScoredWindow
from Agent.Model.outcomes.dual_pressure import DualPressure
from Agent.Model.policy import RuntimePolicy, check_model, identity
from Agent.Switcher.mapping import MappingConfig
from Agent.Switcher.gate import validate_profiles
from Agent.Preload.four.artifacts import validate_manifest

ROOT = Path(__file__).resolve().parents[2]
DIRECTORY = ROOT / 'Agent/Model/development'
FROZEN = ROOT / 'Agent/Model/frozen/four.json'
CONFIG = ROOT / 'docs/openeuler-sp3-wisp618/mixtest.vm.json'
BANKS = ('boundary', 'coarse', 'historical')
DIRECTIONS = {f'{a}->{b}' for a in POLICIES for b in POLICIES if a != b}
VERSION = 'four-pressure-v1'


@dataclass(frozen=True)
class ExtendedWindow(ScoredWindow):
    cohort: str = ''

    @property
    def source(self):
        # The existing gate resets smoothing and confirmations on source changes.
        return self.cohort


class FourPressure(DualPressure):
    """Reuse the two-window predictor and the existing rescue vote protocol."""

    def __init__(self, models):
        base = models[0]
        if len(models) != len(BANKS) or any(
                m.environment != base.environment or m.schema != base.schema for m in models):
            raise ValueError('训练环境或特征不一致')
        super().__init__(base.short, base.long, base.schema, base.environment)
        self.extensions = list(zip(BANKS[1:], models[1:], strict=True))

    # Choose one supported population for the whole observation, then veto weak absolute candidates.
    def score_actions(self, current_policy, samples, *, bounds=None):
        window = super().score_actions(current_policy, samples, bounds=bounds)
        # Preserve calibrated origins when supported. For the other two SCX
        # origins, use the closest supported population for the entire vector.
        calibrated = current_policy in ('default', 'scx_lavd')
        if window.history_s == 5 and (not calibrated or window.source == 'unsupported'):
            vector, (start, end) = window_vector(current_policy, list(samples)[-5:],
                self.schema['observation'], bounds=bounds, skip_unusable=True)
            choices = []
            for name, head in [('model', self.long), *((k, v.long) for k, v in self.extensions)]:
                if head.outside(current_policy, vector):
                    continue
                distance = min(d for d, _ in head.distances(current_policy, vector))
                choices.append((distance, name, head))
                if calibrated:
                    break
            if choices:
                _, name, head = min(choices, key=lambda x: x[0])
                window = ExtendedWindow(current_policy, start, end, 'outcomes',
                                        head.lookup(current_policy, vector), history_s=5, cohort=name)
        if current_policy != 'default':
            # Avoid changing an active SCX on a relative improvement to an
            # alternative whose own absolute pass score remains poor.
            window = replace(window, actions={p: o if o and o.candidate_score >= .8 else None
                                              for p, o in window.actions.items()})
        # Complete four-way rounds and identical neighbours imply a single
        # absolute HOLD probability for all three candidate comparisons.
        holds = [o.hold_score for o in window.actions.values() if o is not None]
        if any(not isclose(q, holds[0], abs_tol=1e-10) for q in holds):
            raise ValueError('保持分数不一致')
        return replace(window, shared_hold=True)


# Check identities and observation contracts before constructing any runtime policy.
def load(path):
    data = read_json(path)
    key = data.pop('policy_id')
    if identity(data) != key or data['version'] != VERSION or set(data['banks']) != set(BANKS):
        raise ValueError('四调度器快照校验失败')
    if data['config_id'] != identity(read_json(CONFIG)):
        raise ValueError('来宾调度器配置有变化')
    mapping = MappingConfig(**data['mapping'])
    if (set(mapping.switch_costs) != DIRECTIONS or set(data['cost_sources']) != DIRECTIONS
            or any(not source.startswith(('measured: ', 'proxy: ')) for source in data['cost_sources'].values())
            or any(not any(v.values()) and not data['cost_sources'][k].startswith('measured: ')
                   for k, v in mapping.switch_costs.items())):
        raise ValueError('需要全部 12 个切换方向的成本，实测才允许零损失')
    models = []
    for name in BANKS:
        item = data['banks'][name]
        model = DualPressure.from_portable(item['weights'], data['schema'], item['metadata'])
        models.append(model)
    predictor = FourPressure(models)
    predictor.schedulers = data.get('schedulers')
    if 'cost_profiles' in data:
        if 'matrix_id' not in data or not all(v.startswith('measured: ') for v in data['cost_sources'].values()):
            raise ValueError('分压力成本需要完整实测来源')
        validate_profiles(data['cost_profiles'], mapping)
        validate_manifest(predictor.schedulers)
        predictor.cost_profiles = data['cost_profiles']
    predictor.policy_id = key
    check_model(predictor, 1000)
    return RuntimePolicy(predictor, mapping, 1000, path.parent, key)
