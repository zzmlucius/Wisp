"""Shared feature contract for training and live prediction."""
# Training and runtime must agree on feature order, units, validity and observation boundaries.
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from statistics import mean
from typing import Literal

PolicyName = Literal["default", "scx_lavd", "scx_bpfland", "scx_rusty"]
POLICIES: tuple[PolicyName, ...] = ("default", "scx_lavd", "scx_bpfland", "scx_rusty")
MetricWindow = tuple[str, int, int]  # status, read start ns, read end ns
INDICATOR_REGISTRY = Path(__file__).resolve().parents[1] / "Collector" / "Indicator.def"
IDS = ("run_id", "config_id", "current_policy", "target_policy")
OMITTED = {
    "disk_read_queue": "No block device in Finegraintest",
    "disk_write_queue": "No block device in Finegraintest",
    "cpu_runqueue_max": "Runqueue probe is unverified",
}
CGROUP_METRICS = {
    "fg_cpu_cores_used", "bg_cpu_cores_used", "fg_cpu_psi_some_pct", "bg_cpu_psi_some_pct",
}
PRESSURE_METRICS = {"cpu_usage_mean", "runnable_per_cpu", "cpu_psi_some_pct"} | CGROUP_METRICS
EVENT_METRICS = PRESSURE_METRICS | {"context_switches_per_sec", "sched_wakeups_per_sec"}
FEATURE_PROFILES = {
    "full": None,
    "pressure": PRESSURE_METRICS,
    "events": EVENT_METRICS,
    "activity": EVENT_METRICS | {"sched_wakeup_latency_p95_us"},
}
WEIGHTED = {
    "cpu_usage_mean", "cpu_psi_some_pct", "context_switches_per_sec",
    "io_psi_some_pct", "fg_cpu_cores_used", "bg_cpu_cores_used",
    "fg_cpu_psi_some_pct", "bg_cpu_psi_some_pct", "sched_wakeups_per_sec",
    "sched_migrations_per_sec",
}


class UnusableWindow(ValueError):
    """The observation is inadequate for a recommendation."""


@dataclass(frozen=True)
class Sample:
    timestamp_monotonic_ns: int
    dt_s: float
    values: Mapping[str, float | int | None]
    windows: Mapping[str, MetricWindow]


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                    encoding="utf-8")


def feature_schema(registry):
    names = []
    metrics = {}
    pattern = re.compile(r'^IND\(\w+,\s*(\w+),\s*"([^"]+)",\s*"([^"]+)",\s*(\w+)\)')
    for line in Path(registry).read_text(encoding="utf-8").splitlines():
        match = pattern.fullmatch(line)
        if not match:
            continue
        name, unit, scope, source = match.groups()
        if name in OMITTED:
            continue
        names.append(name)
        metrics[name] = {"unit": unit, "scope": scope, "source": source,
                         "aggregation": "dt_weighted_mean" if name in WEIGHTED else "mean"}
    if not names or not WEIGHTED.issubset(metrics):
        raise ValueError(f"{registry}: invalid Collector registry")
    return {
        "version": 1,
        "feature_names": [*names, *(f"policy_{policy}" for policy in POLICIES)],
        "metrics": metrics,
        "policy_order": list(POLICIES),
        "excluded_metrics": OMITTED.copy(),
        "window": {
            "duration_s": 5, "samples": 5, "interval_ns": 1_000_000_000,
            "min_gap_s": 0.5, "max_gap_s": 1.5,
            "training": "first five consecutive one-second observations within joint process bounds",
            "prediction": "latest five consecutive one-second observations at decision time",
            "bounds": "actual sample intervals and per-source read windows, CLOCK_MONOTONIC",
        },
        "missing": "skip observation on absent, nonfinite or non-ok selected metric, preserve zero",
        "percentile_note": "p90 and p95 are means of the individual sample percentile statistics",
    }


def observation_contract(registry=INDICATOR_REGISTRY, *, include_cgroup=False, pressure_only=False,
                         profile=None):
    """Project the Collector schema without changing feature order or policy encoding."""
    if profile is None:
        profile = "pressure" if pressure_only else "full"
    if profile not in FEATURE_PROFILES or (pressure_only and profile != "pressure"):
        raise ValueError(f"Invalid observation profile: {profile}")
    selected = FEATURE_PROFILES[profile]
    obs = feature_schema(registry)
    if selected and not (selected - CGROUP_METRICS) <= set(obs["metrics"]):
        raise ValueError(f"Collector does not support the {profile} profile")
    for name in sorted(obs["metrics"]):
        if not include_cgroup and name in CGROUP_METRICS:
            reason = "Requires matching workload cgroups"
        elif selected is not None and name not in selected:
            reason = f"Excluded from CPU {profile} features"
        else:
            continue
        del obs["metrics"][name]
        obs["feature_names"].remove(name)
        obs["excluded_metrics"][name] = reason
    return obs


def validate_schema(schema):
    metrics = schema.get("metrics", {})
    names = schema.get("feature_names", [])
    encoding = [f"policy_{policy}" for policy in POLICIES]
    if (schema.get("version") != 1 or schema.get("policy_order") != list(POLICIES)
            or not metrics or set(names[:-len(encoding)]) != set(metrics)
            or names[-len(encoding):] != encoding or len(set(names)) != len(names)
            or set(names) & set(IDS)
            or any(meta.get("aggregation") not in {"mean", "dt_weighted_mean"}
                   for meta in metrics.values())):
        raise ValueError("Invalid feature_schema.json")


# Reject windows that cross a policy boundary or contain stale, missing or misaligned metrics.
def window_vector(policy, samples, schema, *, bounds=None, first=False, skip_unusable=False):
    """Return one vector and its actual bounds; caller limits samples to one policy period."""
    if policy not in POLICIES:
        raise UnusableWindow(f"unknown current policy: {policy}")
    window = schema["window"]
    count = window["samples"]
    if any(a.timestamp_monotonic_ns >= b.timestamp_monotonic_ns
           for a, b in zip(samples, samples[1:])):
        raise UnusableWindow("non-increasing sample timestamps")
    offsets = range(len(samples) - count + 1)
    names = schema["feature_names"][:-len(POLICIES)]
    lower, upper = bounds if bounds is not None else (0, math.inf)
    last_error = None
    for offset in offsets if first else reversed(offsets):
        chunk = samples[offset:offset + count]
        if any(not window["min_gap_s"] <= row.dt_s <= window["max_gap_s"] for row in chunk):
            continue
        if any(not window["min_gap_s"] <= (b.timestamp_monotonic_ns - a.timestamp_monotonic_ns) / 1e9
               <= window["max_gap_s"] for a, b in zip(chunk, chunk[1:])):
            continue
        left = min(row.timestamp_monotonic_ns - round(row.dt_s * 1e9) for row in chunk)
        right = chunk[-1].timestamp_monotonic_ns
        for row in chunk:
            for name in names:
                status, start, end = row.windows.get(name, ("unavailable", 0, 0))
                if status == "ok" and 0 < start <= end:
                    left, right = min(left, start), max(right, end)
        if not lower <= left < right <= upper:
            continue
        if skip_unusable and not 3.5 <= sum(row.dt_s for row in chunk) <= 6.5:
            continue
        try:
            vector = []
            for name in names:
                values = []
                for row in chunk:
                    status, start, end = row.windows.get(name, ("unavailable", 0, 0))
                    value = row.values.get(name)
                    if (status != "ok" or not 0 < start <= end or not isinstance(value, (int, float))
                            or not math.isfinite(value)):
                        raise UnusableWindow(f"unusable metric: {name} ({status})")
                    values.append(value)
                if schema["metrics"][name]["aggregation"] == "dt_weighted_mean":
                    value = sum(v * row.dt_s for v, row in zip(values, chunk)) / sum(row.dt_s for row in chunk)
                else:
                    value = mean(values)
                vector.append(value)
            return [*vector, *(int(policy == other) for other in POLICIES)], (left, right)
        except UnusableWindow as exc:
            if not skip_unusable:
                raise
            last_error = exc
    if last_error is not None:
        raise last_error
    raise UnusableWindow("no continuous five-sample window within observation bounds")
