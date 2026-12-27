"""Secondary, matched short-window measurements. Never fill gaps in native scores."""
# Short-window diagnostics supplement whole-phase scores and never replace missing primary evidence.
import csv
from hashlib import sha256
from math import ceil
from statistics import median

from Tests.calibration.calibration_window import front_tail
from .plan import FIXED, MODES, directory, read
from .response import NS

STEP = 5
SPAN = 55


def evidence(stage):
    names = ['requests.csv', 'events.csv', 'front.log', 'back.log', 'execution.json', 'launch.json']
    if (stage/'front-native.json').exists():
        names.append('front-native.json')
    return {name: sha256((stage/name).read_bytes()).hexdigest() for name in names if (stage/name).is_file()}


def percentile(values):
    return sorted(values)[ceil(.99*len(values))-1] if values else None


def windows(path, child, start, phase, plan):
    span = plan.get('window', {}).get('score_s', SPAN)
    bins = [[] for _ in range(span//STEP)]
    all_values = []
    with path.open(newline='') as stream:
        for record in csv.reader(stream):
            stamp, latency = map(int, record)
            if not child['exec_monotonic_ns'] <= stamp <= child['exit_monotonic_s']*NS or latency <= 0:
                raise ValueError('请求时钟或延迟无效')
            all_values.append(latency)
            index = (stamp-start)//(NS*STEP)
            if 0 <= index < len(bins):
                bins[index].append(latency)
    native = phase['native']['front'] if 'window' in plan else phase
    rps = native['avg_rps'] if 'window' in plan else phase['actual_rps']
    if (not all_values or percentile(all_values) != native['request_p99_us']
            or abs(len(all_values)/plan['runtime_s'] - rps) > .005001):
        raise ValueError('逐请求记录与原生整段 P99 或吞吐不符')
    result = []
    for i, values in enumerate(bins):
        p99, rps = percentile(values), len(values)/STEP
        passed = (p99 is not None and p99 <= plan['latency_limit_us']
                  and abs(rps/phase['target_rps']-1) <= plan['rps_tolerance'] + 1e-12)
        result.append(dict(end_s=(i+1)*STEP, p99_us=p99, rps=rps, passed=passed))
    return result


def confirmed(bins, *, after_s=0):
    """Report the end of the second full good bin, never backdate recovery."""
    return next((b['end_s'] for a, b in zip(bins, bins[1:])
                 if a['end_s']-STEP >= after_s and a['passed'] and b['passed']), None)


def measure(folder, trial, index, plan, sync):
    from Tests.Bench.Mixbench.mixbench_runner import results

    stage = folder / f'phase-{index:02}'
    phase = trial['phases'][index-1]
    launch = read(stage/'launch.json')
    if (trial['status'] != 'completed' or trial['restored'] is not True
            or phase != read(stage/'metrics.json') or phase['evidence_sha256'] != evidence(stage)
            or launch['commands']['front'][0] != plan['probe_binary']
            or not launch['front_environment']['WISP_REQUEST_TRACE'].endswith(
                f'/{folder.parent.name}/{folder.name}/{stage.name}/requests.csv')):
        raise ValueError('负载、探针或原始记录不一致')
    execution = read(stage/'execution.json')
    children = execution['children']
    if (execution['status'] != 'completed' or set(children) != {'front', 'back'}
            or any(c['exit_code'] != 0 for c in children.values())):
        raise ValueError('负载执行异常')
    start = max(c['exec_monotonic_ns'] for c in children.values())
    if 'window' in plan:
        from .fixed_window import verify
        verify(stage, execution, sync, phase, plan)
        check = phase['timing']['native_duration_checks']['front']
        late = check['process_excess_s'] > check['max_process_excess_s']
        bins = windows(stage/'requests.csv', children['front'], start, phase, plan)
        return dict(bins=bins, pass_s=STEP*sum(b['passed'] for b in bins),
                    stable_s=confirmed(bins), late_exit=late)
    if min(c['last_alive_ns'] for c in children.values()) < start + SPAN*NS:
        raise ValueError('前后台共同运行区间不足')
    duration = plan['runtime_s']
    tail = front_tail(stage, phase, execution, duration)
    native = stage / 'front-native.json'
    front, _ = results.parse_front(stage/'front.log', native if native.exists() else None, duration)
    back = results.parse_back(stage/'back.log')
    cfg = dict(case='mixed', runtime_s=duration, synchronization=sync)
    timing, problems = results.synchronization(execution, cfg, back)
    if (timing != phase['timing'] or problems != ([phase['error']] if tail is not None else [])
            or front['request_p99_us'] != phase['request_p99_us'] or front['avg_rps'] != phase['actual_rps']
            or back['events_s'] != phase['back_events_s'] or back['total_events'] != phase['total_events']):
        raise ValueError('原生负载或同步证据不匹配')
    bins = windows(stage/'requests.csv', children['front'], start, phase, plan)
    return dict(bins=bins, pass_s=STEP*sum(b['passed'] for b in bins),
                stable_s=confirmed(bins), late_exit=tail is not None)


def score_bounds(rows):
    """Extreme assignments of every missing native outcome, with no imputation."""
    groups = {}
    for row in rows:
        groups.setdefault((row['block'], row['phase']), {})[row['mode']] = row['passed']
    bounds = {}
    for mode in FIXED:
        def diff(auto, fixed):
            return 100 * sum((g['auto'] if g['auto'] is not None else auto)
                             - (g[mode] if g[mode] is not None else fixed)
                             for g in groups.values()) / len(groups)
        bounds[mode] = [diff(0, 1), diff(1, 0)]
    return bounds


def analyze(root, plan, rows, response):
    records, errors = [], []
    sync = read(root/'config.json')['synchronization']
    actions = {(r['block'], r['phase']): r['actions'] for r in response['records'] if r['status'] == 'ok'}
    lookup = {(r['block'], r['phase'], r['mode']): r for r in rows}
    for block in plan['blocks']:
        for index, key in enumerate(block['scenario'], 1):
            ident = dict(block=block['id'], phase=index, point=key, scenario=block['scenario'])
            if 'window' in plan:
                ident['span_s'] = plan['window']['score_s']
            arms = {}
            for mode in MODES:
                folder = directory(root, block, mode)
                try:
                    trial = read(folder/'result.json')
                    row = lookup[block['id'], index, mode]
                    if (trial['status'] != 'completed' or not trial['restored']
                            or row['error'] != trial['phases'][index-1]['error']):
                        raise ValueError('对照未完成或轨迹无效')
                    arms[mode] = measure(folder, trial, index, plan, sync)
                except (KeyError, OSError, TypeError, IndexError, ValueError, csv.Error) as exc:
                    errors.append(dict(**ident, mode=mode, error=str(exc)))
            events = actions.get((block['id'], index), [])
            after = None
            if events and 'auto' in arms:
                after = confirmed(arms['auto']['bins'], after_s=events[-1]['observed_s'])
            records.append(dict(**ident, arms=arms, actions=events, after_switch_s=after))
    common = [r for r in records if len(r['arms']) == len(MODES)]
    changes = [r for r in common if r['phase'] > 1]
    def summarize(group):
        return {m: dict(pass_s=sum(r['arms'][m]['pass_s'] for r in group),
                        stable=sum(r['arms'][m]['stable_s'] is not None for r in group),
                        late=sum(r['arms'][m]['late_exit'] for r in group)) for m in MODES}
    events = [e for r in records if r['phase'] > 1 for e in r['actions']]
    times = {k: median(e[k] for e in events) for k in ('begin_s', 'request_s', 'observed_s', 'confirmed_s')} if events else {}
    return dict(common=len(common), planned=len(records), changes=len(changes), all=summarize(common),
                native_bounds_pp=score_bounds(rows),
                dynamic=summarize(changes), clocks=times, records=records, errors=errors)


def render(result):
    span = result['records'][0].get('span_s', SPAN) if result['records'] else SPAN
    note = ('前台全程超出计时预算单列，计分须通过首 60 秒的共同窗口核验。' if span != SPAN else
            '仅前台退出过晚且原始证据完整时可保留窗口，整段仍记缺测。')
    lines = ['', '## 实测恢复过程（辅助指标）', '',
             f'同一探针用于五方。从共同运行起连续观测 {span//STEP} 个 5 秒窗，含首窗和切换。'
             '每窗同时检查请求 P99 与 RPS，连续两窗达标才确认稳定。' + note,
             f"五方窗口可比 {result['common']}/{result['planned']} 段，异常 {len(result['errors'])} 项。", '',
             '| 策略 | 达标窗合计秒数 | 变化后达标窗合计秒数 | 变化后连续达标段 | 退出超时段 |',
             '|---|---:|---:|---:|---:|']
    for mode in MODES:
        all_, dyn = result['all'][mode], result['dynamic'][mode]
        n = result['changes']
        lines.append(f"| {mode} | {all_['pass_s']}/{span*result['common']} | {dyn['pass_s']}/{span*n} | "
                     f"{dyn['stable']}/{n} | {all_['late']} |")
    lines += ['', '按全部计划段计算 Agent 相对各固定策略的整段达标率差。'
              '分别把缺测作最不利和最有利处理，以下范围仅用于检查缺测偏差。']
    for mode, (low, high) in result['native_bounds_pp'].items():
        lines.append(f'- {mode} 为 {low:+.1f} 至 {high:+.1f} 个百分点')
    if result['clocks']:
        times = ' / '.join(f'{v:.2f}' for v in result['clocks'].values())
        lines += ['', f'负载变化后已完成的段内动作，从段首到建议、发起、首次观测目标和稳定确认的中位秒数为 {times}。'
                  '首次观测按控制器轮询计时，可能晚于内核实际生效。']
    lines += ['', '逐段窗口及异常见 report.json 的 recovery 字段。该统计不改变原始整段成绩。']
    return lines
