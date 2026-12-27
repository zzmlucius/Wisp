"""在 Fedora 上检查首晚队列、取回结果并启动后续双时段测试。"""
import argparse
import inspect
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

if __package__:
    from . import host_capacity, staged
    from .origins import annotate
else:
    import host_capacity, staged
    from origins import annotate


ROOT = Path(__file__).resolve().parents[1]
REMOTE = '/opt/Wisp/bench/overnight'
SSH = ['ssh', '-o', 'ServerAliveInterval=30', '-o', 'ServerAliveCountMax=6']
PLANS = {stage: [(stage, 1), (stage, 2)] for stage in ('refine', 'holdout', 'transfer')}
PLANS['both'] = [('holdout', 1), ('transfer', 1), ('transfer', 2), ('holdout', 2)]


def guest_address():
    return os.environ.get('WISP_GUEST') or 'root@192.168.122.220'


def guest_followups():
    """Only request status metadata. Fetch the selected output separately."""
    code = """import json, pathlib
for folder in sorted(pathlib.Path('.').glob('next.*')):
    output = folder / 'output'
    try:
        state = json.loads((output / 'status.json').read_text())
    except (OSError, ValueError):
        state = {'status': 'missing or unreadable status.json'}
    state['queues'] = sorted(p.name for p in (output / 'queues').glob('*-block-*'))
    print(json.dumps([folder.name, state]))
"""
    command = f'cd {REMOTE} && ' + shlex.join(['/usr/bin/python3', '-c', code])
    output = subprocess.check_output([*SSH, '--', guest_address(), command], text=True)
    return dict(json.loads(line) for line in output.splitlines() if line.strip())


def capacity_comparison(reference, measured):
    """Use the same max/min tolerance as the staged control check."""
    from statistics import median
    expected = {key: median(r[key] for r in reference) for key in ('events_per_cpu_s', 'events_s')}
    ratios = {k: measured[k] / value for k, value in expected.items()}
    return dict(reference=expected, measured=measured, ratios=ratios,
                comparable=all(1 / 1.10 <= value <= 1.10 for value in ratios.values()))


def guest_capacity(*, export=False):
    """One default-only sysbench control. No scheduler controller or sudo ticket."""
    import json
    import os
    from pathlib import Path
    import resource
    import subprocess
    import tempfile
    from Tests.Bench.Compile.compilebench_runner.cli import acquire_lock
    from Tests.Bench.Compile.compilebench_runner.policy import Scheduler
    from Tests.Bench.Compile.compilebench_runner.system import digest
    from Tests.Bench.Mixbench.mixbench_runner.results import parse_back

    reader = Scheduler()
    initial = reader.initial()
    if initial['state'] != 'disabled' or initial['ops'] is not None or initial['switch_all'] != '0':
        raise RuntimeError('容量检查需要默认调度器')
    # Never execute commands read from an archive. Match the fixed control and binary first.
    command = ['/usr/bin/sysbench', 'cpu', '--threads=8', '--cpu-max-prime=20000', '--time=30',
               '--events=0', '--rate=0', '--report-interval=1', 'run']
    cpus = sorted(os.sched_getaffinity(0))
    sha = digest(command[0])
    reference = []
    for block in (1, 2):
        root = Path('output/queues') / f'coarse-block-{block:02}'
        jobs = json.loads((root / 'status.json').read_text())['jobs']
        for job in (jobs[0], jobs[-1]):
            batch = root / 'results' / Path(job['result_directories'][0]).name
            snap = json.loads((batch / 'snapshot.json').read_text())
            att = json.loads((batch / 'run-001/default/attempt.json').read_text())
            if (not att['technical_valid'] or att['case'] != 'back' or att['cpu_affinity'] != cpus
                    or att['commands']['back'] != command or snap['program_sha256']['back'] != sha):
                raise RuntimeError('首晚对照的 CPU、sysbench 程序或参数与当前环境不符')
            cpu = att['execution']['children']['back']['resources']['cpu_time_s']
            back = att['back_native']
            reference.append(dict(events_per_cpu_s=back['total_events'] / cpu, events_s=back['events_s']))
    out = Path(tempfile.mkdtemp(prefix='capacity.', dir=Path.cwd().parent))
    print('默认调度器纯后台检查，约 30 秒，记录目录', out, flush=True)
    lock = acquire_lock()
    try:
        reader.verify(initial)
        with (out / 'back.log').open('x') as log:
            if export:
                print('WISP_CAPACITY_BEGIN', out.name, flush=True)
            before = resource.getrusage(resource.RUSAGE_CHILDREN)
            subprocess.run(command, env=dict(os.environ, LC_ALL='C'), stdout=log,
                           stderr=subprocess.STDOUT, check=True, timeout=45)
            after = resource.getrusage(resource.RUSAGE_CHILDREN)
        reader.verify(initial)
    finally:
        os.close(lock)
    cpu = after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime
    native = parse_back(out / 'back.log')
    if cpu <= 0 or not 29.5 <= native['native_duration_s'] <= 30.5:
        raise RuntimeError('容量检查计时异常')
    report = capacity_comparison(reference, dict(events_per_cpu_s=native['total_events'] / cpu,
                                                 events_s=native['events_s'], cpu_s=cpu))
    report.update(source=Path.cwd().name, cpus=cpus, sha256=sha, command=command)
    (out / 'capacity.json').write_text(json.dumps(report, indent=2))
    if export:
        print('WISP_CAPACITY_RESULT', json.dumps(dict(report=report, log=(out / 'back.log').read_text())),
              flush=True)
    for key in report['reference']:
        print(f'{key}  首晚 {report["reference"][key]:.1f}  当前 {report["measured"][key]:.1f}  '
              f'倍率 {report["ratios"][key]:.3f}', flush=True)
    print('容量检查通过' if report['comparable'] else '与首晚相差超过 10%，暂停扩测', flush=True)
    return report['comparable']


def guest_run(plan, focus, check_capacity=False):
    """Run inside the existing night1 workspace, as wisp, with one sudo ticket."""
    import json
    import os
    from pathlib import Path
    import tempfile
    from Tests import Finegraintest as fine, night1, stage_report

    if os.getuid() == 0 or os.uname().release != '6.18.66-wisp618':
        raise SystemExit('需要使用普通用户和 Wisp 内核')
    first = json.loads(Path('output/status.json').read_text())
    required = ['check-block-01', 'pilot-block-01', 'coarse-block-01',
                'pilot-block-02', 'coarse-block-02']
    if first['status'] != 'completed' or first['finished'] != required:
        raise SystemExit('首晚两个时段未全部通过，请先检查 status.json 和 summary.txt')
    if check_capacity or not plan:
        if not guest_capacity(export=not plan):
            return 1
        if not plan:
            return 0
    config = Path('Tests/Bench/Mixbench/mixtest.vm.json').resolve()
    parent = Path(tempfile.mkdtemp(prefix='next.', dir=Path.cwd().parent))
    out = parent / 'output'
    out.mkdir()
    print('取回命令  python3 Tests/after_night1.py fetch', parent.name, flush=True)
    state = dict(status='running', source=Path.cwd().name, plan=plan, focus=focus, finished=[])
    done = []
    try:
        with ((out / 'authorization.log').open('x') as log,
              (out / 'summary.txt').open('x', buffering=1) as summary,
              fine.queue.Authorization(log) as auth):
            for stage, block in plan:
                name = f'{stage}-block-{block:02d}'
                state['current'] = name
                fine.queue.write_status(out / 'status.json', state)
                path = out / 'queues' / name
                args = ['--headless', '--config', str(config), '--stage', stage, '--block', str(block)]
                if stage == 'refine':
                    args += ['--focus', *focus]
                code = fine.main(args, output_dir=path, authorization=auth)
                if code == 130:
                    raise KeyboardInterrupt
                if code not in (0, 1) or json.loads((path / 'status.json').read_text())['status'] not in stage_report.DONE:
                    raise RuntimeError(f'{name} 未完整结束，见 {path}')
                state['finished'].append(name)
                done.append(path)
                # The archived guest runner exports the index even on a quality stop.
                index = stage == 'refine' and len(done) == len(plan)
                if night1.audit(done, summary, index=index):
                    exported = path.parent / 'round-results.csv'
                    if index and exported.is_file():
                        exported.rename(path.parent / 'diagnostic-rows.csv')
                    state['status'] = 'quality_stop'
                    return 1
        state['status'] = 'completed'
        return 0
    except KeyboardInterrupt:
        state['status'] = 'interrupted'
        return 130
    except Exception as exc:
        state.update(status='failed', error=str(exc))
        raise
    finally:
        fine.queue.write_status(out / 'status.json', state)
        print(parent.name, state['status'], flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['status', 'fetch', 'capacity', *PLANS])
    parser.add_argument('run', nargs='?', help='首晚目录名，取回时也支持 next、capacity、calibration 或 showcase 归档')
    parser.add_argument('--focus', nargs='+', help='选择首晚报告推荐的细测中心')
    parser.add_argument('--preview', action='store_true', help='仅预览，不连接虚拟机')
    parser.add_argument('--check-capacity', action='store_true', help='正式队列前对照首晚纯后台速度')
    args = parser.parse_args(argv)
    guest = guest_address()
    if args.check_capacity and args.action not in PLANS:
        parser.error('--check-capacity 仅与正式队列一起使用')
    if args.action == 'status':
        if args.run or args.preview or args.focus:
            parser.error('status 不需要额外参数')
        command = f'''cd {REMOTE} || exit 1
for d in night1.*/output next.*/output calibration.*/output showcase.*/output; do
    test -f "$d/status.json" || continue
    echo "=== $d ==="
    cat "$d/status.json"
    test ! -f "$d/delivery.json" || cat "$d/delivery.json"
    test ! -f "$d/summary.txt" || tail -n 4 "$d/summary.txt"
    echo "取回命令  python3 Tests/after_night1.py fetch ${{d%/output}}"
done
for d in capacity.????????; do
    test -f "$d/capacity.json" || continue
    echo "=== $d ==="
    grep -E '"(comparable|source)"' "$d/capacity.json"
    echo "取回命令  python3 Tests/after_night1.py fetch $d"
done'''
        return subprocess.call([*SSH, '--', guest, command])
    if args.action == 'fetch':
        if args.preview or args.focus or not re.fullmatch(r'(night1|next|capacity|calibration|showcase)\.[a-zA-Z0-9_]{8}', args.run or ''):
            parser.error('fetch 需要 status 中列出的完整目录名')
        dest = ROOT / 'TestData/overnight' / args.run
        if dest.exists():
            parser.error(f'结果已存在，拒绝覆盖 {dest}')
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
            folder = args.run if args.run.startswith('capacity.') else f'{args.run}/output'
            socket = os.environ.get('WISP_SSH_CONTROL')
            options = (['-B', '-o', f'ControlPath={socket}', '-o', 'ConnectTimeout=15',
                        '-o', 'ServerAliveInterval=30', '-o', 'ServerAliveCountMax=6'] if socket else [])
            code = subprocess.call(['scp', *options, '-r', '--', f'{guest}:{REMOTE}/{folder}', tmp])
            if code:
                return code
            (Path(tmp) / Path(folder).name).rename(dest)
        annotate(dest)
        print('结果目录', dest)
        return 0
    if args.focus and args.action != 'refine':
        parser.error('只有 refine 可以指定 --focus')
    plan = PLANS.get(args.action, [])
    focus = args.focus or []
    try:
        points = [staged.configurations(s, b, focus) for s, b in plan]
    except ValueError as exc:
        parser.error(str(exc))
    for (stage, block), pts in zip(plan, points):
        staged.preview(stage, block, pts)
    minutes = sum(staged.budget_seconds(len(p)) for p in points) / 60
    if args.check_capacity or not plan:
        print('先用默认调度器运行 30 秒 sysbench CPU，对照首晚 8 线程纯后台速度')
    if plan:
        print(f'总计 {4 * sum(map(len, points))} 次，预算 {minutes:g} 分钟', flush=True)
    if args.preview:
        return 0
    if not re.fullmatch(r'night1\.[a-zA-Z0-9]{8}', args.run or ''):
        parser.error('请指定首晚两个时段完整通过的 night1.XXXXXXXX 目录名')
    if not sys.stdin.isatty():
        parser.error('请在 Fedora GNOME 终端运行，以便 SSH 和 sudo 认证')
    code = '\n'.join(inspect.getsource(f) for f in (capacity_comparison, guest_capacity, guest_run))
    code += f'\nraise SystemExit(guest_run({plan!r}, {focus!r}, {args.check_capacity!r}))'
    service = ['systemd-run', '--quiet', '--wait', '--pty', '--collect',
               '-p', 'User=wisp', '-p', 'Delegate=yes', '-p', 'DelegateSubgroup=manager',
               '-p', 'RuntimeMaxSec=6h', '-p', 'TimeoutStopSec=90s', '-p', 'KillMode=mixed',
               f'--working-directory={REMOTE}/{args.run}', '--setenv=PATH=/usr/local/bin:/usr/sbin:/usr/bin',
               '/usr/bin/python3', '-u', '-c', code]
    command = ['systemd-inhibit', '--no-ask-password', '--what=idle:sleep', '--mode=block',
               '--who=Wisp', '--why=openEuler benchmark', '--', 'gnome-session-inhibit',
               '--inhibit=idle', '--inhibit=suspend', '--app-id=Wisp', '--reason=benchmark',
               *SSH, '-t', '--', guest, shlex.join(service)]
    if args.action == 'capacity':
        return host_capacity.run(command, ROOT / 'TestData/overnight', args.run)
    return subprocess.call(command)


if __name__ == '__main__':
    raise SystemExit(main())
