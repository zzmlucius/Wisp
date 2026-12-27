"""Standalone openEuler four-scheduler Agent. No workload generator or training data."""
# Validate the frozen policy and its binaries before granting the runtime scheduler authority.
import argparse
from contextlib import ExitStack
from dataclasses import asdict, replace
import os
from pathlib import Path
import subprocess
import tempfile

from Agent import main
from Agent.Model.features import read_json, write_json
from Agent.Model.policy import check_model, identity
from Agent.Model.sampling import INTERVALS_MS
from Tests.Bench.Compile.compilebench_runner.policy import Scheduler
from Tests.Bench.Compile.compilebench_runner.cli import acquire_lock
from Tests.Bench.Compile.compilebench_runner.interrupts import Interrupts
from Tests.Bench.Mixbench.mixbench_runner import collector
from Agent.Preload.four.controller import binaries
from . import runtime
from Agent.Model.four import CONFIG, FROZEN, ROOT, load


def configure(args):
    """Keep the original policy and its deployment hashes immutable."""
    base = load(args.policy)
    if not getattr(base.predictor, 'cost_profiles', None):
        raise ValueError('独立运行需要完成三组成本标定的 four.json，不能直接使用开发快照')
    if base.mapping.confirmations != 2:
        raise ValueError('前台救援投票要求两窗确认')
    overrides = {name: getattr(args, name) for name in ('residence_s', 'alpha', 'min_gain')
                 if getattr(args, name) is not None}
    interval = args.sample_interval_ms if args.sample_interval_ms is not None else base.interval_ms
    check_model(base.predictor, interval)
    policy = replace(base, mapping=replace(base.mapping, **overrides), interval_ms=interval)
    settings = dict(policy_id=base.policy_id, mapping=asdict(policy.mapping),
                    sample_interval_ms=interval, runnable_median=interval == 1000)
    changed = (interval, policy.mapping) != (base.interval_ms, base.mapping)
    return policy, dict(**settings, customized=changed, runtime_id=identity(settings))


def run(args, policy, paths, settings):
    config = read_json(CONFIG)
    cpus = sorted(os.sched_getaffinity(0))
    if os.getuid() == 0 or cpus != config['cpus']:
        raise ValueError('需要来宾普通用户和全部 14 个 CPU')
    main.check_environment(policy.predictor, cpus, automatic=True)
    options = main.collector_options(collector.SOURCE / 'bench/build', [policy.predictor])
    folder = Path(tempfile.mkdtemp(prefix='wisp-four-', dir=Path.home()))
    print('记录目录', folder, flush=True)
    interrupts = Interrupts()
    with ExitStack() as stack:
        stack.callback(os.close, acquire_lock())
        interrupts.install()
        stack.callback(interrupts.restore)
        controller = Scheduler()
        initial = controller.initial()
        if initial['state'] != 'disabled':
            raise RuntimeError('已有外部调度器，拒绝接管')
        write_json(folder / 'run.json', dict(**settings, initial=initial,
                   preload=(args.bin_dir/'SHA256SUMS').read_text(),
                   schedulers=policy.predictor.schedulers,
                   cost_sources=read_json(args.policy)['cost_sources']))
        subprocess.run(['sudo', '-v'], check=True)
        try:
            runtime.run(policy, folder, config, options, interrupts, paths, seconds=args.seconds)
        except KeyboardInterrupt:
            print('正在退出')
        finally:
            state = controller.snapshot()
            write_json(folder / 'final-kernel.json', state)
            if state['state'] != 'disabled' or state['ops'] is not None or state['switch_all'] != '0':
                raise RuntimeError('未能确认已恢复 default，请检查内核状态')


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--policy', type=Path, default=FROZEN)
    parser.add_argument('--bin-dir', type=Path, default=ROOT / 'bench/preload/four')
    parser.add_argument('--seconds', type=int, default=0, help='0 表示一直运行到 Ctrl+C')
    parser.add_argument('--sample-interval-ms', type=int, choices=INTERVALS_MS, help='原始采集周期，决策仍为每秒一次')
    parser.add_argument('--residence-s', type=float, help='切换确认后的最短驻留秒数')
    parser.add_argument('--alpha', type=float, help='指数移动平均系数，范围 (0, 1]')
    parser.add_argument('--min-gain', type=float, help='后台净收益下限，如 0.05')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--inspect', action='store_true', help='仅离线核对策略和参数，无需编译')
    mode.add_argument('--check', action='store_true', help='仅离线校验制品，不启动采集或调度器')
    mode.add_argument('--allow-switch', action='store_true')
    args = parser.parse_args()
    args.mode = 'auto'
    if args.seconds < 0:
        parser.error('时长必须非负')
    try:
        policy, settings = configure(args)
        if not args.inspect:
            paths = binaries(args.bin_dir, policy.predictor.schedulers)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        parser.error(str(exc))
    print('策略', policy.policy_id, '自定义参数' if settings['customized'] else '快照参数',
          '采集', policy.interval_ms, 'ms，最短驻留', policy.mapping.residence_s,
          's，EMA', policy.mapping.alpha, '最低收益', policy.mapping.min_gain)
    if args.inspect:
        return
    print('12 个方向，预加载', *paths, flush=True)
    if args.allow_switch:
        run(args, policy, paths, settings)


if __name__ == '__main__':
    cli()
