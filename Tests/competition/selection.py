"""Carry a measured collection interval into a separate five-way experiment."""
from dataclasses import asdict

from Agent.Model import policy
from Agent.Model.predictor import PRESSURE_FORMAT
from .plan import identity, read, save, scenario_track


def prepare(runtime, root, points):
    """Freeze the recommended clock only. Keep the source mapping and weights."""
    folder = root / 'calibration'
    report = read(folder / 'report.json')
    recommendation = report['recommendation']
    if (report['source_policy_id'] != runtime.policy_id or report['points'] != points
            or not recommendation['complete'] or not report['transition_ids']):
        raise ValueError('缺少与源策略和负载点对应的完整标定')
    mapping = folder / 'mapping.json'
    save(mapping, asdict(runtime.mapping))
    key = policy.freeze(runtime.directory, root / 'policy', mapping_path=mapping,
                        interval_ms=recommendation['interval_ms'])
    return dict(candidate_policy_id=key, source_interval_ms=runtime.interval_ms,
                calibration_id=identity(report))


def selected(root):
    """Verify the same small JSON bundle on Fedora and inside the Wisp guest."""
    state = read(root / 'status.json')
    report = read(root / 'calibration/report.json')
    if (state['status'] != 'completed' or state['finished'] != ['transitions', 'sampling', 'calibration']
            or state['calibration_id'] != identity(report) or not report['recommendation']['complete']
            or state['points'] != report['points'] or state['policy_id'] != report['source_policy_id']):
        raise ValueError('需要同一轮完成的标定、负载点和源策略')
    scenario_track(state['points'], 'AB')
    folder = root / 'policy'
    if read(folder / 'model/model_metadata.json').get('serialization') != PRESSURE_FORMAT:
        raise ValueError('一键闭环仅接收 local-pressure JSON 快照')
    runtime = policy.load_frozen(folder)
    original = read(folder / policy.MANIFEST)
    original.pop('policy_id')
    original['sample_interval_ms'] = state['source_interval_ms']
    if (policy.identity(original) != state['policy_id']
            or runtime.policy_id != state['candidate_policy_id']
            or runtime.interval_ms != report['recommendation']['interval_ms']):
        raise ValueError('闭环候选与源模型、映射或标定间隔不一致')
    return dict(id=state['calibration_id'], source_policy_id=state['policy_id'],
                policy_id=runtime.policy_id, sample_interval_ms=runtime.interval_ms,
                points=state['points'])
