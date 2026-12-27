"""Recheck a long schbench tail for window-only calibration, never for whole-run scores."""
# A late process exit is acceptable only when independent evidence covers the entire scored interval.
from Tests.competition.plan import read


class WindowError(ValueError):
    """A repeatable measurement problem, raised only after checking kernel restoration."""


def front_tail(stage, phase, execution, runtime_s):
    """Return excess seconds only if the sole failure is a late foreground exit.

    The caller must independently verify that both loads cover the scored window.
    Preserve the original whole-run error and all other synchronization limits.
    """
    if not phase["error"]:
        return None
    if phase["error"] in ("前后台启动错位超过容差", "前后台进程重叠比例不足"):
        raise WindowError(phase["error"])
    timing = phase.get("timing", {})
    check = timing.get("native_duration_checks", {}).get("front", {})
    if (not check or check["process_excess_s"] <= check["max_process_excess_s"]
            or check["configured_duration_s"] != runtime_s):
        raise ValueError(phase["error"])

    from Tests.Bench.Mixbench.mixbench_runner import results

    cfg = dict(case="mixed", runtime_s=runtime_s, synchronization=timing["tolerances"])
    native = stage / "front-native.json"
    front, _ = results.parse_front(stage / "front.log", native if native.exists() else None, runtime_s)
    back = results.parse_back(stage / "back.log")
    verified, issues = results.synchronization(execution, cfg, back)
    if (read(stage / "metrics.json") != phase or verified != timing or issues != [phase["error"]]
            or phase["actual_rps"] != front["avg_rps"] or phase["request_p99_us"] != front["request_p99_us"]
            or phase["total_events"] != back["total_events"] or phase["back_events_s"] != back["events_s"]):
        raise ValueError(f'前台超时以外的异常或原始记录不一致，{phase["error"]}')
    return check["process_excess_s"]
