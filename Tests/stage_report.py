"""Audit completed staged queues. Run as python3 -m Tests.stage_report."""
import argparse
from collections import Counter, defaultdict
import csv
from pathlib import Path
from statistics import median

from Agent.Model.data.records import observation
from Agent.Model.features import POLICIES, UnusableWindow, read_json, window_vector
from Agent.Model.pairwise.prepare_pairwise import SUMMARY_FIELDS, batch_configuration, read_attempts
from Agent.Model.pairwise.rules import BACK_MARGIN
from Agent.Model.predictor import PolicyPredictor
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
                or (not back and cfg['front']['locking'] != (plan['stage'] != 'transfer'))):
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


def select_focus(blocks):
    """Select at most one centre per thread pair from replicated coarse runs."""
    ranked = []
    for key in set.intersection(*(set(block) for block in blocks)):
        groups = [block[key] for block in blocks]
        if len({g['default']['config_id'] for g in groups}) != 1:
            raise ValueError(f'{key}: 时段间的有效配置不同')
        passed = [frozenset(p for p, r in g.items() if r['strict_front_met']) for g in groups]
        split = sum(0 < len(s) < len(POLICIES) for s in passed)
        changed = len(set(passed)) > 1
        gaps = []
        for g, policies in zip(groups, passed):
            eps = [g[p]['back_events_s'] for p in policies]
            if len(eps) >= 2 and min(eps) > 0:
                gaps.append(max(eps) / min(eps) - 1)
        gap = median(gaps) if gaps else 0
        if split or changed or gap >= BACK_MARGIN:
            ranked.append((-split, -int(changed), -gap, key))
    centres = {}
    for *_, key in sorted(ranked):
        centres.setdefault(key[:2], '/'.join(map(str, key)))
    return list(centres.values())[:staged.MAX_FOCUS]


def replay(root, groups, model, current):
    """Use only the source run's first usable window. Missing decisions hold."""
    schema = model.schema.get('observation', model.schema)
    stats, gains = Counter(), []
    for group in groups.values():
        src = group[current]
        try:
            samples, bounds = observation(root / src['run_id'], schema)
            _, first = window_vector(current, samples, schema, bounds=bounds,
                                     first=True, skip_unusable=True)
            action = model.predict_policy(current, samples, bounds=first)['predicted_policy']
        except (FileNotFoundError, UnusableWindow):
            action = None
        dst = group[action or current]
        before, after = src['strict_front_met'], dst['strict_front_met']
        stats.update(passed=int(after), no_prediction=int(action is None),
                     changed=int(action is not None and action != current),
                     at_risk=int(before), harm=int(before and not after),
                     recoverable=int(not before and any(r['strict_front_met'] for r in group.values())),
                     rescued=int(not before and after))
        if before and after and src['back_events_s'] > 0:
            gains.append(float(dst['back_events_s'] / src['back_events_s'] - 1))
    progress = f'{median(gains):+.1%}' if gains else 'n/a'
    print(f"  {current} 起步，静态回放达标 {stats['passed']}/{len(groups)}，"
          f"救回 {stats['rescued']}/{stats['recoverable']}，损害 {stats['harm']}/{stats['at_risk']}，"
          f"建议切换 {stats['changed']}，无预测 {stats['no_prediction']}，"
          f"共同达标时后台变化中位数 {progress}（{len(gains)} 轮）")
    return stats


def report(folders, write_index=False, models=()):
    root = folders[0].parent
    seen, rows, speeds, blocks = set(), [], [], []
    independent = {}
    print('策略顺序', *POLICIES, '（+ 达标，- 未达标，? 缺测）')
    good = True
    for folder in folders:
        plan = read_json(folder / 'group.json')
        key = plan['stage'], plan['block']
        if folder.parent != root or key in seen:
            raise ValueError('请选择同一目录下不同的阶段和时段，重跑时同一时段只选一次')
        seen.add(key)
        if key[0] in staged.INDEPENDENT and models:
            raise ValueError('独立容量验证请用 Tests.development.policy_report 核验双时段后回放')
        block = list(block_rows(folder, plan))
        _, attempts = read_attempts(root, rows=block)
        rows.extend(block)
        print(folder.name, *key)
        anchors, complete, total = summarize(root, attempts)
        for path, model in models:
            print('  模型', path)
            for current in ('default', 'scx_lavd'):
                replay(root, complete, model, current)
        speeds.extend(anchors)
        if len(complete) < 0.7 * total:
            good = False
            print('  暂停扩测，四方可比率低于 70%，先检查技术失败分布')
        if plan['stage'] == 'coarse':
            blocks.append(complete)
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
    if good and len(blocks) >= 2 and len(blocks) == len(seen):
        focus = select_focus(blocks)
        print('建议细测 --focus ' + ' '.join(focus) if focus else '没有优先细测点')
    if write_index:
        if any(stage in ('holdout', 'transfer') for stage, _ in seen):
            raise ValueError('盲测结果不能写入训练索引')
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
    parser.add_argument('--model', type=Path, action='append', default=[],
                        help='用可信的本地模型做首窗回放，可重复指定')
    args = parser.parse_args()
    try:
        models = [(path, PolicyPredictor.load(path)) for path in args.model]
        return report([q.resolve() for q in args.queues], args.write_index, models)
    except (ValueError, KeyError, OSError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    raise SystemExit(main())
