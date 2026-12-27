"""Build the portable four-way candidate exclusively from named development archives."""
import argparse
from collections import defaultdict
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from Agent.Model.features import POLICIES, read_json, write_json
from Agent.Model.pairwise.prepare_pairwise import read_attempts
from Agent.Model.policy import identity, load_frozen
from Agent.Model.four import BANKS, CONFIG, ROOT, VERSION, load
from Tests.development.boundary_study import representatives
from Tests.development.dual_study import fit, short_row
from Tests.four.four_costs import calibrate
from Tests.four.four_review import dynamic, review
from Tests.development.policy_report import quality_issues, read_stage
from Tests.development.stage_evaluation import audit_attempts, inputs, observe_traces

ARCHIVES = ROOT / 'TestData/overnight'
BASE = ROOT / 'TestData/models/night1.wXmuQLQn/dual-rc1/policy'
STAGES = {'boundary': ('night1.wXmuQLQn', ('boundary',)),
          'coarse': ('night1.Lz0E9F7Q', ('pilot', 'coarse'))}
# Pin the original Dec 6–11 index. Never discover new runs by scanning the workspace.
HISTORY = '3abdd04aafd6212c4496112b83e5c433af3e974c38418cfdcaaf9ca77b21c7b0'


@dataclass
class Training:
    rows: list
    short: dict
    long: dict
    raw: dict
    points: dict
    starts: dict
    audit: dict


def sources(name):
    if name == 'historical':
        root = (ROOT / 'TestData/historical').resolve()
        if sha256((root / 'round-results.csv').read_bytes()).hexdigest() != HISTORY:
            raise ValueError('历史开发索引发生变化')
        configs, attempts = read_attempts(root)
        yield root, configs, {uid: a for uid, a in attempts.items() if a['case'] == 'mixed'}
        return
    archive, stages = STAGES[name]
    root = (ARCHIVES / archive / 'queues').resolve()
    if read_json(root.parent / 'status.json')['status'] != 'completed':
        raise ValueError(f'未完成的开发归档 {archive}')
    for stage in stages:
        folders = [root / f'{stage}-block-{i:02}' for i in (1, 2)]
        for i, folder in enumerate(folders, 1):
            plan = read_json(folder / 'group.json')
            if plan['stage'] != stage or plan['block'] != i:
                raise ValueError('开发阶段不匹配')
        _, _, configs, attempts = read_stage(folders, allow_blind=False)
        yield root, configs, attempts


def training(name, ref):
    obs = ref.schema['observation']
    rows, raw, short, long, points = [], {}, {}, {}, {}
    starts = defaultdict(list)
    total = 0
    for root, configs, attempts in sources(name):
        records, quality = audit_attempts(root, attempts)
        if name != 'historical':
            issues = quality_issues(quality, {1, 2}, name)
            if issues:
                raise ValueError(str(issues))
        mixed = {uid: a for uid, a in attempts.items() if a['case'] == 'mixed'}
        total += len(mixed)
        if any(a['latency_limit_us'] != 30000 or float(a['rps_tolerance']) != .02 for a in mixed.values()):
            raise ValueError('前台目标不一致')
        traces, _ = observe_traces(root, configs, records, obs, raw=raw)
        examples, _, _ = inputs(configs, attempts, set(), ref.environment, traces, diagnostic=False)
        rounds = defaultdict(list)
        for row in examples:
            a = mixed[row.run_id]
            if row.run_id in traces and len(row.targets) == 3:
                rounds[row.config_id, a['batch_id'], a['round']].append(row)
        for (cid, batch, _), group in rounds.items():
            if len(group) != 4 or {r.current for r in group} != set(POLICIES):
                continue
            if name == 'boundary':
                history = read_json(root / batch / 'metadata.json')['scheduler_controller']['startup_transitions']
                for target in POLICIES[1:]:
                    times = [r for r in history if r['policy'] == target]
                    if (not times or times[0]['state']['state'] != 'disabled'
                            or times[-1]['state']['state'] != 'enabled'
                            or times[-1]['state']['ops'] != configs[cid]['schedulers'][target]['ops']):
                        raise ValueError('缺少启动记录')
                    starts[target].append(times[-1]['monotonic_s'] - times[0]['monotonic_s'])
            a = mixed[group[0].run_id]
            points[cid] = (a['front_workers'], a['back_threads'], int(a['target_rps']))
            for r in group:
                if r.run_id in short:
                    raise ValueError('重复运行')
                short[r.run_id] = short_row(r, raw[r.run_id], obs)
            long.update((r.run_id, r) for r in representatives(group, traces))
            rows.extend(group)
    audit = dict(source='TestData' if name == 'historical' else STAGES[name][0],
                 mixed=total, used=len(rows), configs=len(points), directed_pairs=3*len(rows))
    return Training(rows, short, long, raw, points, dict(starts), audit)


def build_models(data, ref, exclude=None):
    models = []
    for name in BANKS:
        bank = data[name]
        rows = [r for r in bank.rows if not exclude or not exclude(bank.points[r.config_id])]
        models.append(fit(rows, bank.short, bank.long, ref))
    return models


def snapshot(data, ref, mapping, cost_sources, extra):
    models = build_models(data, ref)
    banks = {}
    for name, model in zip(BANKS, models, strict=True):
        bank = data[name]
        meta = dict(view='main', features='pressure', environment=ref.environment,
                    training_config_ids=sorted(bank.points), **bank.audit)
        banks[name] = dict(metadata=meta, weights=model.to_portable())
    settings = dict(version=VERSION, config_id=identity(read_json(CONFIG)), schema=ref.schema,
                    banks=banks, mapping=asdict(mapping), cost_sources=cost_sources,
                    startup_p95_s=extra, reference_id=ref.policy_id)
    return dict(policy_id=identity(settings), **settings)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'TestData/models/four-study',
                        help='新建开发结果目录，禁止覆盖发布模型')
    parser.add_argument('--transitions', type=Path, action='append', default=[],
                        help='额外的独立 transition-v1 开发标定目录')
    parser.add_argument('--require-measured', action='store_true', help='缺少任一方向的直接证据时拒绝导出')
    args = parser.parse_args()
    folder = args.output.resolve()
    if folder.exists():
        parser.error('请使用新目录，保留已有候选')
    policy = load_frozen(BASE)
    ref = policy.predictor
    data = {n: training(n, ref) for n in BANKS}
    for name, bank in data.items():
        print(name, bank.audit, flush=True)
    mapping, sources, extra = calibrate(policy.mapping, data['boundary'].starts,
        [ARCHIVES/'calibration.0rAF1i92/transitions', *args.transitions], strict=args.require_measured)
    result = snapshot(data, ref, mapping, sources, extra)
    folder.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=folder.parent) as tmp:
        stage = Path(tmp) / 'candidate'
        stage.mkdir()
        write_json(stage / 'four.json', result)
        candidate = load(stage / 'four.json')
        results = review(data, policy, candidate, build_models)
        replay = dynamic(ARCHIVES/'showcase.ZUWDYN88/compare', policy, candidate)
        print('开发轨迹', replay)
        write_json(stage / 'development.json', dict(policy_id=candidate.policy_id,
            inputs={k: v.audit for k,v in data.items()}, replay=replay,
            first_decisions=results, cost_sources=sources, startup_p95_s=extra))
        stage.rename(folder)
    print(candidate.policy_id, folder)


if __name__ == '__main__':
    main()
