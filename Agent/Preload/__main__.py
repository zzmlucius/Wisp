"""Run a trusted Wisp policy on the guest without benchmark jobs."""
# Only the dedicated guest performs scheduler actions; the CLI validates inputs first.
import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import subprocess
import tempfile

from Agent import main
from Agent.Model.features import read_json
from Agent.Model.policy import load_frozen
from Tests.Bench.Compile.compilebench_runner.cli import acquire_lock
from Tests.Bench.Compile.compilebench_runner.interrupts import Interrupts
from Tests.Bench.Mixbench.mixbench_runner import collector
from .runtime import run


def cli():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--policy', type=Path, required=True)
    p.add_argument('--binary', type=Path, required=True)
    p.add_argument('--seconds', type=int, default=0)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument('--cold', action='store_true')
    mode.add_argument('--vote', action='store_true', help='启用预加载与前台救援投票')
    mode.add_argument('--rq', action='store_true', help='启用预加载、投票和每秒四次运行队列采样')
    p.add_argument('--allow-switch', action='store_true', required=True)
    args = p.parse_args()
    cfg = read_json(Path('docs/openeuler-sp3-wisp618/mixtest.vm.json'))
    if os.getuid() == 0 or args.seconds < 0 or sorted(os.sched_getaffinity(0)) != cfg['cpus']:
        p.error('需要来宾普通用户、全部 14 个 CPU 和非负时长')
    policy = load_frozen(args.policy)
    main.check_environment(policy.predictor, cfg['cpus'], automatic=True)
    options = main.collector_options(collector.SOURCE / 'bench/build', [policy.predictor])
    folder = Path(tempfile.mkdtemp(prefix='wisp-preload-', dir=Path.home()))
    print('记录目录', folder)
    interrupts = Interrupts()
    with ExitStack() as stack:
        stack.callback(os.close, acquire_lock())
        interrupts.install()
        stack.callback(interrupts.restore)
        # A standalone session starts one supervisor and keeps it until exit.
        subprocess.run(['sudo', '-v'], check=True)
        run(policy, folder, cfg, options, interrupts, args.binary, warm=not args.cold, seconds=args.seconds,
            vote=args.vote or args.rq, runnable_median=args.rq)


if __name__ == '__main__':
    cli()
