'''Wisp standalone runner. No benchmark jobs; load the model just once.'''
import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import subprocess
import tempfile
import time

from Agent.Model.features import read_json, write_json
from Agent.Model.pairwise.rules import CGROUP_METRICS
from Agent.Model.predictor import PolicyPredictor
from Agent.Model.Switcher.online_demo import decide_online, observation_schema


def check_model(predictor):
    obs = observation_schema(predictor)
    missing = CGROUP_METRICS.intersection(obs['metrics'])
    if missing:
        raise ValueError(f'This agent has no foreground/background cgroups: {sorted(missing)}')
    window = obs['window']
    if window['interval_ns'] != 10**9 or window['samples'] != 5:
        raise ValueError('Expected five 1-second samples')


def monitor(args, predictor, out, switcher, collector, interrupts, cfg):
    jobs = []
    try:
        collector.start(jobs, cfg, out, {}, interrupts)
        meta = read_json(out / 'workload-meta.json')
        if meta['probes']['scheduler'] != 'attached':
            raise RuntimeError('Missing scheduler probe; see collector.log')
        start = time.monotonic_ns()

        def alive():
            interrupts.check()
            if jobs[0].poll() is not None:
                raise RuntimeError('Collector exited early; see collector.log')
            return not args.seconds or time.monotonic_ns() - start < args.seconds * 10**9

        decide_online(out, predictor, switcher, alive, args.mode, start)
    finally:
        if jobs:
            with interrupts.defer():
                code = collector.stop(jobs[0])
            if code and not interrupts.requested:
                raise RuntimeError(f'Collector exit {code}; see {out}/collector.log')


def run(args, predictor, source):
    from Agent.Model.Switcher.switcher import Switcher
    from Bench.Compile.compilebench_runner.cli import acquire_lock, scheduler_specs
    from Bench.Compile.compilebench_runner.control import BatchScheduler
    from Bench.Compile.compilebench_runner.interrupts import Interrupts
    from Bench.Compile.compilebench_runner.policy import Scheduler
    from Bench.Mixbench.mixbench_runner import collector

    check_model(predictor)
    build = collector.SOURCE / 'bench/build'
    binary, obj = build / 'libbpf/wisp-collector', build / 'scheduler.bpf.o'
    if not os.access(binary, os.X_OK) or not obj.is_file():
        raise RuntimeError('Build first: make -C Agent/Collector bpf')
    cpus = sorted(os.sched_getaffinity(0))
    cfg = dict(cpus=cpus, sample_interval_s=1, collector=dict(
        binary=str(binary), bpf_object=str(obj), authorized=True))
    out = Path(tempfile.mkdtemp(prefix=f'wisp-{source}-{args.mode}-', dir=Path.home()))
    print('Results:', out, flush=True)
    interrupts = Interrupts()
    with ExitStack() as outer:
        outer.callback(os.close, acquire_lock())
        interrupts.install()
        outer.callback(interrupts.restore)
        reader = Scheduler()
        initial = reader.initial()
        if initial['state'] != 'disabled' or initial['ops'] is not None or initial['switch_all'] != '0':
            raise RuntimeError('Start from default; will not stop an external scheduler')
        write_json(out / 'run.json', dict(source=source, mode=args.mode, cpus=cpus,
                   seconds=args.seconds, initial=initial, model=predictor.model_name,
                   model_dir=str(args.model) if args.model else None))
        try:
            with ExitStack() as stack:
                controller = reader
                if args.mode == 'auto':
                    conf = read_json(args.config)
                    controller = BatchScheduler(scheduler_specs(conf), out, interrupts,
                        timeout=conf.get('scheduler_timeout_s', 30),
                        settle=conf.get('scheduler_settle_s', 5), inhibit=False)
                    stack.callback(controller.close)
                    controller.open()
                else:
                    subprocess.run(['sudo', '-v'], check=True)
                switcher = Switcher(controller, out / 'scheduler.log')
                monitor(args, predictor, out, switcher, collector, interrupts, cfg)
        except KeyboardInterrupt:
            print('Stop requested.', flush=True)
        finally:
            final = reader.snapshot()
            write_json(out / 'final-kernel.json', final)
            print('Final kernel:', final, flush=True)
            if final['state'] != 'disabled' or final['ops'] is not None or final['switch_all'] != '0':
                raise RuntimeError('Default state NOT confirmed. Check kernel state before retrying.')
            if args.mode == 'observe' and final != initial:
                raise RuntimeError('Kernel state changed during observe')


def main(mock=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['observe', 'auto'])
    parser.add_argument('--seconds', type=int, default=0,
                        help='Positive test duration' if mock is not None else '0: until Ctrl+C')
    parser.add_argument('--config', type=Path, help='Trusted scheduler JSON for auto only')
    parser.add_argument('--allow-switch', action='store_true', help='Allow real kernel changes')
    if mock is None:
        parser.add_argument('--model', type=Path, required=True, help='Trusted Wisp model directory')
    else:
        parser.set_defaults(model=None)
    args = parser.parse_args()
    if args.seconds < 0 or (mock is not None and not args.seconds):
        parser.error('Use positive --seconds for mock; real model also accepts 0')
    if args.mode == 'auto' and not (args.allow_switch and args.config):
        parser.error('auto needs --config and --allow-switch (real scheduler changes)')
    if args.mode == 'observe' and args.allow_switch:
        parser.error('observe cannot switch')
    if os.getuid() == 0:
        parser.error('Run as wisp, not sudo python')
    source = 'mock' if mock is not None else 'real'
    print('Source:', source, 'Mode:', args.mode, flush=True)
    predictor = mock if mock is not None else PolicyPredictor.load(args.model)
    run(args, predictor, source)


if __name__ == '__main__':
    main()
