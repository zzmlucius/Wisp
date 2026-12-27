"""One common, left-closed scoring interval for both workloads and all arms."""
# Foreground requests and background events must use exactly the same half-open time interval.
import csv
import math
import os
from pathlib import Path
import subprocess
import time

from .plan import read
from .response import NS

RUN_S = 65
SCORE_S = 60
WINDOW = dict(version=1, run_s=RUN_S, score_s=SCORE_S, origin='max_exec_monotonic_ns',
              interval='[start,end)', front='completed_requests', back='completed_events')


# Reject compressed event records that straddle a scoring boundary.
def event_counts(path, child, threads, expected, start, end):
    """The probe compacts only spans that lie wholly on one side of each boundary."""
    last = {}
    total = inside = 0
    with path.open(newline='') as stream:
        for record in csv.reader(stream):
            worker, first, final, count = map(int, record)
            if (not 0 <= worker < threads or count <= 0 or first > final
                    or not child['exec_monotonic_ns'] <= first <= final <= child['exit_monotonic_s'] * NS
                    or first < last.get(worker, 0) or (count == 1 and first != final)):
                raise ValueError('sysbench 事件数或时钟非法')
            if first < start <= final or first < end <= final:
                raise ValueError('sysbench 压缩记录跨越计分边界')
            last[worker] = final
            total += count
            if start <= first < end:
                inside += count
    if len(last) != threads or total != expected:
        raise ValueError(f'sysbench 轨迹与原生总数或线程数不符 {total}/{expected}')
    return inside


def build_probe(root, program):
    """Check the guest package's timer and counters before committing hours of testing."""
    from Tests.Bench.Mixbench.mixbench_runner.results import parse_back

    if program != '/usr/bin/sysbench':
        raise ValueError('共同窗口需要来宾 /usr/bin/sysbench')
    binary = root.resolve()/'sysbench-events.so'
    source = Path(__file__).with_name('sysbench_events.c')
    subprocess.run(['gcc', '-std=gnu11', '-O2', '-shared', '-fPIC', '-Wall', '-Wextra',
                    str(source), '-o', str(binary), '-ldl', '-pthread'], check=True)
    trace, log = root/'probe-events.csv', root/'probe-sysbench.log'
    with log.open('xb') as stream:
        stamp = time.monotonic_ns()
        env = dict(os.environ, LC_ALL='C', LD_PRELOAD=str(binary), WISP_BACK_EXEC_NS=str(stamp),
                   WISP_BACK_THREADS='2', WISP_BACK_TRACE=str(trace.resolve()))
        subprocess.run([program, 'cpu', '--threads=2', '--time=2', '--cpu-max-prime=20000',
                        '--rate=0', '--events=0', '--report-interval=1', 'run'],
                       env=env, stdout=stream, stderr=subprocess.STDOUT, timeout=15, check=True)
    count = parse_back(log)['total_events']
    child = dict(exec_monotonic_ns=stamp, exit_monotonic_s=time.monotonic())
    event_counts(trace, child, 2, count, stamp, stamp+SCORE_S*NS)
    return binary


def configure(cfg, probe):
    if (cfg['runtime_s'] != SCORE_S or cfg['synchronization']['max_start_skew_s'] > .1
            or cfg['back']['program'] != '/usr/bin/sysbench'):
        raise ValueError('固定窗口要求原 60 秒配置及不超过 100 ms 的启动偏差')
    cfg['runtime_s'] = cfg['_front']['workload']['runtime_s'] = RUN_S
    cfg['_back_probe'] = str(probe)


def requests(stage, child, start, end, front):
    from .recovery import percentile

    all_values, values = [], []
    with (stage/'requests.csv').open(newline='') as stream:
        for record in csv.reader(stream):
            stamp, latency = map(int, record)
            if (not child['exec_monotonic_ns'] <= stamp <= child['exit_monotonic_s']*NS or latency <= 0):
                raise ValueError('前台请求时间或延迟无效')
            all_values.append(latency)
            if start <= stamp < end:
                values.append(latency)
    if (not values or percentile(all_values) != front['request_p99_us']
            or abs(len(all_values)/RUN_S - front['avg_rps']) > .005001):
        raise ValueError('前台窗口无请求或轨迹与原生 P99、RPS 不符')
    return len(values), percentile(values), len(all_values)


# Use the common execution interval for both foreground latency and background event counts.
def measure(stage, execution, sync, row):
    """Retain the native 65 s result and re-derive the primary score from both traces."""
    from Tests.Bench.Mixbench.mixbench_runner import results

    launch = read(stage/'launch.json')
    commands = launch['commands']
    children = execution['children']
    if (execution['status'] != 'completed' or set(children) != {'front', 'back'}
            or any(children[k]['command'] != commands[k] for k in children)
            or any(commands['front'][commands['front'].index(flag)+1] != str(value)
                   for flag, value in [('-r', RUN_S), ('-R', row['target_rps']), ('-t', row['front_workers'])])
            or commands['back'][:2] != ['/usr/bin/sysbench', 'cpu']
            or f'--time={RUN_S}' not in commands['back']
            or f"--threads={row['back_threads']}" not in commands['back']
            or not launch.get('back_probe')):
        raise ValueError('共同窗口启动参数异常')
    native = stage/'front-native.json'
    if ('-j' in commands['front']) != native.is_file():
        raise ValueError('schbench 原生 JSON 与启动参数不符')
    front, _ = results.parse_front(stage/'front.log', native if native.exists() else None, RUN_S)
    back = results.parse_back(stage/'back.log')
    cfg = dict(case='mixed', runtime_s=RUN_S, synchronization=sync)
    timing, issues = results.synchronization(execution, cfg, back)
    row.update(native=dict(front=front, back=back, issues=issues), timing=timing)
    # A late frontend exit remains a native warning. Require both children
    # alive through the entire scored interval in addition to the overlap check.
    start = max(c['exec_monotonic_ns'] for c in children.values())
    end = start + SCORE_S*NS
    if (start <= 0 or any(c['exit_code'] != 0 or not c['reaped'] or c.get('terminated_by_coordinator')
                         or type(c['exec_monotonic_ns']) is not int or type(c['last_alive_ns']) is not int
                         or not math.isfinite(c['exit_monotonic_s'])
                         or c['exec_monotonic_s'] != c['exec_monotonic_ns']/NS
                         or not end <= c['last_alive_ns'] <= c['exit_monotonic_s']*NS
                         for c in children.values())):
        raise ValueError('缺少前后台连续覆盖完整 60 秒或自然退出证据')
    if start - min(c['exec_monotonic_ns'] for c in children.values()) > sync['max_start_skew_s']*NS:
        raise ValueError('前后台启动错位超过容差')
    if timing['process_overlap_ratio'] < sync['min_overlap_ratio']:
        raise ValueError('前后台进程重叠比例不足')
    _, back_errors = results.synchronization(execution, dict(cfg, case='back'), back)
    if back_errors or timing['process_durations_s']['front'] < RUN_S - .01:
        raise ValueError(' / '.join(back_errors) or 'schbench 过早退出')
    count, p99, total = requests(stage, children['front'], start, end, front)
    events = event_counts(stage/'events.csv', children['back'], row['back_threads'],
                          back['total_events'], start, end)
    row['native']['requests'] = total
    row.update(window=dict(start_ns=start, end_ns=end, requests=count, events=events),
               request_p99_us=p99, actual_rps=count/SCORE_S, total_events=events,
               back_events_s=events/SCORE_S)


def verify(stage, execution, sync, phase, plan):
    if (plan['window'] != WINDOW or plan['runtime_s'] != RUN_S
            or read(stage/'launch.json').get('back_probe') != plan['back_probe']):
        raise ValueError('共同窗口协议或探针不同')
    expected = {key: phase[key] for key in ('phase', 'target_rps', 'back_threads', 'front_workers')}
    expected.update(error='', evidence_sha256=phase['evidence_sha256'])
    measure(stage, execution, sync, expected)
    if expected != phase:
        raise ValueError('窗口成绩、原生结果或时间证据发生变化')
