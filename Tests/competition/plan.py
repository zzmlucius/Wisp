"""Portable experiment schedule and result identity. Standard library only."""
# Persist the shuffled order and score against that exact plan rather than regenerating it later.
import hashlib
import json
import random
import re


FIXED = ('default', 'scx_lavd', 'scx_bpfland', 'scx_rusty')
MODES = (*FIXED, 'auto')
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


def trajectories(profile, points):
    if profile != 'showcase' or not points or len(points) != 3:
        raise ValueError('最终对照需要 A、B、C 三个负载点')
    for scenario in scenario_names(points):
        yield scenario_track(points, scenario)


def phase_settings(block):
    rates = block['rates']
    return zip(rates, block.get('back_threads', [None] * len(rates)),
               block.get('front_workers', [None] * len(rates)), strict=True)


def build(profile, rounds, seed, points):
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
    plan['points'] = list(points)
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
