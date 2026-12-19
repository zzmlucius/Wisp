"""Rebuild a comparison from one directory, without loading a model or Linux APIs."""
import csv
import math
from statistics import median

from .plan import FIXED, MODES, directory, identity, phase_settings, read, save, trajectories

LABELS = {'synthetic': '模拟数据，仅用于验证流程',
          'rehearsal': '虚拟机联调，脚本指定切换，仅验证流程',
          'live': '真实 Agent 实测'}


def number(value):
    return type(value) in (float, int) and math.isfinite(value) and value >= 0


def validate_plan(plan):
    # The recorded permutation is authoritative across Python versions.
    expected = sorted(list(phase_settings(track)) for track in trajectories(plan['profile']))
    size = len(expected)
    if (plan['version'] != 1 or plan['source'] not in LABELS
            or type(plan['rounds']) is not int or plan['rounds'] < 1
            or len(plan['blocks']) != plan['rounds'] * size
            or not number(plan['rps_tolerance']) or plan['rps_tolerance'] >= 1
            or not number(plan['latency_limit_us']) or not plan['latency_limit_us']):
        raise ValueError('计划版本、顺序或前台门槛异常')
    for offset in range(0, len(plan['blocks']), size):
        blocks = plan['blocks'][offset:offset + size]
        if any(('back_threads' in b) != (plan['profile'] == 'return') for b in blocks):
            raise ValueError('后台线程轨迹与配置不符')
        if sorted(list(phase_settings(b)) for b in blocks) != expected:
            raise ValueError('轮次中有重复或缺失的轨迹')
        for i, block in enumerate(blocks, offset + 1):
            if (block['id'] != i or block['repeat'] != offset // size + 1
                    or sorted(block['order']) != sorted(MODES)):
                raise ValueError('组号、轮次或策略列表异常')


def load(root):
    plan = read(root / 'plan.json')
    validate_plan(plan)
    key = identity(plan)
    rows, failures = [], []
    switches = decisions = 0
    for block in plan['blocks']:
        for mode in block['order']:
            path = directory(root, block, mode) / 'result.json'
            trial = read(path) if path.exists() else None
            if trial is not None and (trial['plan_id'], trial['block'], trial['mode']) != (key, block['id'], mode):
                raise ValueError(f'{path} 与计划不匹配')
            completed = trial and trial['status'] == 'completed' and trial['restored'] is True
            problem = ''
            if not completed:
                problem = (trial or {}).get('error') or '结果缺失、未完成或未恢复默认调度器'
                failures.append(dict(block=block['id'], mode=mode, error=problem))
            else:
                if len(trial['phases']) != len(block['rates']):
                    raise ValueError(f'{path} 阶段数量异常')
                n, s = trial['decisions'], trial['switches']
                if (type(n) is not int or type(s) is not int or not 0 <= s <= n
                        or (mode == 'auto') != (n > 0)):
                    raise ValueError(f'{path} 决策或切换次数异常')
                switches += s
                decisions += n
            for i, (rate, threads) in enumerate(phase_settings(block), 1):
                row = dict(block=block['id'], repeat=block['repeat'], phase=i, mode=mode,
                           back_threads=threads if threads is not None else plan.get('back', {}).get('threads'),
                           target_rps=rate, actual_rps=None, request_p99_us=None, back_events_s=None,
                           passed=None, error=problem)
                if completed:
                    p = trial['phases'][i - 1]
                    if (p['phase'], p['target_rps']) != (i, rate):
                        raise ValueError(f'{path} 第 {i} 段顺序或目标 RPS 异常')
                    if threads is not None and p.get('back_threads') != threads:
                        raise ValueError(f'{path} 第 {i} 段后台线程数不符')
                    row['error'] = p['error']
                    if not isinstance(row['error'], str):
                        raise ValueError(f'{path} 第 {i} 段 error 应为字符串')
                    for field in ('actual_rps', 'request_p99_us', 'back_events_s'):
                        if number(p.get(field)):
                            row[field] = p[field]
                        elif not row['error']:
                            row['error'] = f'缺失或非法的 {field}'
                    if not row['error']:
                        row['passed'] = (abs(row['actual_rps'] / rate - 1) <= plan['rps_tolerance'] + 1e-12
                                         and row['request_p99_us'] <= plan['latency_limit_us'])
                rows.append(row)
    return plan, rows, dict(failed_trials=failures, decisions=decisions, switches=switches)


def paired(pairs):
    # Each pair contains the Agent measurement and one fixed-policy measurement.
    n = len(pairs)
    rescued = sum(a['passed'] and not b['passed'] for a, b in pairs)
    harmed = sum(b['passed'] and not a['passed'] for a, b in pairs)
    both = [(a, b) for a, b in pairs if a['passed'] and b['passed']]
    progress = [100 * (a['back_events_s'] / b['back_events_s'] - 1)
                for a, b in both if b['back_events_s'] > 0]
    latency = [100 * (1 - a['request_p99_us'] / b['request_p99_us'])
               for a, b in both if b['request_p99_us'] > 0]
    return dict(paired=n, auto_pass=sum(a['passed'] for a, _ in pairs),
                fixed_pass=sum(b['passed'] for _, b in pairs), rescued=rescued, harmed=harmed,
                delta_pp=100 * (rescued - harmed) / n if n else None, both_pass=len(both),
                progress_n=len(progress), back_gain_pct=median(progress) if progress else None,
                latency_n=len(latency), p99_drop_pct=median(latency) if latency else None)


def summarize(rows):
    groups = {}
    for row in rows:
        group = groups.setdefault((row['block'], row['phase']), {})
        if row['mode'] in group:
            raise ValueError('同一阶段出现重复策略')
        group[row['mode']] = row
    complete = [g for g in groups.values() if all(g[m]['passed'] is not None for m in MODES)]
    passes = {m: sum(g[m]['passed'] for g in complete) for m in MODES}
    best = [m for m in FIXED if passes[m] == max(passes[f] for f in FIXED)] if complete else []
    comparisons = {}
    for mode in FIXED:
        comparisons[mode] = paired([(g['auto'], g[mode]) for g in groups.values()
                                    if g['auto']['passed'] is not None and g[mode]['passed'] is not None])
    return dict(planned=len(groups), common=len(complete), common_pass=passes, best_fixed=best,
                missing={m: sum(g[m]['passed'] is None for g in groups.values()) for m in MODES},
                comparisons=comparisons)


def render(plan, summary):
    def fmt(x, unit='%'):
        return '—' if x is None else f'{x:+.2f}{unit}'

    label = LABELS[plan['source']]
    lines = [f'# Wisp 对照实验 · {label}', '',
             f"配置 `{plan['profile']}`，{plan['rounds']} 轮。各段实际 RPS 在目标 ±{plan['rps_tolerance']:.1%} "
             f"以内且请求 p99 ≤ {plan['latency_limit_us']/1000:g} ms 才计为达标。", '',
             f"共计划 {summary['planned']} 段，五方可比 {summary['common']} 段。"
             f"已完成的 Agent 轨迹记录 {summary['decisions']} 次有效决策，切换 {summary['switches']} 次。", '']
    if plan['source'] != 'synthetic':
        lines += [f"内核 `{plan['kernel']}`，{len(plan['cpus'])} 个 CPU，策略来源 `{plan['model']}`。", '']
    if plan['profile'] == 'smoke':
        lines += ['短测仅验证执行和分析流程。', '']
    if plan['profile'] == 'return':
        lines += ['回切开发轨迹来自首晚已知配置，不能计入盲测。固定 1050 RPS，后台线程在 14 和 4 之间变化。', '']
    if summary['common'] < summary['planned']:
        lines += ['**存在缺测。** 成对比较仅含双方有效的对应阶段，各行分母可能不同。详见 phases.csv。', '']
    lines += ['| 固定策略 | 可比段 | Agent 达标 | 固定达标 | 达标率差 | 救回 / 损害 | 共同达标 | 后台增幅 | p99 降幅 |',
              '|---|---:|---:|---:|---:|---:|---:|---:|---:|']
    for mode, r in summary['comparisons'].items():
        lines.append(f"| {mode} | {r['paired']} | {r['auto_pass']} | {r['fixed_pass']} | "
                     f"{fmt(r['delta_pp'], ' 个百分点')} | {r['rescued']} / {r['harmed']} | {r['both_pass']} | "
                     f"{fmt(r['back_gain_pct'])} | {fmt(r['p99_drop_pct'])} |")
    lines += ['', '增幅与降幅取共同达标阶段相对固定策略的变化中位数，正值表示改善。分母为零时跳过该比率。', '',
              '## 同一批有效阶段的比较', '',
              '| 运行方式 | 五方可比段中的达标数 | 各自缺测数 |', '|---|---:|---:|']
    for m in MODES:
        lines.append(f"| {m} | {summary['common_pass'][m]} | {summary['missing'][m]} |")
    if summary['best_fixed']:
        best = summary['best_fixed']
        delta = 100 * (summary['common_pass']['auto'] - summary['common_pass'][best[0]]) / summary['common']
        lines += ['', f"按全程达标数选出的最佳固定策略为 {'、'.join(best)}。"
                  f"Agent 相对它的达标率差为 {fmt(delta, ' 个百分点')}。"]
    else:
        lines += ['', '没有五方可比的阶段，无法评选最佳固定策略。']
    if summary['failed_trials']:
        lines += ['', f"缺失或异常的整场记录有 {len(summary['failed_trials'])} 场，见 report.json。"]
    if 'response' in summary:
        from .response import render as render_response
        lines += render_response(summary['response'], plan['mapping']['min_gain'])
    lines += ['', '同一轨迹中的阶段有关联。表中差值只描述本次观测，不能据此判断统计显著性。']
    return '\n'.join(lines) + '\n'


def generate(root):
    plan, rows, stats = load(root)
    summary = dict(source=plan['source'], plan_id=identity(plan), **stats, **summarize(rows))
    if plan.get('response_version') == 1:
        from .response import analyze
        summary['response'] = analyze(root, plan, rows)
    with (root / 'phases.csv').open('w', encoding='utf-8', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=['source', *rows[0]])
        writer.writeheader()
        writer.writerows(dict(source=plan['source'], **r) for r in rows)
    save(root / 'report.json', summary)
    (root / 'report.md').write_text(render(plan, summary), encoding='utf-8')
    print('报告', root / 'report.md')
    return summary
