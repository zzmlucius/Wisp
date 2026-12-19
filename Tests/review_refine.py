"""Audit completed development blocks, including diagnostics after a quality stop."""
import argparse
from collections import Counter, defaultdict
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
import re
from statistics import median
import subprocess

from Agent.Model.data.records import write_csv
from Agent.Model.features import POLICIES, UnusableWindow, observation_contract, read_json, write_json
from Agent.Model.outcomes.dataset import Example, targets
from Agent.Model.outcomes.replay import Trace, first_action, first_actions, rolling_windows
from Agent.Model.outcomes.validation import decision, summary
from Agent.Model.pairwise.prepare_pairwise import observed_window, read_attempts
from Agent.Model.pairwise.rules import eligible as has_scores, excess_amounts
from Agent.Model.predictor import PolicyPredictor
from Agent.Model.Switcher.mapping import MappingConfig
from . import after_night1, stage_report


ROOT = Path(__file__).resolve().parents[1]
ARCHIVES = ROOT / "bench/overnight"
RESULTS = ROOT / "Agent/Model/results"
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


def point_name(row):
    if row["case"] == "back":
        return "back"
    return f'{row["front_workers"]}/{row["back_threads"]}/{int(row["target_rps"])}'


def outcome(row):
    if not row["technical_valid"]:
        return "technical_error"
    if not has_scores(row):
        return "missing_scores"
    if row["case"] == "back":
        return "control"
    rps, latency = excess_amounts(row)
    if rps and latency:
        return "rps+p99"
    return "rps" if rps else "p99" if latency else "pass"


def audit_attempts(root, attempts):
    """Include every planned run, even when no training label or telemetry exists."""
    records, groups, anchors = [], defaultdict(dict), defaultdict(list)
    by_policy = defaultdict(Counter)
    for r in attempts.values():
        att = read_json(root / r["run_id"] / "attempt.json")
        child = (att.get("execution") or {}).get("children", {}).get("back") or {}
        cpu = (child.get("resources") or {}).get("cpu_time_s")
        events = (att.get("back_native") or {}).get("total_events")
        speed = events / cpu if cpu and cpu > 0 and events is not None else None
        timing = (att.get("synchronization") or {}).get("native_duration_checks") or {}
        front = timing.get("front") or {}
        result = outcome(r)
        if r["case"] == "back":
            anchors[r["batch_id"]].append(speed if has_scores(r) else None)
        else:
            groups[r["queue"], point_name(r)][r["scheduler"]] = r["strict_front_met"]
            by_policy[r["scheduler"]][result] += 1
        records.append(dict(run_id=r["run_id"], config_id=r["config_id"], block=r["queue"], point=point_name(r),
                            policy=r["scheduler"], outcome=result, technical_error=r["technical_error"],
                            error=r["error"], actual_rps=r["actual_rps"], p99_us=r["request_p99_us"],
                            back_eps=r["back_events_s"], back_cpu_s=cpu, back_events_per_cpu_s=speed,
                            front_excess_s=front.get("process_excess_s"),
                            front_limit_s=front.get("max_process_excess_s")))
    symbols = {None: "?", False: "-", True: "+"}
    points = defaultdict(dict)
    for (block, point), group in groups.items():
        points[block][point] = "".join(symbols[group[p]] for p in POLICIES)
    blocks = {block: dict(complete=sum("?" not in s for s in signs.values()), total=len(signs),
                          points=signs) for block, signs in points.items()}
    speeds = {batch: median(values) if len(values) == len(POLICIES) and all(values) else None
              for batch, values in anchors.items()}
    return records, dict(order=POLICIES, blocks=blocks, mixed_by_policy=by_policy, control_cpu_eps=speeds,
                missing=[dict(point=r["point"], policy=r["policy"], block=r["block"],
                              reason=r["technical_error"] or r["error"] or r["outcome"])
                         for r in records if r["outcome"] in ("missing_scores", "technical_error")])


def observe_pressure(root, configs, records, schema, *, selected=None):
    """Keep measured covariates independent of training labels and action scoring."""
    traces, issues = {}, {}
    metrics = schema["feature_names"][:-len(POLICIES)]
    for r in records:
        uid, cid = r["run_id"], r["config_id"]
        r.update(dict.fromkeys(metrics))
        if r["point"] == "back" or (selected is not None and cid not in selected):
            continue
        if r["outcome"] in ("technical_error", "missing_scores"):
            issues[uid] = "missing_outcome"
            continue
        try:
            samples, bounds = observed_window(root / uid, configs[cid], schema)
            windows = list(rolling_windows(r["policy"], samples, schema, bounds))
            vectors = [w[0] for w in windows if w is not None]
            if not vectors:
                raise UnusableWindow("no usable window")
            traces[uid] = Trace(bounds[0], windows)
            for i, name in enumerate(metrics):
                r[name] = median(v[i] for v in vectors)
        except (FileNotFoundError, UnusableWindow) as exc:
            issues[uid] = str(exc)
    return traces, issues


def compare_coarse(reference, records, quality, output, schema):
    """Compare only identical effective configs and schedulers, with repeats kept out of training."""
    configs, older = read_blocks(reference, "coarse", [])
    baseline, previous = audit_attempts(reference, older)
    observe_pressure(reference, configs, baseline, schema, selected={r["config_id"] for r in records})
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
        for field in ("actual_rps", "p99_us", "back_eps", "back_cpu_s", "back_events_per_cpu_s", *schema["metrics"]):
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
            fingerprints[path.name] = sha256((path / "model.joblib").read_bytes()).hexdigest()
    return models, fingerprints, reserved, schema, environment, mapping


def inputs(configs, attempts, reserved, environment, traces, *, diagnostic):
    """Reserve shared evaluation IDs before scoring. Never feed an alternate policy's window."""
    rounds, anchors = defaultdict(dict), defaultdict(list)
    for r in attempts.values():
        cfg = configs[r["config_id"]]
        if dict(kernel=cfg["kernel"][2], os_release=cfg["os_release"], cpus=cfg["cpus"]) != environment:
            raise ValueError(f"Environment differs from training: {r['run_id']}")
        if r["case"] == "back":
            eps = r["back_events_s"]
            anchors[r["queue"], r["scheduler"]].append(float(eps) if r["technical_valid"] and eps else None)
        elif not diagnostic and r["config_id"] not in reserved:
            rounds[r["batch_id"], r["round"]][r["scheduler"]] = r

    rows, rates = [], {}
    for group in rounds.values():
        if set(group) != set(POLICIES):
            raise ValueError("Incomplete scheduler roster")
        throughput = {p: r["back_events_s"] for p, r in group.items()}
        for current, r in group.items():
            uid, cid = r["run_id"], r["config_id"]
            if r["strict_front_met"] is None:
                continue
            rates[uid] = throughput
            vector = next(w[0] for w in traces[uid].windows if w is not None) if uid in traces else []
            rows.append(Example(uid, cid, current, vector, r["strict_front_met"],
                                targets(r, group), r["queue"]))
    controls = [dict(block=q, policy=p, back_eps=values,
                     median_eps=median(values) if len(values) == 2 and all(values) else None)
                for (q, p), values in sorted(anchors.items())]
    return rows, rates, controls


def replay(model, mapping, rows, traces):
    valid = [r for r in rows if r.run_id in traces]
    choices = iter(first_actions(model, valid, traces, mapping)) if valid else iter(())
    for row in rows:
        if row.run_id in traces:
            choice = next(choices)
        else:
            # Missing telemetry on a measured run means HOLD, never extra model coverage.
            choice = first_action(row.current, Trace(0, []), [], mapping)
            choice["reason"] = "missing_window"
        yield decision(row, row.period, **choice)


def evaluate(root, stage, focus, base, output, *, block_count=2, status="completed", reference=None):
    configs, attempts = read_blocks(root, stage, focus, block_count)
    output.mkdir(parents=True, exist_ok=True)
    records, quality = audit_attempts(root, attempts)
    schema = observation_contract(profile="pressure")
    traces, issues = observe_pressure(root, configs, records, schema)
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
