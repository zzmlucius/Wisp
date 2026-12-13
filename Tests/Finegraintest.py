#!/usr/bin/env python3
"""Run a matrix of Mixbench workloads with a separate collector output prefix."""
import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import fcntl
from itertools import product
import json
import os
import re
import shutil
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent.parent
BENCH = ROOT / 'Bench'
for name in ('Compile', 'Schbench', 'Mixbench'):
    sys.path.insert(0, str(BENCH / name))

if __package__:
    from . import finegrain_queue as queue
else:
    import finegrain_queue as queue

from compilebench_runner.cli import acquire_lock, scheduler_specs
from compilebench_runner.control import POLICIES
from compilebench_runner.interrupts import Interrupts
from compilebench_runner.system import power_state
from mixbench_runner import cli as mixed, collector
from mixbench_runner.cli import result_directory_name
from mixbench_runner.configuration import load_config
from schbench_runner.cli import effective


THREADS = (4, 8, 14)
RPS_VALUES = tuple(range(250, 2001, 250))
FINE_RPS_VALUES = tuple(range(125, 2001, 125))
RUNTIME_S = 30
COOLDOWN_S = 30
BATCH_REST_S = 45
BATCHES_PER_GROUP = 4
CONFIGURATIONS = tuple(product(THREADS, THREADS, RPS_VALUES))
GROUPS = tuple(CONFIGURATIONS[i:i + BATCHES_PER_GROUP]
               for i in range(0, len(CONFIGURATIONS), BATCHES_PER_GROUP))
PART_GROUPS = (tuple(range(1, len(GROUPS) + 1, 2)),
               tuple(range(2, len(GROUPS) + 1, 2)))
PREFIX = 'finegrain-workload'
ENTRYPOINT = Path(__file__).resolve()
SETTINGS = BENCH / 'Mixbench/mixtest.json'
BPF_OBJECT = collector.SOURCE / 'bench/build/scheduler.bpf.o'


def print_groups(groups):
    batches = len(groups[0])
    attempts = batches * queue.ROUNDS_PER_BATCH * len(POLICIES)
    seconds = attempts * (RUNTIME_S + COOLDOWN_S) + (batches - 1) * BATCH_REST_S
    print(f'{len(groups)} 组，每组 {attempts} 次；负载和冷却约 {seconds / 60:.2f} 分钟，另加预检和切换。')
    for number, configurations in enumerate(groups, 1):
        front, back, _ = configurations[0]
        rates = ','.join(str(rps) for _, _, rps in configurations)
        print(f'{number:02d}  前台 {front} / 后台 {back} / RPS {rates}')
    for part, group_numbers in enumerate(PART_GROUPS, 1):
        groups = ', '.join(map(str, group_numbers))
        print(f'第 {part} 批（--part {part}）包含组 {groups}，共 {len(group_numbers) * attempts} 次。')


def prepare_jobs(directory, power, *, configurations=CONFIGURATIONS, settings_path=SETTINGS, case='mixed'):
    base = load_config(settings_path, case=case)
    base['collector'] = {**base.get('collector', {}), 'bpf_object': str(BPF_OBJECT),
                         'runqueue_verified': False}
    native_collect = {**collector.prepare(base), 'prefix': PREFIX, 'authorized': True}
    if str(BPF_OBJECT) not in native_collect['files'] or native_collect.get('probe_build_error'):
        raise RuntimeError('需要现有的调度探针和 libbpf 采集器，请先执行 make -C Agent/Collector bpf')
    settings = effective(base)
    settings.update(runtime_s=RUNTIME_S, cooldown_s=COOLDOWN_S,
                    schedulers=scheduler_specs(base), results_dir=str(directory / 'results'))
    inputs = directory / 'inputs'
    inputs.mkdir()
    (directory / 'logs').mkdir()
    jobs = []
    for front, back, rps in configurations:
        if front is not None:
            settings['front']['worker_threads'] = front
        if back is not None:
            settings['back']['threads'] = back
        settings['rps'] = rps
        name = result_directory_name(settings, power, '').rstrip('_')
        path = inputs / (name + '.json')
        queue.write_status(path, settings)
        cfg = load_config(path, case=case)
        cfg.update(_collector=native_collect, _collector_required=True)
        jobs.append({'name': name, 'config_file': str(path), 'config': cfg,
                     'command': queue.commands(cfg, directory / 'results' / name / 'run-NNN' / 'POLICY')})
    return jobs


def check_collector(cfg, directory):
    options = cfg['_collector']
    output = directory / 'collector-preflight'
    output.mkdir()
    command = [options['binary'], '--output', str(output), '--prefix', PREFIX,
               '--cpus', ','.join(map(str, cfg['cpus'])), '--interval', '0.1', '--samples', '2']
    for key, flag in (('device', '--device'), ('bpf_object', '--bpf-object')):
        if options.get(key):
            command.extend([flag, options[key]])
    if options.get('runqueue_verified'):
        command.append('--runqueue-verified')
    with (output / 'collector.log').open('w') as log:
        subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=10)
    meta = json.loads((output / f'{PREFIX}-meta.json').read_text())
    status = [json.loads(line) for line in (output / f'{PREFIX}-status.jsonl').read_text().splitlines()]
    indices = {column['name']: column['id'] for column in meta['columns']}
    required = ('runnable_per_cpu', 'mem_available_kib', 'context_switches_per_sec')
    if len(meta['columns']) != 19 or len(status) != 2 or any(
            status[-1]['indicators'][indices[name]][0] != 'ok' for name in required):
        raise RuntimeError('采集器预检没有生成有效的基础向量，见 collector-preflight')
    return {'schema_version': meta['schema_version'], 'probes': meta['probes'],
            'diagnostics': str(output.relative_to(directory)), 'files': options['files']}


def check_attachment(cfg, directory, interrupts):
    output = directory / 'collector-authorized-preflight'
    output.mkdir()
    spec = {'collector': cfg['_collector'], 'cpus': cfg['cpus'], 'sample_interval_s': 0.5}
    processes = []
    try:
        collector.start(processes, spec, output, {}, interrupts, samples=3)
        if processes[0].wait(timeout=10):
            raise RuntimeError('授权采集预检失败，见 collector.log')
    finally:
        for process in processes:
            collector.stop(process)
    meta = json.loads((output / f'{PREFIX}-meta.json').read_text())
    if meta['probes'] != {'scheduler': 'attached', 'runqueue': 'unverified'}:
        raise RuntimeError('调度探针预检失败，见 collector-authorized-preflight')
    if 'scheduler probe descriptors closed' not in (output / 'collector.log').read_text():
        raise RuntimeError('授权采集预检未确认探针文件描述符关闭')
    return meta['probes']


def check_one_workload(cfg, directory, interrupts):
    result_root = directory / 'ebpf-validation'
    code = mixed.experiment({**cfg, 'results_dir': str(result_root)}, interrupts)
    if code == 130:
        raise KeyboardInterrupt
    metadata, = result_root.glob('*/metadata.json')
    batch = json.loads(metadata.read_text())
    if len(batch.get('attempts', [])) != 1:
        raise RuntimeError('eBPF 短测未完成一次尝试')
    attempt = metadata.parent / batch['attempts'][0]
    details = json.loads((attempt / 'attempt.json').read_text())
    collection = details.get('workload_collection', {})
    if not details['technical_valid'] or collection.get('status') != 'complete':
        raise RuntimeError(f'eBPF 短测失败：{details.get("technical_error") or collection.get("error")}，见 {attempt}')
    log = (attempt / 'collector.log').read_text()
    ids = {int(value) for value in re.findall(r'^scheduler probe program id: (\d+)$', log, re.M)}
    if len(ids) != 5:
        raise RuntimeError(f'短测未记录完整的 5 个调度探针程序 ID，见 {attempt}')
    deadline = time.monotonic() + 3
    while True:
        interrupts.check()
        result = subprocess.run(['sudo', '-n', '--', 'bpftool', '-j', 'prog', 'show'],
                                capture_output=True, text=True, check=True, timeout=10)
        remaining = ids & {info['id'] for info in json.loads(result.stdout)}
        if not remaining:
            break
        if time.monotonic() >= deadline:
            raise RuntimeError(f'内核仍有本次调度探针程序 ID {sorted(remaining)}')
        time.sleep(0.1)
    print(f'已验证 4 项调度事件和本次 5 个程序 ID 已卸载，采集文件 {attempt / collection["csv"]}', flush=True)
    return 0


def restore_noninteractive(previous):
    if previous is None:
        os.environ.pop('WISP_SUDO_NONINTERACTIVE', None)
    else:
        os.environ['WISP_SUDO_NONINTERACTIVE'] = previous


def main(argv=None):
    label = ENTRYPOINT.name
    parser = argparse.ArgumentParser(description='运行细粒度 Mixbench 参数矩阵')
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument('--part', type=int, choices=range(1, len(PART_GROUPS) + 1),
                           help='运行约 8 小时的一批（1–2），每批 36 个配置、432 次尝试')
    selection.add_argument('--group', type=int, choices=range(1, len(GROUPS) + 1),
                           help='运行指定的一小时分组（1–18），每组 4 个配置、48 次尝试')
    selection.add_argument('--groups', nargs='+', type=int, choices=range(1, len(GROUPS) + 1),
                           help='在同一队列按给定顺序运行多个一小时分组，例如 --groups 2 4')
    selection.add_argument('--front-config-range', type=int, nargs=2, metavar=('FIRST', 'LAST'),
                           help='纯前台配置的闭区间，从 1 起按 RPS、worker 顺序编号')
    selection.add_argument('--all', action='store_true', help='连续运行完整 864 次矩阵')
    selection.add_argument('--list-groups', action='store_true', help='显示分组后退出')
    parser.add_argument('--rps-step', type=int, choices=(125, 250), default=250,
                        help='默认 250；混合模式下 125 只补测已有档位间的缺口，纯前台基准覆盖完整网格')
    parser.add_argument('--baseline', choices=('front', 'back'),
                        help='仅运行前台 schbench 或后台 sysbench 的基准')
    parser.add_argument('--config', type=Path, default=SETTINGS,
                        help='Mixbench 配置文件，程序相对路径按该文件目录解析')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true',
                        help='生成矩阵并预检采集器、防熄屏及系统资源')
    mode.add_argument('--check-ebpf', action='store_true',
                      help='授权后用默认调度器实跑一次，验证 CSV 调度事件与探针收尾')
    mode.add_argument('--check-ready', action='store_true',
                      help='验证短测和四种调度器的加载与卸载，完成后退出')
    parser.add_argument('--headless', action='store_true',
                        help='无 GNOME 会话时使用 logind；无温度传感器时保留定时冷却')
    args = parser.parse_args(argv)
    case = args.baseline or 'mixed'
    if args.front_config_range and case != 'front':
        parser.error('--front-config-range 需要 --baseline front')
    rates = FINE_RPS_VALUES if args.rps_step == 125 else RPS_VALUES
    if case == 'mixed' and args.rps_step == 125:
        rates = tuple(rps for rps in rates if rps not in RPS_VALUES)
    low, high = rates[:len(rates) // 2], rates[len(rates) // 2:]
    groups = tuple(tuple((front, back, rps) for rps in half)
                   for front, back, half in product(THREADS, THREADS, (low, high)))
    if args.baseline and (args.group or args.groups or args.list_groups or (case == 'back' and args.part)):
        parser.error('单侧基准不使用组号；纯前台可用 --part 1 或 --part 2 分低、高 RPS')
    if args.list_groups:
        print_groups(groups)
        return 0
    if not (args.baseline or args.part or args.group or args.groups or args.all
            or args.check or args.check_ebpf or args.check_ready):
        parser.error('使用 --part 分批，--group 或 --groups 选组，或 --all 运行完整矩阵')
    if args.part is not None:
        group_numbers = PART_GROUPS[args.part - 1]
        suffix = f'-part-{args.part:02d}'
        scope = f'第 {args.part}/{len(PART_GROUPS)} 批'
    elif args.group is not None:
        group_numbers = (args.group,)
        suffix = f'-group-{args.group:02d}'
        scope = f'第 {args.group}/{len(GROUPS)} 组'
    elif args.groups:
        if len(set(args.groups)) != len(args.groups):
            parser.error('--groups 的组号不能重复')
        group_numbers = tuple(args.groups)
        suffix = '-groups-' + '-'.join(f'{number:02d}' for number in group_numbers)
        scope = '第 ' + '、'.join(map(str, group_numbers)) + ' 组'
    else:
        group_numbers = tuple(range(1, len(GROUPS) + 1))
        suffix = ''
        scope = '完整矩阵'
    if case == 'front':
        selected_rates = (low, high)[args.part - 1] if args.part else rates
        if args.front_config_range:
            first, last = args.front_config_range
            rate_first = tuple((worker, None, rps) for rps, worker in product(rates, THREADS))
            if not 1 <= first <= last <= len(rate_first):
                parser.error(f'纯前台配置编号须满足 1 ≤ FIRST ≤ LAST ≤ {len(rate_first)}')
            configurations = rate_first[first - 1:last]
            suffix = f'-configs-{first:02d}-{last:02d}'
        else:
            configurations = tuple((worker, None, rps) for worker, rps in product(THREADS, selected_rates))
    elif case == 'back':
        configurations = tuple((None, threads, None) for threads in THREADS)
    else:
        configurations = tuple(cfg for group in group_numbers for cfg in groups[group - 1])
    if args.baseline:
        group_numbers = ()
        suffix = f'-baseline-{case}{suffix}'
        scope = ('纯前台基准' if case == 'front' else '纯后台基准') + (f'第 {args.part} 批' if args.part else '')
    if args.rps_step != 250 and case != 'back':
        suffix = '-rps125' + suffix
    settings_path = args.config.expanduser().resolve()
    if os.getuid() == 0:
        print(f'请以普通用户运行 {label}', file=sys.stderr)
        return 2
    short_check = args.check_ebpf or args.check_ready
    if short_check and not shutil.which('bpftool'):
        print('eBPF 短测需要 bpftool 来核对探针是否卸载', file=sys.stderr)
        return 2
    directory, guard = None, None
    interrupts = Interrupts()
    try:
        with ExitStack() as stack:
            lock = acquire_lock()
            stack.callback(os.close, lock)
            queue_root = ROOT / 'bench/overnight'
            queue_root.mkdir(parents=True, exist_ok=True)
            queue_lock = stack.enter_context((queue_root / 'queue.lock').open('a'))
            fcntl.flock(queue_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            interrupts.install()
            stack.callback(interrupts.restore)
            stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')
            directory = BENCH / 'Mixbench/bench/results/finegraintest' / f'{stamp}-{os.getpid()}{suffix}'
            directory.mkdir(parents=True)
            print(f'队列与结果目录 {directory}', flush=True)

            guard = stack.enter_context(queue.DesktopGuard(label, headless=args.headless))
            jobs = prepare_jobs(directory, power_state(), configurations=configurations,
                                settings_path=settings_path, case=case)
            partition = {'version': 1, 'group': args.group, 'total_groups': len(GROUPS),
                         'part': args.part, 'groups': group_numbers,
                         'case': case, 'rps_step': args.rps_step if case != 'back' else None,
                         'settings_path': str(settings_path),
                         'rounds_per_batch': queue.ROUNDS_PER_BATCH,
                         'configurations': [dict(front_workers=front, back_threads=back, rps=rps)
                                            for front, back, rps in configurations],
                         'attempt_count': len(jobs) * queue.ROUNDS_PER_BATCH * len(POLICIES)}
            if args.front_config_range:
                partition['front_config_range'] = args.front_config_range
            queue.write_status(directory / 'group.json', partition)
            cfg = jobs[0]['config']
            report = queue.preflight(jobs, directory, label=label, batch_rest_s=BATCH_REST_S, extra_files=(
                ENTRYPOINT, settings_path, *cfg['_collector']['files']), headless=args.headless)
            planned_seconds = report['minimum_time_s'] + sum(
                job['config']['scheduler_settle_s'] * queue.ROUNDS_PER_BATCH * len(POLICIES)
                for job in jobs)
            report.update(inhibition=dict(guard.info), collector=check_collector(cfg, directory),
                          matrix={'front_workers': sorted({front for front, _, _ in configurations if front is not None}),
                                  'back_threads': sorted({back for _, back, _ in configurations if back is not None}),
                                  'rps': sorted({rps for _, _, rps in configurations if rps is not None}),
                                  'policies': list(POLICIES), 'front_runtime_s': RUNTIME_S,
                                  'back_runtime_s': RUNTIME_S}, partition=partition,
                          planned_time_s=planned_seconds)
            queue.verify_queue(report, directory, guard)
            queue.write_status(directory / 'preflight.json', report)
            if args.check:
                queue.write_status(directory / 'status.json', {'status': 'checked', 'jobs': [
                    {'name': j['name'], 'config_file': j['config_file']} for j in jobs]})
                print(f"{scope}预检通过，共 {report['batch_count']} 种配置、{report['attempt_count']} 次，"
                      f"预计至少 {planned_seconds / 3600:.2f} 小时。", flush=True)
                return 0

            stack.callback(restore_noninteractive, os.environ.get('WISP_SUDO_NONINTERACTIVE'))
            os.environ['WISP_SUDO_NONINTERACTIVE'] = '1'
            if short_check:
                print('将用默认调度器实跑一次。启动时可能要求一次 sudo 密码。', flush=True)
            else:
                print(f"{scope}，{report['batch_count']} 种配置、{report['attempt_count']} 次，预计至少 "
                      f"{planned_seconds / 3600:.2f} 小时。启动时可能要求一次 sudo 密码。", flush=True)
            log = stack.enter_context((directory / 'authorization.log').open('a', buffering=1))
            authorization = stack.enter_context(queue.Authorization(log))
            queue.verify_queue(report, directory, guard)
            report['collector']['authorized_probes'] = check_attachment(cfg, directory, interrupts)
            queue.write_status(directory / 'preflight.json', report)
            if short_check:
                code = check_one_workload(cfg, directory, interrupts)
                if args.check_ready:
                    queue.scheduler_preflight(cfg, directory / 'scheduler-preflight', interrupts)
                    queue.verify_queue(report, directory, guard)
                queue.write_status(directory / 'status.json', {
                    'status': 'ready' if args.check_ready else 'ebpf_verified'})
                return code
            queue.scheduler_preflight(cfg, directory / 'scheduler-preflight', interrupts)
            authorization.check()
            queue.verify_queue(report, directory, guard)
            return queue.run_queue(jobs, directory, authorization, guard, report, interrupts)
    except (KeyboardInterrupt, Exception) as exc:
        cancelled = isinstance(exc, KeyboardInterrupt)
        error = '用户中断' if cancelled else str(exc)
        if directory is not None and not (directory / 'status.json').exists():
            queue.write_status(directory / 'status.json', {'status': 'interrupted' if cancelled else 'failed',
                         'phase': 'preflight_or_authorization', 'error': error})
        if not cancelled:
            print(f'{label} 未能完成：{error}', file=sys.stderr)
        return 130 if cancelled else 2
    finally:
        if directory is not None and guard is not None:
            status = directory / 'status.json'
            if status.exists():
                try:
                    data = json.loads(status.read_text())
                    data['inhibition'] = dict(guard.info)
                    queue.write_status(status, data)
                except (OSError, ValueError) as exc:
                    print(f'保存防熄屏收尾状态失败：{exc}', file=sys.stderr)


if __name__ == '__main__':
    raise SystemExit(main())
