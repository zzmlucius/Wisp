"""Paired execution-cost study and separately frozen unknown-load evaluation."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import time

from Tests.preload import runnable_study
from Tests import staged
from Tests.calibration import transition_probe
from Tests.competition import contract, fixed_window, plan

CONFIG = Path('Tests/Bench/Mixbench/mixtest.vm.json')
BINARY = Path('scx_lavd_wisp')
UNSEEN = ['11/5/540', '5/13/320', '7/9/360']
STUDIES = ('smoke', 'compare', 'blind', 'overnight')
EXTRA = ['Tests/preload/preload_study.py', 'Tests/preload/preload_report.py', 'Tests/preload.sh',
         'Tests/preload/runnable_study.py',
         *('Agent/Collector/' + name for name in ('Makefile', 'Monitor.c', 'MonitorLoop.c', 'Probe.c',
              'snap.c', 'collector.c', 'monitor.h', 'internal.h', 'probe_data.h')),
         'Tests/competition/fixed_window.py', 'Tests/competition/sysbench_events.c',
         'Tests/staged.py', 'Tests/competition/selection.py', 'Agent/Switcher/voting.py',
         *('Agent/Preload/' + name for name in ('build.sh', 'guest-gcc', 'lavd.patch', 'wisp.rs',
                                                'worker.py', 'controller.py', 'runtime.py', '__main__.py'))]


def schedules(item, study):
    if study == 'overnight':
        return {**schedules(item, 'compare'), **schedules(item, 'blind')}
    if study == 'blind':
        return {name: plan.build('showcase', 3, 620, UNSEEN) for name in ('unseen', 'transfer')}
    data = contract.schedule(item['points'], 1 if study == 'smoke' else 3)
    if study == 'smoke':
        scenarios = ('C', 'BAB') if 'window' in item else ('BAB',)
        if 'runnable_sampling' in item:
            scenarios = ('ABA', 'BAB', 'C')
        by_name = {b['scenario']: b for b in data['blocks']}
        data['blocks'] = [dict(by_name[key], id=i) for i, key in enumerate(scenarios, 1)]
    modes = ['baseline', 'vote'] if 'decision' in item else ['cold', 'warm']
    if 'runnable_sampling' in item:
        modes = ['snapshot', 'median']
    for block in data['blocks']:
        # Each scenario crosses over between repeats.
        first = list(plan.scenario_names(item['points'])).index(block['scenario']) + block['repeat']
        block['order'] = modes[::1 if first % 2 else -1]
    return {study: data}


def roster(schedules):
    if 'compare' in schedules and len(schedules) > 1:
        yield from roster({'compare': schedules['compare']})
        yield from roster({k: v for k, v in schedules.items() if k != 'compare'})
        return
    # Same workload order in both domains, alternate which domain goes first.
    names = list(schedules)
    for index in range(len(schedules[names[0]]['blocks'])):
        for name in names[::1 if index % 2 == 0 else -1]:
            block = schedules[name]['blocks'][index]
            for mode in block['order']:
                yield name, block, mode


def binding(candidate, *, vote=False, rq=False):
    item = contract.selected(candidate)
    # Reserve entire thread ratios, including all rates and refinement points.
    seen = {(f, b) for f, b, _ in (*staged.grid(), *staged.PILOT, *staged.REBASE, *staged.BOUNDARY)}
    seen.update(staged.HOLDOUT)
    dev = candidate / 'development.json'
    if dev.exists():
        seen.update(tuple(map(int, row['point'].split('/')[:2])) for row in plan.read(dev)['held'])
    for point in UNSEEN:
        _, back, front = plan.parse_point(point)
        if (front, back) in seen:
            raise ValueError(f'盲测线程组合与已有实验重复 {point}')
    result = dict(base=item['id'], policy_id=item['policy_id'], mapping=item['mapping'],
                  window=fixed_window.WINDOW, synchronization=plan.read(contract.CONFIG)['synchronization'],
                  sample_interval_ms=item['sample_interval_ms'], points=item['points'],
                  extra={p: sha256(Path(p).read_bytes()).hexdigest() for p in EXTRA})
    if vote or rq:
        from Agent.Switcher.voting import settings
        if item['mapping']['confirmations'] != 2 or item['sample_interval_ms'] != 1000:
            raise ValueError('投票实验要求 1 秒采集及双窗确认')
        result['decision'] = settings()
    if rq:
        result['runnable_sampling'] = runnable_study.SAMPLING
    result['schedules'] = {s: plan.identity(schedules(result, s)) for s in STUDIES}
    return result


def preview(candidate, study, *, vote=False, rq=False):
    item = binding(candidate, vote=vote, rq=rq)
    tracks = schedules(item, study)
    arms = list(roster(tracks))
    print('执行协议', plan.identity(item), '策略', item['policy_id'])
    if vote or rq:
        print('预加载投票候选', item['decision'])
    if rq:
        print('两组均启用投票。snapshot 每秒一次快照，median 和盲测 auto 每秒四次取下中位数。')
    if study == 'overnight':
        print('整夜模式，启动前锁定全部计划。三轮冷暖对照验证预加载接管后自动运行两组泛化测试。')
    for name, data in tracks.items():
        print(name, data['points'], 'locking', name != 'transfer')
        for b in data['blocks']:
            print(b['repeat'], b['scenario'], ' '.join(b['order']))
    n = sum(len(b['rates']) for _, b, _ in arms)
    seconds = n*fixed_window.RUN_S + len(arms)*contract.SCORING['cooldown_s']
    print(f'每段运行 {fixed_window.RUN_S} 秒，共同启动起前 {fixed_window.SCORE_S} 秒计分。')
    print(f'{len(arms)} 场，{n} 段。负载和冷却合计 {seconds//60} 分 {seconds%60} 秒，另计构建、启动、切换和清理。')


def automatic(folder, data, block, mode, configs, policy, options, interrupts):
    from Agent.Preload import runtime
    from Tests.competition import live

    folder.mkdir(parents=True)
    record = dict(plan_id=plan.identity(data), block=block['id'], mode=mode, status='failed',
                  initial=live.default_state(live.Scheduler()), restored=False, phases=[])
    try:
        try:
            def drive(owner):
                return live.phases(folder, configs, owner, interrupts, record['phases'])

            record.update(runtime.run(policy, folder, configs[0], options, interrupts, BINARY,
                                      warm=mode != 'cold', driver=drive,
                                      vote='decision' in data and mode in ('vote', 'auto', 'snapshot', 'median'),
                                      runnable_median='runnable_sampling' in data and mode in ('median', 'auto')))
            events = [json.loads(s) for s in (folder/'decisions.jsonl').read_text().splitlines()]
            record.update(decisions=sum(e['action'] != 'discard' and e['predicted_policy'] is not None
                                        for e in events),
                          switches=sum(e['action'] == 'switched' for e in events))
            if len(record['phases']) != len(configs) or not record['decisions']:
                raise RuntimeError('轨迹不完整或无有效决策')
            if 'runnable_sampling' in data:
                record['trace_sha256'] = runnable_study.trace_digests(folder)
        finally:
            record['final'] = live.default_state(live.Scheduler())
            record['restored'] = True
        record['status'] = 'completed'
    except BaseException as exc:
        record['error'] = str(exc) or type(exc).__name__
        raise
    finally:
        plan.save(folder/'result.json', record)


def wait_binary(auth):
    start = time.monotonic()
    deadline = start + 1800
    notice = start
    while not BINARY.exists():
        if Path('build.failed').exists() or time.monotonic() >= deadline:
            raise RuntimeError('Fedora 构建或上传失败，请查阅宿主构建日志')
        now = time.monotonic()
        if now >= notice:
            print(f'等待 Fedora 编译并上传 LAVD，已等 {int(now-start)} 秒。首次构建可能需要几分钟，请勿按 Ctrl+C。', flush=True)
            notice = now + 30
        auth.check()
        time.sleep(2)
    if sha256(BINARY.read_bytes()).hexdigest() != Path('binary.sha256').read_text().strip():
        raise ValueError('制品摘要与宿主不同')
    version = subprocess.check_output([str(BINARY.resolve()), '--wisp-preload', '--version'],
                                      text=True, timeout=10).strip()
    if version != 'scx_lavd 1.1.4 x86_64-unknown-linux-gnu':
        raise ValueError(f'与目标 ops 不符，实际版本 {version}')
    print('LAVD 已上传并通过来宾版本检查，正在准备负载。', flush=True)


def check_handoff(root, meta):
    """Keep the original comparison even if the night is interrupted later."""
    from Tests.preload.preload_report import analyze

    complete = analyze(root, 'compare', output=root/'compare')
    record = plan.read(root/'compare'/'preload.json')
    domain = record['domains']['compare']
    if any(record[k] != meta[k] for k in ('policy_id', 'execution_id', 'binary_sha256')):
        raise ValueError('切换对照与冻结制品不一致')
    if (not domain['b_hits'] or any(c['unexpected_exits'] or c['fallbacks'] for c in domain['costs'].values())
            or any(not row['decisions'] for row in domain['phases'])):
        raise RuntimeError('预加载接管或决策证据异常，保留对照报告，停止盲测')
    if not complete:
        print('对照存在原生测量缺测，保留缺测并继续独立泛化测试。', flush=True)
    print('已核验预加载接管，继续使用同一策略和二进制进行泛化测试。', flush=True)


def run(root, study, auth, machine, interrupts, guard, *, vote=False, rq=False):
    from Agent.Model.policy import load_frozen
    from Tests.competition import live
    from Tests.preload.preload_report import analyze

    item = binding(Path('.'), vote=vote, rq=rq)
    if plan.identity(item) != Path('execution.id').read_text().strip() or plan.read(CONFIG) != plan.read(contract.CONFIG):
        raise ValueError('来宾与宿主的执行协议或 VM 配置不同')
    policy = load_frozen(Path('policy'))
    live.agent.check_environment(policy.predictor, machine['available_cpus'], automatic=True)
    # Build the shipped collector in this run's private directory, never in /opt/Wisp/Agent.
    subprocess.run(['make', '-s', '-C', str(live.collector.SOURCE), 'WITH_BPF=0', 'all'],
                   check=True, timeout=90)
    options = live.agent.collector_options(live.collector.SOURCE / 'bench/build', [policy.predictor])
    if rq:
        runnable_study.self_check(root, options['binary'])
    try:
        back_probe = fixed_window.build_probe(root, '/usr/bin/sysbench')
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f'sysbench 事件探针未通过自检，请查看 {root}/probe-sysbench.log') from exc
    print('sysbench 前置自检通过，事件轨迹与原生计数一致。', flush=True)
    wait_binary(auth)
    tracks = schedules(item, study)
    configs = {}
    probe, info = transition_probe.build(transition_probe.DEFAULT_SOURCE.resolve(), root)
    for name, data in tracks.items():
        folder = root/name
        folder.mkdir()
        for key in {key for b in data['blocks'] for key in plan.phase_settings(b)}:
            cfg = live.workload_config(CONFIG, folder, key)
            fixed_window.configure(cfg, back_probe)
            cfg['_front']['program'] = str(probe)
            cfg['_request_trace'] = True
            if name == 'transfer':
                cfg['front']['locking'] = cfg['_front']['workload']['locking'] = False
            configs[name, key] = cfg
        effective = plan.read(CONFIG)
        effective.update(runtime_s=fixed_window.RUN_S, window=item['window'])
        effective['front']['locking'] = name != 'transfer'
        plan.save(folder/'config.json', effective)
    paths = [*policy.files, BINARY, CONFIG, *item['extra'], *contract.sources(), probe, back_probe,
             options['binary'], cfg['front']['program'], cfg['front']['provenance'], cfg['back']['program'],
             *(spec['command'][0] for spec in live.scheduler_specs(cfg).values())]
    if 'bpf_object' in options:
        paths.append(options['bpf_object'])
    frozen = {str(Path(p).resolve()): live.digest(p) for p in paths}
    meta = dict(source='live', started_at=datetime.now(timezone.utc).isoformat(),
                kernel=machine['uname'][2], cpus=cfg['cpus'], model=policy.predictor.model_name,
                policy_id=policy.policy_id, mapping=item['mapping'], sample_interval_ms=policy.interval_ms,
                response_version=1, probe_binary=str(probe), probe=info, sha256=frozen,
                execution_id=plan.identity(item), binary_sha256=live.digest(BINARY),
                window=item['window'], back_probe=str(back_probe),
                **dict(contract.SCORING, runtime_s=fixed_window.RUN_S))
    if vote or rq:
        meta['decision'] = item['decision']
    if rq:
        meta['runnable_sampling'] = item['runnable_sampling']
    plan.save(root/'execution.json', item)
    plan.save(root/'machine.json', machine)
    for name, data in tracks.items():
        data.update(meta, study=name, front=dict(cfg['front'], worker_threads=None, locking=name != 'transfer'),
                    back=dict(cfg['back'], threads=None))
        plan.save(root/name/'plan.json', data)
    jobs = list(roster(tracks))
    if study == 'overnight':
        plan.save(root/'freeze.json', dict(**{k: meta[k] for k in ('execution_id', 'policy_id', 'binary_sha256')},
                  plans={name: plan.identity(data) for name, data in tracks.items()}))
        print('整夜计划和制品已锁定。先运行 36 场切换对照，再运行 180 场泛化测试。', flush=True)
    print('构建和负载准备完成，可以离开。请保持终端、虚拟机和网络连接。', flush=True)
    for i, (name, block, mode) in enumerate(jobs, 1):
        if study == 'overnight' and i > 1 and jobs[i-2][0] == 'compare' and name != 'compare':
            live.default_state(live.Scheduler())
            check_handoff(root, meta)
        data = tracks[name]
        sequence = [configs[name, key] for key in plan.phase_settings(block)]
        plan.save(root/'progress.json', dict(current=i, total=len(jobs), domain=name,
                                              block=block['id'], scenario=block['scenario'], mode=mode))
        print(f"{i}/{len(jobs)} {name} {block['scenario']} {mode}", flush=True)
        time.sleep(cfg['cooldown_s'])
        interrupts.check()
        auth.check()
        guard.check()
        if any(live.digest(p) != value for p, value in frozen.items()):
            raise RuntimeError('实验期间源码、配置、模型或制品变化')
        issue = live.power_error(machine['power'], live.power_state(), '预加载对照')
        if issue:
            raise RuntimeError(issue)
        if mode in plan.FIXED:
            live.trial(data, block, mode, root/name, sequence, policy.predictor, policy.mapping, options, interrupts)
        else:
            automatic(plan.directory(root/name, block, mode), data, block, mode,
                      sequence, policy, options, interrupts)
    return analyze(root, study)


def guest(study, *, vote=False, rq=False):
    from Tests.competition import live

    machine = live.machine_info()
    if (os.getuid() == 0 or machine['uname'][2] != '6.18.66-wisp618'
            or 'openEuler 24.03 (LTS-SP3)' not in (machine['os_release'] or '')
            or machine['available_cpus'] != list(range(14))):
        raise RuntimeError('需要 openEuler 24.03 LTS-SP3、Wisp 内核、14 CPU 和普通用户')
    live.default_state(live.Scheduler())
    root = Path('output').resolve()
    root.mkdir()
    status = dict(status='running', study=study)
    plan.save(root/'status.json', status)
    try:
        with ExitStack() as stack:
            stack.callback(os.close, live.acquire_lock())
            interrupts = live.Interrupts()
            interrupts.install()
            stack.callback(interrupts.restore)
            guard = stack.enter_context(live.queue.DesktopGuard('Wisp preload', headless=True))
            os.environ['WISP_SUDO_NONINTERACTIVE'] = '1'
            log = stack.enter_context((root/'authorization.log').open('x'))
            auth = stack.enter_context(live.queue.Authorization(log))
            print('启动认证完成。请保持终端、虚拟机和网络连接。', flush=True)
            valid = run(root, study, auth, machine, interrupts, guard, vote=vote, rq=rq)
        status.update(status='completed' if valid else 'quality_stop')
        return int(not valid)
    except BaseException as exc:
        status.update(status='failed', error=str(exc) or type(exc).__name__)
        raise
    finally:
        plan.save(root/'status.json', status)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('study', choices=STUDIES)
    parser.add_argument('--vote', action='store_true', help='对照两种预加载决策，盲测沿用冻结的投票候选')
    parser.add_argument('--rq', action='store_true', help='固定预加载和投票，仅对照运行队列采集方式')
    op = parser.add_mutually_exclusive_group(required=True)
    op.add_argument('--preview', type=Path, metavar='CANDIDATE')
    op.add_argument('--allow-switch', action='store_true')
    op.add_argument('--report', type=Path)
    args = parser.parse_args()
    if (args.vote or args.rq) and args.study == 'overnight':
        parser.error('投票候选先做独立决策对照，核验后再单独盲测')
    if args.preview:
        preview(args.preview, args.study, vote=args.vote, rq=args.rq)
    elif args.report:
        from Tests.preload.preload_report import analyze
        raise SystemExit(int(not analyze(args.report, args.study)))
    else:
        raise SystemExit(guest(args.study, vote=args.vote, rq=args.rq))
