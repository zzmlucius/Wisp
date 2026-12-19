"""Rebuild paired interval measurements from Collector and decision logs."""
import csv
import json
import math
from statistics import median

from Agent.Model.sampling import INTERVALS_MS, SECOND
from Agent.Model.Switcher.observe_replay import compare
from Agent.Model.Switcher.shadow import proposed, usable
from .competition.plan import directory, identity, read, save


def fraction(num, den):
    return num / den if den else None


def phase_metrics(events, anchor, start, end):
    """Only the scorer knows the workload boundaries. Never credit pre-change samples."""
    valid = [e for e in events if usable(e) and start < e["window_end_ns"] <= e["evaluated_ns"] <= end]
    full = [e for e in valid if start <= e["window_start_ns"]]
    # One opportunity per second on the Collector clock. Account for ticks that
    # never made it into decisions.jsonl, including stale data discarded upstream.
    first = math.ceil((start - anchor) / SECOND) + 5
    stop = (end - anchor) // SECOND + 1
    if first >= stop:
        raise ValueError("共同负载时间不足一个完整观测窗")
    slots = {}
    for event in full:
        slot = round((event["sample_ns"] - anchor) / SECOND)
        if first <= slot < stop:
            slots[slot] = event
    pairs = [(slots[i - 1], e) for i, e in slots.items() if i - 1 in slots
             and SECOND // 2 <= e["sample_ns"] - slots[i - 1]["sample_ns"] <= 1.5 * SECOND]

    def delay(stream):
        return (stream[0]["evaluated_ns"] - start) / SECOND if stream else None

    ready = [e for e in full if proposed(e)]
    return dict(first_valid_s=delay(valid), first_full_s=delay(full),
                first_supported_s=delay([e for e in full if e.get("estimate_source") != "unsupported"]),
                first_ready_s=delay(ready), first_target=proposed(ready[0]) if ready else None,
                expected=stop - first, valid=len(slots), missing=stop - first - len(slots),
                unsupported=sum(e.get("estimate_source") == "unsupported" for e in slots.values()),
                adjacent=len(pairs), changes=sum(proposed(a) != proposed(b) for a, b in pairs))


def analyze(folder, record, block, interval, *, plan=None):
    initial = record["initial"]
    if (initial != record["final"] or initial["state"] != "disabled"
            or initial["switch_all"] != "0" or initial["ops"] is not None):
        raise ValueError("轨迹未保持默认调度器")
    meta = read(folder / "workload-meta.json")
    if meta["interval_ns"] != interval * 10**6 or meta["clock"] != "CLOCK_MONOTONIC":
        raise ValueError("采集间隔或时钟不匹配")
    with (folder / "workload.csv").open(newline="") as data, (folder / "workload-status.jsonl").open() as log:
        stamps = []
        for row, line in zip(csv.DictReader(data), log, strict=True):
            stamp = int(row["timestamp_monotonic_ns"])
            if stamp != json.loads(line)["timestamp_monotonic_ns"] or stamps and stamp <= stamps[-1]:
                raise ValueError("原始采样时间戳不匹配")
            stamps.append(stamp)
    if len(stamps) < 2:
        raise ValueError("没有足够的采样记录")
    gaps = sorted((b - a) / 1e6 for a, b in zip(stamps, stamps[1:]))
    events = [json.loads(line) for line in (folder / "decisions.jsonl").read_text().splitlines()]
    previous, seen = 0, set(stamps)
    for e in events:
        if (e["current"] != "default" or e["after"] != "default" or e["shadows"]
                or e["before_kernel"] != initial or e["kernel"] != initial
                or e["sample_ns"] not in seen or not previous < e["sample_ns"] <= e["evaluated_ns"]
                or e["action"] in ("switched", "fallback")):
            raise ValueError("观察记录与采样或内核状态不匹配")
        previous = e["sample_ns"]

    phases, last = [], 0
    for i, (row, rate) in enumerate(zip(record["phases"], block["rates"], strict=True), 1):
        if (row["phase"], row["target_rps"]) != (i, rate):
            raise ValueError("负载阶段与计划不同")
        if row["error"]:
            raise ValueError(f'第 {i} 段技术缺测，{row["error"]}')
        evidence = read(folder / f"phase-{i:02}" / "execution.json")
        children = [evidence["children"][name] for name in ("front", "back")]
        start = max(c["exec_monotonic_ns"] for c in children)
        end = min(c["last_alive_ns"] for c in children)
        if evidence["status"] != "completed" or not last < start < end:
            raise ValueError("负载执行区间不完整或重叠")
        phases.append(dict(phase=i, rps=rate, start_ns=start, end_ns=end,
                           **phase_metrics(events, stamps[0], start, end)))
        last = end

    def total(field):
        return sum(p[field] for p in phases)

    study = None
    observation = folder / "observation.json"
    if observation.is_file():
        meta = read(observation)
        if len(meta["models"]) != 1:
            raise ValueError("采集间隔实验需要一个固定模型")
        if plan and "model" in plan and (meta["models"][0]["name"] != plan["model"]
                                         or meta["mapping"] != plan["mapping"]):
            raise ValueError("观察模型或映射设置与采样计划不符")
        if meta["models"][0]["task"] == "outcomes":
            def measure(stream):
                return [phase_metrics(stream, stamps[0], p["start_ns"], p["end_ns"]) for p in phases]
            study = compare(meta, events, phase_scores=measure)["models"][0]["settings"]

    wall = record["wall_s"]
    if not wall > 0 or min(record["agent_cpu_s"], record["collector_cpu_s"]) < 0:
        raise ValueError("CPU 计量异常")
    return dict(block=block["id"], interval_ms=interval, phases=phases, mapping_study=study,
                agent_cpu_pct=100 * record["agent_cpu_s"] / wall,
                collector_cpu_pct=100 * record["collector_cpu_s"] / wall,
                median_gap_ms=median(gaps), p95_gap_ms=gaps[math.ceil(.95 * len(gaps)) - 1],
                max_gap_ms=gaps[-1], missing_rate=fraction(total("missing"), total("expected")),
                unsupported_rate=fraction(total("unsupported"), total("valid")),
                change_rate=fraction(total("changes"), total("adjacent")))


def paired(common, interval):
    result = {}
    for metric in ("agent_cpu_pct", "collector_cpu_pct", "missing_rate", "unsupported_rate", "change_rate",
                   "first_valid_s", "first_full_s", "first_supported_s", "first_ready_s"):
        pairs = []
        for group in common:
            a, b = group[1000], group[interval]
            if metric.startswith("first_"):
                # The initial cold start is reported per phase, never as a transition.
                pairs.extend(zip(a["phases"][1:], b["phases"][1:], strict=True))
            else:
                pairs.append((a, b))
        deltas = [b[metric] - a[metric] for a, b in pairs if None not in (a[metric], b[metric])
                  and (metric != "first_ready_s" or a["first_target"] == b["first_target"])]
        result[metric] = dict(paired=len(deltas), total=len(pairs),
                              median_delta=median(deltas) if deltas else None, deltas=deltas)
    return result


def mapping_comparison(common, interval):
    """Compare mappings on the same recorded ticks, separately at each raw interval."""
    studies = [g[interval]["mapping_study"] for g in common if g[interval]["mapping_study"]]
    if not studies:
        return {}
    result = {}
    for name in studies[0]:
        if name == "baseline":
            continue
        # A first ready time on a new target isn't directly comparable.
        pairs = [(a, b) for study in studies for a, b in zip(
            study["baseline"]["phases"][1:], study[name]["phases"][1:], strict=True)]
        delays = [b["first_ready_s"] - a["first_ready_s"] for a, b in pairs
                  if a["first_target"] and a["first_target"] == b["first_target"]]
        result[name] = dict(transitions=len(pairs), same_target=len(delays),
                            median_delay_delta_s=median(delays) if delays else None,
                            gained_ready=sum(not a["first_target"] and bool(b["first_target"]) for a, b in pairs),
                            lost_ready=sum(bool(a["first_target"]) and not b["first_target"] for a, b in pairs),
                            different_target=sum(bool(a["first_target"] and b["first_target"]) and
                                                 a["first_target"] != b["first_target"] for a, b in pairs),
                            changes_delta=sum(b["changes"] - a["changes"] for a, b in pairs))
    return result


def generate(root):
    plan = read(root / "plan.json")
    if (plan["study"] != "sampling-v1" or plan["mode"] != "observe"
            or plan["window_s"] != 5 or plan["decision_ms"] != 1000 or not plan["blocks"]):
        raise ValueError("需要固定 5 秒窗和 1 秒决策周期的观察实验")
    key = identity(plan)
    records, failures, common = [], [], []
    for i, block in enumerate(plan["blocks"], 1):
        if block["id"] != i or sorted(block["order"]) != sorted(INTERVALS_MS):
            raise ValueError("组号或采样间隔异常")
        group = {}
        for ms in block["order"]:
            folder = directory(root, block, str(ms))
            try:
                record = read(folder / "result.json")
                if (record["plan_id"], record["block"], record["interval_ms"]) != (key, i, ms):
                    raise ValueError("与采样计划不符")
                if record["status"] != "completed":
                    raise ValueError(record.get("error", "轨迹未完成"))
                group[ms] = analyze(folder, record, block, ms, plan=plan)
                records.append(group[ms])
            except (OSError, KeyError, TypeError, ValueError) as exc:
                failures.append(dict(block=i, interval_ms=ms, error=str(exc)))
        if len(group) == len(INTERVALS_MS):
            common.append(group)
    comparisons = {str(ms): paired(common, ms) for ms in INTERVALS_MS if ms != 1000}
    mappings = {str(ms): mapping_comparison(common, ms) for ms in INTERVALS_MS}
    save(root / "report.json", dict(plan_id=key, common=len(common), planned=len(plan["blocks"]),
                                   records=records, failures=failures, vs_1000_ms=comparisons, mappings=mappings))
    lines = ["# Wisp 采样间隔对照", "",
             f'三档均有记录的轨迹组 {len(common)}/{len(plan["blocks"])}。保持默认调度器，仅观察建议。', "",
             "| 组 | 间隔 ms | 实际中位 / p95 ms | Agent 单核 % | Collector 单核 % | 缺窗率 | 稳态建议变化率 |",
             "|---|---:|---:|---:|---:|---:|---:|"]
    for r in records:
        changes = "无相邻有效窗" if r["change_rate"] is None else f'{r["change_rate"]:.2%}'
        lines.append(f'| {r["block"]} | {r["interval_ms"]} | {r["median_gap_ms"]:.1f} / {r["p95_gap_ms"]:.1f} '
                     f'| {r["agent_cpu_pct"]:.3f} | {r["collector_cpu_pct"]:.3f} | {r["missing_rate"]:.2%} | {changes} |')
    lines += ["", "以下为同轨迹相对 1000 ms 的配对差中位数，负值表示更快。首段冷启动单列在 JSON 中。", ""]
    for ms, comparison in comparisons.items():
        for field, label in (("first_full_s", "完整新窗"), ("first_supported_s", "模型有支持的完整新窗")):
            pair = comparison[field]
            value = "无配对" if not pair["paired"] else f'{pair["median_delta"]:+.3f} 秒'
            lines.append(f'- {ms} ms 首次{label} {value}，配对 {pair["paired"]}/{pair["total"]}')
    if any(mappings.values()):
        lines += ["", "## 同轨迹映射回放", "", "排除冷启动，仅比较建议。时间差只统计首次就绪目标相同的阶段。", "",
                  "| 采集 ms | 改动 | 同目标阶段 / 总数 | 首次就绪时间差 | 新增 / 丢失就绪 | 改换目标 | 稳态变化次数差 |",
                  "|---:|---|---:|---:|---:|---:|---:|"]
        for ms, settings in mappings.items():
            for name, result in settings.items():
                delay = result["median_delay_delta_s"]
                value = "无配对" if delay is None else f"{delay:+.3f} 秒"
                lines.append(f'| {ms} | {name} | {result["same_target"]}/{result["transitions"]} | {value} '
                             f'| {result["gained_ready"]}/{result["lost_ready"]} | {result["different_target"]} '
                             f'| {result["changes_delta"]:+d} |')
    lines.extend(f'- 第 {f["block"]} 组 {f["interval_ms"]} ms 缺测，{f["error"]}' for f in failures)
    (root / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("采样报告", root / "report.md", "完整组", len(common), "/", len(plan["blocks"]))
    return int(bool(failures))
