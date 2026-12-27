"""Offline sensitivity of switch timing to history length, never a new performance score."""
import argparse
from collections import deque
from dataclasses import asdict, replace
import json
from pathlib import Path
from statistics import median

from Agent.Model.features import UnusableWindow, window_vector
from Agent.Model.policy import load_frozen
from Agent.Model.scoring import ScoredWindow
from Agent.Switcher.mapping import Gate, infer
from Agent.Switcher.online import rows

from Tests.competition import plan, selection
from Tests.competition.response import boundaries


def replay(policy, meta, samples, events, length, confirmations, *, verify=False, runtime=False, vote=False,
           vote_gate=None):
    """Stop crediting a proposal after the first divergence in each real policy epoch.

    An alternative action changes the next observations. Only restart at a real
    confirmation, with the original scheduler, never a simulated successor.
    """
    predictor = policy.predictor
    config = replace(policy.mapping, confirmations=confirmations)
    schema = predictor.schema['observation']
    # Short windows are an offline probe outside the frozen five-sample contract.
    schema = dict(schema, window=dict(schema['window'], samples=length))
    buf = deque(maxlen=length)
    current, confirmed = meta['current'], meta['confirmed_ns']
    since = max(confirmed, meta['start_ns'])

    def new_gate(initial):
        if vote:
            from Agent.Switcher.voting import VoteGate
            if not runtime or length != predictor.schema['observation']['window']['samples']:
                raise ValueError('Voting requires the live dual-pressure scoring path')
            return (vote_gate or VoteGate)(config, predictor, buf, initial=initial)
        return Gate(config, initial=initial)

    gate = new_gate(meta['initial'])
    proposed = None
    for event in events:
        if current != event['current']:
            raise ValueError('策略切换记录不连续')
        if event.get('reset_before'):
            gate.reset()
            buf.clear()
        buf.append(samples[event['sample_ns']])
        if runtime:
            score = infer(predictor, current, buf, (since, event['decision_ns']))
        else:
            try:
                v, (start, end) = window_vector(current, list(buf), schema,
                                                 bounds=(since, event['decision_ns']))
                score = ScoredWindow(current, start, end, 'outcomes', predictor.scores_for_vector(current, v))
            except UnusableWindow as exc:
                score = dict(predicted_policy=None, reason=str(exc))
        now = event['evaluated_ns']
        action, reply = gate.evaluate(score, current, since, now, confirmed_ns=confirmed)
        if verify and vote_gate and reply.get('cost_profile') != event.get('cost_profile'):
            raise ValueError('实测与回放使用的成本表不同')
        switched = event['action'] == 'switched'
        if verify and ((action == 'ready') != switched or switched and reply['predicted_policy'] != event['after']):
            raise ValueError('基线无法复现实际动作，停止回放')
        if proposed is None and action == 'ready':
            proposed = dict(at_ns=now, target=reply['predicted_policy'])
            if vote:
                proposed['vote'] = reply.get('vote')
        if switched:
            yield event, proposed
            current = event['after']
            confirmed = since = event['confirmed_ns']
            proposed = None
            gate = new_gate(False)
            buf.clear()
    if proposed is not None:
        yield None, proposed


def compare(root, candidate=None):
    binding = selection.selected(root)
    policy = load_frozen(root / 'policy')
    folder = root / 'showcase'
    schedule = plan.read(folder / 'plan.json')
    if (schedule['source'] != 'live' or schedule['profile'] != 'showcase'
            or schedule['calibration'] != binding or schedule['mapping'] != asdict(policy.mapping)
            or schedule['points'] != binding['points'] or schedule['sample_interval_ms'] != policy.interval_ms
            or schedule['policy_id'] != policy.policy_id or policy.interval_ms != 1000
            or policy.predictor.model_name != 'local-pressure'):
        raise ValueError('需要 1000 ms 的 local-pressure 闭环实测及配套标定快照')
    baseline = (policy.predictor.schema['observation']['window']['samples'], policy.mapping.confirmations)
    trials = {key: [] for key in [baseline, (5, 1), (3, 2), (2, 2), (1, 2)]}
    if candidate is not None:
        if candidate.interval_ms != policy.interval_ms or candidate.predictor.environment != policy.predictor.environment:
            raise ValueError("候选快照环境或时钟不同")
        trials = {baseline: [], (None, candidate.mapping.confirmations): []}
    for block in schedule['blocks']:
        path = plan.directory(folder, block, 'auto')
        result = plan.read(path / 'result.json')
        meta = plan.read(path / 'trajectory.json')
        if (result['plan_id'] != plan.identity(schedule) or result['status'] != 'completed'
                or result['block'] != block['id'] or result['mode'] != 'auto'
                or not result['restored'] or meta['mode'] != 'auto' or meta['policy_id'] != policy.policy_id
                or meta['mapping'] != schedule['mapping']
                or plan.read(path / 'workload-meta.json')['interval_ns'] != policy.interval_ms * 10**6):
            raise ValueError(f'轨迹、策略或采集时钟不匹配 {path}')
        events = [json.loads(line) for line in (path / 'decisions.jsonl').read_text().splitlines()]
        if not events or sum(e['action'] == 'switched' for e in events) != result['switches']:
            raise ValueError(f'决策记录不完整 {path}')
        samples = {s.timestamp_monotonic_ns: s for s in rows(path, policy.predictor, None)}
        periods = boundaries(path, len(block['rates']))
        for key, records in trials.items():
            alt = key[0] is None
            tested = candidate if alt else policy
            settings = (5, key[1]) if alt else key
            for actual, proposed in replay(tested, meta, samples, events, *settings,
                                           verify=key == baseline, runtime=alt):
                anchor = actual['evaluated_ns'] if actual else proposed['at_ns']
                index = next((i for i, (start, end) in enumerate(periods) if start <= anchor < end), None)
                if index is None:
                    raise ValueError('动作位于负载阶段之外，无法计算段内响应时间')
                start, end = periods[index]
                delay = (proposed['at_ns'] - start) / 1e9 if proposed else None
                if not actual:
                    reason = 'extra'
                elif not proposed:
                    reason = 'missed'
                elif proposed['target'] != actual['after'] or not start <= proposed['at_ns'] < end:
                    reason = 'different_target_or_phase'
                else:
                    reason = 'matched'
                records.append(dict(block=block['id'], phase=index+1, point=block['scenario'][index],
                                    actual=actual['after'] if actual else None, delay_s=delay,
                                    target=proposed['target'] if proposed else None, status=reason))
    output = []
    for (length, count), records in trials.items():
        ready = [r['delay_s'] for r in records if r['status'] == 'matched' and r['point'] == 'B']
        output.append(dict(samples=length, confirmations=count, matched_B=len(ready),
                           median_B_s=median(ready) if ready else None, records=records))
    return dict(policy_id=policy.policy_id, plan_id=plan.identity(schedule), results=output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    output = compare(args.archive)
    if args.json:
        print(json.dumps(output, allow_nan=False, indent=2))
        return
    print('离线回放，只比较已观测策略期间的首次建议，不估算改变动作后的成绩。')
    for row in output['results']:
        extra = [r for r in row['records'] if r['status'] != 'matched']
        delay = row['median_B_s']
        print(row['samples'], '秒窗，确认', row['confirmations'], '次，B 同段同目标', row['matched_B'],
              '次，就绪中位秒', round(delay, 3) if delay is not None else '无', '其余差异', extra)


if __name__ == '__main__':
    main()
