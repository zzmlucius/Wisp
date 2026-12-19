"""Rebuild paired transition diagnostics from native traces, never from controller latency."""
from collections import defaultdict
import csv
import hashlib
import math
import re
from statistics import median

from .competition.plan import directory, identity, read, save
from .transition_study import ARMS, HORIZONS, NS, PREFIX_S, RUNTIME_S, build, policies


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
            raise ValueError("后台逐秒数据不连续或线程数异常")
        rates.append(value)
    if (len(rates) not in (duration_s - 1, duration_s) or not phase["total_events"] > 0
            or abs(sum(rates) / phase["total_events"] - 1) > .05):
        raise ValueError("后台进度缺失或与整场事件数不符")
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
    if (record["plan_id"], record["block"], record["arm"]) != (identity(plan), block["id"], arm):
        raise ValueError("实验组身份与计划不符")
    source, target = policies(plan, arm)
    for key in ("initial", "final"):
        check_policy(record[key], "default", plan["ops"])
    action = record["action"]
    if read(folder / "action.json") != action:
        raise ValueError("动作时间记录不一致")
    check_policy(record["before"], source, plan["ops"])
    check_policy(action["after"], target, plan["ops"])
    if source == target and record["before"] != action["after"]:
        raise ValueError("保持组在动作时改变了内核状态")
    phase, = record["phases"]
    stage = folder / "phase-01"
    if (phase != read(stage / "metrics.json") or phase["error"] or phase["target_rps"] != block["rate"]
            or phase["back_threads"] != plan["back_threads"]):
        raise ValueError("原生负载记录异常")
    execution = read(stage / "execution.json")
    children = execution["children"]
    if (execution["status"] != "completed" or set(children) != {"front", "back"}
            or any(c["exit_code"] != 0 for c in children.values())):
        raise ValueError("负载进程未成功结束")
    begin = action["begin_ns"]
    skew = (begin - max(c["exec_monotonic_ns"] for c in children.values())) / NS - PREFIX_S
    end = min(c["last_alive_ns"] for c in children.values())
    if not 0 <= skew <= .1 or begin + max(HORIZONS)*NS > end or not begin <= action["confirmed_ns"] <= end:
        raise ValueError("定时动作偏移过大、确认失败或共同负载覆盖不足")
    if evidence_hashes(folder) != record["evidence_sha256"]:
        raise ValueError("原始测量日志与归档校验值不符")
    bins = front_bins(folder / "requests.csv", begin, children["front"], phase, plan)
    rates = back_rates(stage / "back.log", plan["back_threads"], phase)
    offset = (begin - children["back"]["exec_monotonic_ns"]) / NS

    def window(start, stop):
        good = sum(b["passed"] for b in bins if start <= b["start_s"] < stop)
        return dict(pass_s=good*5, estimated_events=events(rates, offset + start, offset + stop))

    return dict(block=block["id"], arm=arm, rate=block["rate"], start_skew_s=skew,
                confirm_s=(action["confirmed_ns"] - begin) / NS, bins=bins, prefix=window(-25, 0),
                horizons={h: window(0, h) for h in HORIZONS})


def paired(group, plan, block, direction):
    """A→B minus A→A measures net effect. B→B minus A→B estimates transient loss."""
    source, target = policies(plan, direction)
    hold, move, steady = (group[k] for k in (direction[0]*2, direction, direction[1]*2))
    x, y = hold["prefix"]["estimated_events"], move["prefix"]["estimated_events"]
    if min(x, y) <= 0 or max(x, y) > 1.10 * min(x, y):
        raise ValueError("同起点前缀后台速度偏离超过可比范围")
    result = []
    for h in HORIZONS:
        a, b, c = (r["horizons"][h] for r in (hold, move, steady))
        if min(a["estimated_events"], c["estimated_events"]) <= 0:
            raise ValueError("固定对照的后台吞吐为零，无法折算损失")
        # Mapping subtracts this from a relative gain expressed in units of A throughput.
        loss = c["estimated_events"] - b["estimated_events"]
        result.append(dict(block=block["id"], direction=f"{source}->{target}", rate=block["rate"],
                           horizon_s=h, confirm_s=move["confirm_s"],
                           prefix_pass_diff_s=move["prefix"]["pass_s"] - hold["prefix"]["pass_s"],
                           net_pass_s=b["pass_s"] - a["pass_s"],
                           net_events_est=b["estimated_events"] - a["estimated_events"],
                           front_loss_s=c["pass_s"] - b["pass_s"],
                           back_loss_s_est=h * loss / a["estimated_events"]))
    return result


def generate(root):
    plan = read(root / "plan.json")
    expected = build(plan["profile"], plan["seed"], plan["other"])
    if any(plan[k] != v for k, v in expected.items()) or plan["kernel"] != "6.18.66-wisp618":
        raise ValueError("计划或内核与 Wisp 切换实验不一致")
    records, pairs, errors = [], [], []
    for block in plan["blocks"]:
        group = {}
        for arm in ARMS:
            folder = directory(root, block, arm)
            try:
                record = read(folder / "result.json")
                if record["status"] != "completed":
                    raise ValueError(record.get("error", "试验未完成"))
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
    cohorts = defaultdict(list)
    for p in pairs:
        cohorts[p["direction"], p["rate"], p["horizon_s"]].append(p)
    summary = []
    for (direction, rate, h), items in sorted(cohorts.items()):
        values = {k: median(p[k] for p in items) for k in
                  ("confirm_s", "net_pass_s", "net_events_est", "front_loss_s", "back_loss_s_est")}
        summary.append(dict(direction=direction, rate=rate, horizon_s=h, count=len(items), **values))
    save(root / "report.json", dict(plan_id=identity(plan), records=records, pairs=pairs, errors=errors,
                                    summary=summary, scope="Diagnostic estimates only. No automatic cost export."))
    lines = ["# Wisp 定时切换对照", "", f"有效运行 {len(records)}/{4*len(plan['blocks'])}，异常 {len(errors)}。",
             "各列为配对差的中位数。净变化对照保持原策略，损失对照目标策略稳态，负损失表示本次优于稳态。",
             "前台按 5 秒窗评价，后台根据逐秒速率估算。确认耗时包含稳定等待。结果不自动写入线上配置。", "",
             "| 方向 | RPS | 动作后秒数 | 配对 | 确认秒 | 达标净增秒 | 后台净增事件估计 | 前台损失秒 | 后台等效损失秒估计 |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for r in summary:
        lines.append(f'| {r["direction"]} | {r["rate"]} | {r["horizon_s"]} | {r["count"]} | '
                     f'{r["confirm_s"]:.3f} | {r["net_pass_s"]:+g} | {r["net_events_est"]:+.0f} | '
                     f'{r["front_loss_s"]:+g} | {r["back_loss_s_est"]:+.3f} |')
    lines.extend(f'- 第 {e["block"]} 组 {e["arm"]} 缺测，{e["error"]}' for e in errors)
    (root / "report.md").write_text("\n".join(lines)+"\n")
    print("切换报告", root / "report.md", "异常数", len(errors))
    return int(bool(errors))
