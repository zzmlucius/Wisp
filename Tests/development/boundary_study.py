"""Refit candidate policies on one Wisp development archive, never on blind trials."""
import argparse
from collections import defaultdict
from dataclasses import asdict, replace
from pathlib import Path
from statistics import median

from Agent.Model.data.records import write_csv
from Agent.Model.features import POLICIES, observation_contract, read_json, write_json
from Agent.Model.outcomes.mapping_study import reciprocal_pairs
from Agent.Model.outcomes.models import MODELS
from Agent.Model.outcomes.validation import summary
from Agent.Model.policy import freeze, load_frozen

from Tests.development.policy_report import quality_issues, read_stage
from Tests.development.review_rebase import RESULTS, select_blocks
from Tests.development.stage_evaluation import audit_attempts, inputs, observe_traces, point_name, replay
from Tests.stage_report import rebase_controls

CANDIDATE = "local-pressure"
CHECKS = {"period": "留一时段", "config": "留一配置", "forward": "先前时段且未见配置"}


def development(folders, references):
    root = folders[0].parent
    stage, blocks, configs, attempts = read_stage(folders, allow_blind=False)
    if stage != "boundary" or blocks != {1, 2} or read_json(root.parent / "status.json")["status"] != "completed":
        raise ValueError("只接受已完成的双时段 boundary 开发归档")
    if not references or len({p.predictor.model_name for p in references}) != len(references):
        raise ValueError("需要模型名不同的参考快照")
    records, quality = audit_attempts(root, attempts)
    reasons = quality_issues(quality, blocks, stage)
    check = rebase_controls(root, attempts, len(blocks))
    if not check["stable"]:
        reasons.append("14 线程 default 纯后台对照不稳定")
    if reasons:
        raise ValueError(" / ".join(reasons))

    obs = observation_contract(profile="pressure")
    env = references[0].predictor.environment
    if (env["cpus"] != list(range(14)) or env["kernel"] != "6.18.66-wisp618"
            or "openEuler" not in env["os_release"] or "24.03" not in env["os_release"]
            or "LTS-SP3" not in env["os_release"]):
        raise ValueError("需要来自 14 vCPU openEuler 24.03 LTS-SP3 Wisp 的参考策略")
    for policy in references:
        if (policy.predictor.environment != env or policy.predictor.schema["observation"] != obs
                or policy.interval_ms != 1000 or policy.mapping != references[0].mapping):
            raise ValueError("参考策略的环境、压力特征、采集间隔或映射不匹配")
        metadata = read_json(policy.directory / "model_metadata.json")
        reserved = set(metadata["training_config_ids"]) | set(metadata.get("archive_config_ids", []))
        if reserved.intersection(configs):
            raise ValueError("参考策略已见过本次配置，不能计为迁移对照")

    traces, issues = observe_traces(root, configs, records, obs)
    if any(r["raw_interval_ms"] != 1000 for r in records if r["run_id"] in traces):
        raise ValueError("档案必须使用 1000 ms 原始采样")
    rows, rates, _ = inputs(configs, attempts, set(), env, traces, diagnostic=False)
    # Use the same configurations in both directions. Never exclude an SLO miss.
    groups = defaultdict(set)
    for r in rows:
        if len(r.targets) == len(POLICIES) - 1:
            groups[r.config_id].add((r.period, r.current))
    usable = {k for k, seen in groups.items() if len(seen) == len(blocks) * len(POLICIES)}
    if len(usable) < 1 + references[0].mapping.min_configs:
        raise ValueError("双时段四方可比配置不足，无法进行留一配置验证")
    quality.update(controls=check, missing_windows=issues, matched_configs=sorted(usable))
    return [r for r in rows if r.config_id in usable], rates, traces, attempts, quality


def partitions(rows, split):
    """Split whole raw runs before building any training prototypes."""
    periods = sorted({r.period for r in rows})
    if split not in CHECKS or len(periods) != 2:
        raise ValueError("需要两组开发时段和有效的验证方式")
    key = "period" if split == "period" else "config_id"
    for fold in sorted({getattr(r, key) for r in rows}):
        train = [r for r in rows if getattr(r, key) != fold]
        held = [r for r in rows if getattr(r, key) == fold]
        if split == "forward":
            train = [r for r in train if r.period == periods[0]]
            held = [r for r in held if r.period == periods[1]]
        if not train or not held:
            raise ValueError("训练或验证分组为空")
        yield fold, train, held


def representatives(training, traces):
    # Summarize the training run only. A held run always goes through the online
    # five-tick window and confirmation gate, never through an entire-run median.
    for row in training:
        if row.run_id in traces:
            vectors = [w[0] for w in traces[row.run_id].windows if w is not None]
            yield replace(row, vector=[median(c) for c in zip(*vectors, strict=True)])


def scenario_pairs(decisions):
    """Require both the switch and subsequent hold to reproduce in each period."""
    points = defaultdict(dict)
    for d in decisions:
        points[d["point"]][d["fold"], d["current"]] = d

    def stable(point, desired, failing):
        rows = points[point]
        periods = {period for period, _ in rows}
        for period in periods:
            for start in (desired, failing):
                d = rows.get((period, start))
                if (not d or d["target"] != desired or not d["after"] or d["before"] != (start == desired)
                        or d["scored_windows"] == d["unsupported_windows"]):
                    return False
        return len(periods) == 2

    pairs = []
    for other in POLICIES[1:]:
        for a in sorted(p for p in points if stable(p, "default", other)):
            for b in sorted(p for p in points if stable(p, other, "default")):
                pairs.append(dict(a=a, b=b, other=other))
    return pairs


def study(rows, rates, traces, attempts, references):
    policy = references[0]
    names = policy.predictor.schema["observation"]["feature_names"]
    cpus = len(policy.predictor.environment["cpus"])
    rounds = {uid: (a["batch_id"], a["round"]) for uid, a in attempts.items()}
    comparisons, decisions = [], []

    def record(name, split, predictions):
        for d in predictions:
            d["point"] = point_name(attempts[d["run_id"]])
            decisions.append(dict(model=name, split=split, **d))
        comparisons.append(dict(model=name, split=split, scores=summary(predictions, rates),
                                reciprocal_pairs=reciprocal_pairs(predictions, rounds)))

    for ref in references:
        baseline = list(replay(ref.predictor.model, ref.mapping, rows, traces))
        record(ref.predictor.model_name, "historical", baseline)

    names_to_fit = dict.fromkeys(["pressure-lookup", "outcome-forest",
                                  *(p.predictor.model_name for p in references), CANDIDATE])
    for split in CHECKS:
        for name in names_to_fit:
            predictions = []
            for fold, training, held in partitions(rows, split):
                examples = list(representatives(training, traces))
                model = MODELS[name](examples, names, cpus)
                # Count independent training examples with a positive foreground
                # direction, without treating repeated periods as new workloads.
                evidence = {p: len({r.config_id for r in examples if r.current == p
                                    and any(o.rescue for o in r.targets.values())}) for p in POLICIES}
                for d in replay(model, policy.mapping, held, traces):
                    d.update(partition=fold, training_rescue_configs=evidence[d["current"]])
                    predictions.append(d)
            record(name, split, predictions)
    pairs = scenario_pairs([d for d in decisions if d["model"] == CANDIDATE and d["split"] == "period"])
    return comparisons, decisions, pairs


def render(data):
    lines = ["# Wisp 边界开发集对照", "",
             f'归档 `{data["archive"]}`，两个时段共有 {len(data["quality"]["matched_configs"])} 个四方可比配置。'
             '固定调度器的整场分数用于评价首次确认动作。缺窗保持，切换耗时和后续动作不在分数内。', "",
             "原快照使用历史训练数据。其余模型使用相同的本批训练折，每场只贡献一个训练向量，验证时按秒回放。"
             "留一时段双向交叉验证包含相同负载点。留一配置同时剔除两个时段的同一配置。"
             "最后一组仅用第一时段的其他配置预测第二时段。三种对照不能累加。", "",
             "| 验证方式 | 模型 | 起点 | 固定达标 | 回放达标 | 救回 / 机会 | 损害 / 原达标 | 切换 | 整轮越界 | 无窗 | 共同达标后台变化 |",
             "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for entry in data["comparisons"]:
        for p in POLICIES:
            s = entry["scores"][p]
            back = "—" if s["median_back_gain"] is None else f'{s["median_back_gain"]:+.1%}（{s["back_pairs"]}）'
            lines.append(f'| {CHECKS.get(entry["split"], "原快照迁移")} | {entry["model"]} | {p} | '
                         f'{s["at_risk"]}/{s["windows"]} | {s["passes"]}/{s["windows"]} | '
                         f'{s["rescues"]}/{s["recoverable"]} | {s["harms"]}/{s["at_risk"]} | '
                         f'{s["switches"]} | {s["fully_unsupported"]} | {s["no_window"]} | {back} |')
    lines += ["", "## 未见配置的失败诊断", ""]
    for item in data["misses"]:
        evidence = item["training_rescue_configs"]
        lines.append(f'- {item["fold"]} 的 {item["point"]} 从 {item["current"]} 起步，'
                     f'选择 {item["target"]}，可达标策略为 {item["passing"]}。'
                     f'训练折中有 {evidence} 个配置出现过从该起点救回的样本。'
                     f'越界窗 {item["unsupported_windows"]}/{item["scored_windows"]}。')
    if not data["misses"]:
        lines += ["留一配置回放没有错失可救回的机会。"]
    lines += ["", "## 闭环开发候选", "",
              "两个时段均要求 A 仅在这一对策略中由 default 达标，B 仅由另一策略达标。"
              "要求留一时段回放和导出快照的自检均从失守者切入达标者，并从达标者起步保持。", ""]
    lines += [f'- A 为 {r["a"]}，B 为 {r["b"]}，default ↔ {r["other"]}。' for r in data["pairs"]] or [
        "没有满足双向条件的负载组合。"]
    lines += ["", f'开发快照 `{data["policy_id"]}` 使用全部可比开发配置另行拟合。'
              "上述分数来自分折模型。开发轨迹不能作为盲测成绩。逐轮结果见 decisions.csv。"]
    return "\n".join(lines) + "\n"


def evaluate(folders, references, output):
    from Agent.Model.outcomes.train import save_estimator

    if output.exists():
        raise ValueError(f"输出目录已存在 {output}")
    rows, rates, traces, attempts, quality = development(folders, references)
    comparisons, decisions, pairs = study(rows, rates, traces, attempts, references)
    policy = references[0]
    obs, env = policy.predictor.schema["observation"], policy.predictor.environment
    training = list(representatives(rows, traces))
    model = MODELS[CANDIDATE](training, obs["feature_names"], len(env["cpus"]))
    folder = output / "model"
    folder.mkdir(parents=True)
    save_estimator(folder, model, CANDIDATE, training, obs, env, view="main", features="pressure",
                   archive_ids=sorted({a["config_id"] for a in attempts.values() if a["case"] == "mixed"}),
                   window_info=dict(aggregation="median_per_run", source_runs=len(training)))
    write_json(folder / "validation.json", dict(mapping=asdict(policy.mapping), scope="boundary development",
                                               comparisons=comparisons))
    key = freeze(folder, output / "policy")
    frozen = load_frozen(output / "policy")
    check = list(replay(frozen.predictor.model, frozen.mapping, rows, traces))
    for d in check:
        d["point"] = point_name(attempts[d["run_id"]])
    verified = scenario_pairs(check)
    misses = [d for d in decisions if d["model"] == CANDIDATE and d["split"] == "config"
              and d["recoverable"] and not d["after"]]
    data = dict(archive=folders[0].parent.parent.name, quality=quality, comparisons=comparisons,
                pairs=[pair for pair in pairs if pair in verified], misses=misses,
                references={p.predictor.model_name: p.policy_id for p in references}, policy_id=key)
    write_csv(output / "decisions.csv", list(dict.fromkeys(k for row in decisions for k in row)), decisions)
    write_json(output / "report.json", data)
    (output / "report.md").write_text(render(data), encoding="utf-8")
    return data


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("run", help="已取回的 night1.XXXXXXXX")
    cli.add_argument("--reference", type=Path, nargs="+", required=True, help="可信历史压力模型快照")
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    output = args.output or RESULTS / args.run / "boundary-study"
    try:
        folders = select_blocks(args.run)
        references = [load_frozen(p) for p in args.reference]
        data = evaluate(folders, references, output)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        cli.error(str(exc))
    print("报告", output / "report.md")
    print("开发快照", output / "policy", data["policy_id"])
    print("双向开发场景", data["pairs"])


if __name__ == "__main__":
    main()
