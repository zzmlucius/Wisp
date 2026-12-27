"""Compare trusted development snapshots on the same recorded observations."""
from dataclasses import asdict

from Agent.Model.features import POLICIES
from Agent.Model.outcomes.mapping_study import MappingStudy, paired, reciprocal_pairs, triggers
from Agent.Model.outcomes.replay import Trace
from Agent.Model.outcomes.validation import gain_error, summary
from Tests.development.stage_evaluation import replay


def forecast_rows(policies, cohort, scores, baseline):
    """Audit the exact first valid scores seen by the gate, including abstentions."""
    for row in cohort:
        uid = row.run_id
        for candidate, label in row.targets.items():
            estimates = [group[uid][0][candidate] if uid in group else None for group in scores]
            front = all(v is not None for v in estimates)
            back = label.log_gain is not None and front and all(v.log_gain is not None for v in estimates)
            for policy, group, estimate in zip(policies, scores, estimates, strict=True):
                source = "missing_window" if uid not in group else "unsupported"
                yield dict(policy_id=policy.policy_id, run_id=uid, config_id=row.config_id,
                           fold=row.period, point=baseline[uid]["point"], current=row.current,
                           candidate=candidate, source=estimate.source if estimate else source,
                           front_gain=label.front_gain, log_gain=label.log_gain,
                           predicted_front_gain=estimate.front_gain if estimate else None,
                           predicted_log_gain=estimate.log_gain if estimate else None,
                           common_front=front, common_back=back)


def missed_rescues(rows):
    """Partition missed opportunities, excluding rounds where no fixed policy passed."""
    counts = dict(missing=0, unsupported=0, held=0, wrong_candidate=0)
    for d in rows:
        if not d["recoverable"] or d["after"]:
            continue
        if not d["scored_windows"]:
            counts["missing"] += 1
        elif d["scored_windows"] == d["unsupported_windows"]:
            counts["unsupported"] += 1
        elif d["target"] == d["current"]:
            counts["held"] += 1
        else:
            counts["wrong_candidate"] += 1
    return counts


def study_mapping(mapping, matched, rows, traces, rounds, rates, scores, output):
    """Reuse the full timeline, even after the primary gate would have switched."""
    study = MappingStudy(mapping)
    by_id = {r.run_id: r for r in rows}
    for d in matched:
        uid = d["run_id"]
        study(by_id[uid], traces.get(uid, Trace(0, [])), scores.get(uid, []))
    result = study.export(output, matched, rates, rounds)
    changes = {}
    for name, item in result["results"].items():
        pairs = [item[p]["vs_baseline"] for p in POLICIES]
        changes[name] = {k: sum(row[k] for row in pairs)
                         for k in ("changed", "added", "lost", "back_above_5pct", "back_below_minus_5pct")}
        changes[name]["reciprocal"] = len(item["reciprocal_pairs"])
    return changes


def compare(policies, matched, rows, traces, rounds, rates, primary_scores):
    """Keep missing windows as HOLD. Compare estimation errors only on shared support."""
    baseline = {d["run_id"]: d for d in matched}
    cohort = [r for r in rows if r.run_id in baseline]
    periods = sorted({r.period for r in cohort})
    decisions, scores, results = [], [], []
    for index, policy in enumerate(policies):
        model = policy.predictor.model
        scores.append(primary_scores if index == 0 else {})
        chosen = (matched if index == 0 else list(replay(model, policy.mapping, cohort, traces,
                                                         scores=scores[-1])))
        if {d["run_id"] for d in chosen} != baseline.keys() or len(chosen) != len(baseline):
            raise ValueError("策略对照的起点集合不一致")
        item = dict(policy_id=policy.policy_id, model=policy.predictor.model_name,
                    mapping=asdict(policy.mapping), matched=summary(chosen, rates),
                    triggers=triggers(chosen), reciprocal_pairs=reciprocal_pairs(chosen, rounds),
                    by_block={}, vs_primary={}, missed_rescues={})
        for period in periods:
            block = [d for d in chosen if d["fold"] == period]
            item["by_block"][period] = summary(block, rates)
        for current in POLICIES:
            starts = [d for d in chosen if d["current"] == current]
            item["vs_primary"][current] = paired(starts, baseline, rates)
            item["missed_rescues"][current] = missed_rescues(starts)
        for d in chosen:
            uid = d["run_id"]
            ref = baseline[uid]
            before, after = rates[uid][ref["target"]], rates[uid][d["target"]]
            progress = (float(after / before - 1) if ref["after"] and d["after"]
                        and before > 0 and after > 0 else None)
            decisions.append(dict(policy_id=policy.policy_id, model=policy.predictor.model_name,
                                  point=ref["point"], primary_target=ref["target"],
                                  primary_passed=ref["after"], back_vs_primary=progress,
                                  **{k: d[k] for k in ("run_id", "config_id", "fold", "current", "target",
                                                       "before", "after", "reason", "first_ready_s",
                                                       "scored_windows", "unsupported_windows", "outside_counts")}))
        results.append(item)

    # Intersect front and back independently. A missing throughput label must
    # not suppress valid front observations, or vice versa.
    forecasts = list(forecast_rows(policies, cohort, scores, baseline))
    for item in results:
        group = [r for r in forecasts if r["policy_id"] == item["policy_id"]]
        item["available_error"] = gain_error(group)
        item["common_error"] = gain_error([
            dict(r, predicted_log_gain=r["predicted_log_gain"] if r["common_back"] else None)
            for r in group if r["common_front"]])
    return results, decisions, forecasts


def render_comparison(results):
    lines = ["", "## 开发集策略对照", "",
             "所有快照共用相同的配置和原始观测。缺窗或整轮越界时保持。后台变化仅比较双方达标的轮次。",
             "", "| 快照 | 起点 | 达标轮次 | 救回 | 损害 | 切换 | 整轮越界 | 相对主策略新增 / 丢失达标 | 后台变化中位数 |",
             "|---|---|---:|---:|---:|---:|---:|---:|---:|"]
    for item in results:
        key = item["policy_id"][:8]
        for current in POLICIES:
            r, p = item["matched"][current], item["vs_primary"][current]
            gain = p["median_back_delta"]
            back = "—" if gain is None else f'{gain:+.1%}（{p["both_pass"]} 轮）'
            lines.append(f'| {key} | {current} | {r["passes"]}/{r["windows"]} | {r["rescues"]} | '
                         f'{r["harms"]} | {r["switches"]} | {r["fully_unsupported"]} | '
                         f'{p["added"]} / {p["lost"]} | {back} |')
    lines += ["", "仅统计 default 起步未达标、且同轮有其他调度器达标的机会。"
              "有支持仍保持包括未达到收益、风险或连续确认条件的情况。", "",
              "| 快照 | 可救回 | 已救回 | 缺窗 | 整轮越界 | 有支持仍保持 | 切到未达标候选 |",
              "|---|---:|---:|---:|---:|---:|---:|"]
    for item in results:
        r, m = item["matched"]["default"], item["missed_rescues"]["default"]
        lines.append(f'| {item["policy_id"][:8]} | {r["recoverable"]} | {r["rescues"]} | '
                     f'{m["missing"]} | {m["unsupported"]} | {m["held"]} | {m["wrong_candidate"]} |')
    lines += ["", "首个有效窗口的误差仅统计所有模型均有预测和实测的相同方向，各配置等权。"
              "括号内为方向数，不能按独立样本解释。", "",
              "| 快照 | 模型 | 前台净收益 RMSE | 后台对数收益 RMSE | 同轮互相推荐对数 |",
              "|---|---|---:|---:|---:|"]
    for item in results:
        scores = []
        for field in ("front_gain", "log_gain"):
            error = item["common_error"].get(field)
            scores.append(f'{error["rmse"]:.4f}（{error["pairs"]}）' if error else "—")
        lines.append(f'| {item["policy_id"][:8]} | {item["model"]} | {scores[0]} | {scores[1]} | '
                     f'{len(item["reciprocal_pairs"])} |')
    return lines
