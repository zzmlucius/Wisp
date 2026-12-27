"""Lock runtime sources, workload order, VM settings and scoring before a live run."""
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path

from . import plan

CONFIG = Path('docs/openeuler-sp3-wisp618/mixtest.vm.json')
FILES = """
Agent/Collector/Indicator.def Agent/main.py Agent/Model/features.py Agent/Model/predictor.py Agent/Model/policy.py
Agent/Model/sampling.py Agent/Model/scoring.py Agent/Model/data/records.py Agent/Model/data/evidence.py
Agent/Model/pairwise/prepare_pairwise.py Agent/Model/pairwise/rules.py
Agent/Model/outcomes/dual_pressure.py Agent/Model/outcomes/base.py Agent/Model/outcomes/models.py
Agent/Model/outcomes/pressure_tail.py Agent/Model/outcomes/joint.py Agent/Model/outcomes/pass_set.py
Agent/Model/outcomes/dataset.py Agent/Model/outcomes/partitions.py
Agent/Switcher/mapping.py Agent/Switcher/online.py Agent/Switcher/online_demo.py
Agent/Switcher/switcher.py Agent/Switcher/shadow.py Agent/Switcher/observe_replay.py
Tests/night1.sh Tests/Finegraintest.py Tests/finegrain_queue.py Tests/calibration/transition_probe.py Tests/calibration/transition_trace.h
Tests/calibration/calibration_window.py Tests/competition/__init__.py Tests/competition/__main__.py
Tests/competition/contract.py Tests/competition/plan.py Tests/competition/live.py
Tests/competition/report.py Tests/competition/response.py Tests/competition/recovery.py
Tests/competition/showcase.py Tests/competition/dashboard.py
Tests/Bench/Mixbench/mixbench_runner/*.py Tests/Bench/Compile/compilebench_runner/*.py
Tests/Bench/Schbench/schbench_runner/*.py
""".split()
SCORING = dict(runtime_s=60, cooldown_s=30, latency_limit_us=30000, rps_tolerance=.02)
CONTROL = '4/8/300'


def sources():
    paths = {}
    for pattern in FILES:
        files = sorted(Path('.').glob(pattern))
        if not files:
            raise ValueError(f'缺少运行文件 {pattern}')
        for path in files:
            paths[str(path)] = sha256(path.read_bytes()).hexdigest()
    return paths


def schedule(points, rounds):
    if rounds not in (1, 3):
        raise ValueError('一轮核验或三轮正式对照，不能追加或拆轮')
    # A rehearsal uses a different seed. Never count it again in the formal score.
    result = plan.build('showcase', rounds, 618 if rounds == 3 else 619, points)
    # Rotate a shuffled roster, balancing each arm across early/late positions.
    order = result['blocks'][0]['order']
    for i, block in enumerate(result['blocks']):
        k = i % len(order)
        block['order'] = order[k:] + order[:k]
    return result


def create(folder):
    from Agent.Model.policy import load_frozen

    policy = load_frozen(folder/'policy')
    dev = plan.read(folder/'development.json')
    points = [*dev['calibration']['points'], CONTROL]
    if (policy.policy_id != dev['policy_id'] or policy.predictor.model_name != 'dual-pressure'
            or dev['scope'] != 'development' or policy.interval_ms != 1000
            or set(policy.mapping.switch_costs) != {'default->scx_lavd', 'scx_lavd->default'}):
        raise ValueError('开发报告与候选不一致')
    for split in ('config', 'period', 'forward'):
        rows = [r for r in dev['held'] if r['split'] == split]
        old, new = [[r for r in rows if r['model'] == name] for name in ('local-pressure', 'dual-pressure')]
        if (not new or [r['run'] for r in old] != [r['run'] for r in new]
                or sum(r['after'] for r in new) < sum(r['after'] for r in old)
                or any(r['before'] and not r['after'] for r in new)):
            raise ValueError(f'分组复核未通过 {split}')
    baseline, candidate = dev['replay']['results']
    if (not baseline['matched_B'] or candidate['matched_B'] != baseline['matched_B']
            or candidate['median_B_s'] >= baseline['median_B_s']
            or any(r['status'] != 'matched' and not
                   (r['status'] == 'extra' and r['point'] == 'A' and r['target'] == 'default')
                   for r in candidate['records'])):
        raise ValueError('旧轨迹未保留原建议或高压响应没有提速')
    control = [r for r in dev['held'] if r['split'] == 'period' and r['model'] == 'dual-pressure'
               and r['point'] == CONTROL]
    if len(control) != 8 or not all(r['before'] for r in control):
        raise ValueError('稳态对照 C 缺少两时段四方达标记录')
    settings = dict(version=1, policy_id=policy.policy_id, mapping=asdict(policy.mapping),
                    calibration_id=dev['calibration']['id'], sample_interval_ms=policy.interval_ms,
                    points=points, scoring=SCORING, config_id=plan.identity(plan.read(CONFIG)),
                    sources=sources(), development_id=plan.identity(dev),
                    schedules={str(n): plan.identity(schedule(points, n)) for n in (1, 3)})
    path = folder / 'protocol.json'
    if path.exists():
        raise ValueError('拒绝覆盖冻结协议')
    plan.save(path, dict(id=plan.identity(settings), **settings))
    return selected(folder)


def selected(folder):
    from Agent.Model.policy import load_frozen

    item = plan.read(folder/'protocol.json')
    policy = load_frozen(folder/'policy')
    if (policy.predictor.model_name != 'dual-pressure' or policy.policy_id != item['policy_id']
            or asdict(policy.mapping) != item['mapping'] or policy.interval_ms != item['sample_interval_ms']
            or plan.identity(plan.read(CONFIG)) != item['config_id'] or sources() != item['sources']):
        raise ValueError('运行源码、配置或策略已变化，请重新生成独立候选')
    dev = folder / 'development.json'
    if dev.exists() and plan.identity(plan.read(dev)) != item['development_id']:
        raise ValueError('开发报告与冻结记录不同')
    verify(item)
    return item


def verify(item):
    settings = item.copy()
    key = settings.pop('id')
    if (key != plan.identity(settings) or item['version'] != 1 or item['scoring'] != SCORING
            or item['points'][-1] != CONTROL or len(item['points']) != 3):
        raise ValueError('冻结协议摘要或评分规则不同')


def bind(item, rounds):
    verify(item)
    result = schedule(item['points'], rounds)
    if plan.identity(result) != item['schedules'][str(rounds)]:
        raise ValueError('冻结测试顺序发生变化')
    return dict(result, candidate=item)


def validate_record(root, recorded):
    item = recorded['candidate']
    verify(item)
    static = {k: recorded[k] for k in ('version', 'profile', 'rounds', 'seed', 'points', 'blocks')}
    if (item != plan.read(root/'protocol.json') or recorded['source'] != 'live'
            or 'calibration' in recorded or recorded['model'] != 'dual-pressure'
            or recorded['kernel'] != '6.18.66-wisp618' or recorded['cpus'] != list(range(14))
            or plan.identity(static) != item['schedules'][str(recorded['rounds'])]
            or any(recorded[k] != item[k] for k in ('policy_id', 'mapping', 'sample_interval_ms', 'points'))
            or any(recorded[k] != v for k, v in SCORING.items())
            or plan.identity(plan.read(root/'config.json')) != item['config_id']):
        raise ValueError('归档与冻结测试协议不同')
