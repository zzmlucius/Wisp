"""Read-only post-run audit of a frozen three-round Wisp showcase."""
import argparse
import csv
import json
from pathlib import Path
from statistics import median

from Agent.Model.policy import load_frozen
from Agent.Switcher.online import rows as observations
from Tests.competition import plan, recovery, report, response
from Tests.preload.window_candidate import original as original_candidate
from Tests.preload.window_replay import replay


def tail_counts(requests, limit_us, clocks=()):
    """Count completions, not arrivals. Trace pages need not be in time order."""
    if clocks and (len(clocks) != 3 or not 0 < clocks[0] <= clocks[1] <= clocks[2]):
        raise ValueError('动作时钟异常')
    late = [0] * (len(clocks) + 1)
    count = 0
    for stamp, value in requests:
        count += 1
        if value > limit_us:
            late[sum(stamp >= t for t in clocks)] += 1
    if not count:
        raise ValueError('没有请求')
    # The archived native P99 agrees with the nearest-rank estimate, checked in recovery.
    result = dict(requests=count, over_limit=sum(late), allowance=count // 100,
                  headroom=count // 100 - sum(late))
    if clocks:
        result.update(before_request=late[0], loading=late[1], settling=late[2], after_confirm=late[3])
    return result


def verify(root, candidate):
    schedule, rows, stats = report.load(root)
    protocol = original_candidate(candidate)
    original = plan.read(root / 'report.json')
    status = plan.read(root / 'status.json')
    key = plan.identity(schedule)
    if (schedule.get('candidate') != protocol or schedule['rounds'] != 3
            or status['policy_id'] != protocol['policy_id'] or status['plan_id'] != key
            or original['plan_id'] != key or original['protocol_id'] != protocol['id']
            or status['status'] not in ('completed', 'quality_stop') or stats['failed_trials']):
        raise ValueError('必须使用同一份冻结协议和三轮均完成并恢复的实测记录')
    actions = response.analyze(root, schedule, rows)
    windows = recovery.analyze(root, schedule, rows, actions)
    rebuilt = dict(**stats, **report.summarize(rows), response=actions, recovery=windows)
    if any(v != original[k] for k, v in rebuilt.items()):
        raise ValueError('原始证据与归档报告不一致')
    if actions['errors'] or windows['errors'] or actions['boundary'] or actions['no_decisions']:
        raise ValueError('动作或窗口证据不全，请查阅原报告')
    return schedule, rows, rebuilt


def measurements(root, schedule, rows, policy):
    by_key = {(r['block'], r['phase'], r['mode']): r for r in rows}
    records = []
    for block in schedule['blocks']:
        folder = plan.directory(root, block, 'auto')
        events = [json.loads(line) for line in (folder/'decisions.jsonl').read_text().splitlines()]
        meta = plan.read(folder/'trajectory.json')
        ticks = {s.timestamp_monotonic_ns: s for s in observations(folder, policy.predictor, None)}
        # The same action must be reproduced at the same tick, using original epochs and resets.
        list(replay(policy, meta, ticks, events, 5, policy.mapping.confirmations, runtime=True, verify=True))
        periods = response.boundaries(folder, len(block['scenario']))
        for i, (start, end) in enumerate(periods, 1):
            segment = [e for e in events if start <= e['evaluated_ns'] < end]
            actions = [e for e in segment if e['action'] == 'switched']
            for mode in plan.MODES:
                row = by_key[block['id'], i, mode]
                path = plan.directory(root, block, mode) / f'phase-{i:02}' / 'requests.csv'
                times, clocks = {}, ()
                if mode == 'auto':
                    times['switches'] = len(actions)
                    times['lavd_supported'] = sum(bool(e.get('raw', {}).get('scx_lavd')) for e in segment)
                    times['lavd_positive_rescue'] = sum(
                        (e.get('raw', {}).get('scx_lavd') or {}).get('rescue', 0) > 0 for e in segment)
                    if len(actions) == 1:
                        e, = actions
                        clocks = e['action_started_ns'], e['first_observed_ns'], e['confirmed_ns']
                        times.update(target=e['after'], history_s=e.get('history_s'),
                                     request_s=(clocks[0]-start)/1e9, observed_s=(clocks[1]-start)/1e9,
                                     load_s=(clocks[1]-clocks[0])/1e9, confirmed_s=(clocks[2]-start)/1e9)
                with path.open(newline='') as stream:
                    tail = tail_counts((map(int, t) for t in csv.reader(stream)), schedule['latency_limit_us'], clocks)
                p99_ok = row['request_p99_us'] <= schedule['latency_limit_us']
                rps_ok = abs(row['actual_rps']/row['target_rps']-1) <= schedule['rps_tolerance'] + 1e-12
                if p99_ok != (tail['headroom'] >= 0):
                    raise ValueError(f'P99 与逐请求超限数不符 {path}')
                records.append(dict(block=block['id'], phase=i, repeat=block['repeat'],
                                    point=block['scenario'][i-1], mode=mode, passed=row['passed'],
                                    p99_us=row['request_p99_us'], actual_rps=row['actual_rps'],
                                    p99_ok=p99_ok, rps_ok=rps_ok, **tail, **times))
    return records


def render(schedule, summary, records):
    windows = summary['recovery']
    paired = summary['common_default']
    n = paired['paired']
    low, high = windows['native_bounds_pp']['default']
    lines = ['# Wisp 三轮实测复核', '',
             f"策略 `{schedule['policy_id']}`，协议 `{schedule['candidate']['id']}`。",
             f"复核了 {len(schedule['blocks'])*len(plan.MODES)} 场的恢复状态、逐请求数据和动作。"
             f"冻结策略重放与实测的 {summary['switches']} 次动作一致。", '',
             f"五方共同有效 {n}/{summary['planned']} 段。Agent 达标 {paired['auto_pass']}/{n}，"
             f"default 达标 {paired['fixed_pass']}/{n}，差 {paired['delta_pp']:+.2f} 个百分点。"
             f"计入所有计划段，缺测按两个极端赋值的范围为 {low:+.2f} 至 {high:+.2f} 个百分点。", '',
             '## 各负载整段成绩', '',
             '下表按各自有效段计数。不同分母不能直接相减。技术缺测单列。', '',
             '| 负载 | 运行方式 | 达标 / 有效 | 缺测 | P99 超限 | RPS 超限 |',
             '|---|---|---:|---:|---:|---:|']
    for point in 'ABC':
        for mode in plan.MODES:
            group = [r for r in records if r['point'] == point and r['mode'] == mode]
            valid = [r for r in group if r['passed'] is not None]
            lines.append(f"| {point} | {mode} | {sum(r['passed'] for r in valid)}/{len(valid)} | "
                         f"{len(group)-len(valid)} | {sum(not r['p99_ok'] for r in valid)} | "
                         f"{sum(not r['rps_ok'] for r in valid)} |")
    lines += ['', '## 保持期间的模型判断', '',
              '仅统计段内没有切换的 Agent。支持窗口指 LAVD 有原始预测的决策时刻。'
              '救回概率大于零只代表有预测信号，仍需经过风险与切换成本判断。', '']
    for point in 'ABC':
        held = [r for r in records if r['point'] == point and r.get('switches') == 0]
        if held:
            lines.append(f"- {point} 保持 {len(held)} 段。LAVD 有预测 {sum(r['lavd_supported'] for r in held)} 次，"
                         f"其中救回概率大于零 {sum(r['lavd_positive_rescue'] for r in held)} 次。")
    lines += ['', '## 切换期间的慢请求', '',
              '仅拆解段内恰好一次动作的 Agent 记录。以下按完成时刻分组，不能单独证明切换造成延迟。'
              '每段 P99 允许超限数为整段请求数的 1% 向下取整。', '']
    for key in 'ABC':
        single = [r for r in records if r['point'] == key and r.get('switches') == 1]
        if not single:
            continue
        stamps = [median(r[k] for r in single) for k in ('request_s', 'observed_s', 'confirmed_s')]
        times = ' / '.join(f'{v:.2f}' for v in stamps)
        counts = [sum(r[k] for r in single) for k in ('before_request', 'loading', 'settling', 'after_confirm')]
        share = f"{(counts[0]+counts[1])/sum(counts):.1%}" if sum(counts) else "无慢请求"
        lines += [f"### {key} · {len(single)} 段", '',
                  f"段首至发起、首次观测、稳定确认的中位秒数为 {times}。"
                  f"发起至首次观测的配对中位耗时为 {median(r['load_s'] for r in single):.2f} 秒。",
                  f"超限请求共 {sum(counts)} 个。发起前 {counts[0]} 个，发起至首次观测 {counts[1]} 个，"
                  f"首次观测至确认 {counts[2]} 个，确认后 {counts[3]} 个。"
                  f"首次观测目标之前完成的占比为 {share}。", '',
                  '| 组.段 | 目标 | RPS | P99 毫秒 | 超限数 / 允许数 | 首次观测秒 | 整段达标 |',
                  '|---|---|---:|---:|---:|---:|---|']
        for r in single:
            result = {True: '是', False: '否', None: '缺测'}[r['passed']]
            lines.append(f"| {r['block']}.{r['phase']} | {r['target']} | {r['actual_rps']:.2f} | "
                         f"{r['p99_us']/1000:.3f} | {r['over_limit']}/{r['allowance']} | "
                         f"{r['observed_s']:.2f} | {result} |")
        lines.append('')
    lines += ['## 五秒恢复窗口', '',
              '各窗从共同运行开始计时，列名为窗末秒数。计数为同时满足吞吐和延迟约束的次数。'
              '所有窗口只作诊断，保留原生整段结果。', '']
    for key, title in [('all', '全部'), ('dynamic', '变化后')]:
        group = windows[key]
        total = recovery.SPAN * (windows['common'] if key == 'all' else windows['changes'])
        lines.append(f"- {title}，Agent 达标窗合计 {group['auto']['pass_s']}/{total} 秒，"
                     f"default 为 {group['default']['pass_s']}/{total} 秒。")
    lines.append('')
    for point in 'ABC':
        group = [r for r in windows['records'] if r['point'] == point]
        lines += [f"**{point} · {len(group)} 段**", '',
                  '| 方式 | ' + ' | '.join(str(t) for t in range(5, 56, 5)) + ' |',
                  '|---|' + '---:|'*11]
        for mode in plan.MODES:
            counts = [sum(b['passed'] for b in slot)
                      for slot in zip(*(r['arms'][mode]['bins'] for r in group), strict=True)]
            lines.append(f"| {mode} | " + ' | '.join(map(str, counts)) + ' |')
        lines.append('')
    return '\n'.join(lines)


def review(root, candidate, output):
    if output.exists() or any(output.resolve().is_relative_to(p.resolve()) for p in (root, candidate)):
        raise ValueError('请使用归档和候选之外的新目录')
    schedule, rows, summary = verify(root, candidate)
    records = measurements(root, schedule, rows, load_frozen(candidate/'policy'))
    rendered = render(schedule, summary, records)
    output.mkdir(parents=True)
    with (output/'requests_by_phase.csv').open('w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=list(dict.fromkeys(k for r in records for k in r)))
        writer.writeheader()
        writer.writerows(records)
    (output/'review.md').write_text(rendered, encoding='utf-8')
    print(output/'review.md')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('--candidate', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    review(args.archive, args.candidate, args.output)
