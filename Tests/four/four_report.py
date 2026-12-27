"""Audit the new batch alone. No code path from evaluation back into model selection."""
# Recompute scores and replay real actions without feeding evaluation outcomes back into training.
import argparse
import csv
from collections import Counter, defaultdict, deque
from dataclasses import asdict
from math import isfinite, ulp
from pathlib import Path
from statistics import median

from Agent.Model.four import CONFIG, DIRECTIONS, load
from Agent.Preload.four.artifacts import scheduler_manifest
from Agent.Switcher.gate import PROFILES, SCALES, PressureGate
from Agent.Switcher.mapping import infer
from Agent.Switcher.online import rows as observations
from Tests.four import four_matrix as matrix
from Tests.four import runnable_study
from Tests.competition import fixed_window, plan, recovery, report
from Tests.four.four_run import PROTOCOL


def same_pressure(recorded, replayed):
    # CPython 3.11 and newer hosts can round five weighted samples differently.
    # Only the re-derived features get a rounding allowance. The saved row,
    # evidence ID, costs, decision paths and policy hash still match exactly.
    return (len(recorded) == len(replayed) == len(SCALES)
            and all(isfinite(a) and isfinite(b) and abs(a-b) <= 4 * max(ulp(a), ulp(b))
                    for a, b in zip(recorded, replayed)))


def audit_costs(root, item):
    rows = plan.read(root/'matrix/completed.json')
    sync = plan.read(CONFIG)['synchronization']
    for job, row in zip(item['matrix'], rows, strict=True):
        folder = root/row['folder']
        stage = folder/'phase-01'
        if (row != dict(plan.read(folder/'result.json'), folder=row['folder'])
                or any(row[k] != v for k, v in job.items())
                or row['action'] != plan.read(folder/'action.json')
                or not same_pressure(row['pressure'], matrix.before_pressure(folder, job['source']))
                or row['evidence'] != recovery.evidence(stage)):
            raise ValueError(f'标定记录不符 {folder}')
        a, b = job['source'], job['target']
        expect = ([('default', a)] if a != 'default' else []) + ([(a, b)] if a != b else [])
        if matrix.handoffs(folder, expect) != row['handoffs']:
            raise ValueError(f'标定交接记录不符 {folder}')
        rate, back, front = plan.parse_point(job['point'])
        phase = dict(target_rps=rate, front_workers=front, back_threads=back, error='')
        fixed_window.measure(stage, plan.read(stage/'execution.json'), sync, phase)
        derived = matrix.post_window(stage, phase, row['action'])
        if any(row[k] != v for k, v in derived.items()):
            raise ValueError(f'标定时间窗不符 {folder}')
    study = matrix.estimate(rows)
    data = plan.read(root/'four.json')
    if (study != plan.read(root/'costs.json') or plan.identity(study) != data['matrix_id']
            or data['cost_profiles'] != matrix.tables(study)
            or data['mapping']['switch_costs'] != study['costs'] or data['parent_id'] != item['parent_id']
            or not all(v.startswith('measured: ') for v in data['cost_sources'].values())):
        raise ValueError('冻结成本与实测证据不符')
    return study


# Replay resets and cost selection as well as target choices to catch hidden runtime differences.
def verify_decisions(policy, meta, samples, events):
    """Replay the deployed gate, including resets, pressure profiles and switch targets."""
    length = policy.predictor.schema['observation']['window']['samples']
    if length != 5:
        raise ValueError('四调度器回放需要五个采样点')
    buf = deque(maxlen=length)
    current, confirmed = meta['current'], meta['confirmed_ns']
    since = max(confirmed, meta['start_ns'])
    gate = PressureGate(policy.mapping, policy.predictor, buf, initial=meta['initial'])
    for event in events:
        if current != event['current']:
            raise ValueError('策略切换记录不连续')
        if event.get('reset_before'):
            gate.reset()
            buf.clear()
        buf.append(samples[event['sample_ns']])
        score = infer(policy.predictor, current, buf, (since, event['decision_ns']))
        action, reply = gate.evaluate(score, current, since, event['evaluated_ns'], confirmed_ns=confirmed)
        if reply.get('cost_profile') != event.get('cost_profile'):
            raise ValueError('实测与回放使用的成本表不同')
        switched = event['action'] == 'switched'
        if (action == 'ready') != switched or switched and reply['predicted_policy'] != event['after']:
            raise ValueError('无法复现实际动作，停止回放')
        if switched:
            current = event['after']
            confirmed = since = event['confirmed_ns']
            buf.clear()
            gate = PressureGate(policy.mapping, policy.predictor, buf, initial=False)


def audit_auto(root, data, policy):
    verified = 0
    profiles = Counter()
    for block in data['blocks']:
        folder = plan.directory(root, block, 'auto')
        if not (folder/'result.json').is_file():
            continue
        result = plan.read(folder/'result.json')
        if result['status'] != 'completed':
            continue
        events = matrix.lines(folder/'decisions.jsonl')
        moves = [(e['current'], e['after']) for e in events if e['action'] == 'switched']
        if (matrix.handoffs(folder, moves) != result['handoffs']
                or result['trace_sha256'] != runnable_study.trace_digests(folder)):
            raise ValueError(f'执行器交接或决策记录不完整 {folder}')
        runnable_study.check_trace(folder, plan.read(folder/'workload-meta.json'))
        meta = plan.read(folder/'trajectory.json')
        samples = {s.timestamp_monotonic_ns: s for s in observations(folder, policy.predictor, None)}
        verify_decisions(policy, meta, samples, events)
        verified += 1
        windows = [p['window'] for p in result['phases'] if not p['error']]
        for e in events:
            if ('cost_profile' in e and e['action'] != 'discard' and any(
                    w['start_ns'] <= e['evaluated_ns'] < w['end_ns'] for w in windows)):
                profiles[e['cost_profile']] += 1
            if (e.get('decision_rule') != data['decision']['rule']
                    or 'gains' in e and (set(e['gains']) != set(plan.FIXED)
                                         or set(e['raw_scores']) != set(plan.FIXED))):
                raise ValueError(f'候选动作不全 {folder}')
    return verified, profiles


def common(rows):
    groups = defaultdict(dict)
    for row in rows:
        key = row['domain'], row['block'], row['phase']
        if row['mode'] in groups[key]:
            raise ValueError('重复阶段')
        groups[key][row['mode']] = row
    return [g for g in groups.values() if all(m in g and g[m]['passed'] is not None for m in plan.MODES)]


def overview(groups):
    by_mode = {}
    if not groups:
        return by_mode
    for m in plan.MODES:
        rows = [g[m] for g in groups]
        by_mode[m] = dict(passed=sum(r['passed'] for r in rows), n=len(rows),
                          mean_eps=sum(r['back_events_s'] for r in rows)/len(rows),
                          median_p99_ms=median(r['request_p99_us'] for r in rows)/1000)
    return by_mode


def slow_requests(path, start, end, limit, requested):
    """Count by completion time and use the exact nearest-rank P99 budget."""
    count = before = slow = 0
    with path.open(newline='') as stream:
        for line in csv.reader(stream):
            stamp, latency = map(int, line)
            if start <= stamp < end:
                count += 1
                if latency > limit:
                    slow += 1
                    before += stamp < requested
    return dict(requests=count, slow_total=slow, slow_before_request=before,
                p99_budget=count // 100, exceeded_before_request=before > count // 100)


def switch_detail(folder, domain, data, rows):
    """Keep late confirmations visible without crediting them as in-window switches."""
    for row in rows:
        if row['mode'] != 'auto' or row['passed'] is None:
            continue
        trial = plan.directory(folder, {'id': row['block']}, 'auto')
        stage = trial / f"phase-{row['phase']:02d}"
        start, end = row['start_ns'], row['end_ns']
        for event in matrix.lines(trial/'decisions.jsonl'):
            if event['action'] != 'switched' or not start <= event['action_started_ns'] < end:
                continue
            counts = slow_requests(stage/'requests.csv', start, end, data['latency_limit_us'],
                                   event['action_started_ns'])
            if counts['requests'] != row['requests']:
                raise ValueError(f'计分窗口请求数不一致 {stage}')
            yield dict(domain=domain, block=row['block'], scenario=row['scenario'], phase=row['phase'],
                       point=row['scenario'][row['phase']-1], passed=row['passed'],
                       source=event['current'], target=event['after'],
                       request_s=(event['action_started_ns']-start)/1e9,
                       observed_s=(event['first_observed_ns']-start)/1e9,
                       confirmed_s=(event['confirmed_ns']-start)/1e9,
                       late_confirmation=event['confirmed_ns'] >= end, **counts)


def audit_schedulers(root, item, lock, policy):
    artifacts = plan.read(root/'artifacts.json')
    if any(artifacts.get(k) != v for k, v in item['sha256'].items()):
        raise ValueError('归档制品与启动协议不符')
    manifest = scheduler_manifest(artifacts, plan.read(CONFIG)['schedulers'])
    if (lock.get('schedulers') != manifest or manifest != policy.predictor.schedulers
            or lock.get('kernel') != '6.18.66-wisp618'
            or lock['kernel'] != plan.read(root/'machine.json')['uname'][2]):
        raise ValueError('冻结版本、调度器制品或内核与实测不符')


# Validate raw evidence before aggregating any performance improvement.
def generate(root):
    item, lock = plan.read(root/'execution.json'), plan.read(root/'freeze.json')
    policy = load(root/'four.json')
    if (item['version'] != PROTOCOL or plan.identity(item) != lock['execution_id']
            or lock['policy_id'] != policy.policy_id or set(item['tracks']) != {'unseen', 'transfer'}
            or item['matrix'] != matrix.schedule() or item['points'] != matrix.POINTS):
        raise ValueError('泛化复测协议或策略不符')
    audit_schedulers(root, item, lock, policy)
    tour = list(zip(matrix.TOUR, matrix.TOUR[1:]))
    if matrix.handoffs(root/'smoke', tour) != plan.read(root/'smoke/result.json')['handoffs']:
        raise ValueError('12 个方向的交接核验记录不符')
    study = audit_costs(root, item)
    all_rows = []
    switches = Counter()
    diagnostics = {}
    coverage = {}
    details = []
    replayed = 0
    usage = Counter(dict.fromkeys((*PROFILES, 'median'), 0))
    complete = plan.read(root/'status.json')['status'] == 'completed'
    for name in ('unseen', 'transfer'):
        folder = root/name
        data = plan.read(folder/'plan.json')
        if (plan.identity(data) != lock['plans'][name] or data['policy_id'] != policy.policy_id
                or data['mapping'] != asdict(policy.mapping) or data['execution_id'] != lock['execution_id']
                or data['front']['locking'] != (name == 'unseen') or data['rounds'] != 3
                or any(data[k] != v for k, v in item['tracks'][name].items())):
            raise ValueError(f'{name} 计划与冻结不符')
        try:
            verified, profiles = audit_auto(folder, data, policy)
            replayed += verified
            usage.update(profiles)
        except (ValueError, KeyError, TypeError, OSError, RuntimeError) as exc:
            diagnostics[name] = str(exc)
            print(name, '决策核验失败', exc)
            complete = False
        summary = report.generate(folder)
        _, rows, _ = report.load(folder)
        all_rows.extend(dict(r, domain=name) for r in rows)
        resp = summary['response']
        if not (resp['errors'] or summary['recovery']['errors'] or name in diagnostics):
            details.extend(switch_detail(folder, name, data, rows))
        coverage[name] = dict(assessment=summary['assessment'],
                              logged_switches=summary['logged_switches'],
                              in_window_switches=summary['switches'],
                              boundary_phases=[dict(block=r['block'], phase=r['phase'], scenario=r['scenario'])
                                               for r in resp['records'] if r['status'] == 'boundary'])
        for r in resp['records']:
            if r['status'] == 'ok':
                switches.update(f'{a}->{b}' for a, b in zip(r['path'], r['path'][1:]))
        if (resp['errors'] or resp['boundary'] or resp['no_decisions'] or summary['recovery']['errors']
                or summary['common'] != summary['planned']):
            complete = False
    groups = common(all_rows)
    complete = complete and len(groups) == 72 and replayed == 36
    results = overview(groups)
    changes = {key: switches[key] for key in sorted(DIRECTIONS)}
    if details:
        with (root/'switches.csv').open('w', encoding='utf-8', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=list(details[0]))
            writer.writeheader()
            writer.writerows(details)
    plan.save(root/'summary.json', dict(complete=complete, policy_id=policy.policy_id, switches=changes,
              diagnostics=diagnostics, coverage=coverage, replayed=replayed, cost_table_uses=usage,
              common=len(groups), results=results,
              by_domain={k: overview([g for g in groups
              if g['auto']['domain'] == k]) for k in item['tracks']}))
    lines = ['# Wisp 四调度器泛化复测', '', '核验通过。' if complete else '**证据不完整，仅供诊断。**', '',
             f'冻结策略 `{policy.policy_id}`。两种锁配置共 {len(groups)}/72 个五方可比阶段。'
             f'通过动作回放的完整组共 {replayed}/36 场。'
             '每段从共同启动起计 60 秒，计入识别和切换。前台达标要求 P99 ≤ 30 ms 且目标 RPS 偏差 ≤ 2%。',
             '', '| 策略 | 达标 | 各段 P99 中位数 (ms) | 后台平均事件/秒 |',
             '|---|---:|---:|---:|']
    for m, r in results.items():
        lines.append(f"| {m} | {r['passed']}/{r['n']} | {r['median_p99_ms']:.2f} | {r['mean_eps']:.1f} |")
    if results:
        a, d = results['auto'], results['default']
        delta = (a['passed'] - d['passed'])*100/a['n']
        lines += ['', f"Agent 相对 default 达标率变化 {delta:+.2f} 个百分点，"
                  f"后台平均吞吐变化 {(a['mean_eps']/d['mean_eps']-1)*100:+.2f}%。"]
    lines += ['', '[加锁场景](unseen/report.html) · [关闭锁的迁移场景](transfer/report.html)', '',
              '## 分组核验', '']
    for domain, checks in coverage.items():
        lines += [f"- {domain} 记录 {checks['logged_switches']} 次自主切换，"
                  f"其中 {checks['in_window_switches']} 次在同一计分窗口内发起并确认。{checks['assessment']}"]
        for r in checks['boundary_phases']:
            lines.append(f"  - {r['scenario']} 第 {r['block']} 组第 {r['phase']} 段有切换跨界。"
                         "保留性能结果，下表不统计该阶段的任何切换。")
    if details:
        lines += ['', f'[逐次切换记录](switches.csv)包含在计分窗口内发起的 {len(details)} 次动作，'
                  f'其中 {sum(r["late_confirmation"] for r in details)} 次在窗口结束后才确认。'
                  '慢请求按完成时刻统计。每段允许的超限请求数为请求总数的 1% 向下取整。']
    lines += ['', '## 交接标定和实际选用', '',
              '通过回放核验的计分窗口中，各成本表参与评估的次数为 ' +
              '、'.join(f'{name} {count}' for name, count in usage.items()) + '。包括保持决策。', '',
              '每个开发负载独立计算三轮中位数。生效时间为控制器首次观测目标的时间。'
              '自主切换只计可核验的泛化计分窗口，排除强制交接、标定和退出清理。', '',
              '| 方向 | 自主切换次数 |', '|---|---:|']
    lines.extend(f"| {key} | {n} |" for key, n in changes.items())
    for name, profile in study['profiles'].items():
        lines += ['', f"### 开发负载 {profile['point']} · {name}", '',
                  '| 方向 | 观察到生效 (ms) | 稳定确认 (ms) | 前台损失 (s) | 后台损失 (s) |',
                  '|---|---:|---:|---:|---:|']
        for key in changes:
            obs, confirm = (median(r[k] for r in profile['trials'][key])
                            for k in ('observed_ms', 'confirmed_ms'))
            loss = profile['costs'][key]
            lines.append(f"| {key} | {obs:.2f} | {confirm:.2f} | {loss['front_loss_s']:.2f} | "
                         f"{loss['back_loss_s']:.2f} |")
    (root/'report.md').write_text('\n'.join(lines)+'\n')
    print(root/'report.md', lines[2])
    return complete


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    raise SystemExit(int(not generate(parser.parse_args().root)))
