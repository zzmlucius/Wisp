"""Reproduce the two README charts from the verified four-way transfer archive."""
# Charts include every matched valid phase and use the same measurements as the published report.
import argparse
import csv
from hashlib import sha256
from math import isclose
from pathlib import Path
from statistics import mean
from xml.sax.saxutils import escape

from Tests.competition import plan, report
from Tests.competition.recovery import percentile
from Tests.four.four_report import common, overview

ROOT = Path(__file__).resolve().parents[2]
WISP, BASE, INK, GREY = '#007d70', '#526d8d', '#132f46', '#486078'
NAMES = {'auto': 'Wisp', 'scx_rusty': 'Rusty', 'scx_lavd': 'LAVD', 'scx_bpfland': 'Bpfland'}


def phase_stats(groups):
    """Each matched 60-second phase has equal weight, even if it missed the SLO."""
    stats = overview(groups)
    for mode, data in stats.items():
        data['mean_p99_ms'] = mean(g[mode]['request_p99_us'] for g in groups) / 1000
        data['wisp_lower'] = sum(g['auto']['request_p99_us'] < g[mode]['request_p99_us']
                                for g in groups)
    return stats


def compare_default(label, stats):
    d, w = stats['default'], stats['auto']
    print(f"{label}（{d['n']} 段） 分段 P99 均值 {d['mean_p99_ms']:.2f} → {w['mean_p99_ms']:.2f} ms"
          f"（{w['mean_p99_ms']/d['mean_p99_ms']-1:+.2%}），"
          f"后台平均吞吐 {w['mean_eps']/d['mean_eps']-1:+.2%}")


def measurements(root):
    folder = root / 'transfer'
    ref = plan.read(ROOT/'config.json')['reference']
    study, rows, status = report.load(folder)
    if (plan.identity(study) != ref['freeze']['plans']['transfer'] or status['failed_trials']
            or study['front']['locking'] or study['source'] != 'live'):
        raise ValueError('需要发布批次已核验的 transfer 组')
    groups = common(dict(r, domain='transfer') for r in rows)
    changes = [g for g in groups if g['auto']['phase'] > 1]
    busy = [g for g in groups if g['auto']['back_threads'] == 13]
    stats = phase_stats(groups)
    summary = plan.read(root/'summary.json')
    expected = summary['by_domain']['transfer']
    if (len(groups) != 36 or len(changes) != 18 or len(busy) != 12
            or sha256((root/'summary.json').read_bytes()).hexdigest() != ref['original_manifests_sha256']['summary.json']
            or 'transfer' in summary['diagnostics']
            or any(not isclose(stats[m][k], v, rel_tol=1e-12)
                   for m, record in expected.items() for k, v in record.items())):
        raise ValueError('缺少完整的 36 段五方配对或复核结果不符')

    after = phase_stats(changes)
    for mode, data in stats.items():
        pooled = []
        for g in groups:
            row = g[mode]
            stage = plan.directory(folder, {'id': row['block']}, mode) / f"phase-{row['phase']:02}"
            with (stage/'requests.csv').open(newline='') as stream:
                values = [us for t, us in (map(int, pair) for pair in csv.reader(stream))
                          if row['start_ns'] <= t < row['end_ns']]
            if (row['end_ns'] - row['start_ns'] != study['window']['score_s'] * 10**9
                    or len(values) != row['requests'] or percentile(values) != row['request_p99_us']
                    or row['events']/study['window']['score_s'] != row['back_events_s']):
                raise ValueError(f'计分窗口请求数或 P99 不符 {stage}')
            pooled.extend(values)
        slow = sum(x > study['latency_limit_us'] for x in pooled)
        data.update(requests=len(pooled), pooled_ms=percentile(pooled)/1000, slow=slow,
                    slow_rate=slow/len(pooled), pass_rate=data['passed']/data['n'],
                    change_rate=after[mode]['passed']/after[mode]['n'])
    print('保留 default 达标段数', sum(g['auto']['passed'] and g['default']['passed'] for g in groups))
    compare_default('全部', stats)
    for n in range(1, study['rounds']+1):
        compare_default(f'第 {n} 轮', phase_stats([g for g in groups if g['auto']['repeat'] == n]))
    compare_default('负载变化后', after)
    pressure = phase_stats(busy)
    compare_default('负载 B', pressure)
    print(f"负载 B 的 Bpfland 分段 P99 均值 {pressure['scx_bpfland']['mean_p99_ms']:.2f} ms")
    print('负载 B 的 P99 降低且后台吞吐不降段数',
          sum(g['auto']['request_p99_us'] < g['default']['request_p99_us']
              and g['auto']['events'] >= g['default']['events'] for g in busy))
    return stats


def rect(x, y, w, h, color, radius=0):
    return f'<rect x="{x}" y="{y}" width="{w:.2f}" height="{h}" rx="{radius}" fill="{color}"/>'


def text(x, y, value, size=21, color=INK, bold=False, align='start'):
    return (f'<text x="{x:.2f}" y="{y}" fill="{color}" font-size="{size}" '
            f'font-weight="{700 if bold else 400}" text-anchor="{align}">{escape(value)}</text>')


def chart(title, description, height, elements):
    body = '\n'.join(elements)
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="1080" height="{height}" viewBox="0 0 1080 {height}" role="img" aria-labelledby="title desc">
<title id="title">{escape(title)}</title>
<desc id="desc">{escape(description)}</desc>
<style>text {{ font-family: "Segoe UI", "Noto Sans CJK SC", "Microsoft YaHei", "PingFang SC", sans-serif; font-variant-numeric: tabular-nums; }}</style>
<rect x="1" y="1" width="1078" height="{height-2}" rx="16" stroke="#d7e3ea" stroke-width="2" fill="#ffffff"/>
{rect(30, 25, 6, 28, WISP, 3)}
{text(50, 49, title, 27, bold=True)}
{body}
</svg>
"""


def default_chart(stats):
    default, wisp = stats['default'], stats['auto']
    elements = [rect(657, 31, 28, 14, BASE, 3), text(696, 46, 'Linux default', 20),
                rect(893, 31, 28, 14, WISP, 3), text(932, 46, 'Wisp', 20, WISP, True),
                rect(852, 77, 202, 512, '#edf8f5', 9)]
    rows = [('分段 P99 均值', '36 段等权 · 毫秒', 'mean_p99_ms', '.2f', 40),
            ('全量请求 P99', '合并所有请求 · 毫秒', 'pooled_ms', '.2f', 40),
            ('慢请求占比', '请求延迟超过 30 ms', 'slow_rate', '.3%', .016),
            ('前台达标率', '全部 36 段', 'pass_rate', '.2%', 1),
            ('负载变化后达标率', '共 18 段', 'change_rate', '.2%', 1),
            ('后台平均吞吐', 'sysbench 事件 / 秒', 'mean_eps', ',.1f', 15000)]
    for i, (name, unit, key, fmt, maximum) in enumerate(rows):
        y = 118 + i*86
        if i:
            elements.append(rect(30, y-43, 800, 1, '#e1e9ee'))
        elements += [text(32, y-2, name, 22, bold=True), text(32, y+24, unit, 17, GREY)]
        for dy, data, color in [(-15, default, BASE), (15, wisp, WISP)]:
            w = 448*data[key]/maximum
            elements += [rect(241, y+dy-8, 448, 16, '#eff3f7', 4),
                         rect(241, y+dy-8, w, 16, color, 4),
                         text(824, y+dy+7, format(data[key], fmt), 21, color, True, 'end')]
        if key in ('pass_rate', 'change_rate'):
            delta = f"{100*(wisp[key]-default[key]):+.2f} 个百分点"
        else:
            delta = f"{wisp[key]/default[key]-1:+.2%}".replace('-', '−')
        elements.append(text(953, y+9, delta, 22 if '个' in delta else 27, WISP, True, 'middle'))
    elements.append(text(32, 628, '每行从零起按同一刻度比较，右侧为 Wisp 相对 Linux default 的变化。', 18, GREY))
    return chart('前台延迟与后台吞吐', '关闭锁竞争，三轮配对。均值按段等权，全量 P99 和慢请求占比按请求计算。', 652, elements)


def scx_chart(stats):
    base = stats['auto']['mean_p99_ms']
    elements = [text(32, 89, '各段请求 P99 的算术平均值（毫秒）', 20, GREY),
                text(773, 89, 'Wisp 相对变化', 19, GREY, True, 'middle'),
                text(962, 89, 'Wisp 更低的段数', 19, GREY, True, 'middle')]
    for tick in range(0, 26, 5):
        x = 166+tick*17
        elements += [rect(x, 115, 1, 254, '#dfe7ed'), text(x, 397, str(tick), 17, GREY, align='middle')]
    for i, (mode, name) in enumerate(NAMES.items()):
        data = stats[mode]
        value = data['mean_p99_ms']
        y, color = 146+i*64, WISP if mode == 'auto' else BASE
        elements += [text(32, y+8, name, 23, color, True),
                     rect(166, y-15, value*17, 30, color, 4),
                     rect(174+value*17, y-15, 80, 30, '#fff'),
                     text(180+value*17, y+8, f'{value:.2f}', 22, color, True)]
        if mode == 'auto':
            elements.extend(text(x, y+7, '—', 21, GREY, align='middle') for x in (773, 962))
            continue
        diff = base/value-1
        shade, ink = ('#edf8f5', WISP) if diff < 0 else ('#f2f5f8', INK)
        elements += [rect(698, y-21, 150, 42, shade, 8),
                     text(773, y+8, f'{diff:+.2%}'.replace('-', '−'), 24, ink, True, 'middle'),
                     text(962, y+8, f"{data['wisp_lower']} / {data['n']}", 23, INK, True, 'middle')]
    elements.append(text(32, 438, '每种策略均计入全部 36 段。负值表示 Wisp 的平均 P99 更低，持平不计为更低。', 18, GREY))
    return chart('Wisp 与固定 SCX 的分段 P99 对比', '按轮次、负载轨迹和阶段配对。条形越短表示平均延迟越低。', 462, elements)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, default=ROOT/plan.read(ROOT/'config.json')['reference']['archive'])
    parser.add_argument('--output', type=Path, default=ROOT/'docs/performance')
    args = parser.parse_args()
    results = measurements(args.archive)
    for mode, values in results.items():
        print(mode, values)
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output/'default.svg').write_text(default_chart(results), encoding='utf-8')
    (args.output/'scx-p99.svg').write_text(scx_chart(results), encoding='utf-8')
