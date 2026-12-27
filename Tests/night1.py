"""First-night pilot and coarse sweeps. Run via Tests/night1.sh on the host."""
import argparse
from contextlib import redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import sys

from . import Finegraintest as fine, stage_report, staged


def plan_for(pilot_only, two_blocks, rebase=False, boundary=False):
    if rebase or boundary:
        stage = 'boundary' if boundary else 'rebase'
        return [(stage, 1), (stage, 2)]
    if pilot_only:
        return [('pilot', 1)]
    return [(stage, block) for block in range(1, 3 if two_blocks else 2)
            for stage in ('pilot', 'coarse')]


def preview(plan):
    attempts = seconds = 0
    print('openEuler 24.03 LTS-SP3 / 6.18.66-wisp618 / CPU 0–13')
    print('先进行一次短测并核验调度器，以下为正式队列')
    for stage, block in plan:
        points = staged.configurations(stage, block)
        staged.preview(stage, block, points)
        attempts += len(points) * 4
        seconds += staged.budget_seconds(len(points))
    print(f'共 {attempts} 次，预算 {seconds // 3600} 小时 {seconds % 3600 // 60} 分 '
          f'{seconds % 60} 秒，另加启动和短测。')


def audit(folders, log, *, index=False):
    text = io.StringIO()
    with redirect_stdout(text):
        result = stage_report.report(folders, write_index=index)
    print(text.getvalue(), end='', flush=True)
    log.write(text.getvalue())
    return result


def run(plan, output, config, auth, log, status):
    completed, coarse = [], []
    for stage, block in [('check', 1), *plan]:
        check = stage == 'check'
        name = f'{stage}-block-{block:02d}'
        folder = output / 'check' if check else output / 'queues' / name
        status.update(current=name, directory=str(folder))
        fine.queue.write_status(output / 'status.json', status)
        args = ['--headless', '--config', str(config), '--stage', 'pilot' if check else stage,
                '--block', str(block)]
        if check:
            args.append('--check-ready')
        code = fine.main(args, output_dir=folder, authorization=auth)
        if code == 130:
            raise KeyboardInterrupt
        if code not in (0, 1):
            raise RuntimeError(f'{name} 执行失败，请查看 {folder}')
        # A latency violation can return 1 even after a complete and clean run.
        state = json.loads((folder / 'status.json').read_text())['status']
        if state not in (('ready',) if check else stage_report.DONE):
            raise RuntimeError(f'{name} 未完整结束，状态为 {state}')
        status['finished'].append(name)
        if check:
            continue
        completed.append(folder)
        if stage == 'coarse':
            coarse.append(folder)
        # Compare anchors across blocks as well as within each block.
        if audit(completed, log, index=stage not in staged.INDEPENDENT and len(completed) == len(plan)):
            return 1
    if len(coarse) >= 2:
        return audit(coarse, log)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description='Wisp 首晚 schbench + sysbench 队列')
    length = parser.add_mutually_exclusive_group()
    length.add_argument('--pilot-only', action='store_true', help='只运行第一段诊断')
    length.add_argument('--two-blocks', action='store_true', help='第一轮后继续反序复测')
    length.add_argument('--rebase', action='store_true', help='独立双时段验证当前容量，不合并首晚或写训练索引')
    length.add_argument('--boundary', action='store_true', help='双时段探索较低并发下的前台达标边界')
    parser.add_argument('--preview', action='store_true', help='仅查看顺序和时长')
    parser.add_argument('--output', type=Path, help='新建的独立结果目录')
    args = parser.parse_args(argv)
    plan = plan_for(args.pilot_only, args.two_blocks, args.rebase, args.boundary)
    preview(plan)
    if args.preview:
        return 0
    if os.getuid() == 0 or os.uname().release != '6.18.66-wisp618':
        parser.error('请在 Wisp 来宾中使用有 cgroup 委派的普通用户')
    config = fine.BENCH / 'Mixbench/mixtest.vm.json'
    if not config.is_file():
        parser.error(f'未找到 {config}')
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')
    output = (args.output or fine.ROOT / 'TestData/overnight' / f'night1-{stamp}').resolve()
    output.mkdir(parents=True)
    print(f'本次结果保存在 {output}', flush=True)
    status = dict(status='starting', started_utc=fine.queue.stamp(), plan=plan, finished=[])
    path = output / 'status.json'
    fine.queue.write_status(path, status)
    try:
        # A single Python parent keeps the same sudo ticket for every block.
        with (output / 'authorization.log').open('x', buffering=1) as auth_log, \
                (output / 'summary.txt').open('x', encoding='utf-8', buffering=1) as log, \
                fine.queue.Authorization(auth_log) as auth:
            status['status'] = 'running'
            code = run(plan, output, config, auth, log, status)
        status['status'] = 'quality_stop' if code else 'completed'
        return code
    except KeyboardInterrupt:
        status['status'] = 'interrupted'
        return 130
    except Exception as exc:
        status.update(status='failed', error=str(exc))
        print(f'首晚队列停止，{exc}', file=sys.stderr)
        return 2
    finally:
        status['finished_utc'] = fine.queue.stamp()
        fine.queue.write_status(path, status)
        print(f"首晚队列 {status['status']}，详情见 {path}", flush=True)


if __name__ == '__main__':
    raise SystemExit(main())
