"""Audit the four snapshots per second used in the final evaluation."""
# Check raw subsecond samples and their aggregation so timing bias remains visible in the evidence.
import csv
from hashlib import sha256
from itertools import zip_longest
import json
import math
from statistics import median_low
import subprocess

from Tests.competition import plan

SAMPLING = dict(version=1, interval_ms=250, samples=4, aggregation='median_low')


def trace_digests(folder):
    return {name: sha256((folder/name).read_bytes()).hexdigest() for name in (
        'workload.csv', 'workload-status.jsonl', 'workload-meta.json', 'decisions.jsonl')}


def check_trace(folder, meta):
    """Check all four read times, their order statistic and the model-visible span."""
    if meta.get('runnable_sampling') != SAMPLING or meta['interval_ns'] != 10**9:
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
            if not previous:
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
    result = check_trace(folder, plan.read(folder/'workload-meta.json'))
    if result['complete'] != 2:
        raise ValueError('采集器自检未取得两个完整窗口')
    print('运行队列自检通过，每秒四次取下中位数。', flush=True)
