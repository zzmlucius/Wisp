"""Recompute all available directed switch losses using audited AA/AB/BA/BB trials."""
from collections import defaultdict
from dataclasses import replace
from itertools import combinations
from math import ceil, isfinite
from statistics import median

from Agent.Model.features import POLICIES, read_json
from Agent.Model.four import CONFIG, DIRECTIONS
from Tests.calibration.transition_report import audit_all


def pairs():
    """Each experiment already measures both directions, including SCX-to-SCX."""
    return list(combinations(POLICIES, 2))


def measured(directory, horizon):
    config = read_json(CONFIG)
    header = read_json(directory/'plan.json')
    pair = header.get('base', 'default'), header['other']
    if (header['study'] != 'transition-v1' or header['profile'] != 'full'
            or set(pair) not in [set(p) for p in pairs()]
            or header['cpus'] != config['cpus']
            or any(header[k] != config[k] for k in ('latency_limit_us', 'rps_tolerance'))):
        raise ValueError(f'不兼容的切换标定 {directory}')
    for p, label in zip(pair, ('base_ops', 'ops')):
        if p != 'default' and header[label] != config['schedulers'][p]['ops']:
            raise ValueError('调度器版本不符')
    _, _, rows, errors, missing = audit_all(directory)
    if errors or missing:
        raise ValueError(f'切换原始记录未通过复核 {directory}')
    groups = defaultdict(list)
    for r in rows:
        if r['horizon_s'] == horizon:
            groups[r['direction'], r['point'] or r['rate']].append(r)
    estimates = defaultdict(list)
    for (direction, _), runs in groups.items():
        if len(runs) < 3 or sum(r['net_win'] for r in runs) <= len(runs)/2:
            continue
        estimates[direction].append(dict(
            front_loss_s=max(0., median(r['front_loss_s'] for r in runs)),
            back_loss_s=max(0., median(r['back_loss_s_est'] for r in runs))))
    return {d: {k: max(x[k] for x in trials) for k in trials[0]} for d, trials in estimates.items()}


def complete(mapping, starts, measured_costs, labels, *, strict=False):
    """Estimate missing directions explicitly. Never silently price them at zero."""
    costs = dict(measured_costs)
    sources = dict(labels)
    if set(costs) != set(sources) or not set(costs) <= DIRECTIONS:
        raise ValueError('成本来源或方向不符')
    if strict and set(costs) != DIRECTIONS:
        raise ValueError(f'缺少直接标定 {sorted(DIRECTIONS-set(costs))}')
    enter = costs['default->scx_lavd']
    leave = costs['scx_lavd->default']
    if set(starts) != set(POLICIES[1:]) or any(
            not v or not all(isfinite(t) and t > 0 for t in v) for v in starts.values()):
        raise ValueError('缺少启动时序')
    extra = {p: sorted(v)[ceil(.95 * len(v))-1] for p, v in starts.items()}
    for key in sorted(DIRECTIONS - costs.keys()):
        a, b = key.split('->')
        stop = costs.get(f'{a}->default', leave)
        start = costs.get(f'default->{b}', enter)
        # One leg for a return or entry. SCX-to-SCX has both legs, not two
        # complete dwell periods. Charge an allowance only on unmeasured entry.
        if a == 'default':
            costs[key] = {k: enter[k] + extra[b] for k in enter}
            sources[key] = 'proxy: LAVD entry + target startup p95'
        elif b == 'default':
            costs[key] = dict(leave)
            sources[key] = 'proxy: LAVD detach'
        else:
            costs[key] = {k: start[k]+stop[k] for k in enter}
            sources[key] = f'proxy: {a}->default + default->{b}'
        if not any(costs[key].values()):
            raise ValueError(f'无法估算非零成本 {key}')
    return replace(mapping, switch_costs=costs), sources, extra


def calibrate(mapping, starts, archives, *, strict=False):
    direct, labels = {}, {}
    for folder in archives:
        for direction, loss in measured(folder, mapping.horizon_s).items():
            if direction in direct:
                raise ValueError(f'重复的直接标定 {direction}')
            direct[direction] = loss
            labels[direction] = 'measured: ' + folder.parent.name + '/' + folder.name
    return complete(mapping, starts, direct, labels, strict=strict)
