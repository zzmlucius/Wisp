"""Steady and changing workloads on a single, continuously running Agent."""
# Separate steady-state holding from workload-change responses when summarizing policy behavior.
from statistics import median

from .plan import MODES, scenario_names


def scenarios(plan, rows, response):
    from .report import summarize

    result = {}
    for key in scenario_names(plan["points"]):
        subset = [r for r in rows if r["scenario"] == key]
        data = summarize(subset, overall=False)
        observed = [r for r in response["records"] if r["scenario"] == key and r["status"] == "ok"]
        known = [r for r in observed if r["return_case"] != "missing"]
        hold = [r for r in known if r["hold_preferred"] and r["supported_decisions"]]
        need = [r for r in known if r["needs_rescue"]]
        hit = [r for r in need if r["first_passing_s"] is not None]
        # The first phase of a new trial is a cold start, never a reaction to a workload change.
        changes = [r for r in need if r["phase"] > 1]
        reached = [r for r in changes if r["first_passing_s"] is not None]
        delays = [r["first_passing_s"] for r in reached]
        data.update(observed=len(observed), assessed=len(known),
                    unsupported=sum(not r["supported_decisions"] for r in observed),
                    hold_cases=len(hold), held=sum(not r["actions"] for r in hold),
                    need=len(need), reached=len(hit), ended=sum(r["ends_passing"] for r in need),
                    actual_pass=sum(r["auto_passed"] for r in need),
                    changes=len(changes), change_hits=len(delays), within_15s=sum(s <= 15 for s in delays),
                    change_median_s=median(delays) if delays else None,
                    decision_median_s=median(r["first_passing_begin_s"] for r in reached) if reached else None,
                    apply_median_s=median(r["first_passing_apply_s"] for r in reached) if reached else None,
                    reversals=sum(r["reversals"] for r in observed),
                    switches=sum(len(r["actions"]) for r in observed),
                    after_30s=sum(e["confirmed_s"] > 30 for r in observed for e in r["actions"]))
        result[key] = data
    return result


def render(plan, summary):
    names = scenario_names(plan["points"])
    points = "，".join(f"{letter} 为 {point}" for letter, point in zip("ABC", plan["points"]))
    lines = ["", "## 典型场景", "",
             f'前台线程 / 后台线程 / 目标 RPS。{points}。',
             "五方共同有效的阶段用于成绩比较。缺失时钟和跨界动作不参与行为判断。", "",
             "| 场景 | 五方可比 | default | LAVD | Bpfland | Rusty | Agent | 段内切换 | 30 秒后切换 |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for key, s in summary["scenarios"].items():
        passes = " | ".join(str(s["common_pass"][m]) for m in MODES)
        lines.append(f'| {names[key]} | {s["common"]}/{s["planned"]} | {passes} | '
                     f'{s["switches"]} | {s["after_30s"]} |')
    lines += ["", "起点达标且没有其他达标策略超过后台增益门槛时，考察是否保持。"
              "起点未达标而有其他固定策略达标时，考察是否切到其中之一。"
              "响应时间从新负载共同运行开始算至目标调度器确认，只统计成功抵达，冷启动单列。"
              "15 秒是预设观察线。整段成绩包括检测和切换损失。", "",
              "| 场景 | 无切换 / 宜保持 | 抵达 / 需救回 | 需救回时 Agent 实际达标 | 变化后 15 秒内抵达 / 机会 | 决策 / 执行 / 抵达中位秒 | 整段无支持 |",
              "|---|---:|---:|---:|---:|---:|---:|"]
    for key, s in summary["scenarios"].items():
        lag = "—" if s["change_median_s"] is None else " / ".join(
            f'{s[k]:.2f}' for k in ("decision_median_s", "apply_median_s", "change_median_s"))
        def ratio(n, count):
            return f"{n}/{count}" if count else "—"
        lines.append(f'| {names[key]} | {ratio(s["held"], s["hold_cases"])} | {ratio(s["reached"], s["need"])} | '
                     f'{ratio(s["actual_pass"], s["need"])} | {ratio(s["within_15s"], s["changes"])} | {lag} | '
                     f'{s["unsupported"]} |')
    lines += ["", "— 表示没有可观察机会。各列中位数独立计算。整段无训练支持不记作主动保持。"
              "场景切换数只计完整落在共同运行区间内的动作。"
              "动态场景各段会重启负载，Agent 连续运行。稳态场景为一次连续负载。"]
    return lines
