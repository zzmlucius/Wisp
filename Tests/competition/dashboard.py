"""Portable, self-contained view of the same records as the competition report."""
from html import escape

from .plan import MODES, scenario_names

NAMES = dict(default="Default", scx_lavd="LAVD", scx_bpfland="Bpfland", scx_rusty="Rusty", auto="Agent")
COLORS = dict(zip(MODES, ("#54657b", "#5572d2", "#ac7220", "#9955a6", "#008370"), strict=True))

STYLE = """
*{box-sizing:border-box}body{margin:0;background:#f2f5f7;color:#182a3a;font:15px/1.6 system-ui,sans-serif;font-variant-numeric:tabular-nums}
main{max-width:1120px;padding:24px;margin:auto}header{background:#112d3b;color:white;padding:25px 30px;border-radius:18px}
h1{font-size:clamp(22px,4vw,32px);line-height:1.3;margin:10px 0}h2{font-size:19px;margin:0 0 12px}
h3{font-size:16px;margin:0 0 4px}p{margin:6px 0}.note,small,footer{color:#516579;font-size:13px}
header .note{color:#c3d6e0;overflow-wrap:anywhere}mark{font-size:13px;border-radius:5px;padding:3px 9px;background:#ffe4a0;color:#523c0f}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(345px,100%),1fr));gap:16px;margin:18px 0}
section,article{background:white;border:1px solid #dfe6eb;border-radius:15px;padding:21px}
.bar{margin:12px 0;display:grid;grid-template-columns:62px 1fr 55px;gap:12px;align-items:center}
.track{height:13px;background:#e8eef3;border-radius:3px;overflow:hidden;display:flex}
.bar b{text-align:right}i{display:block;height:100%}.pass{color:#007968}.miss{color:#b6422b}.unknown{color:#64748b}
.insight{font-size:24px;margin-top:12px;font-weight:650}summary{cursor:pointer;color:#28546a}
.scroll{overflow:auto}table{width:100%;border-collapse:collapse;white-space:nowrap}th,td{text-align:right;padding:10px 8px;border-bottom:1px solid #e6ecf1}
th:first-child,td:first-child{text-align:left}th{font-size:13px;color:#516579}td:last-child{background:#e8f7f4;font-weight:650}
.phase{margin:15px 0;padding:16px;background:#f6f9fa;border-radius:10px}.path{min-height:26px;margin:8px 0;overflow-wrap:anywhere}
.legend{display:flex;gap:18px;flex-wrap:wrap;font-size:13px}.dot{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:5px}
select{font:inherit;padding:5px;border:1px solid #b5c3cc;border-radius:6px;color:#183346;background:#fff}
section+section{margin-top:16px}.row{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}
footer{margin:20px 0}a{color:#126657}section a{font-size:13px}
@media(max-width:600px){main{padding:10px}section,article,header{padding:14px}.grid{gap:10px}}
@media print{body{background:white}.phase,article{break-inside:avoid}select{display:none}.phase[hidden]{display:block}}
"""


def ratio(n, count):
    return f"{n}/{count}" if count else "—"


def bars(data):
    n = data["common"]
    parts = []
    for mode in MODES:
        passed = data["common_pass"][mode]
        width = 100 * passed/n if n else 0
        parts.append(f'<div class="bar"><span>{NAMES[mode]}</span><div class="track">'
                     f'<i style="width:{width:.3f}%;background:{COLORS[mode]}"></i></div>'
                     f'<b>{ratio(passed,n)}</b></div>')
    return "".join(parts)


def render_path(r):
    if r and r["status"] == "no_decisions":
        return '<p class="unknown">段内没有有效决策，无法判断是否主动保持</p>'
    if not r or r["status"] != "ok":
        return '<p class="unknown">时钟或成绩缺失，或切换跨越阶段边界</p>'
    times = [0.] + [a["confirmed_s"] for a in r["actions"]] + [r["duration_s"]]
    parts, notes = [], []
    for mode, t0, t1 in zip(r["path"], times[:-1], times[1:], strict=True):
        label = f"{NAMES[mode]}  {t0:.2f}–{t1:.2f} 秒"
        parts.append(f'<i title="{label}" style="width:{100*(t1-t0)/times[-1]:.5f}%;background:{COLORS[mode]}"></i>')
        notes.append(f"{NAMES[mode]} {t0:.1f}s")
    timing = ""
    if r.get("needs_rescue"):
        timing = ("未抵达达标候选" if r["first_passing_s"] is None else
                  f'抵达达标候选 {r["first_passing_s"]:.2f}s　·　决策前 {r["first_passing_begin_s"]:.2f}s'
                  f'　·　执行 {r["first_passing_apply_s"]:.2f}s')
    if not r["supported_decisions"]:
        timing = "整段无训练支持"
    return ('<div class="track">' + "".join(parts) + '</div><div class="path">起点与确认时间　'
            + " → ".join(notes) + f'　·　共 {times[-1]:.1f}s</div><small>{timing}</small>')


def window_table(record):
    if not record:
        return ""
    rows = []
    span = record.get("span_s", 55)
    for mode in MODES:
        arm = record["arms"].get(mode)
        if not arm:
            cells = f'<td class="unknown" colspan="{span//5+1}">无可核验窗口</td>'
        else:
            columns = []
            for item in arm["bins"]:
                color, mark = ("pass", "✓") if item["passed"] else ("miss", "×")
                title = f"P99 {item['p99_us']} µs · {item['rps']:g} RPS"
                columns.append(f'<td class="{color}" title="{title}">{mark}</td>')
            cells = ''.join(columns) + f'<td>{arm["pass_s"]} s{" *" if arm["late_exit"] else ""}</td>'
        rows.append(f'<tr><td>{NAMES[mode]}</td>{cells}</tr>')
    timing = [f'{NAMES[a["target"]]}　建议 {a["begin_s"]:.2f} s　发起 {a["request_s"]:.2f} s　'
              f'首次观测 {a["observed_s"]:.2f} s　稳定确认 {a["confirmed_s"]:.2f} s'
              for a in record["actions"]]
    if timing:
        t = record["after_switch_s"]
        timing.append('末次动作后连续两窗达标的确认时刻为 ' + (f'{t} s' if t else '未观测到'))
    head = ''.join(f'<th>{i}</th>' for i in range(5, span+1, 5))
    note = '前台全程超出计时预算，前 60 秒已独立核验' if 'span_s' in record else '前台退出超时，仅供诊断'
    return ('<p>' + '<br>'.join(timing) + '</p><small>共同运行起每 5 秒一窗，含首窗。'
            f'✓ 达标　× 超限　* {note}</small>'
            f'<div class="scroll"><table><thead><tr><th>窗末秒</th>{head}<th>达标合计</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div>')


def detail(block, i, group, response, names, recovery):
    s = block["scenario"]
    auto = group["auto"]
    point = f'{auto["front_workers"]}/{auto["back_threads"]}/{auto["target_rps"]}'
    rows = []
    for title, field, fmt in (("前台", "passed", ""), ("请求 p99 · ms", "request_p99_us", ".2f"),
                              ("实际 RPS", "actual_rps", ".1f"), ("后台事件 / 秒", "back_events_s", ",.1f")):
        values = []
        for m in MODES:
            r = group[m]
            if r["passed"] is None:
                values.append('<td class="unknown">缺测</td>')
            elif field == "passed":
                values.append('<td class="pass">达标</td>' if r[field] else '<td class="miss">超限</td>')
            else:
                value = r[field] / 1000 if field == "request_p99_us" else r[field]
                values.append(f'<td>{value:{fmt}}</td>')
        rows.append(f'<tr><td>{title}</td>{"".join(values)}</tr>')
    headers = "".join(f"<th>{NAMES[m]}</th>" for m in MODES)
    return f"""<div class="phase" data-kind="{s}"><div class="row"><h3>{names[s]}　·　第 {block['repeat']} 轮　/　第 {i} 段</h3>
    <small>{s[i-1]}　{point}</small></div>{render_path(response)}
    <div class="scroll"><table><thead><tr><th>本段结果</th>{headers}</tr></thead><tbody>{''.join(rows)}</tbody></table></div>{window_table(recovery)}</div>"""


def dashboard(plan, rows, summary, label):
    lookup = {(r["block"],r["phase"]):r for r in summary["response"]["records"]}
    groups = {}
    for row in rows:
        groups.setdefault((row["block"],row["phase"]), {})[row["mode"]] = row
    names = scenario_names(plan["points"])
    diagnostic = summary.get("recovery", {})
    windows = {(r["block"], r["phase"]): r for r in diagnostic.get("records", [])}
    details = "".join(detail(b,i,groups[b["id"],i],lookup.get((b["id"],i)),names,windows.get((b["id"],i)))
                      for b in plan["blocks"] for i in range(1,len(b["rates"])+1))
    options = "".join(f'<option value="{key}">{text}</option>' for key,text in names.items())
    cards = []
    for key, data in summary["scenarios"].items():
        if len(key) == 1:
            line = f'宜保持时未切换 {ratio(data["held"],data["hold_cases"])}　·　30 秒后切换 {data["after_30s"]} 次'
        else:
            line = f'变化后 15 秒内抵达 {ratio(data["within_15s"],data["changes"])}　·　段内往返 {data["reversals"]} 次'
        cards.append(f'<article><h2>{names[key]}</h2><p>{line}</p>{bars(data)}'
                     f'<small>五方可比 {data["common"]}/{data["planned"]} 段　·　有时钟记录 {data["observed"]} 段</small></article>')
    top = summary["best_fixed"]
    best = "、".join(NAMES[m] for m in top) or "无可比数据"
    if top and not summary["common_pass"][top[0]]:
        best = "四个固定策略均为零达标"

    def gap(pair):
        diff = pair.get("delta_pp")
        return f'{diff:+.1f} 个百分点' if diff is not None else "—"

    baseline = summary["common_default"]
    gain = baseline["back_gain_pct"]
    background = f'{gain:+.1f}%' if gain is not None else "—"
    response = summary["response"]
    clock = (f"采集间隔 {plan['sample_interval_ms']} ms　·　开发场景闭环验证"
             if "calibration" in plan or "candidate" in plan else "")
    if "window" in plan:
        clock = f"共同启动后前 {plan['window']['score_s']} 秒计分　·　{escape(plan['study'])}"
    switch_scope = "计分窗内" if "window" in plan else "全程"
    if diagnostic:
        clock += (f"　·　{'一轮核验' if plan['rounds'] == 1 else '三轮对照'}　·　"
                  f"窗口可比 {diagnostic['common']}/{diagnostic['planned']} 段　·　诊断异常 {len(diagnostic['errors'])} 项")
        clock += "　·　" + summary["assessment"]
    points = "　　".join(f"{key}　{escape(value)}" for key, value in zip("ABC", plan["points"]))
    legend = "".join(f'<span><span class="dot" style="background:{COLORS[m]}"></span>{NAMES[m]}</span>' for m in MODES[:-1])
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Wisp · {escape(label)}</title><style>{STYLE}</style><main><header><mark>{escape(label)}</mark>
<h1>Wisp　调度策略闭环对照</h1><p>前台线程 / 后台线程 / RPS　　{points}</p>
<div class="note">{plan['rounds']} 轮　·　每段 {plan['runtime_s']} 秒　·　请求 p99 ≤ {plan['latency_limit_us']/1000:g} ms　·　RPS ±{plan['rps_tolerance']:.0%}</div>
<div class="note">策略编号　{escape(plan.get('policy_id') or '未冻结或模拟')}</div>
<div class="note">{escape(clock)}</div></header>
<div class="grid"><article><h2>各策略前台达标段数</h2>{bars(summary)}<small>五方共同有效 {summary['common']}/{summary['planned']} 段</small></article>
<article><h2>Agent 达标率差 · 五方共同有效</h2><div class="insight">{gap(baseline)}</div>相对 Default，救回 {baseline['rescued']} 段，损害 {baseline['harmed']} 段
<div class="insight">{gap(summary['best_comparisons'][top[0]] if top else {})}</div>相对全程最佳固定策略 <b>{best}</b>
<p>与 Default 共同达标时后台吞吐变化中位数 <b>{background}</b>（{baseline['progress_n']} 段）</p>
<p class="note">整段计分包含启动、观测和切换。{switch_scope}切换 {summary['switches']} 次，异常场次 {len(summary['failed_trials'])}，响应记录异常 {len(response['errors'])} 组，跨界 {response['boundary']} 段，无有效决策 {response['no_decisions']} 段。</p></article></div>
<section><h2>稳态保持与负载变化</h2><p class="note">起点达标且其他合格候选的后台增幅均未超过 {plan['mapping']['min_gain']:.1%} 时看保持。起点超限而有其他策略达标时看抵达，冷启动不计入变化响应。— 表示没有可计机会。抵达不保证整段达标。</p>
<div class="grid">{''.join(cards)}</div></section>
<section><div class="row"><h2>逐段对比与 Agent 路径</h2><label>场景　<select id="pick"><option value="">全部</option>{options}</select></label></div>
<p class="note">按调度器确认时刻着色。切换过程归在上一策略的色段内。每段重启负载，同条轨迹内 Agent 连续运行。</p>
<div class="legend">{legend}</div>{details}</section>
<footer>数据来源　{escape(label)}　·　<a href="phases.csv">逐段 CSV</a>　·　<a href="report.json">完整 JSON</a>　·　<a href="report.md">配对报告</a></footer>
<script>document.getElementById('pick').onchange=function(){{for(const el of document.querySelectorAll('.phase'))el.hidden=!!this.value&&el.dataset.kind!==this.value}}</script></main></html>"""
