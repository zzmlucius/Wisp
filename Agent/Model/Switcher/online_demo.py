'''Online decision loop and short integration experiment for Wisp.'''
import argparse
import csv
import json
import math
import os
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

from Agent.Model.features import POLICIES, Sample, read_json
from Agent.Model.predictor import PolicyPredictor
from Agent.Model.data.records import number, observation


def observation_schema(predictor):
    return predictor.schema.get('observation', predictor.schema)


def replay(path, predictor):
    if path.name not in POLICIES:
        raise ValueError('Choose run-NNN/<policy>, e.g. run-001/default')
    samples, bounds = observation(path, observation_schema(predictor))
    result = predictor.predict_policy(path.name, samples, bounds=bounds)
    print('samples:', len(samples), 'current:', path.name, 'prediction:', result)
    if result['predicted_policy'] is None:
        raise SystemExit('No usable prediction: check the sample interval and missing metrics.')


def rows(folder, predictor, alive):
    # The schema is ready at startup, but the batch summary is only available on exit.
    meta = read_json(folder / 'workload-meta.json')
    schema = observation_schema(predictor)
    if meta['clock'] != 'CLOCK_MONOTONIC' or meta['interval_ns'] != schema['window']['interval_ns']:
        raise ValueError('Collector clock or interval differs from the model')
    columns = {item['name']: item for item in meta['columns']}
    for name, spec in schema['metrics'].items():
        if any(columns[name][key] != spec[key] for key in ('unit', 'scope', 'source')):
            raise ValueError('Incompatible metric: ' + name)
    with (folder / 'workload.csv').open() as data, (folder / 'workload-status.jsonl').open() as status:
        if next(csv.reader([data.readline()])) != ['timestamp_monotonic_ns', 'dt_s', *columns]:
            raise ValueError('Collector header mismatch')
        previous = 0
        deadline = time.monotonic() + 5
        while alive():
            offsets = data.tell(), status.tell()
            line, detail = data.readline(), status.readline()
            if not line.endswith('\n') or not detail.endswith('\n'):
                data.seek(offsets[0])
                status.seek(offsets[1])
                if time.monotonic() > deadline:
                    raise RuntimeError('No complete sample for 5 s; check collector.log')
                time.sleep(0.05)
                continue
            stamp, dt, *values = next(csv.reader([line]))
            stamp, detail = int(stamp), json.loads(detail)
            if stamp != detail['timestamp_monotonic_ns'] or stamp <= previous:
                raise ValueError('Unpaired or unordered Collector records')
            previous = stamp
            yield Sample(stamp, float(dt), dict(zip(columns, map(number, values), strict=True)),
                         dict(zip(columns, detail['indicators'], strict=True)))
            deadline = time.monotonic() + 5


def prediction_error(pred):
    """Validate the model's reply before using it for decisions or logging."""
    if not isinstance(pred, dict) or 'predicted_policy' not in pred:
        return 'expected a dictionary with predicted_policy'
    target = pred['predicted_policy']
    if target is not None:
        if not isinstance(target, str) or target not in POLICIES:
            return 'unknown policy'
        start, end = pred.get('window_start_ns'), pred.get('window_end_ns')
        if type(start) is not int or type(end) is not int or not 0 <= start < end:
            return 'invalid or missing window timestamps'
    if 'reason' in pred and not isinstance(pred['reason'], str):
        return 'invalid reason'
    scores = pred.get('scores', {})
    if not isinstance(scores, dict) or any(
        not isinstance(k, str) or (v is not None and not (
            type(v) in (int, float) and 0 <= v <= 1 and math.isfinite(v)))
        for k, v in scores.items()
    ):
        return 'invalid scores'
    return None


MAX_WINDOW_AGE_NS = 1_500_000_000


class Gate:
    '''Experimental rule: two consecutive fresh windows and 10 seconds of residence.'''
    def __init__(self):
        self.pending = self.last_end = None

    def check(self, prediction, current, since, now):
        return self.evaluate(prediction, current, since, now)[0]

    def evaluate(self, prediction, current, since, now):
        """Return the action and a safe v1 reply, never the raw model dictionary."""
        error = prediction_error(prediction)
        if error:
            self.pending = None
            return 'discard', dict(predicted_policy=None, reason='invalid_prediction: ' + error)
        target = prediction['predicted_policy']
        reply = {'predicted_policy': target}
        for key in ('reason', 'scores'):
            if key in prediction:
                reply[key] = prediction[key]
        if target is None:
            self.pending = None
            return 'no_recommendation', reply
        start, end = prediction['window_start_ns'], prediction['window_end_ns']
        reply.update(window_start_ns=start, window_end_ns=end)
        if (not since <= start < end <= now
                or now - end > MAX_WINDOW_AGE_NS or (self.last_end is not None and end <= self.last_end)):
            self.pending = None
            return 'discard', reply
        if target == current:
            self.pending, self.last_end = None, end
            return 'unchanged', reply
        consecutive = (self.pending == target and self.last_end is not None
                       and 500_000_000 <= end - self.last_end <= MAX_WINDOW_AGE_NS)
        self.pending, self.last_end = target, end
        if not consecutive:
            return 'wait_second', reply
        return ('ready' if now - since >= 10_000_000_000 else 'cooldown'), reply


def decide_online(folder, predictor, switcher, alive, mode, start):
    gate = Gate()
    hits = changes = 0
    switcher.samples.clear()
    window_size = observation_schema(predictor)['window']['samples']
    with (folder / 'decisions.jsonl').open('x') as log:
        for sample in rows(folder, predictor, alive):
            before, old_state = switcher.policy, switcher.state.copy()
            switcher.samples.append(sample)
            since = max(start, switcher.confirmed_ns)
            now = time.monotonic_ns()
            if not since < sample.timestamp_monotonic_ns <= now or now - sample.timestamp_monotonic_ns > MAX_WINDOW_AGE_NS:
                switcher.samples.clear()
                gate = Gate()
                continue
            switcher.controller.verify(switcher.state)
            try:
                # A broken latest window must not replay an older recommendation.
                samples = list(switcher.samples)[-window_size:]
                pred = predictor.predict_policy(before, samples, bounds=(since, now))
            except Exception as exc:
                pred = dict(predicted_policy=None, reason='prediction_error: ' + str(exc))
            after_prediction = time.monotonic_ns()
            action, pred = gate.evaluate(pred, before, since, after_prediction)
            hits += int(action != 'discard' and pred['predicted_policy'] is not None)
            if action == 'ready':
                if mode == 'observe':
                    action = 'would_switch'
                elif alive():
                    action = switcher.apply(pred, expires_ns=pred['window_end_ns'] + MAX_WINDOW_AGE_NS)
                    changes += int(action == 'switched')
                    gate = Gate()
                else:
                    break
            finished = time.monotonic_ns()
            event = dict(sample_ns=sample.timestamp_monotonic_ns, decision_ns=now,
                         current=before, **pred, action=action, after=switcher.policy,
                         before_kernel=old_state, kernel=switcher.controller.snapshot(),
                         predict_ms=(after_prediction-now)/1e6,
                         apply_ms=(finished-after_prediction)/1e6 if action in ('switched', 'fallback') else None)
            print(json.dumps(event), file=log, flush=True)
            print(before, '->', pred['predicted_policy'], action, pred.get('reason', ''), flush=True)
            if action in ('stale', 'fallback', 'invalid_prediction', 'invalid_policy'):
                raise RuntimeError('Stopped after ' + action + '; inspect decisions.jsonl')
    print('recommendations:', hits, 'switches:', changes)
    if not hits:
        raise RuntimeError('No usable prediction in this phase; inspect decisions.jsonl')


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
            switcher = Switcher(controller, root / 'scheduler.log')
        for index, cfg in enumerate(phases, 1):
            cfg.update(sample_interval_s=1, collector=dict(binary=str(binary), bpf_object=str(obj),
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
    if args.mode == 'replay':
        replay(args.attempt, predictor)
    else:
        live(args, predictor)


if __name__ == '__main__':
    main()
