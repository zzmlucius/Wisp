"""Combine independent Wisp experiments without double-counting switch execution."""
import argparse
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median
import sys

from Tests.competition.plan import identity, phase_settings, read, save
from Tests.calibration.transition_report import payback
from Tests.calibration.transition_study import policies


def checked(folder, study):
    plan = read(folder / "plan.json")
    report = read(folder / "report.json")
    if plan["study"] != study or identity(plan) != report["plan_id"]:
        raise ValueError(f"{folder} 计划与报告不符")
    if (plan["profile"] != "full" or not plan.get("points")
            or plan["kernel"] != "6.18.66-wisp618" or plan["cpus"] != list(range(14))):
        raise ValueError(f"{folder} 需要全量双负载点 Wisp 实验")
    return plan, report


def combine(sampling, transitions, *, expected_policy_id=None):
    plan, clock = checked(sampling, "sampling-v1")
    source_policy_id = plan.get("source_policy_id")
    if expected_policy_id is not None and source_policy_id != expected_policy_id:
        raise ValueError("采样实际使用的策略快照与标定启动时不一致")
    if clock["failures"] or clock["common"] != 4 or not clock["recommendation"]["complete"]:
        raise ValueError("采样实验缺少完整配对，不能联合估计")
    expected = Counter((b["id"], ms, tuple(phase_settings(b))) for b in plan["blocks"] for ms in b["order"])
    observed = Counter((r["block"], r["interval_ms"],
                        tuple((p["rps"], p["back_threads"], p["front_workers"]) for p in r["phases"]))
                       for r in clock["records"])
    if expected != observed or any(not p["valid"] for r in clock["records"] for p in r["phases"]):
        raise ValueError("采样轨迹不完整、重复或整段没有有效窗口")
    costs, sources = {}, []
    for path in transitions:
        trial, data = checked(path, "transition-v1")
        if (trial["points"] != plan["points"] or trial["latency_limit_us"] != 30000
                or trial["rps_tolerance"] != .02 or read(sampling / "config.json") != read(path / "config.json")):
            raise ValueError(f"{path} 负载点、前台约束或 VM 配置不同")
        if data["errors"] or data.get("unstarted"):
            raise ValueError(f"{path} 存在技术缺测，不能联合估计")
        expected = Counter((b["id"], b["point"], "->".join(policies(trial, arm)), h)
                           for b in trial["blocks"] for arm in ("ab", "ba") for h in trial["horizons"])
        observed = Counter((row["block"], row["point"], row["direction"], row["horizon_s"])
                           for row in data["pairs"])
        if expected != observed:
            raise ValueError(f"{path} 双向代价记录不完整或重复")
        sources.append(data["plan_id"])
        for row in payback(data["pairs"]):
            key = row["point"], row["direction"]
            if key in costs:
                raise ValueError(f"同一方向与负载不能重复纳入 {key}")
            costs[key] = row["earliest_s"]
    # The observer never leaves default. Reverse directions have no sampled
    # detection delay and stay in the individual transition reports.
    latencies = defaultdict(list)
    opportunities = defaultdict(int)
    for record in clock["records"]:
        for phase in record["phases"][1:]:
            point = f'{phase["front_workers"]}/{phase["back_threads"]}/{phase["rps"]}'
            ms = record["interval_ms"]
            opportunities[ms, point] += 1
            if phase["first_target"]:
                direction = "default->" + phase["first_target"]
                latencies[ms, point, direction].append(phase["first_ready_s"])
    rows = []
    for (ms, point), count in sorted(opportunities.items()):
        targets = {d for t, p, d in latencies if (t, p) == (ms, point)}
        for direction in sorted(targets) or [None]:
            times = latencies[ms, point, direction]
            delay = median(times) if times else None
            horizon = costs.get((point, direction))
            estimate = delay + horizon if horizon is not None and delay is not None else None
            reason = ("未给出切换建议" if not times else "该方向未测" if (point, direction) not in costs
                      else "60 秒内未确认持续收益" if horizon is None else "分项估计")
            rows.append(dict(interval_ms=ms, point=point, direction=direction, issued=len(times), total=count,
                             median_ready_s=delay, payback_s=horizon, estimated_phase_s=estimate, note=reason))
    return dict(points=plan["points"], source_policy_id=source_policy_id, sampling_id=clock["plan_id"],
                transition_ids=sources, estimates=rows, recommendation=clock["recommendation"])


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--sampling", type=Path, required=True)
    cli.add_argument("--transitions", type=Path, nargs="+", required=True)
    cli.add_argument("--output", type=Path, required=True)
    cli.add_argument("--expected-policy-id", help="核对观察实验实际使用的源策略快照")
    args = cli.parse_args(argv)
    try:
        result = combine(args.sampling, args.transitions, expected_policy_id=args.expected_policy_id)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        print("联合估计未通过检查，", exc, file=sys.stderr)
        return 1
    args.output.mkdir(parents=True)
    save(args.output / "report.json", result)
    lines = ["# Wisp 采集与切换联合估计", "",
             f'采样源策略 `{result["source_policy_id"] or "未绑定快照"}`', "",
             f'建议在闭环验证 {result["recommendation"]["interval_ms"]} ms。'
             "从 default 起步，按同一负载和首次建议的目标匹配。阶段长度估计为建议就绪中位时间加上动作后的持续净收益检查点。"
             "后者包含执行与确认耗时。两项来自独立实验，不能替代真实闭环成绩。", "",
             "| 采集 ms | 负载 | 首次建议方向 | 建议次数 / 变化次数 | 就绪秒 | 动作后秒 | 阶段长度估计秒 | 备注 |",
             "|---:|---|---|---:|---:|---:|---:|---|"]
    for row in result["estimates"]:
        times = " | ".join("—" if row[k] is None else f'{row[k]:.2f}'
                           for k in ("median_ready_s", "payback_s", "estimated_phase_s"))
        lines.append(f'| {row["interval_ms"]} | {row["point"]} | {row["direction"] or "—"} | '
                     f'{row["issued"]}/{row["total"]} | {times} | {row["note"]} |')
    (args.output / "report.md").write_text("\n".join(lines)+"\n", encoding="utf-8")
    print("联合估计", args.output / "report.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
