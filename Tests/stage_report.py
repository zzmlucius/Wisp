"""Audit completed staged queues. Run as python3 -m Tests.stage_report."""
# Require complete scheduler rosters and comparable control speeds before accepting training evidence.
import argparse
from collections import Counter, defaultdict
import csv
from pathlib import Path
from statistics import median

from Agent.Model.features import POLICIES, read_json
from Agent.Model.pairwise.prepare_pairwise import SUMMARY_FIELDS, batch_configuration, read_attempts
from . import staged


DONE = ('completed', 'completed_with_invalid_results')


def block_rows(folder, plan):
    """Rebuild archive-relative paths even if the VM results have been moved."""
    status = read_json(folder / 'status.json')
    if status['status'] not in DONE or plan['rounds_per_batch'] != 1:
        raise ValueError(f'{folder}: 需要一个已完成的单轮时段')
    points = staged.configurations(plan['stage'], plan['block'], plan['focus'])
    paths = set()
    for job, point in zip(status['jobs'], points, strict=True):
        if job['status'] not in DONE:
            raise ValueError(f'{folder}: 未完成的批次')
        result, = job['result_directories']
        batch = folder / 'results' / Path(result).name
        cfg, _, scores = batch_configuration(batch)
        back = cfg['case'] == 'back'
        if (batch in paths or set(scores) != {(1, p) for p in POLICIES}
                or cfg['case'] != ('back' if point[0] is None else 'mixed')
                or (None if back else cfg['front']['worker_threads'], cfg['back']['threads'], cfg['rps']) != point
                or (not back and not cfg['front']['locking'])):
            raise ValueError(f'{batch}: 批次与计划不符')
        paths.add(batch)
        prefix = batch.relative_to(folder.parent)
        for (_, policy), score in scores.items():
            path = prefix / 'run-001' / policy
            attempt = read_json(folder.parent / path / 'attempt.json')
            sample = path / 'finegrain-workload.csv'
            yield dict(case=cfg['case'], run_id=str(path), scheduler=policy, round=1,
                       target_rps=cfg['rps'], **{k: score[v] for k, v in SUMMARY_FIELDS.items()},
                       valid=score['valid'], technical_valid=str(attempt['technical_valid']),
                       error=score['error'], front_workers=point[0], back_threads=point[1],
                       cpu_range=','.join(map(str, cfg['cpus'])),
                       latency_limit_us=None if back else cfg['latency_limit_us'],
                       rps_tolerance=None if back else cfg['rps_tolerance'],
                       config_path=str(prefix / 'mixtest.json'), summary_path=str(prefix / 'summary.csv'),
                       workload_path=str(sample) if (folder.parent / sample).is_file() else '')


def control_speed(root, row):
    if not row['technical_valid'] or not row['back_events_s']:
        return None
    att = read_json(root / row['run_id'] / 'attempt.json')
    child = (att.get('execution') or {}).get('children', {}).get('back') or {}
    cpu = (child.get('resources') or {}).get('cpu_time_s')
    events = (att.get('back_native') or {}).get('total_events')
    return events / cpu if cpu and cpu > 0 and events else None


def rebase_controls(root, attempts, block_count):
    """Compare default to itself, independently of the four-policy median."""
    controls = []
    for r in attempts.values():
        if r['case'] != 'back' or r['scheduler'] != 'default':
            continue
        speed = control_speed(root, r)
        if speed:
            controls.append(dict(config_id=r['config_id'], run_id=r['run_id'],
                                 events_per_cpu_s=speed, events_s=float(r['back_events_s'])))
    stable = (len(controls) == 2 * block_count and len({c['config_id'] for c in controls}) == 1
              and all(max(c[k] for c in controls) <= 1.10 * min(c[k] for c in controls)
                      for k in ('events_per_cpu_s', 'events_s')))
    return dict(controls=controls, stable=stable)


def summarize(root, attempts):
    anchors, mixed, missing = defaultdict(list), defaultdict(dict), Counter()
    for row in attempts.values():
        if row['case'] == 'back':
            values = anchors[row['batch_id']]
            speed = control_speed(root, row)
            if speed:
                values.append(speed)
        else:
            key = row['front_workers'], row['back_threads'], int(row['target_rps'])
            mixed[key][row['scheduler']] = row
            if row['strict_front_met'] is None:
                missing[row['scheduler']] += 1
    speeds = [median(values) if len(values) == 4 else None for values in anchors.values()]
    complete = {key: group for key, group in mixed.items()
                if all(r['strict_front_met'] is not None for r in group.values())}
    print('  纯后台 events/CPU秒', [round(v, 1) if v else None for v in speeds])
    print(f'  四方可比 {len(complete)}/{len(mixed)}，缺测', dict(missing))
    print('  在可比轮次中各自严格达标次数',
          {p: sum(group[p]['strict_front_met'] for group in complete.values()) for p in POLICIES})
    for key, group in sorted(mixed.items()):
        print('  ', '/'.join(map(str, key)), ''.join(
            {None: '?', True: '+', False: '-'}[group[p]['strict_front_met']] for p in POLICIES))
    return speeds, complete, len(mixed)


def report(folders, write_index=False):
    root = folders[0].parent
    seen, rows, speeds = set(), [], []
    independent = {}
    print('策略顺序', *POLICIES, '（+ 达标，- 未达标，? 缺测）')
    good = True
    for folder in folders:
        plan = read_json(folder / 'group.json')
        key = plan['stage'], plan['block']
        if folder.parent != root or key in seen:
            raise ValueError('请选择同一目录下不同的阶段和时段，重跑时同一时段只选一次')
        seen.add(key)
        block = list(block_rows(folder, plan))
        _, attempts = read_attempts(root, rows=block)
        rows.extend(block)
        print(folder.name, *key)
        anchors, complete, total = summarize(root, attempts)
        speeds.extend(anchors)
        if len(complete) < 0.7 * total:
            good = False
            print('  暂停扩测，四方可比率低于 70%，先检查技术失败分布')
        if plan['stage'] in staged.INDEPENDENT:
            independent.update(attempts)
    if not all(speeds) or max(speeds) / min(speeds) > 1.10:
        good = False
        print('暂停扩测，纯后台对照缺失或相差超过 10%，请分时段排查')
    if any(stage in staged.INDEPENDENT for stage, _ in seen):
        if write_index or len({stage for stage, _ in seen}) != 1:
            raise ValueError('独立容量验证不能跨阶段合并或写入训练索引')
        check = rebase_controls(root, independent, len(seen))
        print('14 线程 default 纯后台 events/s', [round(c['events_s'], 1) for c in check['controls']])
        if not check['stable']:
            good = False
            print('暂停扩测，default 对照缺失、配置改变或速度相差超过 10%')
    if write_index:
        with (root / 'round-results.csv').open('x', encoding='utf-8', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        print('已写入', root / 'round-results.csv')
    return 0 if good else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('queues', type=Path, nargs='+', help='本次纳入的完整队列目录')
    parser.add_argument('--write-index', action='store_true', help='在共同父目录新建训练用 round-results.csv')
    args = parser.parse_args()
    try:
        return report([q.resolve() for q in args.queues], args.write_index)
    except (ValueError, KeyError, OSError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    raise SystemExit(main())
