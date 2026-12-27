"""Recompute paired, whole-phase SLOs separately from scheduler timings."""
import json
from statistics import median

from Tests.preload import runnable_study
from Tests.competition import contract, fixed_window, plan, recovery, report, response


def lines(path):
    return [json.loads(s) for s in path.read_text().splitlines()]


def middle(values):
    values = list(values)
    return median(values) if values else None


def timings(folder, data, block, mode):
    trial = plan.read(folder/'result.json')
    context = plan.read(folder/'trajectory.json')
    meta = plan.read(folder/'workload-meta.json')
    if (trial['plan_id'] != plan.identity(data) or trial['mode'] != mode or trial['block'] != block['id']
            or trial['status'] != 'completed' or not trial['restored']
            or len(trial['phases']) != len(block['scenario']) or context['mode'] != 'auto'
            or context['policy_id'] != data['policy_id'] or context['mapping'] != data['mapping']
            or meta['interval_ns'] != data['sample_interval_ms'] * 10**6):
        raise ValueError(f'策略、轨迹或恢复状态不匹配 {folder}')
    events = lines(folder/'decisions.jsonl')
    switches = response.changes(events, trial['switches'], require_clocks=True)
    rq = 'runnable_sampling' in data
    if rq:
        if trial.get('trace_sha256') != runnable_study.trace_digests(folder):
            raise ValueError(f'原始采集或决策记录与实测摘要不同 {folder}')
        samples = runnable_study.check_trace(folder, meta, mode in ('median', 'auto'))
    if 'window' in data and trial['decisions'] != sum(e['action'] != 'discard' and e['predicted_policy'] is not None
                                                     for e in events):
        raise ValueError(f'完整轨迹与决策数不符 {folder}')
    if 'decision' in data:
        expected = data['decision']['rule'] if mode in ('auto', 'vote', 'snapshot', 'median') else None
        if not events or any(e.get('decision_rule') != expected for e in events):
            raise ValueError(f'日志与计划中的决策规则不符 {folder}')
        for event in events:
            if event.get('vote', {}).get('accepted') and (
                    not expected or event['reason'] != 'foreground_rescue'
                    or event.get('history_s') != 2 or event['action'] != 'switched'):
                raise ValueError(f'快速确认记录与实际动作不符 {folder}')
    periods = response.boundaries(folder, len(block['scenario']))
    path = folder/'preload.jsonl'
    log = lines(path) if path.exists() else []

    def by_kind(kind):
        return [r for r in log if r['event'] == kind]

    entries = [e for e in events if e['action'] == 'switched' and e['after'] == 'scx_lavd']
    requests, attached = by_kind('request'), by_kind('attached')
    if len(entries) != len(requests) or len(entries) != len(attached):
        raise ValueError(f'接管回执与决策数不符 {folder}')
    hits = {}
    for entry, req, ack in zip(entries, requests, attached, strict=True):
        if (req['pid'] != ack['pid'] or not entry['action_started_ns'] <= req['ns'] <= ack['ns']
                <= entry['confirmed_ns'] or (mode == 'cold' and req['hit'])):
            raise ValueError('接管时钟或实例不匹配')
        hits[entry['confirmed_ns']] = req['hit']
    if mode != 'cold' and not by_kind('ready'):
        raise ValueError('待命实例没有就绪证据')
    if [r['pid'] for r in by_kind('spawn')] != [r['pid'] for r in by_kind('stopped')]:
        raise ValueError('调度器实例缺少退出记录')
    phases = []
    for i, ((start, full_end), phase, setting) in enumerate(zip(periods, trial['phases'],
                                                           plan.phase_settings(block), strict=True), 1):
        if (phase['target_rps'], phase['back_threads'], phase['front_workers']) != setting:
            raise ValueError('阶段负载不匹配')
        end = start + data['window']['score_s']*response.NS if 'window' in data else full_end
        if end > full_end and not phase['error']:
            raise ValueError('共同运行时长未覆盖计分窗口')
        end = min(end, full_end)
        valid = [e for e in events if start <= e['evaluated_ns'] < end and e['action'] != 'discard'
                 and e['predicted_policy'] is not None]
        actions = [e for e in valid if e['action'] == 'switched']
        if 'window' in data:
            actions = [e for e in actions if e['confirmed_ns'] < end]
        row = dict(block=block['id'], phase=i, mode=mode, point=block['scenario'][i-1],
                   decisions=len(valid), switches=len(actions), passed=None,
                   back_events_s=phase.get('back_events_s'), request_p99_us=phase.get('request_p99_us'))
        if rq:
            row.update(initial=next((p for _, t, p in reversed(switches) if t < start), 'default'),
                       after=next((p for _, t, p in reversed(switches) if t < end), 'default'),
                       from_b=i > 1 and block['scenario'][i-2:i] == 'BA',
                       unsupported=sum(e['reason'] == 'no_training_support' for e in valid))
        if 'window' in data:
            row.update(window=phase.get('window'), native=phase.get('native'),
                       actual_rps=phase.get('actual_rps'), error=phase['error'],
                       tail_switches=sum(e['action'] == 'switched' and end <= e['action_started_ns'] < full_end
                                         for e in events),
                       boundary=any(e['action'] == 'switched' and
                                    (e['evaluated_ns'] < start <= e['confirmed_ns'] or
                                     e['evaluated_ns'] < end <= e['confirmed_ns']) for e in events))
        if not phase['error']:
            row['passed'] = (abs(phase['actual_rps']/setting[0]-1) <= data['rps_tolerance']+1e-12
                             and phase['request_p99_us'] <= data['latency_limit_us'])
        if len(actions) == 1 and actions[0]['confirmed_ns'] < end:
            event, = actions
            begin, seen, confirmed = (event[k] for k in ('action_started_ns', 'first_observed_ns', 'confirmed_ns'))
            row.update(target=event['after'], hit=hits.get(confirmed), decision_s=(begin-start)/1e9,
                       execute_s=(seen-begin)/1e9, settle_s=(confirmed-seen)/1e9)
            if 'decision' in data:
                row['fast_vote'] = event.get('vote', {}).get('accepted', False)
        phases.append(row)
    overhead = dict(mode=mode, startup_s=trial['startup_s'], wall_s=trial['wall_s'],
                    ready=by_kind('ready'), attached=attached, fallbacks=len(by_kind('cold_fallback')),
                    hits=sum(hits.values()), entries=len(entries),
                    unexpected_exits=sum(r['unexpected'] for r in by_kind('stopped')),
                    child_cpu_s=sum(r['child_cpu_s'] for r in by_kind('stopped')))
    if rq:
        overhead.update(samples)
    return phases, overhead


def comparison(rows, *, vote=False, rq=False):
    grouped = {}
    for row in rows:
        grouped.setdefault((row['block'], row['phase']), {})[row['mode']] = row
    candidate, baseline = ('vote', 'baseline') if vote else ('warm', 'cold')
    if rq:
        candidate, baseline = 'median', 'snapshot'
    pairs = [(r[candidate], r[baseline]) for r in grouped.values()]
    score = report.paired([(a, b) for a, b in pairs if None not in (a['passed'], b['passed'])])
    # Never substitute zero latency for a missed switch; retain misses in whole-phase counts.
    matched = [(a, b) for a, b in pairs if a['point'] == 'B' and
               a.get('target') == b.get('target') == 'scx_lavd']
    clock = 'decision_s' if vote or rq else 'execute_s'
    result = dict(whole=score, planned=len(pairs), b_planned=sum(a['point'] == 'B' for a, _ in pairs),
                  b_matched=len(matched), b_saved_s=middle(b[clock]-a[clock] for a, b in matched),
                  b_hits=sum(a['hit'] and (not (vote or rq) or b['hit']) for a, b in matched),
                  by_point={p: report.paired([(a, b) for a, b in pairs if a['point'] == p
                                             and None not in (a['passed'], b['passed'])])
                            for p in sorted({a['point'] for a, _ in pairs})})
    result['b_' + baseline + '_s'] = middle(b[clock] for _, b in matched)
    result['b_' + candidate + '_s'] = middle(a[clock] for a, _ in matched)
    if rq:
        result['sampling'] = runnable_study.diagnostics(rows)
        result['assessment'] = runnable_study.assessment(result)
    elif vote:
        # Keep SLO failures and non-switches in the business comparison.
        valid_b = [(a, b) for a, b in pairs if a['point'] == 'B' and None not in (a['passed'], b['passed'])]
        result.update(b_fast=sum(a.get('fast_vote', False) for a, _ in matched),
                      b_baseline_p99_ms=middle(b['request_p99_us']/1000 for _, b in valid_b),
                      b_vote_p99_ms=middle(a['request_p99_us']/1000 for a, _ in valid_b),
                      switch_counts={m: {p: sum(r['switches'] for r in rows if r['mode'] == m and r['point'] == p)
                                         for p in 'ABC'} for m in (baseline, candidate)})
    return result


def render(result):
    def fmt(x):
        return '—' if x is None else f'{x:.3f}'

    label = '通过' if result['evidence_complete'] else '仅供诊断'
    scope = ('每段运行 65 秒，从前后台共同启动起统计前 60 秒的请求 P99、RPS 和后台事件率。'
             '计入首次识别和切换。原生结果和超时记录保留在各段 metrics.json。'
             if 'window' in result else '达标按原生 60 秒整段计算。')
    out = ['# Wisp 切换执行与闭环表现', '', f"证据检查{label}。策略 `{result['policy_id']}`。",
           scope + '技术缺测单列。证据检查通过只说明记录可用。']
    if 'decision' in result:
        out += [f"决策候选 `{result['decision']['rule']}`，执行协议 `{result['execution_id']}`。"]
    if 'runnable_sampling' in result:
        out += ['采集对照两组均启用投票。snapshot 每秒一次，median 和盲测 auto 对每秒四次运行队列读数取下中位数。']
    for name, domain in result['domains'].items():
        out += ['', f'## {name}', '',
                '| 模式 | 启动中位数 s | 加载中位数 ms | 挂载中位数 ms | 命中/切入 | 回退 | 子进程累计 CPU s | 总用时 s |',
                '|---|---:|---:|---:|---:|---:|---:|---:|']
        for mode, c in domain['costs'].items():
            ms = [fmt(c[k]/1000 if c[k] is not None else None) for k in ('load_us', 'attach_us')]
            out.append(f"| {mode} | {fmt(c['startup_s'])} | {ms[0]} | {ms[1]} | {c['hits']}/{c['entries']} | "
                       f"{c['fallbacks']} | {fmt(c['total_child_cpu_s'])} | {fmt(c['total_wall_s'])} |")
        if 'window' in result:
            rows = domain['phases']
            issues = sum(bool((r['native'] or {}).get('issues')) for r in rows)
            out += ['', f"动态策略共 {len(rows)} 段。原生计时告警 {issues} 段，"
                    f"计分缺测 {sum(bool(r['error']) for r in rows)} 段，"
                    f"切换跨界 {sum(r['boundary'] for r in rows)} 段，"
                    f"计分后发起切换 {sum(r['tail_switches'] for r in rows)} 次。"]
            out += [f"- 组 {r['block']} 第 {r['phase']} 段 {r['mode']} 缺测，{r['error']}"
                    for r in rows if r['error']]
        if 'sampling' in domain:
            out += ['', '| 采集方式 | B 命中切入 | B→A 回切/计划 | 以 LAVD 开始的回切段达标 | 回切段全程无支持 | 其他 A/C 切换 | 窗外切换 | 缺失采样 |',
                    '|---|---:|---:|---:|---:|---:|---:|---:|']
            for mode, s in domain['sampling'].items():
                out.append(f"| {mode} | {s['b_entries']}/{s['b_planned']} | {s['returned']}/{s['return_planned']} | "
                           f"{s['passed']}/{s['opportunities']} | {s['unsupported']} | {s['outside_b']} | "
                           f"{s['tail_switches']} | {domain['costs'][mode]['incomplete']} |")
            for mode, s in domain['sampling'].items():
                out += [f"- {mode} 第 {b} 组第 {i} 段未观察到完整 B→A 回切。" for b, i in s['misses']]
            out += ['', f"B 发起切换中位数为快照 {fmt(domain['b_snapshot_s'])} s、聚合 {fmt(domain['b_median_s'])} s。",
                    domain['assessment'] if result['study'] == 'compare' and result['evidence_complete']
                    else '联调或证据不完整，仅供诊断。', '']
            arms = {'全部': domain['whole'], **domain['by_point']}
            header = '场景 | 有效配对 | 聚合达标 | 快照达标'
        elif 'b_vote_s' in domain:
            counts = domain['switch_counts']
            changes = '、'.join(f"{p} {counts['baseline'][p]} → {counts['vote'][p]}" for p in 'ABC')
            out += ['', f"B 共 {domain['b_planned']} 段。两组均切入且命中预加载 {domain['b_hits']} 段，"
                    f"双方均切入的 {domain['b_matched']} 段中有 {domain['b_fast']} 段快速确认。",
                    f"段首至发起中位数为原决策 {fmt(domain['b_baseline_s'])} s、"
                    f"投票 {fmt(domain['b_vote_s'])} s。配对节省中位数为 {fmt(domain['b_saved_s'])} s。",
                    f"B 的共同有效段 P99 中位数从 {fmt(domain['b_baseline_p99_ms'])} ms "
                    f"变为 {fmt(domain['b_vote_p99_ms'])} ms。各场景切换次数为 {changes}。",
                    f"全部有效配对中新增达标 {domain['whole']['rescued']} 段，"
                    f"退化 {domain['whole']['harmed']} 段。", '']
            arms = {'全部': domain['whole'], **domain['by_point']}
            header = '场景 | 有效配对 | 投票达标 | 原决策达标'
        elif 'whole' in domain:
            out += ['', f"B 共 {domain['b_planned']} 段。两组都完成一次段内切入的有 {domain['b_matched']} 段，"
                    f"其中待命命中 {domain['b_hits']} 段。发起到首次观测的中位数分别为冷启动 "
                    f"{fmt(domain['b_cold_s'])} s、预加载 {fmt(domain['b_warm_s'])} s。"
                    f"配对节省中位数为 {fmt(domain['b_saved_s'])} s。", '']
            arms = {'全部': domain['whole'], **domain['by_point']}
            header = '场景 | 有效配对 | 预加载达标 | 冷启动达标'
        else:
            out += ['', f"五方共同有效 {domain['common']}/{domain['planned']} 段。"
                    f"[查看稳态和变化轨迹]({name}/report.html)。", '']
            arms = {'default': domain['default'], **domain['best']}
            header = '固定策略 | 有效配对 | Agent 达标 | 固定达标'
        out += [f'| {header} | 达标率差（百分点） | 共同达标时后台增幅中位数 % |',
                '|---|---:|---:|---:|---:|---:|']
        for key, r in arms.items():
            out.append(f"| {key} | {r['paired']} | {r['auto_pass']} | {r['fixed_pass']} | "
                       f"{fmt(r['delta_pp'])} | {fmt(r['back_gain_pct'])} |")
    return '\n'.join(out) + '\n'


def analyze(root, study, *, output=None):
    from Tests.preload.preload_study import schedules

    item = plan.read(root/'execution.json')
    tracks = schedules(item, study)
    if plan.identity(tracks) != item['schedules'][study]:
        raise ValueError('测试计划已变化')
    if study == 'overnight':
        frozen = plan.read(root/'freeze.json')
        if (frozen['execution_id'] != plan.identity(item) or frozen['policy_id'] != item['policy_id']
                or frozen['plans'] != {n: plan.identity(plan.read(root/n/'plan.json')) for n in tracks}
                or frozen['binary_sha256'] != plan.read(root/'compare'/'plan.json')['binary_sha256']):
            raise ValueError('整夜运行的策略、执行器或计划与冻结记录不同')
    result = dict(study=study, execution_id=plan.identity(item), policy_id=item['policy_id'], domains={})
    scoring = contract.SCORING
    if 'window' in item:
        if (item['window'] != fixed_window.WINDOW
                or item['synchronization'] != plan.read(contract.CONFIG)['synchronization']):
            raise ValueError('共同窗口协议或同步配置不同')
        result['window'] = item['window']
        scoring = dict(scoring, runtime_s=fixed_window.RUN_S)
    if 'decision' in item:
        result['decision'] = item['decision']
    rq = 'runnable_sampling' in item
    if rq:
        if item['runnable_sampling'] != runnable_study.SAMPLING or 'decision' not in item:
            raise ValueError('采集对照需要相同的预加载投票规则和运行队列配置')
        result['runnable_sampling'] = item['runnable_sampling']
    valid = True
    for name, expected in tracks.items():
        folder = root/name
        data = plan.read(folder/'plan.json')
        if (any(data[k] != v for k, v in expected.items()) or data['execution_id'] != plan.identity(item)
                or data.get('decision') != item.get('decision')
                or data.get('runnable_sampling') != item.get('runnable_sampling')
                or data['study'] != name or data['source'] != 'live'
                or any(data[k] != item[k] for k in ('policy_id', 'mapping', 'sample_interval_ms'))
                or data.get('window') != item.get('window')
                or any(data[k] != v for k, v in scoring.items())
                or result.setdefault('binary_sha256', data['binary_sha256']) != data['binary_sha256']):
            raise ValueError('实测记录与执行协议不同')
        rows, costs = [], []
        config = plan.read(folder/'config.json')
        sync = config['synchronization']
        if 'window' in item and (config.get('window') != item['window'] or sync != item['synchronization']
                                 or config['runtime_s'] != scoring['runtime_s']
                                 or data['back_probe'] not in data['sha256']):
            raise ValueError('共同窗口配置或探针缺失')
        for block, mode in plan.trials(data):
            path = plan.directory(folder, block, mode)
            for i, setting in enumerate(plan.phase_settings(block), 1):
                commands = plan.read(path/f'phase-{i:02}'/'launch.json')['commands']
                front = commands['front']
                if (('-L' in front) != (name == 'transfer') or int(front[front.index('-R')+1]) != setting[0]
                        or int(front[front.index('-t')+1]) != setting[2]
                        or f'--threads={setting[1]}' not in commands['back']):
                    raise ValueError('实际负载与计划不同')
            if mode not in plan.FIXED:
                phases, overhead = timings(path, data, block, mode)
                if name in ('compare', 'smoke'):
                    trial = plan.read(path/'result.json')
                    for row in phases:
                        if row['passed'] is not None:
                            recovery.measure(path, trial, row['phase'], data, sync)
                rows.extend(phases)
                costs.append(overhead)
        aggregate = {}
        for mode in sorted({r['mode'] for r in costs}):
            arm = [r for r in costs if r['mode'] == mode]
            aggregate[mode] = dict(startup_s=middle(r['startup_s'] for r in arm),
                                   total_wall_s=sum(r['wall_s'] for r in arm),
                                   total_child_cpu_s=sum(r['child_cpu_s'] for r in arm),
                                   **{k: sum(r[k] for r in arm)
                                      for k in ('hits', 'entries', 'fallbacks', 'unexpected_exits')},
                                   **{k: middle(e[k] for r in arm for e in r[group])
                                      for group, fields in [('ready', ('init_us', 'load_us', 'arena_us')),
                                                            ('attached', ('attach_us',))] for k in fields})
            if rq:
                aggregate[mode].update({k: sum(r[k] for r in arm) for k in ('complete', 'incomplete')})
        if (any(c['fallbacks'] or c['unexpected_exits'] for c in costs)
                or any(not r['decisions'] or r.get('boundary') for r in rows)):
            valid = False
        domain = dict(costs=aggregate, phases=rows)
        result['domains'][name] = domain
        if name in ('unseen', 'transfer'):
            summary = report.generate(folder)
            if 'recovery' in summary:
                recovery_data = summary['recovery']
            else:
                _, original, _ = report.load(folder)
                recovery_data = recovery.analyze(folder, data, original, summary['response'])
            plan.save(folder/'recovery.json', recovery_data)
            valid &= (summary['common'] == summary['planned'] and not summary['response']['errors']
                      and not summary['response']['boundary'] and not recovery_data['errors'])
            domain.update(default=summary['common_default'], best=summary['best_comparisons'],
                          common=summary['common'], planned=summary['planned'],
                          bounds=recovery_data['native_bounds_pp'])
            print(name, '共同有效段', summary['common'], '/', summary['planned'],
                  '相对 default 达标率变化（百分点）', domain['default']['delta_pp'])
        else:
            vote = 'decision' in item
            stats = comparison(rows, vote=vote, rq=rq)
            domain.update(stats)
            valid &= (stats['whole']['paired'] == stats['planned'] and stats['b_hits'] > 0)
            print('B 同阶段均切入', stats['b_matched'], '/', stats['b_planned'])
            if rq:
                print('运行队列采集对照', stats['sampling'])
                if study == 'compare' and valid:
                    print(stats['assessment'])
            elif vote:
                valid &= stats['b_fast'] > 0
                print('原决策、投票和配对节省中位秒数', stats['b_baseline_s'], stats['b_vote_s'], stats['b_saved_s'])
            else:
                print('冷启动、预加载和配对节省中位秒数', stats['b_cold_s'], stats['b_warm_s'], stats['b_saved_s'])
            print('共同有效段', stats['whole']['paired'], '/', stats['planned'],
                  '聚合相对快照' if rq else '投票相对原决策' if vote else '预加载相对冷启动',
                  '达标率变化（百分点）', stats['whole']['delta_pp'])
        print('分段耗时和待命命中', aggregate)
    result['evidence_complete'] = valid
    output = output or root
    plan.save(output/'preload.json', result)
    (output/'preload.md').write_text(render(result), encoding='utf-8')
    print('报告', output/'preload.md')
    print('证据核验', '通过' if valid else '存在缺测或未验证到接管，仅供诊断')
    return valid
