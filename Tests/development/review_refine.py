"""Audit completed development blocks, including diagnostics after a quality stop."""
import argparse
from collections import defaultdict
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
import re
from statistics import median
import subprocess

from Agent.Model.data.records import write_csv
from Agent.Model.features import POLICIES, observation_contract, read_json, write_json
from Agent.Model.outcomes.validation import summary
from Agent.Model.pairwise.prepare_pairwise import read_attempts
from Agent.Model.predictor import PolicyPredictor, model_filename
from Agent.Switcher.mapping import MappingConfig
from Tests import after_night1, stage_report
from Tests.development.stage_evaluation import audit_attempts, inputs, observe_traces, point_name, replay


ROOT = Path(__file__).resolve().parents[2]
ARCHIVES = ROOT / "TestData/overnight"
RESULTS = ROOT / "TestData/models"
BLOCKS = ["refine-block-01", "refine-block-02"]
MODELS = ("outcome-forest", "joint-xgboost")


def eligible(state):
    if state.get("plan") != [["refine", 1], ["refine", 2]]:
        return False
    if state.get("status") == "quality_stop":
        return state.get("finished") in (BLOCKS[:1], BLOCKS)
    return state.get("status") == "completed" and state.get("finished") == BLOCKS


def select_archive(parent, name=None, *, fetch=False):
    if name and not re.fullmatch(r"next\.[a-zA-Z0-9_]{8}", name):
        raise ValueError("请指定 next.XXXXXXXX 目录名")
    matches = []
    for path in parent.glob(name or "next.????????"):
        if not (path / "status.json").is_file():
            continue
        state = read_json(path / "status.json")
        if eligible(state):
            matches.append(path)
    if not matches and fetch:
        statuses = after_night1.guest_followups()
        remote = [key for key, state in statuses.items()
                  if (not name or name == key) and re.fullmatch(r"next\.[a-zA-Z0-9_]{8}", key)
                  and eligible(state)]
        if len(remote) != 1:
            details = [f'{key} {s.get("status")} 已完成 {s.get("finished", [])}'
                       for key, s in sorted(statuses.items())]
            raise ValueError("需要唯一的细测归档，来宾目录 " + ("，".join(details) or "未找到 next.*"))
        if after_night1.main(["fetch", remote[0]]):
            raise ValueError("取回细测失败，未执行复核")
        return select_archive(parent, remote[0])
    if not matches:
        raise ValueError("本地未找到已结束且至少完成一个时段的细测，可加 --fetch 取回")
    if len(matches) != 1:
        raise ValueError("多个细测归档，请指定其中一个 " + ", ".join(sorted(p.name for p in matches)))
    return matches[0]


def read_blocks(root, stage, focus, block_count=2):
    if stage not in ("coarse", "refine"):
        raise ValueError("Only development blocks are eligible")
    rows = []
    for number in range(1, block_count + 1):
        folder = root / f"{stage}-block-{number:02}"
        plan = read_json(folder / "group.json")
        if (plan["stage"], plan["block"], plan["focus"]) != (stage, number, focus):
            raise ValueError(f"{folder} 与队列计划不一致")
        rows.extend(stage_report.block_rows(folder, plan))
    # Rebuild from native records, independent of any copied training index.
    return read_attempts(root, rows=rows)


def compare_coarse(reference, records, quality, output, schema):
    """Compare only identical effective configs and schedulers, with repeats kept out of training."""
    configs, older = read_blocks(reference, "coarse", [])
    baseline, previous = audit_attempts(reference, older)
    observe_traces(reference, configs, baseline, schema, selected={r["config_id"] for r in records})
    groups = defaultdict(list)
    for row in baseline:
        groups[row["config_id"], row["policy"]].append(row)
    matches = []
    for row in records:
        history = groups.get((row["config_id"], row["policy"]))
        if not history:
            continue
        valid = [r for r in history if r["outcome"] not in ("technical_error", "missing_scores")]
        match = {k: row[k] for k in ("block", "point", "policy", "run_id", "outcome")}
        match.update(reference_runs=len(history), reference_valid=len(valid))
        for field in ("actual_rps", "p99_us", "back_eps", "back_cpu_s", "back_events_per_cpu_s",
                      "workload_cpu_cores", "vm_steal_pct", *schema["metrics"]):
            values = [float(r[field]) for r in valid if r[field] is not None]
            match["reference_" + field] = median(values) if values else None
            match[field] = row[field] if row["outcome"] not in ("technical_error", "missing_scores") else None
        matches.append(match)
    if matches:
        write_csv(output / "matched.csv", list(matches[0]), matches)
    anchors = [r for r in matches if r["point"] == "back"]
    before = list(previous["control_cpu_eps"].values())
    after = list(quality["control_cpu_eps"].values())
    result = dict(source=reference.parent.name, matched=len(matches), reference_cpu_eps=before,
                  current_cpu_eps=after, ratio=None, comparable=None)
    if (len(anchors) == len(after) * len(POLICIES) and all(before + after)
            and all(r["reference_runs"] == len(before) for r in anchors)):
        ratio = median(after) / median(before)
        result.update(ratio=ratio, comparable=max(before + after) / min(before + after) <= 1.10)
    return result


def candidates(base):
    models, fingerprints, reserved = {}, {}, set()
    schema = observation_contract(profile="pressure")
    environment = mapping = None
    for era in ("all", "recent"):
        for name in MODELS:
            path = base / f"{era}-pressure-{name}"
            meta = read_json(path / "model_metadata.json")
            model = PolicyPredictor.load(path)
            settings = MappingConfig(**read_json(path / "validation.json")["mapping"])
            if (model.model_name != name or model.schema["observation"] != schema
                    or meta["pressure_tail"] or meta.get("calibration") is not None
                    or bool(meta.get("train_since")) != (era == "recent")
                    or not meta["training_config_ids"]
                    or (environment is not None and (environment != model.environment or mapping != settings))):
                raise ValueError(f"Unmatched pressure model or mapping in {path}")
            environment, mapping = model.environment, settings
            reserved.update(meta["training_config_ids"])
            reserved.update(meta.get("archive_config_ids", []))
            models[path.name] = model.model
            fingerprints[path.name] = sha256((path / model_filename(meta)).read_bytes()).hexdigest()
    return models, fingerprints, reserved, schema, environment, mapping


def evaluate(root, stage, focus, base, output, *, block_count=2, status="completed", reference=None):
    configs, attempts = read_blocks(root, stage, focus, block_count)
    output.mkdir(parents=True, exist_ok=True)
    records, quality = audit_attempts(root, attempts)
    schema = observation_contract(profile="pressure")
    traces, issues = observe_traces(root, configs, records, schema)
    write_csv(output / "attempts.csv", list(records[0]), records)
    comparison = compare_coarse(reference, records, quality, output, schema) if reference else None
    diagnostic = status == "quality_stop" or (comparison is not None and comparison["comparable"] is False)
    if diagnostic:
        # Inspect the archive even on a host without any trained artifacts.
        models, hashes, reserved = {}, {}, set()
        mapping = None
        cfg = next(iter(configs.values()))
        env = dict(kernel=cfg["kernel"][2], os_release=cfg["os_release"], cpus=cfg["cpus"])
    elif status == "completed" and block_count == 2:
        models, hashes, reserved, _, env, mapping = candidates(base)
    else:
        raise ValueError("Expected complete development data or a quality stop")
    issues = {uid: msg for uid, msg in issues.items() if attempts[uid]["config_id"] not in reserved}
    rows, rates, controls = inputs(configs, attempts, reserved, env, traces, diagnostic=diagnostic)
    if models and not rows:
        raise ValueError("No unseen configurations with results")
    report = dict(stage=stage, focus=focus, attempts=len(attempts), quality=quality,
                  mapping=asdict(mapping) if mapping else None,
                  status=status, block_count=block_count, diagnostic_only=diagnostic, comparison=comparison,
                  model_sha256=hashes, environment=env, controls=controls, issues=issues,
                  excluded_configs=sorted(set(configs) & reserved), models={})
    for name, model in models.items():
        decisions = list(replay(model, mapping, rows, traces))
        groups = defaultdict(list)
        for item in decisions:
            r = attempts[item["run_id"]]
            point = point_name(r)
            item.update(point=point, back_eps=float(r["back_events_s"]))
            groups["all"].append(item)
            groups[item["fold"]].append(item)
            if focus:
                groups["centres" if point in focus else "neighbors"].append(item)
        write_csv(output / f"{name}.csv", list(decisions[0]), decisions)
        report["models"][name] = {k: summary(v, rates) for k, v in groups.items()}
    write_json(output / "summary.json", report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description="取回并复核开发细测。质量中止时仅诊断已完成的时段。")
    parser.add_argument("run", nargs="?", help="已取回的 next.XXXXXXXX，只有一份时自动选择")
    parser.add_argument("--fetch", action="store_true", help="本地没有对应细测时从来宾取回，不启动测试")
    args = parser.parse_args(argv)
    try:
        path = select_archive(ARCHIVES, args.run, fetch=args.fetch)
        state = read_json(path / "status.json")
        if not re.fullmatch(r"night1\.[a-zA-Z0-9_]{8}", state["source"]):
            raise ValueError("首晚来源目录名不合法")
        output = RESULTS / path.name / "review"
        reference = ARCHIVES / state["source"] / "queues"
        report = evaluate(path / "queues", "refine", state["focus"], RESULTS / state["source"] / "activity",
                          output, block_count=len(state["finished"]), status=state["status"],
                          reference=reference if reference.is_dir() else None)
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))
    comparison = report["comparison"]
    if comparison and comparison["ratio"] is not None:
        print(f'纯后台每 CPU 秒事件数相对首晚 {comparison["ratio"]:.1%}，'
              f'跨时段对照{"一致" if comparison["comparable"] else "相差超过 10%"}')
    else:
        print("首晚对照缺失或配置不同，无法检查跨时段速度")
    if report["diagnostic_only"]:
        print("仅诊断已完成时段，不作为模型选型或训练依据。")
    quality = report["quality"]
    print("本轮记录", report["attempts"], "策略顺序", *quality["order"], "（+ 达标，- 未达标，? 缺测）")
    for block, stats in quality["blocks"].items():
        print(f'{block}  四方可比 {stats["complete"]}/{stats["total"]}')
        for point, signs in stats["points"].items():
            print(" ", point, signs)
    for item in quality["missing"]:
        print("缺测", item["block"], item["point"], item["policy"], item["reason"])
    if report["diagnostic_only"]:
        for policy in quality["order"]:
            counts = quality["mixed_by_policy"][policy]
            print(f'{policy}  达标 {counts["pass"]}  仅 RPS 超限 {counts["rps"]}  '
                  f'仅 p99 超限 {counts["p99"]}  两项均超限 {counts["rps+p99"]}  '
                  f'缺测 {counts["missing_scores"] + counts["technical_error"]}')
    print("纯后台 events/CPU秒", [round(v, 1) if v else None for v in quality["control_cpu_eps"].values()])
    print("有成绩但缺少可用观测窗", sum(reason != "missing_outcome" for reason in report["issues"].values()))
    for name, checks in report["models"].items():
        print(name)
        for policy in POLICIES:
            row = checks["all"][policy]
            print(f'  {policy}  达标 {row["passes"]}/{row["windows"]}  救回 {row["rescues"]}  '
                  f'损害 {row["harms"]}  整轮无支持 {row["fully_unsupported"]}  无窗口 {row["no_window"]}')
    print("结果", output)


if __name__ == "__main__":
    main()
