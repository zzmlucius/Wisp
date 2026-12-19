"""Portable experiment schedule and result identity. Standard library only."""
import hashlib
import json
import random


FIXED = ('default', 'scx_lavd', 'scx_bpfland', 'scx_rusty')
MODES = (*FIXED, 'auto')
RETURN_THREADS = [[14, 4, 14], [4, 14, 4]]
PROFILES = {'smoke': [[800]], 'full': [[300, 1400, 300], [1400, 300, 1400]],
            'return': [[1050] * len(t) for t in RETURN_THREADS]}


def trajectories(profile):
    for i, rates in enumerate(PROFILES[profile]):
        track = dict(rates=list(rates))
        if profile == 'return':
            track['back_threads'] = list(RETURN_THREADS[i])
        yield track


def phase_settings(block):
    rates = block['rates']
    return zip(rates, block.get('back_threads', [None] * len(rates)), strict=True)


def build(profile, rounds, seed):
    if rounds is None:
        rounds = 3 if profile == 'full' else 1
    if type(rounds) is not int or rounds < 1:
        raise ValueError('轮数必须为正整数')
    rng = random.Random(seed)
    blocks = []
    for repeat in range(1, rounds + 1):
        tracks = list(trajectories(profile))
        rng.shuffle(tracks)
        for track in tracks:
            order = list(MODES)
            rng.shuffle(order)
            blocks.append(dict(id=len(blocks) + 1, repeat=repeat, **track, order=order))
    return dict(version=1, profile=profile, rounds=rounds, seed=seed, blocks=blocks)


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
    root.mkdir(parents=True)
    save(root / 'plan.json', plan)
    key = identity(plan)
    for block, mode in trials(plan):
        folder = directory(root, block, mode)
        folder.mkdir(parents=True)
        phases = []
        for i, (rate, threads) in enumerate(phase_settings(block), 1):
            k = (block['id'] + i + MODES.index(mode)) % 5
            phases.append(dict(phase=i, target_rps=rate, back_threads=threads, actual_rps=rate * (0.95 if k == 1 else 1),
                               request_p99_us=16000 + 4000 * k, back_events_s=3000 + 100 * k,
                               error='模拟缺测' if missing and (block['id'], mode, i) == (1, 'scx_rusty', 1) else ''))
        save(folder / 'result.json', dict(plan_id=key, block=block['id'], mode=mode,
             status='completed', restored=True, switches=int(mode == 'auto'),
             decisions=52 * len(phases) if mode == 'auto' else 0, phases=phases))
