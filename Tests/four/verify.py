"""Offline cross-checks for the published checkout. No sudo, VM or workload."""
# Checkout fingerprints may change after source edits; original run identities remain historical evidence.
import argparse
from hashlib import sha256
from pathlib import Path

from Agent.Model.four import CONFIG, DIRECTORY, FROZEN, ROOT, load
from Agent.Model.features import read_json
from Tests.competition.plan import identity
from Tests.four import four_matrix, four_run


def require(condition, label):
    if not condition:
        raise ValueError(f'冻结配置不一致，检查 {label}')


def verify(config, archive=None):
    require(config['format'] == 'wisp-release-v1', 'format')
    pins = config['checkout_sha256']
    require(four_run.sources() <= pins.keys(), '上传源码清单')
    for name, digest in pins.items():
        require(sha256((ROOT/name).read_bytes()).hexdigest() == digest, name)

    record = config['reference']
    lock = record['freeze']
    model, exp = config['model'], config['experiment']
    require((ROOT/model['frozen'], ROOT/model['development'], ROOT/exp['vm_config'])
            == (FROZEN, DIRECTORY/'four.json', CONFIG), '模型和来宾配置路径')
    deployed = load(FROZEN)
    frozen = read_json(FROZEN)
    candidate = read_json(DIRECTORY/'four.json')
    require(deployed.policy_id == lock['policy_id'] and frozen['schedulers'] == lock['schedulers']
            and deployed.predictor.environment['kernel'] == lock['kernel'] == config['kernel']['release']
            and deployed.predictor.environment['cpus'] == config['guest']['cpus'], '策略及环境')
    require(frozen['banks'] == candidate['banks'] and frozen['schema'] == candidate['schema']
            and frozen['parent_id'] == candidate['policy_id'] == model['development_id'], '开发与冻结权重')
    profiles = frozen['cost_profiles']
    require(frozen['matrix_id'] == model['matrix_id']
            and four_matrix.aggregate_costs(profiles) == deployed.mapping.switch_costs,
            '标定成本与压力中心')
    require(model['mapping'] == {k:v for k,v in frozen['mapping'].items() if k != 'switch_costs'}
            and model['sample_ms'] == deployed.interval_ms
            and model['features'] == frozen['schema']['observation']['feature_names'], '采样、特征和映射')
    vm = read_json(CONFIG)
    require(frozen['config_id'] == exp['config_id'] == identity(vm)
            and all(exp[k] == vm[k] for k in ('latency_limit_us', 'rps_tolerance', 'synchronization',
                                              'scheduler_settle_s', 'scheduler_timeout_s')), '计分与调度配置')
    lines = (ROOT/config['kernel']['config']).read_text().splitlines()
    require(set(config['kernel']['config_keys']) <= set(lines), '内核选项')
    plan = four_run.protocol(False, plan_only=True)
    require(plan['version'] == exp['protocol'] and plan['decision'] == model['vote']
            and plan['runnable_sampling'] == model['runnable'] and plan['window'] == exp['window']
            and list(plan['tour']) == exp['tour'] and plan['points'] == exp['calibration_points']
            and identity(plan['matrix']) == exp['calibration_schedule_id']
            and identity(plan['tracks']) == exp['track_id'], '测量协议与负载顺序')
    jobs = list(four_run.roster(plan['tracks']))
    require(len(jobs) == exp['runs'] and sum(len(b['rates']) for _,b,_ in jobs) == exp['phases']
            and len(plan['matrix']) == exp['calibration_runs'], '场次与阶段')
    if archive:
        for name, digest in record['original_manifests_sha256'].items():
            require(sha256((archive/name).read_bytes()).hexdigest() == digest, name)
        costs = read_json(archive/'costs.json')
        require(identity(costs) == model['matrix_id'] and four_matrix.tables(costs) == profiles
                and costs['costs'] == deployed.mapping.switch_costs, '归档标定证据')
        require(read_json(archive/'freeze.json') == lock and read_json(archive/'four.json') == frozen
                and identity(read_json(archive/'execution.json')) == lock['execution_id'], '实测批次')
    print(f"核验通过，{len(pins)} 个文件，{len(profiles)} 张成本表，"
          f"{len(plan['matrix'])} 场标定，{len(jobs)} 场对照计划。")
    print('冻结策略', deployed.policy_id)
    print('核验范围为文件与计划。原批次仅 transfer 通过，整批仍为诊断结果。')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, help='另核对原批次归档摘要，无需重新实验')
    args = parser.parse_args()
    try:
        verify(read_json(ROOT/'config.json'), args.archive)
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.error(str(error))
