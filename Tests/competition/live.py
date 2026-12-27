"""openEuler-only workload and scheduler adapters. No training or offline labels."""
# Keep the Agent alive across workload phases while fixed-policy arms omit its collector.
from contextlib import ExitStack, closing
import csv
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

from Agent import main as agent
from Agent.Switcher.online_demo import LAUNCH, stop_child
from Tests.Bench.Compile.compilebench_runner.cli import acquire_lock, build_environment, scheduler_specs
from Tests.Bench.Compile.compilebench_runner.control import BatchScheduler
from Tests.Bench.Compile.compilebench_runner.interrupts import Interrupts
from Tests.Bench.Compile.compilebench_runner.metrics import BuildCgroup
from Tests.Bench.Compile.compilebench_runner.policy import Scheduler
from Tests.Bench.Compile.compilebench_runner.system import digest, machine_info, power_error, power_state
from Tests.Bench.Mixbench.mixbench_runner import collector, configuration, results, worker
from Tests.Finegraintest import queue
from .plan import FIXED, directory, identity, read, save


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


def run_arm(folder, mode, configs, interrupts, record):
    """Fixed arms never start the Agent or its collector."""
    if mode not in FIXED:
        raise ValueError(f'不是固定策略 {mode}')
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
        state = initial if mode == 'default' else controller.select(mode, folder / 'scheduler.log')
        owner = SimpleNamespace(controller=controller, state=state)
        start = time.monotonic()
        sequence = stack.enter_context(closing(phases(folder, configs, owner, interrupts, record['phases'])))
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


def trial(plan, block, mode, root, configs, interrupts):
    folder = directory(root, block, mode)
    folder.mkdir(parents=True)
    row = dict(plan_id=identity(plan), block=block['id'], mode=mode, status='failed',
               decisions=0, switches=0, phases=[], restored=False)
    try:
        try:
            run_arm(folder, mode, configs, interrupts, row)
        finally:
            row['final'] = default_state(Scheduler())
            row['restored'] = True
        row['status'] = 'completed'
    except BaseException as exc:
        row['error'] = str(exc) or type(exc).__name__
        raise
    finally:
        save(folder / 'result.json', row)
