"""One openEuler batch. Freeze all twelve transition prices before re-evaluation."""
# Complete development calibration and freeze all directions before entering either evaluation track.
import argparse
from contextlib import ExitStack
from dataclasses import asdict
from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import time

from Agent.Switcher import runtime
from Agent.Preload.four.artifacts import PRELOAD, revisions, scheduler_manifest
from Agent.Preload.four.controller import binaries
from Agent.Model.four import CONFIG, DIRECTORY, ROOT, VERSION, load
from Agent.Switcher.voting import settings
from Tests.four import four_matrix as matrix
from Tests.four import runnable_study
from Tests.calibration import transition_probe
from Tests.competition import contract, fixed_window, live, plan, report

BASE = DIRECTORY/'four.json'
BIN = ROOT/PRELOAD
VM = Path('Tests/Bench/Mixbench/mixtest.vm.json')
UNSEEN = ['11/5/540', '5/13/320', '7/9/360']
COOLDOWN = 15
MATRIX_COOLDOWN = 5
PROTOCOL = 'four-retest-v3'


def sources():
    """Source-only contract. A clean checkout contains no build products."""
    return set(contract.sources()) | {
        'Tests/four/four_run.py', 'Tests/four/four_matrix.py', 'Tests/four.sh', 'Tests/four/four_preflight.py',
        'Agent/Preload/four/scx.rev',
        'Agent/Model/four.py', 'Agent/Switcher/gate.py', 'Agent/Switcher/runtime.py',
        'Agent/__main__.py', 'Agent/Switcher/__main__.py', 'Tests/four/four_report.py', 'Tests/four/runnable_study.py',
        str(contract.CONFIG), str(BASE.relative_to(ROOT)), str(transition_probe.DEFAULT_SOURCE),
        *(str(p) for p in Path('Agent/Preload/four').glob('*.py'))}


def package():
    # Never stage training archives, previous evaluations or local credentials.
    files = sources()
    transition_probe.checked_source(transition_probe.DEFAULT_SOURCE)
    for path in (BIN/'SHA256SUMS', BIN/'scx.rev', *binaries(BIN).values()):
        files.add(str(path.relative_to(ROOT)))
    return {p: live.digest(p) for p in sorted(files)}


def protocol(smoke, *, plan_only=False):
    policy = load(BASE)
    if (policy.mapping.confirmations != 2 or policy.mapping.horizon_s != matrix.HORIZON
            or set(plan.FIXED) != {'default', *revisions()}):
        raise ValueError('策略、切换窗口或执行器不符')
    tracks = {} if smoke else {name: plan.build('showcase', 3, 620, UNSEEN)
                               for name in ('unseen', 'transfer')}
    reserved = {plan.parse_point(p)[1:] for t in tracks.values() for p in t['points']}
    if any(plan.parse_point(p)[1:] in reserved for p in matrix.POINTS.values()):
        raise ValueError('开发标定与泛化线程组合重叠')
    return dict(version=PROTOCOL, parent_id=policy.policy_id, sha256=None if plan_only else package(),
                tour=matrix.TOUR, points=matrix.POINTS, matrix=[] if smoke else matrix.schedule(),
                matrix_cooldown_s=MATRIX_COOLDOWN, cooldown_s=COOLDOWN,
                window=fixed_window.WINDOW, decision=settings(), runnable_sampling=runnable_study.SAMPLING,
                tracks=tracks)


def roster(schedules):
    # Same workload order in both domains, alternate which domain goes first.
    names = list(schedules)
    for index in range(len(schedules[names[0]]['blocks'])):
        for name in names[::1 if index % 2 == 0 else -1]:
            block = schedules[name]['blocks'][index]
            for mode in block['order']:
                yield name, block, mode


def preview(item):
    if item['sha256'] is None:
        print('仅预览计划，未核验构建产物或生成执行协议。开发快照', item['parent_id'])
    else:
        print('执行协议', plan.identity(item), '开发快照', item['parent_id'])
    print('预加载版本', '、'.join(f'{name} {rev[:7]}' for name, rev in revisions().items()))
    print('预加载核验全部 12 个有向切换，最后恢复 default。')
    if not item['tracks']:
        return
    for name, data in item['tracks'].items():
        print(name, data['points'], 'locking', name != 'transfer', data['rounds'], '轮')
    jobs = list(roster(item['tracks']))
    n = sum(len(b['rates']) for _, b, _ in jobs)
    cost = len(item['matrix']) * (fixed_window.RUN_S + MATRIX_COOLDOWN)
    total = cost + n * fixed_window.RUN_S + len(jobs) * COOLDOWN
    print(f"开发标定 {'、'.join(item['points'].values())}，各 3 轮，共 {len(item['matrix'])} 场。")
    print(f"冻结三组成本表后重测 {' '.join(plan.MODES)}，共 {len(jobs)} 场 {n} 段。")
    print(f'标定与泛化的负载和冷却共 {total//3600} 小时 {total//60%60:02} 分，另计初始化、核验和清理。')
    print('来宾最长 11 小时 30 分，整批限时 11 小时 50 分。超时保留已完成记录。')


def workload(folder, key, probe, back_probe, *, transfer=False):
    cfg = live.workload_config(VM, folder, key)
    fixed_window.configure(cfg, back_probe)
    cfg['_front']['program'] = str(probe)
    cfg['_request_trace'] = True
    cfg['front']['locking'] = cfg['_front']['workload']['locking'] = not transfer
    return cfg


def automatic(folder, data, block, configs, policy, options, interrupts, paths):
    folder.mkdir(parents=True)
    record = dict(plan_id=plan.identity(data), block=block['id'], mode='auto', status='failed',
                  initial=live.default_state(live.Scheduler()), restored=False, phases=[])
    try:
        try:
            def drive(owner):
                return live.phases(folder, configs, owner, interrupts, record['phases'])

            record.update(runtime.run(policy, folder, configs[0], options, interrupts, paths, driver=drive))
            events = matrix.lines(folder/'decisions.jsonl')
            moves = [(e['current'], e['after']) for e in events if e['action'] == 'switched']
            record.update(decisions=sum(e['action'] != 'discard' and e['predicted_policy'] is not None
                                        for e in events), switches=len(moves),
                          handoffs=matrix.handoffs(folder, moves), trace_sha256=runnable_study.trace_digests(folder))
            if len(record['phases']) != len(configs) or not record['decisions']:
                raise RuntimeError('轨迹不完整或无有效决策')
            if any(str(e.get('reason', '')).startswith('prediction_error') for e in events):
                raise RuntimeError('四调度器推理异常，见 decisions.jsonl')
        finally:
            record['final'] = live.default_state(live.Scheduler())
            record['restored'] = True
        record['status'] = 'completed'
    except BaseException as exc:
        record['error'] = str(exc) or type(exc).__name__
        raise
    finally:
        plan.save(folder/'result.json', record)


def calibration(root, item, configs, interrupts, paths, options, preflight):
    development = root/'matrix'
    development.mkdir()
    rows = []
    retries = 0
    for i, job in enumerate(item['matrix'], 1):
        cfg = configs[job['profile']]
        if (cfg['rps'], cfg['back']['threads'], cfg['front']['worker_threads']) != plan.parse_point(job['point']):
            raise ValueError('标定负载与计划不符')
        for attempt in range(2):
            folder = development / job['profile'] / f"round-{job['repeat']}/{job['source']}-{job['target']}-{attempt+1}"
            preflight('matrix', i, len(item['matrix']), MATRIX_COOLDOWN, **job, attempt=attempt+1)
            try:
                row = matrix.measure(folder, job, cfg, interrupts, paths, options)
            except ValueError as exc:
                # A technical window failure can be remeasured. Never repeat an SLO miss.
                live.default_state(live.Scheduler())
                if attempt or retries >= 3 or not (folder/'phase-01/metrics.json').exists():
                    raise
                plan.save(folder/'invalid.json', dict(error=str(exc)))
                retries += 1
                continue
            rows.append(dict(folder=str(folder.relative_to(root)), **row))
            break
    plan.save(development/'completed.json', rows)
    return matrix.freeze(root, BASE, rows)


def evaluate(root, item, machine, policy, cfg, options, interrupts, paths, preflight, probe, back_probe, info):
    tracks = {}
    configs = {}
    execution_id = plan.identity(item)
    for name, template in item['tracks'].items():
        folder = root/name
        folder.mkdir()
        for key in {key for b in template['blocks'] for key in plan.phase_settings(b)}:
            configs[name, key] = workload(folder, key, probe, back_probe, transfer=name == 'transfer')
        effective = plan.read(VM)
        effective.update(runtime_s=fixed_window.RUN_S, window=item['window'], cooldown_s=COOLDOWN)
        effective['front']['locking'] = name != 'transfer'
        plan.save(folder/'config.json', effective)
        data = dict(template, source='live', started_at=datetime.now(timezone.utc).isoformat(),
                    kernel=machine['uname'][2], cpus=cfg['cpus'], model=VERSION, study=name,
                    policy_id=policy.policy_id, mapping=asdict(policy.mapping), sample_interval_ms=policy.interval_ms,
                    response_version=1, probe_binary=str(probe), probe=info, back_probe=str(back_probe),
                    execution_id=execution_id, window=item['window'], decision=item['decision'],
                    runnable_sampling=item['runnable_sampling'], front=dict(cfg['front'], worker_threads=None,
                    locking=name != 'transfer'), back=dict(cfg['back'], threads=None),
                    **dict(contract.SCORING, runtime_s=fixed_window.RUN_S, cooldown_s=COOLDOWN))
        report.validate_plan(data)
        plan.save(folder/'plan.json', data)
        tracks[name] = data
    plan.save(root/'freeze.json', dict(execution_id=execution_id, policy_id=policy.policy_id,
              kernel=machine['uname'][2], schedulers=policy.predictor.schedulers,
              plans={name: plan.identity(data) for name, data in tracks.items()}))
    jobs = list(roster(tracks))
    print('三种压力下的 12 个方向均已实测，冻结策略', policy.policy_id, '开始两组泛化复测。', flush=True)
    for i, (name, block, mode) in enumerate(jobs, 1):
        preflight(name, i, len(jobs), COOLDOWN, block=block['id'], scenario=block['scenario'], mode=mode)
        sequence = [configs[name, key] for key in plan.phase_settings(block)]
        data = tracks[name]
        if mode in plan.FIXED:
            live.trial(data, block, mode, root/name, sequence, interrupts)
        elif mode == 'auto':
            automatic(plan.directory(root/name, block, mode), data, block,
                      sequence, policy, options, interrupts, paths)
        else:
            raise ValueError(mode)


def run(root, item, auth, machine, interrupts, guard):
    if (plan.identity(item) != Path('execution.id').read_text().strip()
            or plan.read(VM) != plan.read(CONFIG)):
        raise ValueError('宿主与来宾协议或配置不符')
    plan.save(root/'execution.json', item)
    plan.save(root/'machine.json', machine)
    paths = binaries(BIN)
    if not item['tracks']:
        matrix.smoke(root, plan.read(VM), interrupts, paths)
        return
    predictor = load(BASE).predictor
    live.agent.check_environment(predictor, machine['available_cpus'], automatic=True)
    subprocess.run(['make', '-s', '-C', str(live.collector.SOURCE), 'WITH_BPF=0', 'all'],
                   check=True, timeout=90)
    options = live.agent.collector_options(live.collector.SOURCE/'bench/build', [predictor])
    runnable_study.self_check(root, options['binary'])
    back_probe = fixed_window.build_probe(root, '/usr/bin/sysbench')
    probe, info = transition_probe.build(transition_probe.DEFAULT_SOURCE.resolve(), root)
    configs = {key: workload(root, plan.parse_point(point), probe, back_probe)
               for key, point in item['points'].items()}
    cfg = configs['steady']
    extra = [VM, probe, back_probe, options['binary'], cfg['front']['program'], cfg['front']['provenance'],
             cfg['back']['program'], *(spec['command'][0] for spec in live.scheduler_specs(cfg).values())]
    frozen = {**item['sha256'], **{str(p): live.digest(p) for p in extra}}
    plan.save(root/'artifacts.json', frozen)
    schedulers = scheduler_manifest(frozen, cfg['schedulers'])

    def preflight(domain, current, total, cooldown, **details):
        status = dict(domain=domain, current=current, total=total, **details)
        plan.save(root/'progress.json', status)
        print(status, flush=True)
        time.sleep(cooldown)
        interrupts.check()
        auth.check()
        guard.check()
        live.default_state(live.Scheduler())
        if any(live.digest(p) != value for p, value in frozen.items()):
            raise RuntimeError('运行期间制品发生变化')
        issue = live.power_error(machine['power'], live.power_state(), '四调度器复测')
        if issue:
            raise RuntimeError(issue)

    matrix.smoke(root, cfg, interrupts, paths)
    policy = calibration(root, item, configs, interrupts, paths, options, preflight)
    if policy.predictor.schedulers != schedulers:
        raise ValueError('标定前后的调度器制品不一致')
    paths = binaries(BIN, schedulers)
    frozen[str(root/'four.json')] = live.digest(root/'four.json')
    evaluate(root, item, machine, policy, cfg, options, interrupts, paths, preflight, probe, back_probe, info)
    live.default_state(live.Scheduler())


def guest(smoke):
    machine = live.machine_info()
    if (os.getuid() == 0 or machine['uname'][2] != '6.18.66-wisp618'
            or 'openEuler 24.03 (LTS-SP3)' not in (machine['os_release'] or '')
            or machine['available_cpus'] != list(range(14))):
        raise RuntimeError('需要 openEuler 24.03 LTS-SP3、Wisp 内核、14 CPU 和普通用户')
    root = Path('output').resolve()
    root.mkdir()
    status = dict(status='running', study='four-smoke' if smoke else 'four-retest',
                  started_utc=datetime.now(timezone.utc).isoformat())
    plan.save(root/'status.json', status)
    try:
        with ExitStack() as stack:
            stack.callback(os.close, live.acquire_lock())
            live.default_state(live.Scheduler())
            interrupts = live.Interrupts()
            interrupts.install()
            stack.callback(interrupts.restore)
            guard = stack.enter_context(live.queue.DesktopGuard('Wisp four', headless=True))
            os.environ['WISP_SUDO_NONINTERACTIVE'] = '1'
            log = stack.enter_context((root/'authorization.log').open('x'))
            auth = stack.enter_context(live.queue.Authorization(log))
            print('启动认证完成。请保持终端、虚拟机和网络连接。', flush=True)
            run(root, protocol(smoke), auth, machine, interrupts, guard)
            status['final'] = live.default_state(live.Scheduler())
        status.update(status='completed')
    except BaseException as exc:
        status.update(status='failed', error=str(exc) or type(exc).__name__)
        raise
    finally:
        status['finished_utc'] = datetime.now(timezone.utc).isoformat()
        plan.save(root/'status.json', status)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--smoke', action='store_true')
    op = parser.add_mutually_exclusive_group(required=True)
    op.add_argument('--plan', action='store_true', help='仅查看计划，无需编译')
    op.add_argument('--preview', action='store_true')
    op.add_argument('--stage', type=Path)
    op.add_argument('--allow-switch', action='store_true')
    args = parser.parse_args()
    if args.allow_switch:
        guest(args.smoke)
    else:
        try:
            item = protocol(args.smoke, plan_only=args.plan)
        except (OSError, ValueError) as exc:
            parser.error(f'{exc}。请按复现指南准备源码和预加载程序，或用 --plan 查看计划。')
        preview(item)
        if args.stage:
            (args.stage/'execution.id').write_text(plan.identity(item))
            (args.stage/'files').write_text(''.join(f+'\n' for f in item['sha256']))
