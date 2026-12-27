'''Online decision loop and short integration experiment for Wisp.'''
# Workload integration and standalone observation reuse the same online decision machinery.
import argparse
import json
import os
import subprocess
import sys
import time
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path

from Agent.Model.features import POLICIES, write_json
from Agent.Model.policy import load_runtime
from Agent.Model.predictor import PolicyPredictor
from Agent.Model.sampling import INTERVALS_MS, check_interval
from Agent.Model.data.records import observation
from Agent.Switcher.mapping import Gate, MappingConfig, select
from Agent.Switcher.online import check_environment, decide_online, fixed_observer, observation_schema, rows
from Agent.Switcher.shadow import phase_report


def replay(path, predictor, mapping=None):
    if path.name not in POLICIES:
        raise ValueError('Choose run-NNN/<policy>, e.g. run-001/default')
    samples, bounds = observation(path, observation_schema(predictor))
    if getattr(predictor, 'policy_id', None) and predictor.model_name == 'dual-pressure':
        from Agent.Model.outcomes.replay import runtime_action
        choice = runtime_action(predictor, mapping, path.name, (samples, bounds))
        print('Static first confirmed action, already resident:', predictor.policy_id, choice)
        return
    if getattr(predictor, 'policy_id', None):
        from Agent.Model.outcomes.replay import Trace, first_action, rolling_windows
        trace = Trace(bounds[0], list(rolling_windows(path.name, samples, observation_schema(predictor), bounds)))
        vectors = [step[0] for step in trace.windows if step]
        estimates = predictor.model.score_many([path.name] * len(vectors), vectors)
        choice = first_action(path.name, trace, estimates, mapping, outside=predictor.model.outside)
        print('Static first confirmed action, already resident:', predictor.policy_id, choice)
        return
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


def run_phase(folder, cfg, predictor, switcher, interrupts, mode, *, shadows=()):
    from Tests.Bench.Compile.compilebench_runner.metrics import BuildCgroup
    from Tests.Bench.Mixbench.mixbench_runner import collector, configuration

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

        if predictor is not None:
            decision_mode = 'auto' if mode == 'auto' else 'observe'
            decide_online(folder, predictor, switcher, alive, decision_mode, start, shadows=shadows)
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
    if predictor is not None and mode != 'auto':
        summary = phase_report(folder, [predictor, *shadows], start)
        write_json(folder / 'shadow.json', summary)
        print('Fixed-policy observations:', summary, flush=True)
    write_json(folder / 'completed.json', completed)


def live(args, predictor, *, shadows=()):
    from Agent.Switcher.switcher import Switcher
    from Tests.Bench.Compile.compilebench_runner.cli import acquire_lock, scheduler_specs
    from Tests.Bench.Compile.compilebench_runner.control import BatchScheduler
    from Tests.Bench.Compile.compilebench_runner.interrupts import Interrupts
    from Tests.Bench.Compile.compilebench_runner.policy import Scheduler
    from Tests.Bench.Mixbench.mixbench_runner import collector, configuration

    if os.getuid() == 0:
        raise SystemExit('Use a delegated non-root shell, e.g. wisp')
    root = Path('TestData/models/online').resolve() / f'{time.time_ns()}-{args.mode}'
    root.mkdir(parents=True)
    print('Results:', root, flush=True)
    phases = [configuration.load_config(args.config, rps=rps) for rps in args.rps]
    mapping = args.mapping or MappingConfig()
    models = [predictor, *shadows] if predictor is not None else []
    for model in models:
        check_interval(observation_schema(model), args.sample_interval_ms * 10**6)
        for phase in phases:
            check_environment(model, phase['cpus'], automatic=args.mode == 'auto')
    write_json(root / 'run.json', dict(mode=args.mode, mapping=asdict(mapping),
               policy_id=getattr(predictor, "policy_id", None),
               sample_interval_ms=args.sample_interval_ms, rps=args.rps,
               models=[dict(name=model.model_name, directory=str(path.resolve()))
                       for model, path in zip(models, [args.model, *args.shadow_model] if models else [],
                                              strict=True)]))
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
            state = controller.select(args.mode, root / 'scheduler.log')
            switcher = fixed_observer(controller, args.mode, state, mapping)
        elif args.mode == 'auto':
            switcher = Switcher(controller, root / 'scheduler.log', mapping=mapping)
        else:
            state = controller.initial()
            if state['state'] != 'disabled' or state['ops'] is not None or state['switch_all'] != '0':
                raise RuntimeError('Expected a clean default policy before observation')
            switcher = fixed_observer(controller, 'default', state, mapping)
        for index, cfg in enumerate(phases, 1):
            cfg.update(sample_interval_s=args.sample_interval_ms / 1000,
                       collector=dict(binary=str(binary), bpf_object=str(obj),
                                      authorized=True, runqueue_verified=False))
            print('Phase', index, 'RPS:', cfg['rps'], 'CPUs:', cfg['cpus'], flush=True)
            run_phase(root / f'phase-{index:02d}', cfg, predictor, switcher, interrupts, args.mode,
                      shadows=shadows)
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
    parser.add_argument('--shadow-model', type=Path, action='append', default=[],
                        help='Also score this trusted model on the same live samples without applying it')
    parser.add_argument('--config', type=Path, default=Path('Tests/Bench/Mixbench/mixtest.json'))
    parser.add_argument('--rps', type=int, nargs='+', default=[250])
    parser.add_argument('--mapping', type=Path, help='JSON settings for action scoring models')
    parser.add_argument('--sample-interval-ms', type=int, choices=INTERVALS_MS)
    parser.add_argument('--allow-switch', action='store_true', help='Allow real kernel changes')
    args = parser.parse_args()
    if hasattr(os, 'getuid') and os.getuid() == 0:
        parser.error('Run the model and workloads as an ordinary user')
    if (args.mode == 'auto' or args.mode in POLICIES[1:]) and not args.allow_switch:
        parser.error('Changing the kernel scheduler requires --allow-switch')
    if args.mode == 'replay' and not args.attempt:
        parser.error('replay requires --attempt')
    if args.shadow_model and (not args.model or args.mode == 'replay'):
        parser.error('--shadow-model requires --model and a live experiment')
    predictor = None
    if args.mode not in POLICIES or args.model:
        if not args.model:
            parser.error('Pass --model with a trusted Wisp model directory')
        policy = load_runtime(args.model, args.mapping, args.sample_interval_ms)
        predictor = policy.predictor
        if args.mapping and not hasattr(predictor, 'score_actions'):
            parser.error('--mapping requires a scoring model')
        args.mapping = policy.mapping if policy.policy_id or args.mapping else None
        args.sample_interval_ms = policy.interval_ms
        print('Model:', predictor.model_name, 'task:', predictor.schema.get('task', 'multiclass'),
              'metrics:', len(observation_schema(predictor)['metrics']), flush=True)
    elif args.mapping:
        parser.error('--mapping requires a scoring model')
    else:
        args.sample_interval_ms = args.sample_interval_ms or 1000
    if args.mode == 'replay':
        replay(args.attempt, predictor, args.mapping)
    else:
        live(args, predictor, shadows=[PolicyPredictor.load(p) for p in args.shadow_model])


if __name__ == '__main__':
    main()
