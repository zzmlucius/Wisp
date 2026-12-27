"""Rebuild paired transition diagnostics from native traces, never from controller latency."""
from collections import defaultdict
import csv
import hashlib
import math
import re
from statistics import median

from Tests.calibration.calibration_window import WindowError, front_tail
from Tests.competition.plan import directory, identity, read, save
from Tests.calibration.transition_study import ARMS, HORIZONS, NS, PREFIX_S, RUNTIME_S, build, policies


def evidence_hashes(folder):
    """Keep the original traces and scheduler-independent measurements verifiable after fetch."""
    names = ["requests.csv", "phase-01/front.log", "phase-01/back.log",
             "phase-01/execution.json", "phase-01/launch.json"]
    if (folder / "phase-01/front-native.json").exists():
        names.append("phase-01/front-native.json")
    return {name: hashlib.sha256((folder / name).read_bytes()).hexdigest() for name in names}


def percentile99(values):
    return sorted(values)[math.ceil(.99 * len(values)) - 1] if values else None


def front_bins(path, action_ns, child, phase, plan):
    """Use native bucket values and exact completion times in five-second SLO bins."""
    data = defaultdict(list)
    all_samples = []
    with path.open(newline="") as stream:
        for line in csv.reader(stream):
            stamp, latency = map(int, line)
            if not child["exec_monotonic_ns"] <= stamp <= child["exit_monotonic_s"] * NS or latency <= 0:
                raise ValueError("请求时间或延迟无效")
            data[(stamp - action_ns) // (5 * NS)].append(latency)
            all_samples.append(latency)
    if (not all_samples or percentile99(all_samples) != phase["request_p99_us"] or
            abs(len(all_samples) / RUNTIME_S - phase["actual_rps"]) > .005001):
        raise ValueError("请求记录与原生整场 p99 或 RPS 不符")
    target = phase["target_rps"]
    result = []
    for i in range(-5, max(HORIZONS) // 5):
        values = data[i]
        rps = len(values) / 5
        p99 = percentile99(values)
        passed = (p99 is not None and p99 <= plan["latency_limit_us"]
                  and abs(rps - target) <= target * plan["rps_tolerance"] + 1e-10)
        result.append(dict(start_s=i*5, requests=len(values), rps=rps, p99_us=p99, passed=passed))
    return result


def back_rates(path, threads, phase, duration_s=RUNTIME_S):
    """sysbench reports rounded one-second rates. Reject gaps and implausible totals."""
    pattern = re.compile(r"^\[\s*(\d+)s\s*\]\s+thds:\s*(\d+)\s+eps:\s*([0-9.]+)\s", re.M)
    rates = []
    for stamp, active, eps in pattern.findall(path.read_text()):
        value = float(eps)
        # Some final reports race the worker teardown. This bin lies beyond the observation tail.
        closing = int(stamp) == duration_s and 0 <= int(active) < threads
        if (int(stamp) != len(rates) + 1 or (int(active) != threads and not closing) or
                not math.isfinite(value) or value < 0):
            raise WindowError("后台逐秒数据不连续或线程数异常")
        rates.append(value)
    if (len(rates) not in (duration_s - 1, duration_s) or not phase["total_events"] > 0
            or abs(sum(rates) / phase["total_events"] - 1) > .05):
        raise WindowError("后台进度缺失或与整场事件数不符")
    return rates[:duration_s - 1]


def events(rates, begin, end):
    """Integrate rate bins with partial seconds weighted by overlap."""
    if not 0 <= begin < end <= len(rates):
        raise ValueError("后台时间段没有完整覆盖")
    return sum(rates[i] * (min(end, i+1) - max(begin, i)) for i in range(math.floor(begin), math.ceil(end)))


def check_policy(snapshot, policy, ops):
    expected = ("disabled", None, "0") if policy == "default" else ("enabled", ops, "1")
    if (snapshot["state"], snapshot["ops"], snapshot["switch_all"]) != expected:
        raise ValueError("调度器状态与实验计划不符")


def audit(folder, plan, block, arm, record):
    key = f'block-{block["id"]:02}/{arm}'
    reused = plan.get("resume", {}).get("records", {}).get(key)
    if reused and identity(record) != reused["result_id"]:
        raise ValueError("复用场次记录与原归档不一致")
    expected = reused["plan_id"] if reused else identity(plan)
    if (record["plan_id"], record["block"], record["arm"]) != (expected, block["id"], arm):
        raise ValueError("实验组身份与计划不符")
    source, target = policies(plan, arm)
    for key in ("initial", "final"):
        check_policy(record[key], "default", plan["ops"])
    action = record["action"]
    if read(folder / "action.json") != action:
        raise ValueError("动作时间记录不一致")
    def ops(policy):
        return plan["base_ops"] if policy == plan.get("base") else plan["ops"]

    check_policy(record["before"], source, ops(source))
    check_policy(action["after"], target, ops(target))
    if source == target and record["before"] != action["after"]:
        raise ValueError("保持组在动作时改变了内核状态")
    phase, = record["phases"]
    stage = folder / "phase-01"
    threads = block.get("back_threads", plan["back_threads"])
    if (phase != read(stage / "metrics.json") or phase["target_rps"] != block["rate"]
            or phase["back_threads"] != threads or
            "front_workers" in block and phase.get("front_workers") != block["front_workers"]):
        raise ValueError("原生负载记录异常")
    execution = read(stage / "execution.json")
    children = execution["children"]
    if (execution["status"] != "completed" or set(children) != {"front", "back"}
            or any(c["exit_code"] != 0 for c in children.values())):
        raise ValueError("负载进程未成功结束")
    begin = action["begin_ns"]
    skew = (begin - max(c["exec_monotonic_ns"] for c in children.values())) / NS - PREFIX_S
    end = min(c["last_alive_ns"] for c in children.values())
    if not begin <= action["confirmed_ns"] <= end:
        raise ValueError("定时动作确认失败或共同负载覆盖不足")
    if evidence_hashes(folder) != record["evidence_sha256"]:
        raise ValueError("原始测量日志与归档校验值不符")
    if not 0 <= skew <= .1 or begin + max(HORIZONS)*NS > end:
        raise WindowError("定时动作偏移过大或共同负载覆盖不足")
    tail = front_tail(stage, phase, execution, RUNTIME_S)
    bins = front_bins(folder / "requests.csv", begin, children["front"], phase, plan)
    rates = back_rates(stage / "back.log", threads, phase)
    offset = (begin - children["back"]["exec_monotonic_ns"]) / NS

    def window(start, stop):
        good = sum(b["passed"] for b in bins if start <= b["start_s"] < stop)
        return dict(pass_s=good*5, estimated_events=events(rates, offset + start, offset + stop))

    return dict(block=block["id"], arm=arm, rate=block["rate"], point=block.get("point"), start_skew_s=skew,
                confirm_s=(action["confirmed_ns"] - begin) / NS, front_tail_s=tail, bins=bins, prefix=window(-25, 0),
                horizons={h: window(0, h) for h in HORIZONS})


def comparable(hold, move):
    x, y = hold["prefix"]["estimated_events"], move["prefix"]["estimated_events"]
    return min(x, y) > 0 and max(x, y) <= 1.10 * min(x, y)


def paired(group, plan, block, direction):
    """A→B minus A→A measures net effect. B→B minus A→B estimates transient loss."""
    source, target = policies(plan, direction)
    hold, move, steady = (group[k] for k in (direction[0]*2, direction, direction[1]*2))
    if not comparable(hold, move):
        raise ValueError("同起点前缀后台速度偏离超过可比范围")
    result = []
    for h in HORIZONS:
        a, b, c = (r["horizons"][h] for r in (hold, move, steady))
        if min(a["estimated_events"], c["estimated_events"]) <= 0:
            raise ValueError("固定对照的后台吞吐为零，无法折算损失")
        # Mapping subtracts this from a relative gain expressed in units of A throughput.
        loss = c["estimated_events"] - b["estimated_events"]
        win = (b["pass_s"] > a["pass_s"] or
               b["pass_s"] == a["pass_s"] == h and b["estimated_events"] > 1.05 * a["estimated_events"])
        result.append(dict(block=block["id"], direction=f"{source}->{target}", rate=block["rate"],
                           point=block.get("point"), net_win=win,
                           horizon_s=h, confirm_s=move["confirm_s"],
                           prefix_pass_diff_s=move["prefix"]["pass_s"] - hold["prefix"]["pass_s"],
                           net_pass_s=b["pass_s"] - a["pass_s"],
                           net_events_est=b["estimated_events"] - a["estimated_events"],
                           front_loss_s=c["pass_s"] - b["pass_s"],
                           back_loss_s_est=h * loss / a["estimated_events"]))
    return result


def payback(pairs):
    """Earliest sampled horizon with repeated benefit through the rest of the trace."""
    groups = defaultdict(lambda: defaultdict(dict))
    for r in pairs:
        key = r["direction"], r.get("point") or str(r["rate"])
        groups[key][r["block"]][r["horizon_s"]] = r["net_win"]
    rows = []
    for (direction, point), repeats in sorted(groups.items()):
        complete = [d for d in repeats.values() if set(d) == set(HORIZONS)]
        wins = {h: sum(all(d[t] for t in HORIZONS if t >= h) for d in complete) for h in HORIZONS}
        earliest = next((h for h in HORIZONS if len(complete) == 3 and wins[h] >= 2), None)
        rows.append(dict(direction=direction, point=point, repeats=len(complete),
                         sustained_wins=wins, earliest_s=earliest))
    return rows


def audit_all(root):
    plan = read(root / "plan.json")
    expected = build(plan["profile"], plan["seed"], plan["other"], plan.get("points"), plan.get("base", "default"))
    if any(plan[k] != v for k, v in expected.items()) or plan["kernel"] != "6.18.66-wisp618":
        raise ValueError("计划或内核与 Wisp 切换实验不一致")
    records, pairs, errors, unstarted = [], [], [], []
    for block in plan["blocks"]:
        group = {}
        for arm in ARMS:
            folder = directory(root, block, arm)
            if not folder.exists():
                unstarted.append(dict(block=block["id"], arm=arm))
                continue
            try:
                record = read(folder / "result.json")
                if record["status"] != "completed":
                    detail = " / ".join(p["error"] for p in record.get("phases", []) if p.get("error"))
                    reason = record.get("error", "")
                    if detail and detail not in reason:
                        reason = f"{reason} / {detail}" if reason else detail
                    raise ValueError(reason or "试验未完成")
                group[arm] = audit(folder, plan, block, arm, record)
                records.append(group[arm])
            except (OSError, KeyError, TypeError, ValueError) as exc:
                errors.append(dict(block=block["id"], arm=arm, error=str(exc)))
        for direction in ("ab", "ba"):
            if {"aa", "bb", direction} <= group.keys():
                try:
                    pairs.extend(paired(group, plan, block, direction))
                except ValueError as exc:
                    errors.append(dict(block=block["id"], arm=direction, error=str(exc)))
    return plan, records, pairs, errors, unstarted


def generate(root):
    plan, records, pairs, errors, unstarted = audit_all(root)
    cohorts = defaultdict(list)
    for p in pairs:
        cohorts[p["direction"], p["point"] or str(p["rate"]), p["horizon_s"]].append(p)
    summary = []
    for (direction, point, h), items in sorted(cohorts.items()):
        values = {k: median(p[k] for p in items) for k in
                  ("confirm_s", "net_pass_s", "net_events_est", "front_loss_s", "back_loss_s_est")}
        summary.append(dict(direction=direction, rate=items[0]["rate"], point=point,
                            horizon_s=h, count=len(items), **values))
    recovery = payback(pairs)
    save(root / "report.json", dict(plan_id=identity(plan), records=records, pairs=pairs, errors=errors,
                                    unstarted=unstarted,
                                    summary=summary, payback=recovery,
                                    scope="Diagnostic estimates only. No automatic cost export."))
    counts = f"有效运行 {len(records)}/{4*len(plan['blocks'])}，异常 {len(errors)}，未启动 {len(unstarted)}。"
    lines = ["# Wisp 定时切换对照", "", counts,
             "各列为配对差的中位数。净变化对照保持原策略，损失对照目标策略稳态，负损失表示本次优于稳态。",
             "前台按 5 秒窗评价，后台根据逐秒速率估算。确认耗时包含稳定等待。结果不自动写入线上配置。", "",
             "| 方向 | 负载点或 RPS | 动作后秒数 | 配对 | 确认秒 | 达标净增秒 | 后台净增事件估计 | 前台损失秒 | 后台等效损失秒估计 |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    if "resume" in plan:
        source = plan["resume"]
        lines[3:3] = [f'从 `{source["archive"]}` 复用 {len(source["records"])} 场，'
                      + "、".join(source["records"]) + "。同起点配对在同次启动内完成。"
                      "若同组两对来自不同时段，目标稳态损失估计可能受时段差异影响。", ""]
    for r in summary:
        lines.append(f'| {r["direction"]} | {r["point"]} | {r["horizon_s"]} | {r["count"]} | '
                     f'{r["confirm_s"]:.3f} | {r["net_pass_s"]:+g} | {r["net_events_est"]:+.0f} | '
                     f'{r["front_loss_s"]:+g} | {r["back_loss_s_est"]:+.3f} |')
    lines += ["", "## 切换后多久出现持续净收益", "",
              "前台达标秒数高于保持组，或双方前台全程达标且后台事件数多于保持组 5%，记为有净收益。"
              "每个方向需三次完整配对，其中至少两次从该时点到 60 秒的每个检查点都有净收益。"
              "时间从动作开始计，包含执行耗时。不能将其直接当成未来负载的最短驻留时间。", ""]
    for r in recovery:
        value = (f'{r["earliest_s"]} 秒' if r["earliest_s"] else
                 "重复不足" if r["repeats"] < 3 else "60 秒内未确认")
        lines.append(f'- {r["direction"]}，负载 {r["point"]}，{r["repeats"]} 组，{value}。')
    lines.extend(f'- 第 {r["block"]} 组 {r["arm"]} 前台额外运行 {r["front_tail_s"]:.3f} 秒，仅计共同观测窗。'
                 for r in records if r["front_tail_s"] is not None)
    lines.extend(f'- 第 {e["block"]} 组 {e["arm"]} 缺测，{e["error"]}' for e in errors)
    (root / "report.md").write_text("\n".join(lines)+"\n")
    print("切换报告", root / "report.md", counts)
    return int(bool(errors or unstarted))
