"""Development only. Stop at the first proposal per fixed run or real policy epoch."""
from collections import Counter, defaultdict, deque
from dataclasses import replace
import json

from Agent.Model.features import read_json
from Agent.Switcher.mapping import infer
from Agent.Switcher.online import rows
from Agent.Switcher.voting import VoteGate
from Agent.Model.four import FourPressure
from Tests.preload.window_replay import replay


def decide(policy, current, raw):
    ticks, (start, end) = raw
    samples = deque(maxlen=5)
    # Fixed-policy runs start after the scheduler has settled. Model an already
    # resident source for every origin, including SCX, just like runtime_action.
    gate = VoteGate(replace(policy.mapping, residence_s=0), policy.predictor, samples, initial=True)
    for t in ticks:
        now = max(t.timestamp_monotonic_ns, *(e for _, _, e in t.windows.values()))
        if not start < now <= end:
            gate.reset()
            samples.clear()
            continue
        samples.append(t)
        window = infer(policy.predictor, current, samples, (start, now))
        status, reply = gate.evaluate(window, current, start, now)
        if status == 'ready':
            return reply['predicted_policy']
    return current


def score(bank, row, policy, result):
    target = decide(policy, row.current, bank.raw[row.run_id])
    if target != row.current:
        result['switches'][f'{row.current}->{target}'] += 1
    passed = row.passed if target == row.current else bool(row.targets[target].candidate_score)
    for key in ('all', row.current):
        counts = result[key]
        counts['n'] += 1
        counts['before'] += row.passed
        counts['after'] += passed
        counts['harms'] += row.passed and not passed
        counts['rescues'] += not row.passed and passed


def review(data, reference, candidate, build):
    result = {}
    groups = defaultdict(list)
    for name, bank in data.items():
        result[name] = {k: defaultdict(Counter) for k in ('fit', 'held', 'previous')}
        for row in bank.rows:
            score(bank, row, candidate, result[name]['fit'])
            score(bank, row, reference, result[name]['previous'])
            groups[bank.points[row.config_id][:2]].append((name, row))
    # Withhold the same thread combination across populations, rates and repeats.
    for pair, group in groups.items():
        models = build(data, reference.predictor, lambda point: point[:2] == pair)
        held = replace(candidate, predictor=FourPressure(models))
        for name, row in group:
            score(data[name], row, held, result[name]['held'])
    return result


def dynamic(archive, reference, candidate):
    plan = read_json(archive / 'plan.json')
    if plan['study'] != 'compare' or plan['policy_id'] != reference.policy_id:
        raise ValueError('需要原双窗开发对照')
    totals = Counter()
    for block in plan['blocks']:
        folder = archive / f"block-{block['id']:02}" / 'median'
        trial, meta = (read_json(folder / name) for name in ('result.json', 'trajectory.json'))
        if (trial['status'] != 'completed' or not trial['restored']
                or meta['policy_id'] != reference.policy_id or trial['mode'] != 'median'):
            raise ValueError('开发执行记录不匹配')
        samples = {s.timestamp_monotonic_ns: s for s in rows(folder, reference.predictor, None)}
        events = [json.loads(s) for s in (folder / 'decisions.jsonl').read_text().splitlines()]
        args = meta, samples, events, 5, candidate.mapping.confirmations
        list(replay(reference, *args, runtime=True, vote=True, verify=True))
        totals['runs'] += 1
        for actual, proposed in replay(candidate, *args, runtime=True, vote=True):
            if actual is None:
                totals['extra'] += 1
            elif proposed is None:
                totals['missed'] += 1
            elif actual['after'] != proposed['target']:
                totals['changed'] += 1
            else:
                totals['matched_target'] += 1
    return totals
