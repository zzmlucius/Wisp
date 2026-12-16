'''Online decision loop and short integration experiment for Wisp.'''
import argparse
import json
import os
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

from Agent.Model.features import POLICIES, read_json
from Agent.Model.predictor import PolicyPredictor
from Agent.Model.sampling import INTERVALS_MS, check_interval
from Agent.Model.data.records import observation
from Agent.Model.Switcher.mapping import Gate, MappingConfig, select
from Agent.Model.Switcher.online import check_environment, decide_online, observation_schema, rows


def replay(path, predictor, mapping=None):
    if path.name not in POLICIES:
        raise ValueError('Choose run-NNN/<policy>, e.g. run-001/default')
    samples, bounds = observation(path, observation_schema(predictor))
    if mapping is None:
        result = predictor.predict_policy(path.name, samples, bounds=bounds)
    else:
        result = select(predictor.score_actions(path.name, samples, bounds=bounds), mapping)
    print('samples:', len(samples), 'current:', path.name, 'prediction:', result)
    if result['predicted_policy'] is None:
        raise SystemExit('No usable prediction: check the sample interval and missing metrics.')


def stop_child(child):
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=3)
    child.stdin.close()


def release_collectors(processes, collector):
    for process in processes:
        if collector.stop(process) != 0:
            raise RuntimeError('Collector exit failure; check collector.log')


# Wait for the parent to move us to the correct cgroup before exec, including all new threads.
LAUNCH = '''
import os, sys
if sys.stdin.buffer.read(1) != b'1':
    sys.exit(2)
os.execv(sys.argv[1], sys.argv[1:])
'''


def run_phase(folder, cfg, predictor, switcher, interrupts, mode):
    from Bench.Compile.compilebench_runner.metrics import BuildCgroup
    from Bench.Mixbench.mixbench_runner import collector, configuration

    folder.mkdir()
    commands = configuration.commands(cfg, folder)
    (folder / 'commands.json').write_text(json.dumps(commands, indent=2))
    with ExitStack() as stack:
        # Hold both children until the collector is ready. No scheduler management by Mixbench.
        groups, jobs, samplers = {}, {}, []
        for side, command in commands.items():
            with interrupts.defer():
                group = BuildCgroup()
                if not group.path:
                    raise RuntimeError(group.reason)
                stack.callback(group.close)
                groups[side] = group.path
                out = stack.enter_context((folder / (side + '.log')).open('xb'))
                job = subprocess.Popen([sys.executable, '-I', '-c', LAUNCH, *command],
                                       stdin=subprocess.PIPE, stdout=out, stderr=subprocess.STDOUT)
                stack.callback(stop_child, job)
                group.attach(job.pid)
                os.sched_setaffinity(job.pid, cfg['cpus'])
                jobs[side] = job
        interrupts.check()
        stack.callback(release_collectors, samplers, collector)
        subprocess.run(['sudo', '-v'], check=True)
        collector.start(samplers, cfg, folder, groups, interrupts)
        switcher.controller.verify(switcher.state)
        for job in jobs.values():
            job.stdin.write(b'1')
            job.stdin.flush()
        start = time.monotonic_ns()
        deadline = time.monotonic() + cfg['timeout_s']

        def alive():
            interrupts.check()
            if time.monotonic() > deadline:
                raise TimeoutError('Workload timeout')
            if samplers[0].poll() is not None:
                raise RuntimeError('Collector exited early; see collector.log')
            return all(job.poll() is None for job in jobs.values())

        if mode in ('observe', 'auto'):
            decide_online(folder, predictor, switcher, alive, mode, start)
        else:
            while alive():
                switcher.controller.verify(switcher.state)
                time.sleep(0.25)
        for side, job in jobs.items():
            if job.wait(timeout=5):
                raise RuntimeError('Workload failed; see ' + side + '.log')
        switcher.controller.verify(switcher.state)
        completed = dict(mode=mode, start_ns=start, end_ns=time.monotonic_ns(),
                         final=switcher.state, rps=cfg['rps'], cpus=cfg['cpus'])
    (folder / 'completed.json').write_text(json.dumps(completed))


def live(args, predictor):
    from Agent.Model.Switcher.switcher import Switcher
    from Bench.Compile.compilebench_runner.cli import acquire_lock, scheduler_specs
    from Bench.Compile.compilebench_runner.control import BatchScheduler
    from Bench.Compile.compilebench_runner.interrupts import Interrupts
    from Bench.Compile.compilebench_runner.policy import Scheduler
    from Bench.Mixbench.mixbench_runner import collector, configuration

    if os.getuid() == 0:
        raise SystemExit('Use a delegated non-root shell, e.g. wisp')
    root = Path('Agent/Model/results/online').resolve() / f'{time.time_ns()}-{args.mode}'
    root.mkdir(parents=True)
    print('Results:', root, flush=True)
    phases = [configuration.load_config(args.config, rps=rps) for rps in args.rps]
    if predictor is not None:
        check_interval(observation_schema(predictor), args.sample_interval_ms * 10**6)
        for phase in phases:
            check_environment(predictor, phase['cpus'], automatic=args.mode == 'auto')
    obj = collector.SOURCE / 'bench/build/scheduler.bpf.o'
    binary = obj.parent / 'libbpf/wisp-collector'
    if not obj.is_file() or not binary.is_file():
        raise SystemExit('Build Agent/Collector bpf in this VM first')
    with ExitStack() as stack:
        stack.callback(os.close, acquire_lock())
        interrupts = Interrupts()
        interrupts.install()
        stack.callback(interrupts.restore)
        controller = Scheduler()
        if args.mode == 'auto' or args.mode in POLICIES[1:]:
            controller = BatchScheduler(scheduler_specs(phases[0]), root, interrupts,
                                        settle=phases[0].get('scheduler_settle_s', 5),
                                        timeout=phases[0].get('scheduler_timeout_s', 30), inhibit=False)
            stack.callback(controller.close)
            controller.open()
        if args.mode in POLICIES[1:]:
            from types import SimpleNamespace
            state = controller.select(args.mode, root / 'scheduler.log')
            switcher = SimpleNamespace(controller=controller, state=state)
        else:
            switcher = Switcher(controller, root / 'scheduler.log', mapping=args.mapping or MappingConfig())
        for index, cfg in enumerate(phases, 1):
            cfg.update(sample_interval_s=args.sample_interval_ms / 1000,
                       collector=dict(binary=str(binary), bpf_object=str(obj),
                                      authorized=True, runqueue_verified=False))
            print('Phase', index, 'RPS:', cfg['rps'], 'CPUs:', cfg['cpus'], flush=True)
            run_phase(root / f'phase-{index:02d}', cfg, predictor, switcher, interrupts, args.mode)
    final = Scheduler().initial()
    print('Final kernel:', final)
    if final['state'] != 'disabled' or final['ops'] is not None or final['switch_all'] != '0':
        raise RuntimeError('Could not confirm a clean final state')
    (root / 'final-kernel.json').write_text(json.dumps(final))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('replay', 'observe', 'auto', *POLICIES))
    parser.add_argument('--attempt', type=Path)
    parser.add_argument('--model', type=Path, help='Trusted Wisp model directory; required for prediction')
    parser.add_argument('--config', type=Path, default=Path('Bench/Mixbench/mixtest.json'))
    parser.add_argument('--rps', type=int, nargs='+', default=[250])
    parser.add_argument('--mapping', type=Path, help='JSON settings for action scoring models')
    parser.add_argument('--sample-interval-ms', type=int, choices=INTERVALS_MS, default=1000)
    parser.add_argument('--allow-switch', action='store_true', help='Allow real kernel changes')
    args = parser.parse_args()
    if hasattr(os, 'getuid') and os.getuid() == 0:
        parser.error('Run the model and workloads as an ordinary user')
    if (args.mode == 'auto' or args.mode in POLICIES[1:]) and not args.allow_switch:
        parser.error('Changing the kernel scheduler requires --allow-switch')
    if args.mode == 'replay' and not args.attempt:
        parser.error('replay requires --attempt')
    predictor = None
    if args.mode not in POLICIES:
        if not args.model:
            parser.error('Pass --model with a trusted Wisp model directory')
        predictor = PolicyPredictor.load(args.model)
        print('Model:', predictor.model_name, 'task:', predictor.schema.get('task', 'multiclass'),
              'metrics:', len(observation_schema(predictor)['metrics']), flush=True)
    if args.mapping:
        if not hasattr(predictor, 'score_actions'):
            parser.error('--mapping requires a scoring model')
        args.mapping = MappingConfig(**read_json(args.mapping))
    if args.mode == 'replay':
        replay(args.attempt, predictor, args.mapping)
    else:
        live(args, predictor)


if __name__ == '__main__':
    main()
