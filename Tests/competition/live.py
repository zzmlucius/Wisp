"""openEuler-only workload and scheduler adapters. No training or offline labels."""
from contextlib import ExitStack, closing
import csv
from dataclasses import asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

from Agent import main as agent
from Agent.Model.policy import load_runtime
from Agent.Switcher.mapping import MappingConfig
from Agent.Switcher.online_demo import LAUNCH, stop_child
from Agent.Switcher.switcher import Switcher
from Tests.Bench.Compile.compilebench_runner.cli import acquire_lock, build_environment, scheduler_specs
from Tests.Bench.Compile.compilebench_runner.control import BatchScheduler
from Tests.Bench.Compile.compilebench_runner.interrupts import Interrupts
from Tests.Bench.Compile.compilebench_runner.metrics import BuildCgroup
from Tests.Bench.Compile.compilebench_runner.policy import Scheduler
from Tests.Bench.Compile.compilebench_runner.system import digest, machine_info, power_error, power_state
from Tests.Bench.Mixbench.mixbench_runner import collector, configuration, results, worker
from Tests.Finegraintest import queue, restore_noninteractive
from .plan import directory, identity, phase_settings, read, save, trials


def default_state(reader):
    state = reader.initial()
    if state['state'] != 'disabled' or state['ops'] is not None or state['switch_all'] != '0':
        raise RuntimeError(f'未确认默认调度器，停止实验。当前状态 {state}')
    return state


def workload_config(path, root, setting):
    rate, threads, workers = setting
    override = {} if workers is None else dict(front_workers=workers)
    cfg = configuration.load_config(path, rps=rate, bg_threads=threads, output=root, **override)
    if (cfg['rps'] != rate or threads is not None and cfg['back']['threads'] != threads
            or workers is not None and cfg['front']['worker_threads'] != workers):
        raise ValueError('负载配置未应用计划中的 RPS 或线程数')
    if workers is not None and (cfg['cpus'] != list(range(14)) or cfg['front']['message_threads'] != 1
            or not cfg['front']['locking'] or cfg['front']['operations'] != 5
            or cfg['back']['cpu_max_prime'] != 20000 or cfg['runtime_s'] != 60
            or cfg['rps_tolerance'] != .02 or cfg['latency_limit_us'] != 30000):
        raise ValueError('自定义负载点需要 14 vCPU 的 Wisp 配置，60 秒、±2% 和 30 ms')
    return cfg


def measure(folder, cfg, evidence, phase):
    """Keep timing and parsing failures distinct from real SLO violations."""
    row = dict(phase=phase, target_rps=cfg['rps'], back_threads=cfg['back']['threads'],
               front_workers=cfg['front']['worker_threads'], error='')
    try:
        if cfg.get('_back_probe'):
            from . import fixed_window
            fixed_window.measure(folder, evidence, cfg['synchronization'], row)
            return row
        front, _ = results.parse_front(folder / 'front.log',
            folder / 'front-native.json' if cfg['_front']['_native_json'] else None, cfg['runtime_s'])
        back = results.parse_back(folder / 'back.log')
        timing, issues = results.synchronization(evidence, cfg, back)
        row.update(actual_rps=front['avg_rps'], request_p99_us=front['request_p99_us'],
                   back_events_s=back['events_s'], total_events=back['total_events'],
                   timing=timing, error=' / '.join(issues))
    except (ValueError, OSError, csv.Error, KeyError, TypeError, IndexError) as exc:
        row['error'] = str(exc)
    return row


def phases(folder, configs, owner, interrupts, rows, *, front_environment=None):
    """Advance the workload from the same clock loop in both treatment arms."""
    for i, cfg in enumerate(configs, 1):
        stage = folder / f'phase-{i:02}'
        stage.mkdir()
        owner.controller.verify(owner.state)
        spec = dict(commands=configuration.commands(cfg, stage), cpus=cfg['cpus'],
                    sample_interval_s=1, expected_scheduler=owner.state)
        if cfg.get('_request_trace'):
            spec['front_environment'] = {'WISP_REQUEST_TRACE': str(stage / 'requests.csv')}
        elif front_environment:
            spec["front_environment"] = front_environment
        if cfg.get('_back_probe'):
            spec['back_probe'] = cfg['_back_probe']
        launch, evidence = stage / 'launch.json', stage / 'execution.json'
        save(launch, spec)
        env = dict(build_environment(cfg), LC_ALL='C', LANG='C')
        command = [sys.executable, '-I', '-c', LAUNCH, sys.executable, str(Path(worker.__file__).resolve()),
                   str(launch), str(evidence)]
        with ExitStack() as stack:
            with interrupts.defer():
                group = BuildCgroup(cfg['cgroup_parent'])
                if not group.path:
                    raise RuntimeError(group.reason)
                stack.callback(group.close)
                stack.callback(group.kill_remaining)
                log = stack.enter_context((stage / 'worker.log').open('xb'))
                job = subprocess.Popen(command, env=env, start_new_session=True, stdin=subprocess.PIPE,
                                       stdout=log, stderr=subprocess.STDOUT)
                stack.callback(stop_child, job)
                group.attach(job.pid)
                job.stdin.write(b'1')
                job.stdin.flush()
            start = time.monotonic()
            ready = False
            while job.poll() is None:
                interrupts.check()
                elapsed = time.monotonic() - start
                if elapsed > cfg['timeout_s'] or (not ready and elapsed > 10):
                    raise TimeoutError(f'负载超时，见 {stage}')
                # The worker verifies the initial scheduler before releasing both
                # children. A change during this gate would invalidate the trial.
                if not ready:
                    if evidence.exists():
                        children = read(evidence).get('children', {})
                        ready = all(children.get(side, {}).get('exec_monotonic_ns')
                                    for side in ('front', 'back'))
                    if not ready:
                        time.sleep(0.01)
                        continue
                yield True
            if job.returncode:
                raise RuntimeError(f'Mixbench 执行失败，见 {stage}')
        owner.controller.verify(owner.state)
        record = read(evidence)
        if record['status'] != 'completed':
            raise RuntimeError(f'负载未正常结束，见 {evidence}')
        row = measure(stage, cfg, record, i)
        if cfg.get('_request_trace'):
            from .recovery import evidence
            row['evidence_sha256'] = evidence(stage)
        rows.append(row)
        save(stage / 'metrics.json', row)


def run_arm(folder, mode, configs, predictor, mapping, options, interrupts, record, interval_ms):
    """One Agent lifetime per trajectory. Fixed arms never start its collector."""
    reader = Scheduler()
    initial = default_state(reader)
    record['initial'] = initial
    with ExitStack() as stack:
        controller = reader
        cfg = configs[0]
        if mode != 'default':
            controller = BatchScheduler(scheduler_specs(cfg), folder, interrupts, inhibit=False,
                timeout=cfg['scheduler_timeout_s'], settle=cfg['scheduler_settle_s'])
            stack.callback(controller.close)
            controller.open()
        if mode == 'auto':
            owner = Switcher(controller, folder / 'scheduler.log', mapping=mapping)
        else:
            state = initial if mode == 'default' else controller.select(mode, folder / 'scheduler.log')
            owner = SimpleNamespace(controller=controller, state=state)
        start = time.monotonic()
        sequence = stack.enter_context(closing(phases(folder, configs, owner, interrupts, record['phases'])))
        if mode == 'auto':
            agent.monitor(SimpleNamespace(seconds=0, mode='auto'), predictor, folder, owner,
                          collector, interrupts, dict(cpus=cfg['cpus'], sample_interval_s=interval_ms/1000,
                                                      collector=options),
                          keep_running=lambda: next(sequence, False))
            events = [json.loads(line) for line in (folder / 'decisions.jsonl').read_text().splitlines()]
            record.update(decisions=sum(e['action'] != 'discard' and e['predicted_policy'] is not None
                                        for e in events),
                          switches=sum(e['action'] == 'switched' for e in events))
        else:
            while next(sequence, False):
                interrupts.check()
                controller.verify(owner.state)
                time.sleep(0.05)
        record['wall_s'] = time.monotonic() - start
        controller.verify(owner.state)
        if len(record['phases']) != len(configs):
            raise RuntimeError('轨迹没有运行完整')
        if controller is not reader:
            issue = controller.stop()
            if issue:
                raise RuntimeError(issue)


def trial(plan, block, mode, root, *args):
    folder = directory(root, block, mode)
    folder.mkdir(parents=True)
    row = dict(plan_id=identity(plan), block=block['id'], mode=mode, status='failed',
               decisions=0, switches=0, phases=[], restored=False)
    try:
        try:
            run_arm(folder, mode, *args, row, plan.get('sample_interval_ms', 1000))
            if (plan['source'] == 'rehearsal' and mode == 'auto' and not row['switches']
                    and block.get('scenario') not in ('A', 'B')):
                raise RuntimeError('联调期间没有验证到实际切换，请检查 decisions.jsonl')
        finally:
            row['final'] = default_state(Scheduler())
            row['restored'] = True
        row['status'] = 'completed'
    except BaseException as exc:
        row['error'] = str(exc) or type(exc).__name__
        raise
    finally:
        save(folder / 'result.json', row)


def run(plan, root, args):
    if not args.allow_switch or os.getuid() == 0:
        raise ValueError('真实实验需要普通用户和显式 --allow-switch')
    machine = machine_info()
    if (machine['uname'][2] != '6.18.66-wisp618'
            or 'openEuler 24.03 (LTS-SP3)' not in (machine['os_release'] or '')):
        raise RuntimeError('实测需要 openEuler 24.03 LTS-SP3 和 6.18.66-wisp618')
    default_state(Scheduler())
    settings = {s for block in plan['blocks'] for s in phase_settings(block)}
    configs = {key: workload_config(args.config, root, key) for key in sorted(settings)}
    cfg = next(iter(configs.values()))
    if plan['profile'] == 'return' and (cfg['front']['worker_threads'] != 14
            or cfg['front']['message_threads'] != 1 or len(cfg['cpus']) != 14):
        raise ValueError('回切开发轨迹需要 14 个 CPU、1 个消息线程和 14 个前台工作线程')
    if cfg['cpus'] != machine['available_cpus'] or cfg['sample_interval_s'] != 1:
        raise ValueError(f"VM 配置需使用全部可用 CPU {machine['available_cpus']} 和 1 秒采集周期")
    if args.mock:
        from Tests.unit.mock_predictor import MockPredictor
        predictor = MockPredictor()
        policy_id, interval_ms = None, args.sample_interval_ms or 1000
        mapping = MappingConfig(**read(args.mapping)) if args.mapping else MappingConfig()
        paths = [Path(__file__).resolve().parents[2] / 'Tests/unit/mock_predictor.py']
    else:
        policy = load_runtime(args.model, args.mapping, args.sample_interval_ms)
        predictor, mapping, paths = policy.predictor, policy.mapping, policy.files
        policy_id, interval_ms = policy.policy_id, policy.interval_ms
        if 'calibration' in plan or 'candidate' in plan:
            binding = plan.get('calibration') or plan['candidate']
            if (policy_id != binding['policy_id'] or interval_ms != binding['sample_interval_ms']
                    or plan['points'] != binding['points']):
                raise ValueError('标定后策略、采集间隔或负载点发生变化')
    agent.check_model(predictor, interval_ms)
    agent.check_environment(predictor, cfg['cpus'], automatic=True)
    options = agent.collector_options(collector.SOURCE / 'bench/build', [predictor])
    paths += [args.config, cfg['front']['program'], cfg['front']['provenance'],
              cfg['back']['program'], options['binary']]
    paths += [spec['command'][0] for spec in scheduler_specs(cfg).values()]
    if args.mapping:
        paths.append(args.mapping)
    if 'bpf_object' in options:
        paths.append(options['bpf_object'])
    root.mkdir(parents=True)
    if 'candidate' in plan:
        from Tests.calibration import transition_probe
        from . import contract
        item = plan['candidate']
        if (args.mock or item != contract.selected(args.candidate)
                or identity(read(args.config)) != item['config_id']
                or contract.bind(item, plan['rounds']) != plan):
            raise ValueError('策略或实测设置与冻结协议不同')
        save(root / 'protocol.json', item)
        source = transition_probe.DEFAULT_SOURCE.resolve()
        binary, probe = transition_probe.build(source, root)
        for config in configs.values():
            config['_front']['program'] = str(binary)
            config['_request_trace'] = True
        paths += [binary, source, root / 'protocol.json', *item['sources']]
        plan.update(probe=probe, probe_binary=str(binary))
    frozen = {str(Path(p).resolve()): digest(p) for p in paths}
    back, front = dict(cfg['back']), dict(cfg['front'])
    if plan['profile'] in ('return', 'showcase'):
        back['threads'] = None  # The ordered counts are stored on each block.
    if plan['profile'] == 'showcase':
        front['worker_threads'] = None
    plan.update(source='rehearsal' if args.mock else 'live', started_at=datetime.now(timezone.utc).isoformat(),
                kernel=machine['uname'][2], cpus=cfg['cpus'], model=predictor.model_name,
                runtime_s=cfg['runtime_s'], cooldown_s=cfg['cooldown_s'], mapping=asdict(mapping),
                sample_interval_ms=interval_ms, policy_id=policy_id, response_version=1,
                latency_limit_us=cfg['latency_limit_us'], rps_tolerance=cfg['rps_tolerance'],
                front=front, back=back, sha256=frozen)
    save(root / 'plan.json', plan)
    save(root / 'status.json', dict(status='running', policy_id=policy_id, plan_id=identity(plan)))
    save(root / 'config.json', read(args.config))
    save(root / 'machine.json', machine)
    print('实验目录', root, flush=True)
    interrupts = Interrupts()
    with ExitStack() as stack:
        stack.callback(os.close, acquire_lock())
        interrupts.install()
        stack.callback(interrupts.restore)
        guard = stack.enter_context(queue.DesktopGuard('Wisp competition', headless=True))
        stack.callback(restore_noninteractive, os.environ.get('WISP_SUDO_NONINTERACTIVE'))
        os.environ['WISP_SUDO_NONINTERACTIVE'] = '1'
        auth = getattr(args, 'authorization', None)
        if auth is None:
            log = stack.enter_context((root / 'authorization.log').open('x'))
            auth = stack.enter_context(queue.Authorization(log))
            if 'candidate' in plan:
                print('启动认证完成，可以离开。请保持终端、虚拟机和网络连接。', flush=True)
        for block, mode in trials(plan):
            sequence = [configs[key] for key in phase_settings(block)]
            threads = [c['back']['threads'] for c in sequence]
            print(f"第 {block['id']}/{len(plan['blocks'])} 组，{mode}，RPS {block['rates']}，后台线程 {threads}",
                  flush=True)
            time.sleep(cfg['cooldown_s'])
            interrupts.check()
            auth.check()
            guard.check()
            if any(digest(path) != expected for path, expected in frozen.items()):
                raise RuntimeError('程序、配置或模型在实验期间发生变化')
            issue = power_error(machine['power'], power_state(), '比赛对照')
            if issue:
                raise RuntimeError(issue)
            # The scripted test double has a cursor. Each trajectory starts fresh.
            current = MockPredictor() if args.mock and mode == 'auto' else predictor
            trial(plan, block, mode, root, sequence, current, mapping, options, interrupts)
