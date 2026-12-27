"""Common audit and first confirmed action replay for staged fixed-policy archives."""
from collections import Counter, defaultdict
import json
from statistics import median

from Agent.Model.features import POLICIES, UnusableWindow, read_json
from Agent.Model.outcomes.dataset import Example, targets
from Agent.Model.outcomes.replay import Trace, first_action, first_actions, rolling_windows, runtime_action
from Agent.Model.outcomes.validation import decision
from Agent.Model.pairwise.prepare_pairwise import observed_window
from Agent.Model.pairwise.rules import eligible as has_scores, excess_amounts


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


def cpu_diagnostics(execution):
    """Only for offline analysis. Compare cgroup time in the middle of a 30 s run."""
    start, end = execution.get("cpu_ticks_start"), execution.get("cpu_ticks_end")
    steal_pct = None
    if start and end:
        ticks = end["total"] - start["total"]
        lost = end["steal"] - start["steal"]
        if ticks > 0 and 0 <= lost <= ticks:
            steal_pct = 100 * lost / ticks
    sides = execution.get("children", {})
    release = execution.get("released_monotonic_s")
    samples = [(s["monotonic_s"], [(s.get(k) or {}).get("cpu_time_s") for k in sides])
               for s in execution.get("side_samples", [])
               if release is not None and 3 <= s["monotonic_s"] - release <= 28]
    cores = None
    if sides and samples:
        t0, first = samples[0]
        t1, last = samples[-1]
        if t1 - t0 >= 20 and all(a is not None and b is not None and a <= b
                                for a, b in zip(first, last)):
            cores = (sum(last) - sum(first)) / (t1 - t0)
    return dict(workload_cpu_cores=cores, vm_steal_pct=steal_pct)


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
                            front_limit_s=front.get("max_process_excess_s"),
                            **cpu_diagnostics(att.get("execution") or {})))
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


def observe_traces(root, configs, records, schema, *, selected=None, raw=None):
    """Keep measured covariates independent of training labels and action scoring."""
    traces, issues = {}, {}
    metrics = schema["feature_names"][:-len(POLICIES)]
    for r in records:
        uid, cid = r["run_id"], r["config_id"]
        r.update(dict.fromkeys(metrics), raw_interval_ms=None)
        if r["point"] == "back" or (selected is not None and cid not in selected):
            continue
        if r["outcome"] in ("technical_error", "missing_scores"):
            issues[uid] = "missing_outcome"
            continue
        try:
            samples, bounds = observed_window(root / uid, configs[cid], schema)
            meta = read_json(root / uid / "finegrain-workload-meta.json")
            r["raw_interval_ms"] = meta["interval_ns"] / 10**6
            if raw is not None:
                raw[uid] = samples, bounds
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


def workload_coverage(records, quality, traces, model):
    """Audit the workload and input domain even after a quality stop. Never score actions."""
    groups = defaultdict(list)
    for r in records:
        r.update(valid_windows=None, in_range_windows=None, outside_features=None)
        if r["point"] == "back":
            continue
        groups[r["point"]].append(r)
        trace = traces.get(r["run_id"])
        if trace is None:
            continue
        outside = [model.outside(r["policy"], step[0]) for step in trace.windows if step is not None]
        counts = Counter(feature for features in outside for feature in features)
        r.update(valid_windows=len(outside), in_range_windows=sum(not v for v in outside),
                 outside_features=json.dumps(counts, sort_keys=True))

    points = {}
    for point, group in groups.items():
        patterns = {name: block["points"][point] for name, block in quality["blocks"].items()
                    if point in block["points"]}
        complete = [s for s in patterns.values() if "?" not in s]
        valid = [r for r in group if r["outcome"] not in ("technical_error", "missing_scores")]
        times = [float(r["p99_us"]) / 1000 for r in valid if r["p99_us"] is not None]
        measured = [r for r in valid if r["valid_windows"]]
        points[point] = dict(
            patterns=patterns, complete=len(complete), all_fail=complete.count("-" * len(POLICIES)),
            rescue_from_default=sum(s[0] == "-" and "+" in s for s in complete),
            return_to_default=sum(s[0] == "+" and "-" in s for s in complete),
            back_comparable=sum(s.count("+") >= 2 for s in complete),
            measured=len(valid), passed=sum(r["outcome"] == "pass" for r in valid),
            p99_ms=[min(times), max(times)] if times else None,
            with_windows=len(measured), fully_outside=sum(not r["in_range_windows"] for r in measured),
            timing_failures=[dict(run_id=r["run_id"], policy=r["policy"], excess_s=r["front_excess_s"],
                                  limit_s=r["front_limit_s"]) for r in group
                             if r["outcome"] == "technical_error" and r["front_excess_s"] is not None
                             and r["front_limit_s"] is not None and r["front_excess_s"] > r["front_limit_s"]])
    return points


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


def replay(model, mapping, rows, traces, *, scores=None):
    def remember(row, trace, actions):
        scores[row.run_id] = actions

    valid = [r for r in rows if r.run_id in traces]
    compare = remember if scores is not None else None
    choices = first_actions(model, valid, traces, mapping, compare=compare) if valid else iter(())
    for row in rows:
        if row.run_id in traces:
            choice = next(choices)
        else:
            # Missing telemetry on a measured run means HOLD, never extra model coverage.
            choice = first_action(row.current, Trace(0, []), [], mapping)
            choice["reason"] = "missing_window"
            if hasattr(model, "calibration"):
                choice.update(uncalibrated_target=row.current, uncalibrated_ready_s=None, uncalibrated_source=None)
            if hasattr(model, "pressure_tails"):
                choice.update(strict_target=row.current, strict_ready_s=None)
        yield decision(row, row.period, **choice)


def replay_runtime(policy, rows, raw):
    for row in rows:
        choice = runtime_action(policy.predictor, policy.mapping, row.current, raw.get(row.run_id))
        yield decision(row, row.period, **choice)
