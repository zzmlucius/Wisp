"""Use python -m Tests.competition from the repository root."""
import argparse
import json
from pathlib import Path
import sys

from . import plan, report


def report_status(summary):
    response = summary.get('response', {})
    return int(summary['common'] < summary['planned'] or bool(response.get('errors'))
               or bool(response.get('no_decisions'))
               or bool(summary.get('recovery', {}).get('errors')))


def main(argv=None, *, authorization=None):
    parser = argparse.ArgumentParser(description='Wisp 自动对照实验和离线分析')
    commands = parser.add_subparsers(dest='command', required=True)
    actions = [('plan', '预览测试顺序'), ('demo', '生成模拟记录并分析')]
    if Path(__file__).with_name('live.py').is_file():
        actions.append(('run', '在 openEuler Wisp 来宾执行真实对照'))
    for action, help_text in actions:
        cmd = commands.add_parser(action, help=help_text)
        cmd.add_argument('--profile', choices=plan.PROFILES, default='smoke' if action == 'run' else 'full')
        cmd.add_argument('--rounds', type=int)
        cmd.add_argument('--seed', type=int, default=618)
        cmd.add_argument('--points', nargs=2, metavar=('A', 'B'), help='showcase 前台/后台/RPS 两个负载点')
        if action == 'plan':
            selected_policy = cmd.add_mutually_exclusive_group()
            selected_policy.add_argument('--candidate', type=Path, help='预览冻结的候选对照')
            selected_policy.add_argument('--calibrated', type=Path, help='使用已完成的标定归档预览闭环对照')
        if action != 'plan':
            cmd.add_argument('--output', type=Path, required=True, help='新建结果目录')
        if action == 'demo':
            cmd.add_argument('--missing', action='store_true', help='模拟一个阶段缺测')
        if action == 'run':
            cmd.add_argument('--config', type=Path, default=Path('Tests/Bench/Mixbench/mixtest.vm.json'))
            policy = cmd.add_mutually_exclusive_group(required=True)
            policy.add_argument('--model', type=Path, help='受信的全机模型目录')
            policy.add_argument('--calibrated', type=Path, help='使用已完成的标定归档和候选快照')
            policy.add_argument('--candidate', type=Path, help='运行冻结的候选对照')
            policy.add_argument('--mock', action='store_true', help='用脚本建议联调真实 SCX，不加载模型')
            cmd.add_argument('--mapping', type=Path)
            cmd.add_argument('--sample-interval-ms', type=int, choices=(250, 500, 1000),
                             help='冻结的 Agent 原始采样间隔，短于 1 秒时要求压力模型')
            cmd.add_argument('--allow-switch', action='store_true', required=True,
                             help='允许实际切换来宾调度器')
    review = commands.add_parser('report', help='重新分析已有记录')
    review.add_argument('directory', type=Path)
    review.add_argument('--candidate', type=Path, help='核对本地冻结协议')
    args = parser.parse_args(argv)
    if args.command == 'report':
        if args.candidate:
            from . import contract
            if contract.selected(args.candidate) != plan.read(args.directory / 'plan.json').get('candidate'):
                parser.error('取回的归档与本地候选不同')
        summary = report.generate(args.directory)
        return report_status(summary)
    try:
        binding = None
        if getattr(args, 'calibrated', None):
            if (args.profile != 'showcase' or args.points is not None
                    or getattr(args, 'mapping', None) or getattr(args, 'sample_interval_ms', None)):
                parser.error('标定归档仅用于 showcase，禁止覆盖负载点、间隔或映射')
            from .selection import selected
            binding = selected(args.calibrated)
            args.points = binding['points']
            args.model = args.calibrated / 'policy'
        if getattr(args, 'candidate', None):
            from . import contract
            if (args.profile != 'showcase' or args.points or args.seed != 618
                    or getattr(args, 'mapping', None) or getattr(args, 'sample_interval_ms', None)):
                parser.error('候选只允许冻结的 showcase 协议和参数')
            binding = contract.selected(args.candidate)
            schedule = contract.bind(binding, 1 if args.rounds is None else args.rounds)
            args.model = args.candidate / 'policy'
        else:
            schedule = plan.build(args.profile, args.rounds, args.seed, args.points)
            if binding:
                schedule['calibration'] = binding
    except (OSError, KeyError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    if args.command == 'plan':
        runs = len(schedule['blocks']) * len(plan.MODES)
        phases = sum(len(b['rates']) for b in schedule['blocks']) * len(plan.MODES)
        if binding:
            if 'candidate' in schedule:
                print('冻结协议', binding['id'])
            print('闭环候选快照', binding['policy_id'])
            print('负载点', *binding['points'], '，采集间隔', binding['sample_interval_ms'], 'ms')
            print(f"{schedule['rounds']} 轮，{runs} 场，预计 {phases + runs / 2:g} 分钟，另计初始化、切换和恢复。")
            for block in schedule['blocks']:
                print(plan.scenario_names(binding['points'])[block['scenario']], *block['order'])
            return 0
        # A preview never imports the guest adapter or reads local configuration.
        print(json.dumps(dict(**schedule, runs=runs, phases=phases,
                              estimated_minutes_at_60s_plus_30s_cooldown=phases + runs / 2), indent=2))
        return 0
    root = args.output.resolve()
    if root.exists():
        parser.error(f'结果目录已存在，请换一个新目录 {root}')
    if args.command == 'demo':
        plan.demo(schedule, root, missing=args.missing)
        report.generate(root)
        return 0
    if sys.platform != 'linux':
        parser.error('实测需要 openEuler，其他系统可运行 plan、demo 和 report')
    from .live import run
    args.authorization = authorization
    status = 'failed'
    try:
        run(schedule, root, args)
        status = 'quality_stop'
    except KeyboardInterrupt:
        status = 'interrupted'
        raise
    finally:
        if (root / 'plan.json').is_file():
            try:
                summary = report.generate(root)
                if status == 'quality_stop' and not report_status(summary):
                    status = 'completed'
            finally:
                plan.save(root / 'status.json', dict(status=status, policy_id=schedule.get('policy_id'),
                                                    plan_id=plan.identity(schedule)))
    return report_status(summary)


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
