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
    if 'calibration' in plan:
        binding = plan['calibration']
        if (plan['profile'] != 'showcase' or plan['source'] != 'live'
                or not binding['policy_id'] or plan['policy_id'] != binding['policy_id']
                or plan['sample_interval_ms'] != binding['sample_interval_ms']
                or plan['points'] != binding['points']):
            raise ValueError('闭环计划与标定结果不匹配')
    # The recorded permutation is authoritative across Python versions.
    if plan['profile'] == 'showcase' and (not plan.get('points') or plan.get('response_version') != 1):
        raise ValueError('典型场景缺少负载点或闭环时钟版本')
    expected = list(trajectories(plan['profile'], plan.get('points')))
    size = len(expected)
    if (plan['version'] != 1 or plan['source'] not in LABELS
            or type(plan['rounds']) is not int or plan['rounds'] < 1
            or len(plan['blocks']) != plan['rounds'] * size
            or not number(plan['rps_tolerance']) or plan['rps_tolerance'] >= 1
            or not number(plan['latency_limit_us']) or not plan['latency_limit_us']):
        raise ValueError('计划版本、顺序或前台门槛异常')
    for offset in range(0, len(plan['blocks']), size):
        blocks = plan['blocks'][offset:offset + size]
        if any(('back_threads' in b) != (plan['profile'] in ('return', 'showcase')) for b in blocks):
            raise ValueError('后台线程轨迹与配置不符')
        actual = [{k: v for k, v in b.items() if k not in ('id', 'repeat', 'order')} for b in blocks]
        if sorted(map(identity, actual)) != sorted(map(identity, expected)):
            raise ValueError('轮次中有重复或缺失的轨迹')
        for i, block in enumerate(blocks, offset + 1):
            if (block['id'] != i or block['repeat'] != offset // size + 1
                    or sorted(block['order']) != sorted(MODES)):
                raise ValueError('组号、轮次或策略列表异常')


def load(root):
    plan = read(root / 'plan.json')
    validate_plan(plan)
    if 'candidate' in plan:
        from .contract import validate_record
        validate_record(root, plan)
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
            if completed and mode == 'auto' and any(k in plan for k in ('calibration', 'candidate', 'window')):
                try:
                    context = read(path.parent / 'trajectory.json')
                    meta = read(path.parent / 'workload-meta.json')
                    if (context['mode'] != 'auto' or context['policy_id'] != plan['policy_id']
                            or context['mapping'] != plan['mapping']
                            or meta['interval_ns'] != plan['sample_interval_ms'] * 10**6):
                        raise ValueError('实测策略、映射或采集间隔与标定计划不匹配')
                except (OSError, KeyError, TypeError, ValueError) as exc:
                    completed = False
                    problem = f'Agent 轨迹核对失败，{exc}'
            if not completed:
                problem = problem or (trial or {}).get('error') or '结果缺失、未完成或未恢复默认调度器'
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
            for i, (rate, threads, workers) in enumerate(phase_settings(block), 1):
                row = dict(block=block['id'], repeat=block['repeat'], phase=i, mode=mode,
                           scenario=block.get('scenario'), front_workers=workers or plan.get('front', {}).get('worker_threads'),
                           back_threads=threads if threads is not None else plan.get('back', {}).get('threads'),
                           target_rps=rate, actual_rps=None, request_p99_us=None, back_events_s=None,
                           passed=None, error=problem)
                if 'window' in plan:
                    row.update(start_ns=None, end_ns=None, requests=None, events=None,
                               native_rps=None, native_p99_us=None, native_back_events_s=None, native_issues='')
                if completed:
                    p = trial['phases'][i - 1]
                    if (p['phase'], p['target_rps']) != (i, rate):
                        raise ValueError(f'{path} 第 {i} 段顺序或目标 RPS 异常')
                    if threads is not None and p.get('back_threads') != threads:
                        raise ValueError(f'{path} 第 {i} 段后台线程数不符')
                    if workers is not None and p.get('front_workers') != workers:
                        raise ValueError(f'{path} 第 {i} 段前台线程数不符')
                    row['error'] = p['error']
                    if 'window' in plan:
                        w = p.get('window', {})
                        native = p.get('native', {})
                        row.update({k: w.get(k) for k in ('start_ns', 'end_ns', 'requests', 'events')})
                        row.update(native_rps=native.get('front', {}).get('avg_rps'),
                                   native_p99_us=native.get('front', {}).get('request_p99_us'),
                                   native_back_events_s=native.get('back', {}).get('events_s'),
                                   native_issues=' / '.join(native.get('issues', [])))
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


def summarize(rows, *, overall=True):
    groups = {}
    for row in rows:
        group = groups.setdefault((row['block'], row['phase']), {})
        if row['mode'] in group:
            raise ValueError('同一阶段出现重复策略')
        group[row['mode']] = row
    complete = [g for g in groups.values() if all(g[m]['passed'] is not None for m in MODES)]
    passes = {m: sum(g[m]['passed'] for g in complete) for m in MODES}
    comparisons = {}
    for mode in FIXED:
        comparisons[mode] = paired([(g['auto'], g[mode]) for g in groups.values()
                                    if g['auto']['passed'] is not None and g[mode]['passed'] is not None])
    result = dict(planned=len(groups), common=len(complete), common_pass=passes,
                  missing={m: sum(g[m]['passed'] is None for g in groups.values()) for m in MODES},
                  comparisons=comparisons)
    if overall:
        top = max(passes[m] for m in FIXED)
        best = [m for m in FIXED if complete and passes[m] == top]
        result['best_fixed'] = best
        result['common_default'] = paired([(g['auto'], g['default']) for g in complete])
        result['best_comparisons'] = {m: paired([(g['auto'], g[m]) for g in complete]) for m in best}
    return result


def summarize_stages(profile, rows):
    field = 'back_threads' if profile == 'return' else 'target_rps'
    levels = {}
    for row in rows:
        key = row['block'], row['phase']
        # A named workload can change both thread counts and the offered rate.
        scenario = row.get('scenario')
        level = scenario[row['phase'] - 1] if scenario else row[field]
        if levels.setdefault(key, level) != level:
            raise ValueError(f'第 {key[0]} 组第 {key[1]} 段的负载标记不一致')
    groups = {}
    for row in rows:
        block, phase = row['block'], row['phase']
        if phase == 1:
            stage = 'start'
        else:
            previous = levels[block, phase - 1]
            current = levels[block, phase]
            if current == previous:
                stage = 'steady'
            elif row.get('scenario'):
                stage = f'to_{current}'
            else:
                stage = 'up' if current > previous else 'down'
        groups.setdefault(stage, []).append(row)
    return {key: summarize(group, overall=False) for key, group in groups.items()}


def worst_vs_default(plan, rows):
    """Keep one example per metric. Equal losses favor the earliest block and phase."""
    fixed = {(r['block'], r['phase']): r for r in rows if r['mode'] == 'default'}
    worst = {}

    def record(metric, loss, row):
        if loss <= 0 or (metric in worst and loss <= worst[metric]['loss']):
            return
        folder = f"block-{row['block']:02d}"
        worst[metric] = dict(block=row['block'], phase=row['phase'], target_rps=row['target_rps'],
                             scenario=row.get('scenario'), front_workers=row.get('front_workers'),
                             back_threads=row.get('back_threads'), loss=loss,
                             auto_path=f'{folder}/auto/result.json', default_path=f'{folder}/default/result.json')

    agents = (r for r in rows if r['mode'] == 'auto' and r['passed'] is not None)
    for a in sorted(agents, key=lambda r: (r['block'], r['phase'])):
        b = fixed[a['block'], a['phase']]
        if not b['passed']:
            continue
        if not a['passed']:
            error = abs(a['actual_rps'] / a['target_rps'] - 1)
            if error > plan['rps_tolerance'] + 1e-12:
                record('rps_error_pp', 100 * (error - abs(b['actual_rps'] / b['target_rps'] - 1)), a)
            if a['request_p99_us'] > plan['latency_limit_us']:
                record('p99_rise_ms', (a['request_p99_us'] - b['request_p99_us']) / 1000, a)
        else:
            rates = paired([(a, b)])
            if rates['back_gain_pct'] is not None:
                record('back_drop_pct', -rates['back_gain_pct'], a)
            if rates['p99_drop_pct'] is not None:
                record('p99_rise_pct', -rates['p99_drop_pct'], a)
    return worst


def render(plan, summary):
    def fmt(x, unit='%'):
        return '—' if x is None else f'{x:+.2f}{unit}'

    def ratio(value, count, both):
        return fmt(value) if count == both else f'{fmt(value)}（{count} 段）'

    def comparison_table(stats):
        table = ['| 固定策略 | 可比段 | Agent 达标 | 固定达标 | 达标率差 | 救回 / 损害 | 共同达标 | 后台增幅 | p99 降幅 |',
                 '|---|---:|---:|---:|---:|---:|---:|---:|---:|']
        for mode in FIXED:
            r = stats['comparisons'][mode]
            table.append(f"| {mode} | {r['paired']} | {r['auto_pass']} | {r['fixed_pass']} | "
                         f"{fmt(r['delta_pp'], ' 个百分点')} | {r['rescued']} / {r['harmed']} | "
                         f"{r['both_pass']} | {ratio(r['back_gain_pct'], r['progress_n'], r['both_pass'])} | "
                         f"{ratio(r['p99_drop_pct'], r['latency_n'], r['both_pass'])} |")
        return table

    def highlight(mode, stats):
        n = stats['paired']
        if not n:
            return f'- 与 `{mode}` 没有双方均有效的阶段，无法比较。'
        return (f"- 对比 `{mode}`，Agent 达标 {stats['auto_pass']}/{n}，固定策略达标 {stats['fixed_pass']}/{n}，"
                f"达标率差 {fmt(stats['delta_pp'], ' 个百分点')}。共同达标 {stats['both_pass']} 段，"
                f"后台增幅 {fmt(stats['back_gain_pct'])}（{stats['progress_n']} 段），"
                f"p99 降幅 {fmt(stats['p99_drop_pct'])}（{stats['latency_n']} 段）。")

    label = LABELS[plan['source']]
    scope = '计分窗口内' if 'window' in plan else '已完成的 Agent 轨迹'
    lines = [f'# Wisp 对照实验 · {label}', '',
             f"配置 `{plan['profile']}`，{plan['rounds']} 轮。各段实际 RPS 在目标 ±{plan['rps_tolerance']:.1%} "
             f"以内且请求 p99 ≤ {plan['latency_limit_us']/1000:g} ms 才计为达标。", '',
             f"共计划 {summary['planned']} 段，五方可比 {summary['common']} 段。"
             f"{scope}记录 {summary['decisions']} 次有效决策，切换 {summary['switches']} 次。", '']
    if plan['source'] != 'synthetic':
        lines += [f"内核 `{plan['kernel']}`，{len(plan['cpus'])} 个 CPU，策略来源 `{plan['model']}`。", '']
    if plan.get('policy_id'):
        lines += [f"冻结策略 `{plan['policy_id']}`，原始采集间隔 {plan['sample_interval_ms']} ms。", '']
    if 'candidate' in plan or 'window' in plan:
        note = '使用开发场景，不能替代未见配置盲测。'
        if 'window' in plan:
            note = (f"未知负载 {plan['study']}。每段运行 65 秒，从前后台共同启动起计前 60 秒，"
                    "包含初始识别和切换。全程原生结果见 phases.csv 的 native 列。")
        lines += [f"冻结协议 `{summary['protocol_id']}`。" + note,
                  summary['assessment'], '',
                  '每轮在五方共同有效的阶段内比较。全程最佳固定策略按所有轮次选定，平局全部保留。',
                  '', '| 轮次 | 可比段 | default | LAVD | Bpfland | Rusty | Agent |',
                  '|---|---:|---:|---:|---:|---:|---:|']
        for repeat, row in summary['by_repeat'].items():
            passed = ' | '.join(str(row['common_pass'][m]) for m in MODES)
            lines.append(f"| {repeat} | {row['common']}/{row['planned']} | {passed} |")
        lines.append('')
    if 'calibration' in plan:
        lines += [f"标定报告 `{plan['calibration']['id']}`。使用开发阶段选定的两个场景点，仅验证闭环行为。", '']
    if plan['profile'] == 'smoke':
        lines += ['短测仅验证执行和分析流程。', '']
    if plan['profile'] == 'return':
        lines += ['回切开发轨迹来自首晚已知配置，不能计入盲测。固定 1050 RPS，后台线程在 14 和 4 之间变化。', '']
    if summary['common'] < summary['planned']:
        lines += ['**存在缺测。** 成对比较仅含双方有效的对应阶段，各行分母可能不同。详见 phases.csv。', '']
    lines += ['## 重点对照', '', '### 默认策略（双方有效）', '',
              highlight('default', summary['comparisons']['default']), '']
    if 0 < summary['common'] < summary['comparisons']['default']['paired']:
        lines += ['### 默认策略（与最佳固定策略使用同一批五方有效阶段）', '',
                  highlight('default', summary['common_default']), '']
    lines += ['### 全程最佳固定策略（五方有效）', '']
    if summary['best_fixed']:
        lines += ['按五方可比阶段的累计达标数选出，保留全部并列策略。', '']
        if not any(summary['common_pass'][m] for m in FIXED):
            lines += ['**四个固定策略均为零达标，无法据此区分优劣。**', '']
        lines += [highlight(m, summary['best_comparisons'][m]) for m in summary['best_fixed']]
    else:
        lines += ['没有五方可比的阶段，无法评选最佳固定策略。']
    lines += ['', '## 总体对照', '']
    lines += comparison_table(summary)
    lines += ['', '增幅与降幅取共同达标阶段相对固定策略的变化中位数，正值表示改善。分母为零时跳过该比率。', '',
              '## 同一批有效阶段的比较', '',
              '| 运行方式 | 五方可比段中的达标数 | 各自缺测数 |', '|---|---:|---:|']
    for m in MODES:
        lines.append(f"| {m} | {summary['common_pass'][m]} | {summary['missing'][m]} |")
    if summary['failed_trials']:
        lines += ['', f"缺失或异常的整场记录有 {len(summary['failed_trials'])} 场，见 report.json。"]
    if 'worst_vs_default' in summary:
        lines += ['', '## 相对 default 的退化阶段', '']
        worst = summary['worst_vs_default']
        base = summary['comparisons']['default']
        if not base['paired']:
            lines += ['没有双方均有效的阶段，无法定位退化。']
        elif not base['fixed_pass']:
            lines += ['default 在可比段中均未达标，无法按本节条件定位退化。']
        elif not worst and not (base['progress_n'] or base['latency_n']):
            lines += ['未发现仅 default 达标的阶段。共同达标阶段无有效比率，无法判断后台和 p99 的相对变化。']
        elif not worst:
            lines += ['未发现仅 default 达标的阶段。共同达标阶段的可计算比率未显示退化。']
        else:
            lines += ['各指标分别取退化最大的一段，并列时取最早的组和段。链接指向该场原始记录。', '']
            metrics = [('rps_error_pp', '仅 default 达标，RPS 绝对偏差率增加', ' 个百分点'),
                       ('p99_rise_ms', '仅 default 达标，p99 超限并增加', ' ms'),
                       ('back_drop_pct', '共同达标，后台吞吐下降', '%'),
                       ('p99_rise_pct', '共同达标，p99 上升', '%')]
            for metric, title, unit in metrics:
                if metric not in worst:
                    continue
                w = worst[metric]
                scene = f"轨迹 {w['scenario']}，" if w.get('scenario') else ''
                threads = f"，前台 {w['front_workers']} 线程" if w.get('front_workers') else ''
                if w['back_threads'] is not None:
                    threads += f"，后台 {w['back_threads']} 线程"
                lines.append(f"- {title} {w['loss']:.4g}{unit}。{scene}第 {w['block']} 组第 {w['phase']} 段，"
                             f"目标 {w['target_rps']} RPS{threads}。[auto]({w['auto_path']}) / "
                             f"[default]({w['default_path']})")
    axis = '后台线程数' if plan['profile'] == 'return' else '目标 RPS'
    stages = summary['by_stage']
    targets = sorted(k for k in stages if k.startswith('to_'))
    rule = '按切换后的目标负载分类' if targets else f'按{axis}的变化方向分类'
    lines += ['', '## 分阶段对照', '',
              f'每组首段为起始，后续{rule}。'
              '表内可比段只要求对照双方数据有效。“—”表示无法计算该比率。']
    labels = [('start', '起始'), ('up', '升压'), ('down', '降压'), ('steady', '持平')]
    labels.extend((k, f'转入 {k[3:]}') for k in targets)
    for key, title in labels:
        stage = stages.get(key)
        if stage is None:
            continue
        lines += ['', f"### {title}（计划 {stage['planned']} 段，五方可比 {stage['common']} 段）", '']
        lines += comparison_table(stage)
    if 'response' in summary:
        from .response import render as render_response
        lines += render_response(summary['response'], plan['mapping']['min_gain'])
    if 'scenarios' in summary:
        from .showcase import render as render_showcase
        lines += render_showcase(plan, summary)
    if 'recovery' in summary:
        from .recovery import render as render_recovery
        lines += render_recovery(summary['recovery'])
    lines += ['', '同一轨迹中的阶段有关联。表中差值只描述本次观测，不能据此判断统计显著性。']
    return '\n'.join(lines) + '\n'


def generate(root):
    plan, rows, stats = load(root)
    summary = dict(source=plan['source'], plan_id=identity(plan), **stats, **summarize(rows))
    if plan.get('policy_id'):
        summary.update(policy_id=plan['policy_id'], sample_interval_ms=plan['sample_interval_ms'])
    if 'calibration' in plan:
        summary['calibration'] = plan['calibration']
    summary['by_stage'] = summarize_stages(plan['profile'], rows)
    summary['worst_vs_default'] = worst_vs_default(plan, rows)
    if plan.get('response_version') == 1:
        from .response import analyze
        summary['response'] = analyze(root, plan, rows)
    if plan['profile'] == 'showcase':
        from .showcase import scenarios
        summary['scenarios'] = scenarios(plan, rows, summary['response'])
    if 'candidate' in plan or 'window' in plan:
        from .recovery import analyze as recovery
        if 'window' in plan:
            summary.update(protocol_id=plan['execution_id'], window=plan['window'])
            for key in ('decisions', 'switches'):
                summary['logged_' + key] = summary[key]
                summary[key] = sum(r['window_' + key] for r in summary['response']['records'])
        else:
            summary['protocol_id'] = plan['candidate']['id']
        summary['recovery'] = recovery(root, plan, rows, summary['response'])
        summary['by_repeat'] = {str(n): summarize([r for r in rows if r['repeat'] == n], overall=False)
                                for n in range(1, plan['rounds']+1)}
        if (summary['common'] != summary['planned'] or summary['response']['errors']
                or summary['response']['no_decisions'] or summary['recovery']['errors']
                or ('window' in plan and summary['response']['boundary'])):
            summary['assessment'] = '证据不完整，结果仅作诊断。'
        elif plan['rounds'] == 1:
            summary['assessment'] = '一轮核验完成，仅用于检查行为与测量链路。'
        else:
            passed = summary['common_pass']
            delta = passed['auto'] - max(passed[m] for m in FIXED)
            summary['assessment'] = (f"三轮整段达标数相对 default 相差 {passed['auto']-passed['default']:+d} 段，"
                                     f"相对全程最佳固定策略相差 {delta:+d} 段。")
    with (root / 'phases.csv').open('w', encoding='utf-8', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=['source', *rows[0]])
        writer.writeheader()
        writer.writerows(dict(source=plan['source'], **r) for r in rows)
    save(root / 'report.json', summary)
    (root / 'report.md').write_text(render(plan, summary), encoding='utf-8')
    if 'scenarios' in summary:
        from .dashboard import dashboard
        (root / 'report.html').write_text(dashboard(plan, rows, summary, LABELS[plan['source']]), encoding='utf-8')
        print('场景对照', root / 'report.html')
    print('报告', root / 'report.md')
    return summary
