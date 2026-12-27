'''Wisp standalone runner. No benchmark jobs; load the model just once.'''
# The collector, predictor and controller share one lifetime so cleanup covers every exit path.
import argparse
from contextlib import ExitStack
from dataclasses import asdict
import os
from pathlib import Path
import subprocess
import tempfile
import time

from Agent.Model.features import read_json, write_json
from Agent.Model.policy import check_model, load_runtime
from Agent.Model.predictor import PolicyPredictor
from Agent.Model.sampling import INTERVALS_MS
from Agent.Switcher.mapping import MappingConfig
from Agent.Switcher.online import check_environment, decide_online, fixed_observer, observation_schema


def collector_options(build, models):
    # Pressure-only models need /proc counters, not the scheduler latency probe.
    probe = any(spec["source"] == "SCHED" for model in models
                for spec in observation_schema(model)["metrics"].values())
    core, bpf = (build / mode / "wisp-collector" for mode in ("core", "libbpf"))
    if not probe:
        binary = core if os.access(core, os.X_OK) else bpf
        if not os.access(binary, os.X_OK):
            raise RuntimeError("Build first: make -C Agent/Collector")
        return dict(binary=str(binary))
    obj = build / "scheduler.bpf.o"
    if not os.access(bpf, os.X_OK) or not obj.is_file():
        raise RuntimeError("Build first: make -C Agent/Collector bpf")
    return dict(binary=str(bpf), bpf_object=str(obj), authorized=True)


def monitor(args, predictor, out, switcher, collector, interrupts, cfg, *, shadows=(), keep_running=None):
    jobs = []
    try:
        collector.start(jobs, cfg, out, {}, interrupts)
        meta = read_json(out / 'workload-meta.json')
        if "sample_interval_s" in cfg and meta["interval_ns"] != round(cfg["sample_interval_s"] * 1e9):
            raise RuntimeError("Collector did not apply the requested interval")
        if cfg.get('collector', {}).get('bpf_object') and meta['probes']['scheduler'] != 'attached':
            raise RuntimeError('Missing scheduler probe; see collector.log')
        start = time.monotonic_ns()

        def alive():
            interrupts.check()
            if jobs[0].poll() is not None:
                raise RuntimeError('Collector exited early; see collector.log')
            if args.seconds and time.monotonic_ns() - start >= args.seconds * 10**9:
                return False
            return keep_running is None or keep_running()

        decide_online(out, predictor, switcher, alive, args.mode, start, shadows=shadows)
    finally:
        if jobs:
            with interrupts.defer():
                code = collector.stop(jobs[0])
            if code and not interrupts.requested:
                raise RuntimeError(f'Collector exit {code}; see {out}/collector.log')


def run(args, predictor, source, *, mapping, policy_id=None):
    from Agent.Switcher.switcher import Switcher
    from Tests.Bench.Compile.compilebench_runner.cli import acquire_lock, scheduler_specs
    from Tests.Bench.Compile.compilebench_runner.control import BatchScheduler
    from Tests.Bench.Compile.compilebench_runner.interrupts import Interrupts
    from Tests.Bench.Compile.compilebench_runner.policy import Scheduler
    from Tests.Bench.Mixbench.mixbench_runner import collector

    shadows = [PolicyPredictor.load(path) for path in args.shadow_model]
    for model in [predictor, *shadows]:
        check_model(model, args.sample_interval_ms)
    options = collector_options(collector.SOURCE / 'bench/build', [predictor, *shadows])
    cpus = sorted(os.sched_getaffinity(0))
    check_environment(predictor, cpus, automatic=args.mode == 'auto')
    for model in shadows:
        check_environment(model, cpus, automatic=False)
    cfg = dict(cpus=cpus, sample_interval_s=args.sample_interval_ms / 1000, collector=options)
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
                   seconds=args.seconds, initial=initial, model=predictor.model_name, policy_id=policy_id,
                   model_dir=str(args.model) if args.model else None,
                   sample_interval_ms=args.sample_interval_ms, decision_interval_ms=1000,
                   scheduler_probe=bool(options.get("bpf_object")),
                   mapping=asdict(mapping), shadow_dirs=list(map(str, args.shadow_model))))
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
                elif options.get('authorized'):
                    subprocess.run(['sudo', '-v'], check=True)
                switcher = (Switcher(controller, out / 'scheduler.log', mapping=mapping)
                            if args.mode == 'auto' else fixed_observer(reader, 'default', initial, mapping))
                monitor(args, predictor, out, switcher, collector, interrupts, cfg, shadows=shadows)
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
    parser.add_argument('--sample-interval-ms', type=int, choices=INTERVALS_MS,
                        help='Raw Collector interval. Decisions remain on a 1 s clock.')
    parser.add_argument('--mapping', type=Path, help='JSON mapping settings, e.g. residence_s and alpha')
    parser.add_argument('--shadow-model', type=Path, action='append', default=[],
                        help='Trusted model directory for comparison only, repeatable')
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
    if mock is not None:
        mapping = MappingConfig(**read_json(args.mapping)) if args.mapping else MappingConfig()
        args.sample_interval_ms = args.sample_interval_ms or 1000
        run(args, mock, source, mapping=mapping)
    else:
        policy = load_runtime(args.model, args.mapping, args.sample_interval_ms)
        args.sample_interval_ms = policy.interval_ms
        run(args, policy.predictor, source, mapping=policy.mapping, policy_id=policy.policy_id)


if __name__ == '__main__':
    main()
