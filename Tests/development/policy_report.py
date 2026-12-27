"""Replay a frozen Wisp policy, optionally with development-only shadow policies."""
import argparse
from collections import defaultdict
from dataclasses import asdict
from pathlib import Path
from random import Random
from statistics import mean, median

from Agent.Model.data.records import write_csv
from Agent.Model.features import POLICIES, read_json, write_json
from Agent.Model.outcomes.validation import matched_windows, summary
from Agent.Model.pairwise.prepare_pairwise import read_attempts
from Agent.Model.policy import load_frozen
from Tests.after_night1 import capacity_comparison
from Tests.development.policy_comparison import compare, render_comparison, study_mapping
from Tests.development.stage_evaluation import audit_attempts, inputs, observe_traces, point_name, replay, replay_runtime, workload_coverage
from Tests.stage_report import block_rows, rebase_controls
from Tests.staged import INDEPENDENT


BLIND = {"holdout", "transfer"}
RESAMPLES = 5000


def read_stage(folders, *, allow_blind=True):
    root = folders[0].parent
    blocks, records = set(), []
    stage = None
    for folder in folders:
        plan = read_json(folder / "group.json")
        if not allow_blind and plan["stage"] in BLIND:
            raise ValueError("盲测只允许一个冻结策略，不能使用影子对照或映射试验")
        if stage is None:
            stage = plan["stage"]
        if folder.parent != root or plan["stage"] != stage or plan["block"] in blocks:
            raise ValueError("一次仅接收同一归档、同一阶段、不同编号的时段")
        blocks.add(plan["block"])
        records.extend(block_rows(folder, plan))
    configs, attempts = read_attempts(root, rows=records)
    return stage, blocks, configs, attempts


def quality_issues(quality, blocks, stage):
    reasons = []
    if stage in BLIND and blocks != {1, 2}:
        reasons.append("盲测需要两个完整时段")
    if stage in INDEPENDENT and blocks != {1, 2}:
        reasons.append("独立容量验证需要两个完整时段")
    if len(quality["blocks"]) != len(blocks) or any(
            b["complete"] < .7 * b["total"] for b in quality["blocks"].values()):
        reasons.append("混合负载四方可比率低于 70% 或缺少时段")
    speeds = list(quality["control_cpu_eps"].values())
    if (len(speeds) != 2 * len(blocks) or not all(speeds) or max(speeds) > 1.10 * min(speeds)):
        reasons.append("纯后台对照缺测或相差超过 10%")
    return reasons


def compare_capacity(reference, records):
    """Compare default control runs only, using the same two units as the VM preflight."""
    folders = [reference / f"coarse-block-{i:02}" for i in (1, 2)]
    stage, blocks, _, attempts = read_stage(folders)
    if stage != "coarse" or blocks != {1, 2}:
        raise ValueError("容量参考需要两个粗测时段")
    previous, _ = audit_attempts(reference, attempts)

    def controls(data):
        return [r for r in data if r["point"] == "back" and r["policy"] == "default"]

    before, after = controls(previous), controls(records)
    if (len(before) != 4 or not after or len({r["config_id"] for r in before + after}) != 1
            or any(r["outcome"] != "control" or not r["back_eps"] or not r["back_events_per_cpu_s"]
                   for r in before + after)):
        return dict(source=reference.parent.name, comparable=None)

    def measure(r):
        return dict(events_per_cpu_s=r["back_events_per_cpu_s"], events_s=float(r["back_eps"]))

    current = [measure(r) for r in after]
    measured = {k: median(r[k] for r in current) for k in current[0]}
    return dict(source=reference.parent.name, **capacity_comparison([measure(r) for r in before], measured))


def paired_deltas(matched, current="default"):
    """Keep all repeats of a configuration together, including in the resamples."""
    groups = defaultdict(list)
    for row in matched:
        if row["current"] == current and row["complete"]:
            groups[row["config_id"]].append(row)
    n = len(groups)
    if not n:
        return {}
    results = {}
    for fixed in POLICIES:
        by_block = defaultdict(list)
        deltas = []
        for cid in sorted(groups):
            repeats = []
            for row in groups[cid]:
                delta = int(row["after"]) - int(fixed in row["passing"].split(","))
                repeats.append(delta)
                by_block[row["fold"]].append(delta)
            deltas.append(mean(repeats))
        per_block = {block: 100 * mean(values) for block, values in by_block.items()}
        interval = None
        if n > 1:
            rng = Random(618)  # Identical resampled configuration IDs for all fixed baselines.
            draws = sorted(100 * sum(rng.choices(deltas, k=n)) / n for _ in range(RESAMPLES))
            interval = [draws[RESAMPLES // 40], draws[-RESAMPLES // 40 - 1]]
        results[fixed] = dict(configs=n, delta_pp=100 * mean(deltas), interval_pp=interval,
                              by_block_pp=per_block,
                              opposite_signs=min(per_block.values()) < 0 < max(per_block.values()))
    return results


def render_coverage(quality):
    points = quality["workload_coverage"]
    lines = ["## 混合负载与观测范围", "",
             "每串依次为 default、LAVD、Bpfland、Rusty。+ 达标，− 未达标，? 缺测。"
             "p99 只取技术有效的记录。整轮越界只检查主模型训练范围，不执行动作预测。", "",
             "| 前台/后台/RPS | 各时段结果 | 达标/有效 | p99 范围 (ms) | 整轮越界/有窗口 |",
             "|---|---|---:|---:|---:|"]
    for point, r in sorted(points.items(), key=lambda item: tuple(map(int, item[0].split("/")))):
        signs = " ".join(f'`{name.rsplit("-", 1)[-1]} {s}`' for name, s in sorted(r["patterns"].items()))
        span = "–".join(f"{v:.2f}" for v in r["p99_ms"]) if r["p99_ms"] else "—"
        windows = f'{r["fully_outside"]}/{r["with_windows"]}' if r["with_windows"] else "—"
        lines.append(f'| {point} | {signs} | {r["passed"]}/{r["measured"]} | {span} | {windows} |')

    def total(key):
        return sum(r[key] for r in points.values())

    lines += ["", f'四方完整 {total("complete")} 轮，其中全部未达标 {total("all_fail")} 轮。'
              f'default 失败而其他策略达标 {total("rescue_from_default")} 轮，'
              f'default 达标而至少一个 SCX 失败 {total("return_to_default")} 轮，'
              f'至少两种策略达标 {total("back_comparable")} 轮。']
    if not total("rescue_from_default"):
        lines.append("没有可检验从 default 起步救回能力的完整轮次。")
    if not total("back_comparable"):
        lines.append("没有可比较双方前台达标时后台收益的完整轮次。")
    for point, stats in points.items():
        for r in stats["timing_failures"]:
            lines.append(f'- {r["run_id"].split("/")[0]} 的 {point} {r["policy"]} 前台进程'
                         f'额外运行 {r["excess_s"]:.3f} 秒，超过 {r["limit_s"]:.3f} 秒预算，按缺测处理。')
    return [*lines, ""]


def render(report):
    lines = ["# Wisp 固定策略归档回放", "",
             f'阶段 `{report["stage"]}`，模型 `{report["model"]}`，策略编号 `{report["policy_id"]}`。',
             f'策略采样间隔 {report["sample_interval_ms"]} ms，归档实际间隔 '
             + ("、".join(f"{n:g} ms" for n in report["recorded_intervals_ms"]) or "未知") + "。",
             "按各起点已经驻留的条件逐窗判断，只计首次确认的动作。缺窗时保持。",
             "分数来自同轮独立固定策略的整场结果，无法测量真实切换损失或验证最短驻留时间。", ""]
    capacity = report["capacity"]
    if report["stage"] in INDEPENDENT:
        controls = report["quality"][report["stage"]]["controls"]
        rates = "、".join(f'{r["events_s"]:.1f}' for r in controls) or "无有效数据"
        lines += ["独立开发时段，只在本归档内比较，不与首晚合并。",
                  f"14 线程 default 纯后台每秒事件数为 {rates}。", ""]
        lines += render_coverage(report["quality"])
    elif capacity and "ratios" in capacity:
        ratio = capacity["ratios"]
        lines += [f'相对 `{capacity["source"]}` 的 default 纯后台对照，每 CPU 秒事件数倍率'
                  f'为 {ratio["events_per_cpu_s"]:.3f}，每秒事件数倍率为 {ratio["events_s"]:.3f}。', ""]
    else:
        lines += ["未核实跨归档容量可比性。", ""]
    if report["diagnostics"]:
        lines += ["**仅作诊断，不给出模型排名。**", *[f"- {s}" for s in report["diagnostics"]]]
        return "\n".join(lines) + "\n"
    if report["recorded_intervals_ms"] != [report["sample_interval_ms"]]:
        lines += ["**采集间隔不同。** 仅评价原归档上的策略建议，无法验证冻结的采集间隔。", ""]
    lines += [f'排除历史重复配置 {len(report["excluded_configs"])} 个。'
              "主表只统计每个时段都四方可比的配置，各配置等权。", "",
              "| 起点 | 达标轮次 | 救回 | 损害 | 首次切换 | 无窗 | 整轮越界 | 共同达标后台变化中位数 |",
              "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for name in POLICIES:
        r = report["matched"][name]
        change = r["median_back_gain"]
        progress = f'{change:+.1%}（{r["back_pairs"]} 轮）' if change is not None else "—"
        lines.append(f'| {name} | {r["passes"]}/{r["windows"]} | {r["rescues"]}/{r["recoverable"]} | '
                     f'{r["harms"]}/{r["at_risk"]} | {r["switches"]} | {r["no_window"]} | '
                     f'{r["fully_unsupported"]} | {progress} |')
    lines += ["", "## 固定策略和各时段成绩", "",
              "| 范围 | 可比轮次 | 固定 default | 固定 LAVD | 固定 Bpfland | 固定 Rusty | default 起步回放 |",
              "|---|---:|---:|---:|---:|---:|---:|"]
    for name, result in [("共同配置", report["matched"]), *report["by_block"].items()]:
        r = result["default"]
        rates = [*(r["fixed"][p] for p in POLICIES), r["after"]]
        values = " | ".join("—" if rate is None else f"{rate:.1%}" for rate in rates)
        lines.append(f'| {name} | {r["windows"]} | {values} |')
    lines += ["", "## default 起步相对固定策略的达标率差", "",
              "单位为百分点。每个配置先对重复时段取均值，再按配置等权。"
              f"以配置为单位重采样 {RESAMPLES} 次，给出中间 95% 区间。", "",
              "| 固定策略 | 达标率差 | 重采样区间 | 时段方向相反 |", "|---|---:|---:|---:|"]
    for fixed, pair in report["paired_default"].items():
        bounds = pair["interval_pp"]
        span = f'{bounds[0]:+.1f} 至 {bounds[1]:+.1f}' if bounds else "配置不足"
        flip = "是" if pair["opposite_signs"] else "否"
        lines.append(f'| {fixed} | {pair["delta_pp"]:+.1f} | {span} | {flip} |')
    lines += ["", "区间包含零或时段方向相反时，无法确认有稳定提升。该区间仅描述已测配置的波动。"]
    if report.get("comparison"):
        lines += render_comparison(report["comparison"])
    if report.get("mapping_study"):
        lines += ["", "## 主策略映射参数对照", "",
                  "每次只改一项，合计四种起点。后台只计双方达标轮。互相推荐来自独立运行，不能视为真实往返。",
                  "", "| 参数 | 改选 | 新增达标 | 丢失达标 | 后台快于 5% | 后台慢于 5% | 互相推荐对数 |",
                  "|---|---:|---:|---:|---:|---:|---:|"]
        for name, result in report["mapping_study"].items():
            lines.append(f'| {name} | {result["changed"]} | {result["added"]} | {result["lost"]} | '
                         f'{result["back_above_5pct"]} | {result["back_below_minus_5pct"]} | '
                         f'{result["reciprocal"]} |')
    return "\n".join(lines) + "\n"


def evaluate(folders, snapshot, output, *, reference=None, shadows=(), mapping_study=False):
    if output.exists():
        raise ValueError(f"输出目录已存在，拒绝覆盖 {output}")
    root = folders[0].parent
    development = bool(shadows or mapping_study)
    stage, blocks, configs, attempts = read_stage(folders, allow_blind=not development)
    policies = [load_frozen(path) for path in (snapshot, *shadows)]
    policy = policies[0]
    predictor = policy.predictor
    dual = predictor.model_name == 'dual-pressure'
    if development and any(p.predictor.model_name == 'dual-pressure' for p in policies):
        raise ValueError('双窗开发验证请使用 Tests.development.dual_study，单快照评测请移除影子和映射对照')
    raw = {} if dual else None
    if len({p.policy_id for p in policies}) != len(policies):
        raise ValueError("策略快照重复")
    reserved = set()
    for candidate in policies:
        if (candidate.interval_ms != policy.interval_ms or candidate.predictor.environment != predictor.environment
                or candidate.predictor.schema["observation"] != predictor.schema["observation"]):
            raise ValueError("影子对照需要相同环境、采集间隔和观测特征")
        metadata = read_json(candidate.directory / "model_metadata.json")
        reserved.update(metadata["training_config_ids"])
        reserved.update(metadata.get("archive_config_ids", []))
    overlap = set(configs) & reserved
    if stage in BLIND and overlap:
        raise ValueError("盲测包含历史开发配置，拒绝评分")
    records, quality = audit_attempts(root, attempts)
    reasons = quality_issues(quality, blocks, stage)
    status = root.parent / "status.json"
    if root.name == "queues" and status.is_file():
        state = read_json(status)
        if state["status"] != "completed":
            reasons.append(f'归档状态为 {state["status"]}')
        source = state.get("source")
        if reference is None and source:
            if not source.startswith("night1.") or Path(source).name != source:
                raise ValueError("首晚来源目录名不合法")
            candidate = root.parent.parent / source / "queues"
            if candidate.is_dir():
                reference = candidate
            else:
                reasons.append("缺少来源归档，请用 --reference 指定首晚 queues 目录")
    if stage in INDEPENDENT:
        if reference is not None:
            raise ValueError("独立容量验证使用本次 14 线程对照，不能指定首晚参考")
        quality[stage] = rebase_controls(root, attempts, len(blocks))
        if not quality[stage]["stable"]:
            reasons.append("14 线程 default 对照缺失、配置改变或速度相差超过 10%")
    capacity = compare_capacity(reference, records) if reference else None
    if capacity and capacity["comparable"] is not True:
        reasons.append("默认策略纯后台对照不可比或超出 10% 容差")
    traces, issues = observe_traces(root, configs, records, predictor.schema["observation"],
                                    selected=set(configs) - reserved, **({"raw": raw} if dual else {}))
    if stage in INDEPENDENT:
        model = predictor.long if dual else predictor.model
        quality["workload_coverage"] = workload_coverage(records, quality, traces, model)
        if dual:
            quality["coverage_scope"] = "Long window geometry only. Actions use both windows."
    rows, rates, controls = inputs(configs, attempts, reserved, predictor.environment, traces,
                                   diagnostic=bool(reasons))
    intervals = sorted({r["raw_interval_ms"] for r in records if r["raw_interval_ms"] is not None})
    if not reasons and not rows:
        reasons.append("没有可独立评估的配置")
    if len(intervals) > 1:
        reasons.append("混合运行使用了不同的采集间隔")
    report = dict(stage=stage, policy_id=policy.policy_id, model=predictor.model_name,
                  sample_interval_ms=policy.interval_ms, recorded_intervals_ms=intervals,
                  mapping=asdict(policy.mapping), environment=predictor.environment,
                  scope="Static first confirmed action, already resident, full-run fixed policy outcomes",
                  quality=quality, capacity=capacity, controls=controls, diagnostics=reasons, issues=issues,
                  excluded_configs=sorted(overlap))
    decisions = []
    scores = {} if development else None
    if not reasons:
        decisions = (list(replay_runtime(policy, rows, raw)) if dual else
                     list(replay(predictor.model, policy.mapping, rows, traces, scores=scores)))
        for item in decisions:
            item["point"] = point_name(attempts[item["run_id"]])
        matched = matched_windows(decisions, set(quality["blocks"]))
        if matched:
            rounds = {uid: (a["batch_id"], a["round"]) for uid, a in attempts.items()}
            report.update(matched=summary(matched, rates), all_complete=summary(decisions, rates),
                          paired_default=paired_deltas(matched),
                          by_block={block: summary([d for d in decisions if d["fold"] == block], rates)
                                    for block in sorted(quality["blocks"])})
            if shadows:
                report["comparison"], comparisons, forecasts = compare(
                    policies, matched, rows, traces, rounds, rates, scores)
        else:
            reasons.append("各时段没有共同的四方可比配置")
    output.mkdir(parents=True)
    write_csv(output / "attempts.csv", list(records[0]), records)
    if decisions and not reasons:
        write_csv(output / "decisions.csv", list(decisions[0]), decisions)
        if shadows:
            write_csv(output / "comparison.csv", list(comparisons[0]), comparisons)
            write_csv(output / "forecasts.csv", list(forecasts[0]), forecasts)
        if mapping_study:
            report["mapping_study"] = study_mapping(policy.mapping, matched, rows, traces, rounds,
                                                     rates, scores, output)
    write_json(output / "report.json", report)
    (output / "report.md").write_text(render(report), encoding="utf-8")
    return report


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("queues", type=Path, nargs="+")
    cli.add_argument("--policy", type=Path, required=True, help="Trusted policy snapshot")
    cli.add_argument("--shadow", action="append", type=Path, default=[],
                     help="开发阶段对照的可信策略快照，可重复指定，盲测禁用")
    cli.add_argument("--mapping-study", action="store_true", help="复用主策略预测比较映射参数，盲测禁用")
    cli.add_argument("--reference", type=Path, help="首晚 queues 目录，用于核验跨时段容量")
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args(argv)
    try:
        report = evaluate([q.resolve() for q in args.queues], args.policy.resolve(), args.output.resolve(),
                          reference=args.reference.resolve() if args.reference else None,
                          shadows=[p.resolve() for p in args.shadow], mapping_study=args.mapping_study)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        cli.error(str(exc))
    print("报告", args.output / "report.md")
    for reason in report["diagnostics"]:
        print("仅作诊断", reason)
    return int(bool(report["diagnostics"]))


if __name__ == "__main__":
    raise SystemExit(main())
