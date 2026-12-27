"""Audit the optional four-snapshot collector independently of the model scores."""
import csv
from hashlib import sha256
from itertools import zip_longest
import json
import math
from statistics import median_low
import subprocess
from tempfile import TemporaryDirectory
from pathlib import Path

from Tests.competition import plan

SAMPLING = dict(version=1, interval_ms=250, samples=4, aggregation='median_low')


def trace_digests(folder):
    return {name: sha256((folder/name).read_bytes()).hexdigest() for name in (
        'workload.csv', 'workload-status.jsonl', 'workload-meta.json', 'decisions.jsonl')}


def check_trace(folder, meta, enabled):
    """Check all four read times, their order statistic and the model-visible span."""
    expected = SAMPLING if enabled else None
    if meta.get('runnable_sampling') != expected or meta['interval_ns'] != 10**9:
        raise ValueError(f'运行队列采样配置不符 {folder}')
    index = [col['name'] for col in meta['columns']].index('runnable_per_cpu')
    complete = missing = 0
    previous = 0
    with (folder/'workload.csv').open() as stream, (folder/'workload-status.jsonl').open() as log:
        for tick, record in zip_longest(csv.DictReader(stream), log):
            if tick is None or record is None:
                raise ValueError('运行队列样本与状态行数量不一致')
            entry = json.loads(record)
            stamp = int(tick['timestamp_monotonic_ns'])
            if stamp <= previous or entry['timestamp_monotonic_ns'] != stamp:
                raise ValueError('采样时钟无效')
            status, start, end = entry['indicators'][index]
            value = tick['runnable_per_cpu']
            if not enabled:
                if 'runnable_samples' in entry:
                    raise ValueError('快照组不应使用聚合')
                complete += int(status == 'ok')
                missing += int(status != 'ok')
            elif not previous:
                if status != 'baseline' or entry['runnable_samples'] != [] or value:
                    raise ValueError('首行应为无历史的基线')
            else:
                points = entry['runnable_samples']
                if len(points) != SAMPLING['samples']:
                    raise ValueError('缺少四个采样时点')
                if status == 'incomplete' and not value:
                    missing += 1
                else:
                    if (status != 'ok' or (start, end) != (points[0][0], points[-1][1])
                            or not 125000000 <= start-previous <= 375000000
                            or not start <= stamp <= end
                            or any(not 0 < a <= b or x is None or not math.isfinite(x) or x < 0
                                   for a, b, x in points)
                            or any(a[1] > b[0] or not 125000000 <= b[0]-a[0] <= 375000000
                                   for a, b in zip(points, points[1:]))
                            or float(value) != median_low(p[2] for p in points)):
                        raise ValueError(f'运行队列窗口或下中位数与轨迹不符 {folder} {stamp}')
                    complete += 1
            previous = stamp
    if not complete:
        raise ValueError(f'没有完整运行队列记录 {folder}')
    return dict(complete=complete, incomplete=missing)


def self_check(root, binary):
    folder = root/'collector-check'
    folder.mkdir()
    subprocess.run([binary, '--output', str(folder), '--interval', '1', '--samples', '3',
                    '--runnable-median'], check=True, timeout=10, stdout=subprocess.DEVNULL)
    result = check_trace(folder, plan.read(folder/'workload-meta.json'), True)
    if result['complete'] != 2:
        raise ValueError('采集器自检未取得两个完整窗口')
    print('运行队列自检通过，每秒四次取下中位数。', flush=True)


def diagnostics(rows):
    """Count B→A opportunities without giving credit for end-of-run cleanup."""
    result = {}
    for mode in ('snapshot', 'median'):
        arm = [r for r in rows if r['mode'] == mode]
        planned = [r for r in arm if r['from_b']]
        returns = [r for r in planned if r['initial'] == 'scx_lavd']
        result[mode] = dict(
            b_entries=sum(r.get('target') == 'scx_lavd' and r.get('hit') is True for r in arm if r['point'] == 'B'),
            b_planned=sum(r['point'] == 'B' for r in arm),
            return_planned=len(planned), opportunities=len(returns),
            returned=sum(r.get('target') == 'default' and r['after'] == 'default' for r in returns),
            unsupported=sum(r['unsupported'] == r['decisions'] and r['decisions'] > 0 for r in returns),
            passed=sum(r['passed'] is True for r in returns),
            misses=[[r['block'], r['phase']] for r in planned if r['initial'] != 'scx_lavd'
                    or r.get('target') != 'default' or r['after'] != 'default'],
            tail_switches=sum(r.get('tail_switches', 0) for r in arm),
            outside_b=sum(r['switches'] for r in arm if r['point'] != 'B' and not r['from_b']))
    return result


def assessment(domain):
    before, after = (domain['sampling'][k] for k in ('snapshot', 'median'))
    if domain['whole']['paired'] != domain['planned']:
        return '存在技术缺测，先复核原始证据。'
    if (after['b_entries'] < after['b_planned'] or not after['opportunities']
            or after['returned'] != after['return_planned'] or after['unsupported']):
        return 'B 切入或 B→A 回切未完整复现，建议先排查对应轨迹。'
    if (domain['whole']['delta_pp'] < 0 or domain['by_point']['B']['delta_pp'] < 0
            or after['outside_b'] > before['outside_b'] or after['tail_switches'] > before['tail_switches']):
        return '观察到达标数回退或额外切换，建议先复核退化阶段。'
    return '切入和回切完整，整体及 B 的达标数未下降。证据核验通过后可进入独立盲测。'


def verify_freeze(root, saved):
    """Only reuse the recorded run if the raw data still reproduce its report."""
    from Tests.preload.preload_report import analyze
    if plan.read(root/'status.json') != dict(status='completed', study='compare'):
        raise ValueError('需要已完成的三轮采集对照')
    with TemporaryDirectory() as tmp:
        if not analyze(root, 'compare', output=Path(tmp)) or plan.read(Path(tmp)/'preload.json') != saved:
            raise ValueError('无法用归档证据复现采集对照')
