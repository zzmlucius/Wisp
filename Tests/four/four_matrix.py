"""Shared steady controls, timed handoffs and equivalent losses at three development loads."""
# Matched hold controls separate transition losses from the target scheduler's steady performance.
from contextlib import closing, contextmanager
from itertools import product
import json
from random import Random
from statistics import median
import time
from types import SimpleNamespace

from Agent.Model.features import UnusableWindow, observation_contract, window_vector
from Agent.Switcher.online import rows as observations
from Agent.Switcher import runtime
from Agent.Preload.four.artifacts import scheduler_manifest
from Agent.Switcher.gate import PROFILES, center, pressure
from Agent.Model.four import CONFIG, DIRECTIONS, load
from Tests.four import runnable_study
from Tests.competition import fixed_window, live, plan, recovery
from Tests.competition.response import NS

POINTS = dict(steady='4/8/300', background='4/14/300', foreground='14/4/650')
REPEATS = 3
HORIZON = 30
D, L, B, R = plan.FIXED
TOUR = (D, L, D, B, D, R, L, B, L, R, B, R, D)


def transition(owner, source, target, folder):
    """Keep A→A and B→B continuously running. Never reload the held scheduler."""
    controller = owner.controller
    controller.verify(owner.state)
    begin = time.monotonic_ns()
    if source != target:
        if controller.active:
            error = controller.stop()
            if error:
                raise RuntimeError(error)
        owner.state = controller.select(target, folder / "switch.log")
    controller.verify(owner.state)
    return dict(begin_ns=begin, confirmed_ns=time.monotonic_ns(), after=owner.state)


def schedule():
    rng = Random(618)
    jobs = []
    for repeat in range(1, REPEATS + 1):
        # Rotate all three load blocks through early/middle/late positions.
        for profile in PROFILES[repeat-1:] + PROFILES[:repeat-1]:
            arms = list(product(plan.FIXED, repeat=2))
            rng.shuffle(arms)
            jobs.extend(dict(profile=profile, point=POINTS[profile], repeat=repeat,
                             source=a, target=b) for a, b in arms)
    return jobs


def lines(path):
    return [json.loads(s) for s in path.read_text().splitlines()]


def handoffs(folder, expected):
    path = folder / 'handoffs.jsonl'
    rows = lines(path) if path.exists() else []
    if [(r['source'], r['target']) for r in rows] != expected or any(
            not r['begin_ns'] <= r['observed_ns'] <= r['confirmed_ns'] for r in rows):
        raise RuntimeError(f'切换记录或时钟不完整 {folder}')
    for name in plan.FIXED[1:]:
        events = lines(folder/name/'preload.jsonl')
        requests = [e for e in events if e['event'] == 'request']
        acks = [e for e in events if e['event'] == 'attached']
        entries = [r for r in rows if r['target'] == name]
        if (not any(e['event'] == 'ready' for e in events)
                or [e['pid'] for e in events if e['event'] == 'spawn'] !=
                   [e['pid'] for e in events if e['event'] == 'stopped']
                or len(requests) != len(entries) or len(requests) != len(acks)
                or any(e.get('unexpected') or e['event'] == 'cold_fallback' for e in events)):
            raise RuntimeError(f'预加载未命中或异常退出 {folder/name}')
        for req, ack, entry in zip(requests, acks, entries, strict=True):
            if (not req['hit'] or req['pid'] != ack['pid']
                    or not entry['begin_ns'] <= req['ns'] <= ack['ns'] <= entry['confirmed_ns']):
                raise RuntimeError(f'预加载实例或挂载回执与交接不符 {folder/name}')
    return rows


def smoke(root, cfg, interrupts, paths):
    folder = root/'smoke'
    folder.mkdir()
    with runtime.activated(cfg, folder, interrupts, paths) as ctrl:
        owner = SimpleNamespace(controller=ctrl, state=live.default_state(ctrl))
        for a, b in zip(TOUR, TOUR[1:]):
            print('交接核验', a, '→', b, flush=True)
            transition(owner, a, b, folder)
    final = live.default_state(live.Scheduler())
    receipts = handoffs(folder, list(zip(TOUR, TOUR[1:])))
    plan.save(folder/'result.json', dict(handoffs=receipts, final=final))


def post_window(stage, row, action):
    # The probe compresses within integer seconds of sysbench exec. Anchoring
    # the 30s boundary there gives exact event counts, without interpolation.
    children = plan.read(stage/'execution.json')['children']
    origin = children['back']['exec_monotonic_ns']
    start = origin + HORIZON*NS
    end = start + HORIZON*NS
    if row['error'] or not 0 <= action['begin_ns'] - start <= NS//10 or action['confirmed_ns'] >= end:
        raise ValueError(row['error'] or '动作时间不在约定窗口')
    scoring = dict(window=fixed_window.WINDOW, runtime_s=fixed_window.RUN_S,
                   latency_limit_us=30000, rps_tolerance=.02)
    bins = recovery.windows(stage/'requests.csv', children['front'], origin, row, scoring)
    post = [b for b in bins if b['end_s'] > HORIZON]
    events = fixed_window.event_counts(stage/'events.csv', children['back'], row['back_threads'],
                                       row['native']['back']['total_events'], start, end)
    if not events or len(post) * recovery.STEP != HORIZON:
        raise ValueError('不完整的 30 秒切换观测')
    return dict(pass_s=recovery.STEP * sum(b['passed'] for b in post), events=events,
                bins=post, offset_ms=(action['begin_ns']-start)/1e6)


@contextmanager
def collect(folder, cfg, options, interrupts):
    jobs = []
    spec = dict(cpus=cfg['cpus'], sample_interval_s=1, collector=dict(options, runnable_median=True))
    try:
        live.collector.start(jobs, spec, folder, {}, interrupts)
        yield
    finally:
        if jobs:
            with interrupts.defer():
                code = live.collector.stop(jobs[0])
            if code and not interrupts.requested:
                raise RuntimeError(f'压力采集器提前退出 {folder}')


def before_pressure(folder, source):
    """Use only fully observed five-second windows before the scheduled action."""
    stage = folder/'phase-01'
    children = plan.read(stage/'execution.json')['children']
    begin = max(c['exec_monotonic_ns'] for c in children.values()) + 5*NS
    end = children['back']['exec_monotonic_ns'] + HORIZON*NS
    meta = plan.read(folder/'workload-meta.json')
    if meta.get('runnable_sampling') != runnable_study.SAMPLING or meta['interval_ns'] != NS:
        raise ValueError('标定采集节拍不符')
    schema = observation_contract(profile='pressure')
    model = SimpleNamespace(schema=schema)
    samples = [s for s in observations(folder, model, None) if begin < s.timestamp_monotonic_ns <= end]
    vectors = []
    for i in range(5, len(samples)+1):
        try:
            v, _ = window_vector(source, samples[i-5:i], schema, bounds=(begin, end), skip_unusable=True)
        except UnusableWindow:
            continue
        vectors.append(pressure(v, schema))
    if len(vectors) < 3:
        raise ValueError(f'动作前缺少有效的五秒压力窗口 {folder}')
    return center(vectors)


def measure(folder, job, cfg, interrupts, paths, options):
    folder.mkdir(parents=True)
    a, b = job['source'], job['target']
    rows = []
    stage = folder/'phase-01'
    action = deadline = None
    with runtime.activated(cfg, folder, interrupts, paths) as ctrl:
        state = live.default_state(ctrl) if a == D else ctrl.select(a, folder/'initial.log')
        owner = SimpleNamespace(controller=ctrl, state=state)
        with collect(folder, cfg, options, interrupts), closing(
                live.phases(folder, [cfg], owner, interrupts, rows)) as phases:
            for _ in phases:
                if deadline is None:
                    back = plan.read(stage/'execution.json')['children']['back']
                    deadline = back['exec_monotonic_ns'] + HORIZON*NS
                if action is None and time.monotonic_ns() >= deadline:
                    action = transition(owner, a, b, folder)
                    plan.save(folder/'action.json', action)
                time.sleep(.01)
        ctrl.verify(owner.state)
    live.default_state(live.Scheduler())
    expected = ([(D, a)] if a != D else []) + ([(a, b)] if a != b else [])
    moves = handoffs(folder, expected)
    if not action or len(rows) != 1:
        raise RuntimeError(f'缺少完整负载或定时动作 {folder}')
    result = dict(**job, pressure=before_pressure(folder, a), before=state, action=action,
                  handoffs=moves, evidence=rows[0]['evidence_sha256'],
                  **post_window(stage, rows[0], action))
    plan.save(folder/'result.json', result)
    return result


# Compare switched runs against matched hold controls and clamp median losses to nonnegative costs.
def estimate_point(rows):
    by_arm = {(r['repeat'], r['source'], r['target']): r for r in rows}
    costs, raw = {}, {}
    for key in sorted(DIRECTIONS):
        a, b = key.split('->')
        trials = []
        for i in range(1, REPEATS + 1):
            aa, ab, bb = by_arm[i,a,a], by_arm[i,a,b], by_arm[i,b,b]
            edge = ab['handoffs'][-1]
            if ((edge['source'], edge['target']) != (a, b)
                    or not edge['begin_ns'] <= edge['observed_ns'] <= edge['confirmed_ns']
                    or min(x['events'] for x in (aa, ab, bb)) <= 0):
                raise ValueError(f'方向或计数错误 {key}')
            trials.append(dict(repeat=i, front_loss_s=bb['pass_s'] - ab['pass_s'],
                back_loss_s=HORIZON*(bb['events'] - ab['events'])/aa['events'],
                observed_ms=(edge['observed_ns'] - edge['begin_ns'])/1e6,
                confirmed_ms=(edge['confirmed_ns'] - edge['begin_ns'])/1e6))
        raw[key] = trials
        costs[key] = {k: max(0., median(t[k] for t in trials)) for k in ('front_loss_s', 'back_loss_s')}
    centers = {p: center([r['pressure'] for r in rows if r['source'] == p]) for p in plan.FIXED}
    return dict(point=rows[0]['point'], centers=centers, trials=raw, costs=costs)


def aggregate_costs(by_profile):
    """The fallback when multiple pressure centers are equally close."""
    return {direction: {metric: median(p['costs'][direction][metric] for p in by_profile.values())
                        for metric in ('front_loss_s', 'back_loss_s')}
            for direction in sorted(DIRECTIONS)}


def estimate(rows):
    def key(r):
        return r['profile'], r['point'], r['repeat'], r['source'], r['target']

    jobs = schedule()
    if len(rows) != len(jobs) or set(map(key, rows)) != set(map(key, jobs)):
        raise ValueError('三个开发负载分别需要三轮完整 4×4 对照')
    by_profile = {name: estimate_point([r for r in rows if r['profile'] == name])
                  for name in PROFILES}
    costs = aggregate_costs(by_profile)
    return dict(horizon_s=HORIZON, profiles=by_profile, costs=costs, evidence_id=plan.identity(rows))


def tables(study):
    return {name: dict(centers=p['centers'], costs=p['costs']) for name, p in study['profiles'].items()}


# Bind all measured directions and scheduler artifacts into a new immutable policy identity.
def freeze(root, base, rows):
    study = estimate(rows)
    data = plan.read(base)
    if data['mapping']['horizon_s'] != HORIZON:
        raise ValueError('成本窗口与策略不符')
    data['parent_id'] = data.pop('policy_id')
    data['schedulers'] = scheduler_manifest(plan.read(root/'artifacts.json'), plan.read(CONFIG)['schedulers'])
    data['matrix_id'] = plan.identity(study)
    data['mapping']['switch_costs'] = study['costs']
    data['cost_profiles'] = tables(study)
    data['cost_sources'] = {k: f'measured: 3 loads x 3x30s {data["matrix_id"]}' for k in sorted(DIRECTIONS)}
    plan.save(root/'costs.json', study)
    plan.save(root/'four.json', dict(policy_id=plan.identity(data), **data))
    return load(root/'four.json')
