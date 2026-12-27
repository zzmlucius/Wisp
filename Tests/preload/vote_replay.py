"""Replay only the first proposal of each recorded scheduler epoch on development traces."""
import argparse
import json
from pathlib import Path
from statistics import median

from Agent.Model.policy import load_frozen
from Agent.Switcher.online import rows
from Agent.Switcher.voting import settings
from Tests.competition import contract, plan, response
from Tests.preload.window_replay import replay
from Tests.preload.window_candidate import original


def compare_trial(folder, policy, data, block, mode):
    trial = plan.read(folder/'result.json')
    meta = plan.read(folder/'trajectory.json')
    events = [json.loads(line) for line in (folder/'decisions.jsonl').read_text().splitlines()]
    if (trial['status'] != 'completed' or not trial['restored'] or trial['mode'] != mode
            or trial['block'] != block['id'] or trial['plan_id'] != plan.identity(data)
            or meta['policy_id'] != policy.policy_id or meta['mapping'] != data['mapping']
            or plan.read(folder/'workload-meta.json')['interval_ns'] != policy.interval_ms * 10**6
            or not events or any('decision_rule' in e for e in events)):
        raise ValueError(f'需要完整的原版 Agent 轨迹 {folder}')
    response.changes(events, trial['switches'], require_clocks=True)
    periods = response.boundaries(folder, len(block['rates']))
    samples = {s.timestamp_monotonic_ns: s for s in rows(folder, policy.predictor, None)}
    args = policy, meta, samples, events, 5, policy.mapping.confirmations
    # Reject mismatched archives before considering any alternative action.
    list(replay(*args, runtime=True, verify=True))
    records = []
    for actual, proposed in replay(*args, runtime=True, vote=True):
        t = actual['evaluated_ns'] if actual else proposed['at_ns']
        i = next((i for i, (start, end) in enumerate(periods) if start <= t < end), None)
        if i is None:
            raise ValueError('动作位于负载阶段之外')
        start, end = periods[i]
        if not actual:
            status = 'extra'
        elif not proposed:
            status = 'missed'
        elif proposed['target'] != actual['after'] or not start <= proposed['at_ns'] < end:
            status = 'different_target_or_phase'
        else:
            status = 'matched'
        records.append(dict(block=block['id'], phase=i+1, point=block['scenario'][i], status=status,
                            actual=actual['after'] if actual else None, proposed=proposed,
                            before_s=(t-start)/1e9 if actual else None,
                            after_s=(proposed['at_ns']-start)/1e9 if proposed else None))
    return len(events), records


def compare(archive, candidate):
    item = original(candidate)
    policy = load_frozen(candidate/'policy')
    root = archive/'compare' if (archive/'execution.json').is_file() else archive
    data = plan.read(root/'plan.json')
    if root == archive:
        contract.validate_record(root, data)
        if data['candidate']['id'] != item['id']:
            raise ValueError('候选不同')
    else:
        from Tests.preload.preload_study import schedules
        execution = plan.read(archive/'execution.json')
        expected = schedules(item, 'compare')['compare']
        if (execution['base'] != item['id'] or data['execution_id'] != plan.identity(execution)
                or data['study'] != 'compare' or any(data[k] != v for k, v in expected.items())):
            raise ValueError('只接受同一候选的开发冷暖对照')
    if (data['source'] != 'live' or data['kernel'] != '6.18.66-wisp618'
            or any(data[k] != item[k] for k in ('policy_id', 'mapping', 'sample_interval_ms', 'points'))):
        raise ValueError('开发计划、模型或环境不同')
    groups = {}
    for block, mode in plan.trials(data):
        if mode in plan.FIXED:
            continue
        n, records = compare_trial(plan.directory(root, block, mode), policy, data, block, mode)
        group = groups.setdefault(mode, dict(events=0, trials=0, records=[]))
        group['events'] += n
        group['trials'] += 1
        group['records'].extend(records)
    return dict(policy_id=policy.policy_id, decision=settings(), plan_id=plan.identity(data), groups=groups)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('--candidate', type=Path, default=Path('TestData/models/night1.wXmuQLQn/dual-rc1'))
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    result = compare(args.archive, args.candidate)
    if args.json:
        print(json.dumps(result, indent=2, allow_nan=False))
        return
    print('离线就绪时间，按真实策略周期首次建议比较。无法推算切换后的业务成绩。')
    for mode, group in result['groups'].items():
        records = group['records']
        print(mode, group['trials'], '条轨迹，决策', group['events'], '条，差异',
              [r for r in records if r['status'] != 'matched'])
        for point in 'ABC':
            matched = [r for r in records if r['point'] == point and r['status'] == 'matched']
            if matched:
                print(point, '同段同目标', len(matched), '提前', sum(r['after_s'] < r['before_s'] for r in matched),
                      '就绪中位秒', *[round(median(r[k] for r in matched), 3) for k in ('before_s', 'after_s')])


if __name__ == '__main__':
    main()
