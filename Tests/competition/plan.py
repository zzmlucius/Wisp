"""Portable experiment schedule and result identity. Standard library only."""
import hashlib
import json
import random
import re


FIXED = ('default', 'scx_lavd', 'scx_bpfland', 'scx_rusty')
MODES = (*FIXED, 'auto')
RETURN_THREADS = [[14, 4, 14], [4, 14, 4]]
PROFILES = {'smoke': [[800]], 'full': [[300, 1400, 300], [1400, 300, 1400]],
            'return': [[1050] * len(t) for t in RETURN_THREADS], 'showcase': []}
EXAMPLE_POINTS = ['14/4/650', '4/14/300']
SCENARIOS = {'A': '稳定 A', 'B': '稳定 B', 'ABA': 'A → B → A', 'BAB': 'B → A → B'}


def scenario_names(points):
    if points and len(points) == 3:
        return {**SCENARIOS, 'C': '稳定 C', 'ACA': 'A → C → A'}
    return SCENARIOS


def parse_point(text):
    if not isinstance(text, str) or not re.fullmatch(r'[1-9]\d?/[1-9]\d?/[1-9]\d{0,3}', text):
        raise ValueError('负载点格式应为前台线程/后台线程/RPS，例如 14/4/650')
    front, back, rate = map(int, text.split('/'))
    if max(front, back) > 14:
        raise ValueError('Wisp 对照实验前后台各使用 1 至 14 个线程')
    return rate, back, front


def scenario_track(points, scenario):
    if len(points) not in (2, 3) or len(set(points)) != len(points):
        raise ValueError('需要互不相同的负载点')
    settings = dict(zip('ABC'[:len(points)], map(parse_point, points), strict=True))
    rates, back, front = zip(*(settings[key] for key in scenario))
    return dict(scenario=scenario, rates=list(rates), back_threads=list(back), front_workers=list(front))


def trajectories(profile, points=None):
    if profile == 'showcase':
        for scenario in scenario_names(points):
            yield scenario_track(EXAMPLE_POINTS if points is None else points, scenario)
        return
    if points is not None:
        raise ValueError('--points 仅用于 showcase 场景')
    for i, rates in enumerate(PROFILES[profile]):
        track = dict(rates=list(rates))
        if profile == 'return':
            track['back_threads'] = list(RETURN_THREADS[i])
        yield track


def phase_settings(block):
    rates = block['rates']
    return zip(rates, block.get('back_threads', [None] * len(rates)),
               block.get('front_workers', [None] * len(rates)), strict=True)


def build(profile, rounds, seed, points=None):
    if rounds is None:
        rounds = 3 if profile in ('full', 'showcase') else 1
    if type(rounds) is not int or rounds < 1:
        raise ValueError('轮数必须为正整数')
    rng = random.Random(seed)
    blocks = []
    for repeat in range(1, rounds + 1):
        tracks = list(trajectories(profile, points))
        rng.shuffle(tracks)
        for track in tracks:
            order = list(MODES)
            rng.shuffle(order)
            blocks.append(dict(id=len(blocks) + 1, repeat=repeat, **track, order=order))
    plan = dict(version=1, profile=profile, rounds=rounds, seed=seed, blocks=blocks)
    if profile == 'showcase':
        plan['points'] = list(EXAMPLE_POINTS if points is None else points)
    return plan


def save(path, data):
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + '\n',
                   encoding='utf-8')
    tmp.replace(path)


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def identity(plan):
    encoded = json.dumps(plan, sort_keys=True, allow_nan=False, separators=(',', ':'))
    return hashlib.sha256(encoded.encode()).hexdigest()


def directory(root, block, mode):
    return root / f"block-{block['id']:02}" / mode


def trials(plan):
    """The offline and openEuler runners must consume the same schedule."""
    for block in plan['blocks']:
        for mode in block['order']:
            yield block, mode


def demo(plan, root, *, missing=False):
    """Generate labelled synthetic records with an optional technical failure."""
    plan.update(source='synthetic', runtime_s=60, cooldown_s=30, rps_tolerance=0.02,
                latency_limit_us=30000, simulate_missing=missing)
    if plan['profile'] == 'showcase':
        plan.update(response_version=1, mapping=dict(min_gain=.05))
    root.mkdir(parents=True)
    save(root / 'plan.json', plan)
    key = identity(plan)
    for block, mode in trials(plan):
        folder = directory(root, block, mode)
        folder.mkdir(parents=True)
        phases = []
        if plan['profile'] == 'showcase':
            from .showcase import simulate
            simulate(folder, key, block, mode, missing)
            continue
        for i, (rate, threads, _) in enumerate(phase_settings(block), 1):
            k = (block['id'] + i + MODES.index(mode)) % 5
            phases.append(dict(phase=i, target_rps=rate, back_threads=threads, actual_rps=rate * (0.95 if k == 1 else 1),
                               request_p99_us=16000 + 4000 * k, back_events_s=3000 + 100 * k,
                               error='模拟缺测' if missing and (block['id'], mode, i) == (1, 'scx_rusty', 1) else ''))
        save(folder / 'result.json', dict(plan_id=key, block=block['id'], mode=mode,
             status='completed', restored=True, switches=int(mode == 'auto'),
             decisions=52 * len(phases) if mode == 'auto' else 0, phases=phases))
