"""Short real-workload video demonstration, excluded from formal evaluation."""
# Use the frozen runtime for a short live comparison and report only actions present in its event log.
import argparse
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from html import escape
import os
import json
from pathlib import Path
import subprocess
import threading
import time
from statistics import mean

from Agent.Model.four import FROZEN, ROOT, load
from Agent.Preload.four.controller import binaries
from Agent.Switcher import runtime
from Tests.four import four_run as four
from Tests.competition import live, plan, fixed_window
from Tests.calibration import transition_probe

POINTS = ['11/5/540', '5/13/320']


# Tail only complete JSON lines so an in-progress log write cannot produce a fake action.
@contextmanager
def terminal(root):
    """Follow actual decision events. Never invent or force a policy change."""
    stop = threading.Event()
    started = time.monotonic()

    def follow():
        offset, last, last_print = 0, 'default', 0
        log = plan.directory(root, {'id': 1}, 'auto')/'decisions.jsonl'
        while not stop.wait(.5):
            elapsed = int(time.monotonic()-started)
            if log.exists():
                with log.open() as stream:
                    stream.seek(offset)
                    while True:
                        begin = stream.tell()
                        line = stream.readline()
                        if not line or not line.endswith('\n'):
                            stream.seek(begin)
                            break
                        offset = stream.tell()
                        try:
                            event = json.loads(line)
                        except ValueError:
                            continue
                        last = event.get('after') or event.get('current') or last
                        if event.get('action') == 'switched':
                            origin = event.get('action_started_ns')
                            observed, confirmed = event.get('first_observed_ns'), event.get('confirmed_ns')
                            span = ('生效 %.1f ms，稳定确认 %.1f ms' %
                                    ((observed-origin)/1e6, (confirmed-origin)/1e6)
                                    if all(isinstance(t, int) for t in (origin, observed, confirmed)) else '时间戳见原始记录')
                            print(f"[切换完成] {event['current']} → {event['after']} · {span}", flush=True)
                        elif event.get('action') == 'fallback':
                            print('[回退] '+str(event), flush=True)
            if elapsed-last_print >= 10:
                mode = 'Wisp 自动调优' if log.exists() else 'Linux default 对照 / 初始化'
                print(f'[运行 {elapsed:3d}s] {mode} · 当前策略 {last}', flush=True)
                last_print = elapsed

    thread = threading.Thread(target=follow, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=3)


def files():
    return sorted(four.sources() | {'Tests/demo/run.py', str(FROZEN.relative_to(ROOT))})


def locate():
    frozen = load(FROZEN).predictor.schedulers
    candidates = [Path('/opt/Wisp/bench/preload/four')]
    candidates += sorted(Path('/opt/Wisp/bench/overnight').glob('showcase.*/bench/preload/four'),
                         key=lambda p: p.stat().st_mtime, reverse=True)
    for path in candidates:
        try:
            binaries(path, frozen)
        except (OSError, ValueError):
            continue
        target = four.BIN
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(path.resolve(), target_is_directory=True)
        print('已找到与冻结策略匹配的预加载程序', path, flush=True)
        return
    raise RuntimeError('来宾中未找到与冻结策略匹配的预加载程序，请先按 docs/replay.md.in 部署。')



# Report missing phases explicitly and compare only phases measured successfully in both arms.
def report(root):
    state = plan.read(root/'status.json')
    records, events = {}, []
    for mode in ('default', 'auto'):
        folder = plan.directory(root, {'id': 1}, mode)
        if (folder/'result.json').exists():
            records[mode] = plan.read(folder/'result.json')
        log = folder/'decisions.jsonl'
        if log.exists():
            events = [json.loads(s) for s in log.read_text().splitlines()]
    def cell(value):
        return escape(str(value))
    rows = []
    for i, point in enumerate(POINTS):
        for mode, name in [('default', 'Linux default'), ('auto', 'Wisp')]:
            phases = records.get(mode, {}).get('phases', [])
            p = phases[i] if len(phases) > i else {}
            valid = not p.get('error', '结果缺失')
            rows.append('<tr>' + ''.join('<td>'+cell(v)+'</td>' for v in (
                'AB'[i]+' · '+point, name,
                f"{p['request_p99_us']/1000:.2f} ms" if valid else '—',
                f"{p['back_events_s']:,.1f}" if valid else '—',
                '达标' if valid and p['request_p99_us'] <= 30000 and abs(p['actual_rps']/[540,320][i]-1) <= .02 else '未达标' if valid else p.get('error', '结果缺失')))+'</tr>')
    paired = [i for i in range(2) if all(len(records.get(m, {}).get('phases', [])) > i
              and not records[m]['phases'][i]['error'] for m in ('default', 'auto'))]
    metrics = []
    for key, title, scale, unit in [('request_p99_us', '分段 P99 均值', 1000, 'ms'),
                                     ('back_events_s', '后台平均吞吐', 1, 'events/s')]:
        if paired:
            vals = [mean(records[m]['phases'][i][key] for i in paired)/scale for m in ('default', 'auto')]
            metrics.append(f'<article><h2>{title}</h2><strong>{vals[0]:,.2f} → {vals[1]:,.2f} {unit}</strong>'
                           f'<p>相对变化 {vals[1]/vals[0]-1:+.2%} · {len(paired)} 个可比阶段</p></article>')
    moves = [e for e in events if e['action'] == 'switched']
    def seconds(e, key):
        value = e.get(key)
        return '—' if value is None else f"{(value-e['action_started_ns'])/1e6:.1f} ms"
    actions = ['<tr>'+''.join('<td>'+cell(v)+'</td>' for v in (
        e['current'], e['after'], seconds(e, 'first_observed_ns'), seconds(e, 'confirmed_ns')))+'</tr>' for e in moves]
    if not actions:
        actions = ['<tr><td colspan="4">本次未观察到自主切换，保留实际结果。</td></tr>']
    result = dict(kind='video-demo', status=state, comparable_phases=len(paired),
                  switches=len(moves), results=records)
    plan.save(root/'report.json', result)
    html = '''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>Wisp 运行报告</title>
<style>body{font:18px system-ui,sans-serif;background:#f2f6f7;color:#173547;margin:0}main{max-width:1100px;margin:40px auto;padding:32px}h1{font-size:38px}h2{font-size:22px}strong{font-size:27px;color:#007568}article,section{background:white;border-radius:12px;padding:24px;margin:20px 0}.grid{display:grid;grid-template-columns:1fr 1fr;gap:20px}.tag{color:#007568;font-weight:bold}table{width:100%;border-collapse:collapse;font-size:17px}td,th{padding:14px;text-align:left;border-bottom:1px solid #dfe8eb}th{background:#173547;color:white}p{line-height:1.6}a{color:#007568}</style><main><div class="tag">WISP / openEuler / 实时运行</div><h1>从系统压力到调度策略</h1>'''
    html += f'<p>运行状态 {cell(state["status"])} · 结束时间 {cell(state.get("finished_utc", "—"))}</p>'
    if state.get('error'):
        html += '<p>异常 '+cell(state['error'])+'</p>'
    html += '<p>两组依次执行相同的 A → B 轨迹。前台 schbench，后台 sysbench CPU。每段运行 65 秒，自共同启动起计前 60 秒，包含识别与切换耗时。</p>'
    html += '<div class="grid">'+''.join(metrics)+'</div><section><h2>前台延迟与后台吞吐</h2><table><tr><th>阶段</th><th>策略</th><th>请求 P99</th><th>后台 events/s</th><th>前台状态</th></tr>'+''.join(rows)+'</table><p>达标要求 P99 ≤ 30 ms，实际 RPS 偏差 ≤ 2%。</p></section>'
    html += '<section><h2>自主切换记录 · '+str(len(moves))+' 次</h2><table><tr><th>原策略</th><th>目标策略</th><th>发起至观测生效</th><th>发起至稳定确认</th></tr>'+''.join(actions)+'</table><p>稳定确认包含检查等待，期间工作负载持续运行。</p></section>'
    html += '<section><h2>计量说明</h2><p>本次依次运行 Linux default 和 Wisp，各执行 A、B 两段已知负载，单轮对照。均值按双方有效的对应阶段计算，缺测单列。所有指标来自本次实际采集。</p><a href="report.json">原始汇总 JSON</a> · <a href="status.json">运行状态</a></section></main></html>'
    (root/'report.html').write_text(html, encoding='utf-8')
    print('运行报告', root/'report.html', flush=True)


# Use the released model and actual runtime; workload choice never forces a scheduler transition.
def guest():
    root = Path('output').resolve()
    root.mkdir()
    state = dict(status='starting', study='video-demo', started_utc=datetime.now(timezone.utc).isoformat())
    plan.save(root/'status.json', state)
    try:
        machine = live.machine_info()
        if os.getuid() == 0 or machine['uname'][2] != '6.18.66-wisp618' or machine['available_cpus'] != list(range(14)):
            raise RuntimeError('需要普通用户、Wisp 内核及 CPU 0–13')
        policy = load(FROZEN)
        paths = binaries(four.BIN, policy.predictor.schedulers)
        live.agent.check_environment(policy.predictor, machine['available_cpus'], automatic=True)
        with ExitStack() as stack:
            stack.callback(os.close, live.acquire_lock())
            live.default_state(live.Scheduler())
            interrupts = live.Interrupts()
            interrupts.install()
            stack.callback(interrupts.restore)
            stack.enter_context(live.queue.DesktopGuard('Wisp demo', headless=True))
            os.environ['WISP_SUDO_NONINTERACTIVE'] = '1'
            auth = stack.enter_context(live.queue.Authorization(stack.enter_context((root/'authorization.log').open('x'))))
            print('认证完成。开始约 4 分 20 秒的真实负载对照，初始化和清理另计。', flush=True)
            stack.enter_context(terminal(root))
            subprocess.run(['make', '-s', '-C', str(live.collector.SOURCE), 'all'], check=True, timeout=90)
            options = live.agent.collector_options(live.collector.SOURCE/'bench/build', [policy.predictor])
            probe, _ = transition_probe.build(transition_probe.DEFAULT_SOURCE.resolve(), root)
            back = fixed_window.build_probe(root, '/usr/bin/sysbench')
            block = dict(id=1, rates=[540,320], scenario='AB')
            data = dict(source='live', study='video-demo', sample_interval_ms=1000)
            plan.save(root/'plan.json', dict(points=POINTS, block=block, policy_id=policy.policy_id))
            plan.save(root/'machine.json', machine)
            for mode in ('default', 'auto'):
                auth.check()
                live.default_state(live.Scheduler())
                configs = [four.workload(root, plan.parse_point(p), probe, back, transfer=True) for p in POINTS]
                print(f'[{1 if mode == "default" else 2}/2] {mode} · A 65 秒 → B 65 秒', flush=True)
                if mode == 'default':
                    live.trial(data, block, mode, root, configs, interrupts)
                else:
                    folder = plan.directory(root, block, mode)
                    folder.mkdir(parents=True)
                    record = dict(status='running', phases=[])
                    try:
                        def drive(owner):
                            return live.phases(folder, configs, owner, interrupts, record['phases'])
                        record.update(runtime.run(policy, folder, configs[0], options, interrupts, paths, driver=drive))
                        record['status'] = 'completed'
                    finally:
                        plan.save(folder/'result.json', record)
                live.default_state(live.Scheduler())
                print('本组完成并恢复 default。', flush=True)
            state.update(status='completed', final=live.default_state(live.Scheduler()))
    except BaseException as exc:
        state.update(status='failed', error=str(exc) or type(exc).__name__)
        raise
    finally:
        state['finished_utc'] = datetime.now(timezone.utc).isoformat()
        plan.save(root/'status.json', state)
        report(root)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    op = parser.add_mutually_exclusive_group(required=True)
    op.add_argument('--locate', action='store_true')
    op.add_argument('--plan', action='store_true')
    op.add_argument('--stage', type=Path)
    op.add_argument('--allow-switch', action='store_true')
    op.add_argument('--report', type=Path)
    args = parser.parse_args()
    if args.plan:
        print('运行：Linux default 与 Wisp，依次运行 A→B，每段 65 秒，总负载 260 秒。')
        print('A 11/5/540，B 5/13/320，关闭锁竞争，使用已冻结的四调度器策略。')
        print('初始化、认证、清理、取回另计。生成 report.html 和 report.json，单轮实测。')
    elif args.locate:
        locate()
    elif args.stage:
        (args.stage/'files').write_text(''.join(p+'\n' for p in files()))
    elif args.report:
        report(args.report)
    else:
        guest()
