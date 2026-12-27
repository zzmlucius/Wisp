"""Align confirmed Agent actions with workload clocks after a closed-loop trial."""
# Attribute reactions using actual workload and confirmation clocks, not the requested scenario order alone.
import json
from statistics import median

from .plan import FIXED, directory, read


NS = 10**9


def changes(events, expected, *, require_clocks=False):
    policy, previous = "default", 0
    switches = []
    for event in events:
        start = event["evaluated_ns"]
        if type(start) is not int or start < previous or event["current"] != policy:
            raise ValueError("决策顺序或策略链断裂")
        previous = start
        after = event["after"]
        if event["action"] == "switched":
            end = event["confirmed_ns"]
            if (type(end) is not int or end < start or after not in FIXED or
                    after == policy or after != event["predicted_policy"]):
                raise ValueError("切换确认异常")
            if require_clocks or "action_started_ns" in event or "first_observed_ns" in event:
                request, seen = event.get("action_started_ns"), event.get("first_observed_ns")
                if (type(request) is not int or type(seen) is not int
                        or not start <= request <= seen <= end):
                    raise ValueError("发起、首次观测与稳定确认时钟不完整或乱序")
            switches.append((start, end, after))
            policy, previous = after, end
        elif after != policy:
            raise ValueError("缺少策略切换记录")
    if len(switches) != expected:
        raise ValueError("切换次数与原始日志不一致")
    return switches


def boundaries(folder, count, *, score_s=None):
    periods = []
    previous_end = 0
    for i in range(1, count+1):
        execution = read(folder / f"phase-{i:02}/execution.json")
        children = execution["children"]
        if execution["status"] != "completed" or set(children) != {"front", "back"}:
            raise ValueError("缺少前后台共同负载记录")
        start = max(c["exec_monotonic_ns"] for c in children.values())
        end = min(c["last_alive_ns"] for c in children.values())
        if (type(start) is not int or type(end) is not int or not 0 < start < end
                or start < previous_end):
            raise ValueError("阶段时钟无效")
        previous_end = end
        if score_s is not None:
            if end < start + score_s*NS:
                raise ValueError("共同运行时长未覆盖计分窗口")
            end = start + score_s*NS
        periods.append((start, end))
    return periods


def phase_response(start, end, switches, fixed, margin):
    # Never use the final cleanup to credit a return. Treat straddling actions as unresolved.
    if any(a < start <= b or a < end <= b for a, b, _ in switches):
        return dict(status="boundary")
    initial = next((p for _, t, p in reversed(switches) if t < start), "default")
    actions = [dict(begin_s=(a-start)/NS, confirmed_s=(t-start)/NS, target=p)
               for a, t, p in switches if start <= t < end]
    inside = [(r["confirmed_s"], r["target"]) for r in actions]
    path = [initial] + [p for _, p in inside]
    returned = next((s for s, p in inside if p == "default"), None)
    row = dict(status="ok", path=path, actions=actions, duration_s=(end-start)/NS,
               first_switch_s=inside[0][0] if inside else None,
               reversals=sum(a == b for a, b in zip(path, path[2:])),
               return_s=returned if initial != "default" else None,
               first_switch_risk=None, return_case="missing")
    if any(fixed[p]["passed"] is None for p in FIXED):
        return row
    passing = [p for p in FIXED if fixed[p]["passed"]]
    # Classify opportunities only from independent fixed-arm measurements.
    # A controller need not change when all arms miss their target.
    start_eps = fixed[initial]["back_events_s"]
    row["needs_rescue"] = bool(passing) and initial not in passing
    row["hold_preferred"] = initial in passing and not any(
        fixed[p]["back_events_s"] > start_eps * (1 + margin) for p in passing)
    if row["needs_rescue"]:
        reached = next((a for a in actions if a["target"] in passing), None)
        row["first_passing_s"] = reached["confirmed_s"] if reached else None
        row["first_passing_begin_s"] = reached["begin_s"] if reached else None
        row["first_passing_apply_s"] = reached["confirmed_s"] - reached["begin_s"] if reached else None
        row["ends_passing"] = path[-1] in passing
    if inside:
        row["first_switch_risk"] = fixed[initial]["passed"] and not fixed[path[1]]["passed"]
    baseline = fixed["default"]
    others = [fixed[p]["back_events_s"] for p in FIXED[1:] if fixed[p]["passed"]]
    if initial == "default":
        row["return_case"] = "already_default"
    elif not baseline["passed"]:
        row["return_case"] = "no_advantage"
    elif not others:
        row["return_case"] = "only_default"
    elif min(others) > 0 and baseline["back_events_s"] > max(others) * (1 + margin):
        row["return_case"] = "faster_default"
    else:
        row["return_case"] = "no_advantage"
    return row


def analyze(root, plan, rows):
    groups = {}
    for row in rows:
        groups.setdefault((row["block"], row["phase"]), {})[row["mode"]] = row
    records, errors = [], []
    for block in plan["blocks"]:
        folder = directory(root, block, "auto")
        try:
            trial = read(folder / "result.json")
            if trial["status"] != "completed" or trial["restored"] is not True:
                raise ValueError("Agent 轨迹未完成或未恢复")
            events = [json.loads(line) for line in (folder / "decisions.jsonl").read_text().splitlines()]
            if not events:
                raise ValueError("缺少决策")
            if block.get("scenario"):
                valid_count = sum(e["action"] != "discard" and e["predicted_policy"] is not None
                                  for e in events)
                if valid_count != trial["decisions"]:
                    raise ValueError("有效决策次数与原始日志不一致")
            switches = changes(events, trial["switches"], require_clocks=True)
            clocks = {e["confirmed_ns"]: e for e in events if e["action"] == "switched"}
            periods = boundaries(folder, len(block["rates"]), score_s=plan.get("window", {}).get("score_s"))
        except (OSError, KeyError, TypeError, ValueError) as exc:
            errors.append(dict(block=block["id"], error=str(exc)))
            continue
        for i, (start, end) in enumerate(periods, 1):
            group = groups[block["id"], i]
            row = (phase_response(start, end, switches, group, plan["mapping"]["min_gain"])
                   if group["auto"]["passed"] is not None else dict(status="missing"))
            if block.get("scenario") and row["status"] == "ok":
                valid = [e for e in events if start <= e["evaluated_ns"] < end and
                         e["action"] != "discard" and e.get("predicted_policy") is not None]
                for action in row["actions"]:
                    stamp = start + round(action["confirmed_s"] * NS)
                    event = clocks[stamp]
                    if "first_observed_ns" in event:
                        action.update(request_s=(event["action_started_ns"] - start)/NS,
                                      observed_s=(event["first_observed_ns"] - start)/NS,
                                      history_s=event.get("history_s"))
                row["valid_decisions"] = len(valid)
                row["supported_decisions"] = sum(e.get("estimate_source") != "unsupported" for e in valid)
                if not valid:
                    row = dict(status="no_decisions")
            auto = group["auto"]
            if "window" in plan:
                row["window_decisions"] = sum(start <= e["evaluated_ns"] < end and e["action"] != "discard"
                                              and e["predicted_policy"] is not None for e in events)
                row["window_switches"] = sum(start <= a <= t < end for a, t, _ in switches)
            if row.get("needs_rescue"):
                row["auto_passed"] = auto["passed"]
            if row.get("return_case") in ("only_default", "faster_default"):
                incumbent = group[row["path"][0]]
                row["auto_passed"] = auto["passed"]
                row["back_vs_start_pct"] = (
                    100 * (auto["back_events_s"] / incumbent["back_events_s"] - 1)
                    if auto["passed"] and incumbent["passed"] and incumbent["back_events_s"] > 0 else None)
            records.append(dict(block=block["id"], phase=i, scenario=block.get("scenario"),
                                front_workers=auto.get("front_workers"), target_rps=auto.get("target_rps"),
                                back_threads=auto.get("back_threads"), **row))
    usable = [r for r in records if r["status"] == "ok"]
    no_decisions = sum(r["status"] == "no_decisions" for r in records)
    boundary = sum(r["status"] == "boundary" for r in records)
    first = [r["first_switch_s"] for r in usable if r["first_switch_s"] is not None]
    risks = [r["first_switch_risk"] for r in usable if r["first_switch_risk"] is not None]
    opportunities = [r for r in usable if r["return_case"] in ("only_default", "faster_default")]
    delays = [r["return_s"] for r in opportunities if r["return_s"] is not None]
    progress = [r["back_vs_start_pct"] for r in opportunities if r["back_vs_start_pct"] is not None]
    return dict(records=records, errors=errors, usable=len(usable), switched=len(first),
                no_decisions=no_decisions, boundary=boundary,
                first_s=median(first) if first else None, risk=sum(risks), risk_n=len(risks),
                reversals=sum(r["reversals"] for r in usable), opportunities=len(opportunities),
                only_default=sum(r["return_case"] == "only_default" for r in opportunities),
                returned=len(delays), return_s=median(delays) if delays else None,
                stayed=sum(r["path"][-1] == "default" for r in opportunities),
                passed=sum(r["auto_passed"] for r in opportunities), back_n=len(progress),
                back_vs_start_pct=median(progress) if progress else None,
                no_advantage=sum(r["return_case"] == "no_advantage" for r in usable),
                already_default=sum(r["return_case"] == "already_default" for r in usable),
                missing=sum(r["return_case"] == "missing" for r in usable))


def render(summary, margin):
    def delay(t):
        return "无观测" if t is None else f"{t:.2f} 秒"

    s = summary
    change = "无观测" if not s["back_n"] else f"{s['back_vs_start_pct']:+.2f}%"
    return ["", "## 闭环响应", "",
            f"日志或时钟异常 {len(s['errors'])} 组，切换跨界 {s['boundary']} 段，"
            f"段内未观察到有效决策 {s['no_decisions']} 段。这些记录不参与响应统计，整段负载成绩单独保留。",
            f"按共同负载时钟可分析 {s['usable']} 段，段内完成切换 {s['switched']} 段。"
            f"从阶段开始到首次确认的中位数为 {delay(s['first_s'])}，段内连续两次切换回原策略 {s['reversals']} 次。",
            f"起点已在 default 的有 {s['already_default']} 段，未见明确返回优势的有 {s['no_advantage']} 段，"
            f"固定对照缺测 {s['missing']} 段。", "",
            f"从 SCX 起步，且同组只有 default 达标，或 default 达标且后台比其他达标策略中最快者高出"
            f" {margin:.1%} 以上，记为一次返回机会。共 {s['opportunities']} 次，其中仅 default 达标"
            f" {s['only_default']} 次。实际返回 {s['returned']} 次，段末仍在 default 的有 {s['stayed']} 次。"
            f"成功返回耗时中位数为 {delay(s['return_s'])}。",
            f"所有返回机会中 Agent 达标 {s['passed']} 段。与起点固定策略共同达标 {s['back_n']} 段，"
            f"整段后台吞吐相对起点的变化中位数为 {change}，包含未切换的机会。",
            f"有固定成绩可查的 {s['risk_n']} 次段内首次切换中，{s['risk']} 次起点达标而目标未达标。"
            "这是固定对照提示的风险，不能认定为切换造成的损害。时钟缺失或动作跨界的阶段单列于 report.json。"]
