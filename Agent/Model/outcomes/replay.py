"""Replay held-out fixed-policy samples up to the first admissible switch."""
# After a hypothetical action diverges, subsequent observations no longer support that path.
from collections import Counter
from dataclasses import dataclass, replace
import json

from ..data.records import read_csv
from ..features import UnusableWindow, read_json, window_vector
from ..pairwise.prepare_pairwise import observed_window, relative
from ..scoring import ScoredWindow
from Agent.Switcher.mapping import Gate, NS, infer


@dataclass(frozen=True)
class Trace:
    start_ns: int
    windows: list[tuple[list[float], tuple[int, int]] | None]
    audited_bounds: tuple[int, int] | None = None


def rolling_windows(current, samples, obs, bounds):
    """Use only the latest five ticks. An invalid tick must break confirmation."""
    size = obs["window"]["samples"]
    for stop in range(size, len(samples) + 1):
        try:
            yield window_vector(current, samples[stop-size:stop], obs, bounds=bounds, skip_unusable=True)
        except UnusableWindow:
            yield None


def load_traces(archive, dataset, rows, obs, view):
    archive = archive.resolve()
    configs = read_json(dataset / "configurations.json")
    original = read_json(dataset / view / "feature_schema.json")["observation"]
    audited = {w["run_id"]: w for w in read_csv(dataset / view / "windows.csv")}
    traces = {}
    for row in rows:
        path = relative(archive, row.run_id)
        samples, bounds = observed_window(path, configs[row.config_id], original)
        # A pressure-only window can start before one requiring the scheduler
        # probe. Verify the archived full window before projecting the stream.
        values, times = window_vector(row.current, samples, original, bounds=bounds,
                                      first=True, skip_unusable=True)
        first = audited[row.run_id]
        if (times != (int(first["window_start_ns"]), int(first["window_end_ns"]))
                or values != [float(first[k]) for k in original["feature_names"]]):
            raise ValueError(f"Archive differs from audited window: {row.run_id}")
        traces[row.run_id] = Trace(bounds[0], list(rolling_windows(row.current, samples, obs, bounds)), times)
    return traces


def training_windows(row, trace, limit):
    """Keep the audited anchor. Then take the earliest disjoint observations, without using labels."""
    if trace.audited_bounds is None or limit < 1:
        raise ValueError("Expected an audited first window and a positive limit")
    selected = [(row.vector, trace.audited_bounds)]
    for step in trace.windows:
        if len(selected) >= limit:
            break
        if step is not None and step[1][0] >= selected[-1][1][1]:
            selected.append(step)
    return selected


def expand_training(rows, selected):
    """Expand only the training side of an outer or calibration split."""
    return [replace(row, vector=vector, window_weight=1 / len(selected[row.run_id]))
            for row in rows for vector, _ in selected[row.run_id]]


def scored_traces(model, rows, traces):
    """Score each usable window once, retaining gaps in the original timelines."""
    requests = [(row.current, step[0]) for row in rows
                for step in traces[row.run_id].windows if step is not None]
    estimates, original = model.score_with_reference([p for p, _ in requests], [v for _, v in requests])
    if len(estimates) != len(requests) or len(original) != len(requests):
        raise ValueError("Missing replay predictions")
    offset = 0
    for row in rows:
        trace = traces[row.run_id]
        count = sum(step is not None for step in trace.windows)
        if not count:
            raise ValueError(f"No valid replay window: {row.run_id}")
        yield row, trace, estimates[offset:offset+count], original[offset:offset+count]
        offset += count


def first_actions(model, rows, traces, config, *, compare=None):
    """Consume scores causally with a fresh Gate per run and optional alternative gates."""
    for row, trace, actions, original in scored_traces(model, rows, traces):
        result = first_action(row.current, trace, actions, config, outside=model.outside)
        if compare is not None:
            compare(row, trace, actions)
        if hasattr(model, "calibration"):
            raw = first_action(row.current, trace, original, config)
            result.update(uncalibrated_target=raw["target"], uncalibrated_ready_s=raw["first_ready_s"],
                          uncalibrated_source=raw["estimate_source"])
        if hasattr(model, "pressure_tails"):
            # The strict policy must see the *whole* stream. It may make a
            # supported recommendation after the new policy would have left.
            strict = result
            if result["tail_windows"]:
                masked = [{p: o if o is None or o.source == "model" else None for p, o in a.items()}
                          for a in actions]
                strict = first_action(row.current, trace, masked, config)
            result.update(strict_target=strict["target"], strict_ready_s=strict["first_ready_s"])
        yield result


def first_action(current, trace, estimates, config, *, outside=None):
    # Each source is already resident. The archive has no post-switch stream.
    gate = Gate(replace(config, residence_s=0), initial=False)
    scores = iter(estimates)
    used = unsupported = tail_windows = 0
    source = None
    metrics = Counter()
    target, reason, delay = current, "no_confirmed_switch", None
    for step in trace.windows:
        if step is None:
            gate.reset()
            continue
        vector, (left, right) = step
        actions = next(scores)
        used += 1
        window = ScoredWindow(current, left, right, "outcomes", actions)
        if window.source != "model":
            unsupported += int(window.source == "unsupported")
            tail_windows += int(window.source == "pressure_tail")
            if outside is not None:
                metrics.update(outside(current, vector))
        state, reply = gate.evaluate(window, current, trace.start_ns, right)
        if state == "ready":
            target, reason = reply["predicted_policy"], reply["reason"]
            source = window.source
            delay = (right - trace.start_ns) / NS
            break
    return dict(target=target, reason=reason, first_ready_s=delay, scored_windows=used,
                estimate_source=source, tail_windows=tail_windows,
                unsupported_windows=unsupported, outside_counts=json.dumps(metrics, sort_keys=True))


def runtime_action(predictor, mapping, current, raw):
    """Fixed-policy stream, already resident. Stop before any counterfactual observation."""
    gate = Gate(replace(mapping, residence_s=0), initial=False)
    result = first_action(current, Trace(0, []), [], mapping)
    if raw is None:
        return dict(result, reason="missing_window")
    ticks, (start, end) = raw
    for i, sample in enumerate(ticks):
        now = max([sample.timestamp_monotonic_ns] + [e for _, _, e in sample.windows.values()])
        if not start < now <= end:
            gate.reset()
            continue
        score = infer(predictor, current, ticks[max(0, i-4):i+1], (start, now))
        status, reply = gate.evaluate(score, current, start, now)
        if isinstance(score, ScoredWindow):
            result["scored_windows"] += 1
            result["unsupported_windows"] += int(score.source == "unsupported")
        if status == "ready":
            result.update(target=reply["predicted_policy"], reason=reply["reason"],
                          first_ready_s=(now-start)/1e9, estimate_source=score.source)
            break
    return result
