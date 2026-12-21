"""Use python -m Tests.competition from the repository root."""
import argparse
import json
from pathlib import Path
import sys

from . import plan, report


def report_status(summary):
    response = summary.get('response', {})
    return int(summary['common'] < summary['planned'] or bool(response.get('errors'))
               or bool(response.get('no_decisions')))


def main(argv=None):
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
        if action != 'plan':
            cmd.add_argument('--output', type=Path, required=True, help='新建结果目录')
        if action == 'demo':
            cmd.add_argument('--missing', action='store_true', help='模拟一个阶段缺测')
        if action == 'run':
            cmd.add_argument('--config', type=Path, default=Path('Bench/Mixbench/mixtest.vm.json'))
            policy = cmd.add_mutually_exclusive_group(required=True)
            policy.add_argument('--model', type=Path, help='受信的全机模型目录')
            policy.add_argument('--mock', action='store_true', help='用脚本建议联调真实 SCX，不加载模型')
            cmd.add_argument('--mapping', type=Path)
            cmd.add_argument('--sample-interval-ms', type=int, choices=(250, 500, 1000),
                             help='冻结的 Agent 原始采样间隔，短于 1 秒时要求压力模型')
            cmd.add_argument('--allow-switch', action='store_true', required=True,
                             help='允许实际切换来宾调度器')
    commands.add_parser('report', help='重新分析已有记录').add_argument('directory', type=Path)
    args = parser.parse_args(argv)
    if args.command == 'report':
        summary = report.generate(args.directory)
        return report_status(summary)
    try:
        schedule = plan.build(args.profile, args.rounds, args.seed, args.points)
    except ValueError as exc:
        parser.error(str(exc))
    if args.command == 'plan':
        runs = len(schedule['blocks']) * len(plan.MODES)
        phases = sum(len(b['rates']) for b in schedule['blocks']) * len(plan.MODES)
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
    try:
        run(schedule, root, args)
    finally:
        if (root / 'plan.json').is_file():
            summary = report.generate(root)
    return report_status(summary)


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
