"""Adapt raw Collector ticks to the existing one-second CPU pressure contract."""
# Subsecond samples are aggregated before inference to preserve the trained one-second contract.
import math

from .features import PRESSURE_METRICS, Sample

INTERVALS_MS = (250, 500, 1000)
SECOND = 10**9


def check_interval(schema, interval_ns):
    if schema["window"]["interval_ns"] == interval_ns:
        return
    if (schema["window"]["interval_ns"] != SECOND or interval_ns not in (SECOND // 4, SECOND // 2)
            or not set(schema["metrics"]) <= PRESSURE_METRICS):
        raise ValueError("Subsecond collection requires a one-second CPU pressure model")


def merge_ticks(ticks, metrics):
    """Preserve read boundaries and propagate invalidity separately for each source."""
    dt = sum(t.dt_s for t in ticks)
    values, windows = {}, {}
    for name in metrics:
        spans = [t.windows.get(name, ("unavailable", 0, 0)) for t in ticks]
        readings = [t.values.get(name) for t in ticks]
        if (any(status != "ok" or not 0 < start <= end for status, start, end in spans)
                or any(x is None or not math.isfinite(x) for x in readings)):
            values[name] = None
            windows[name] = ("unavailable", 0, 0)
            continue
        windows[name] = ("ok", min(s[1] for s in spans), max(s[2] for s in spans))
        # Runnable is an instantaneous snapshot. Rates summarize the whole interval.
        values[name] = (readings[-1] if name == "runnable_per_cpu" else
                        sum(t.dt_s * t.values[name] for t in ticks) / dt)
    return Sample(ticks[-1].timestamp_monotonic_ns, dt, values, windows)


# Resample the raw stream without changing the model decision frequency.
def model_samples(stream, interval_ns, metrics):
    """Emit one model tick per full block. Never bridge missing ticks or fill a partial tail."""
    if interval_ns == SECOND:
        yield from stream
        return
    if interval_ns not in (SECOND // 4, SECOND // 2) or not set(metrics) <= PRESSURE_METRICS:
        raise ValueError("Unsupported raw interval or metrics for pressure aggregation")
    size = SECOND // interval_ns
    ticks, previous = [], None
    for tick in stream:
        stamp = tick.timestamp_monotonic_ns
        valid = (interval_ns / 2 <= tick.dt_s * SECOND <= interval_ns * 1.5
                 and (previous is None or interval_ns / 2 <= stamp - previous <= interval_ns * 1.5))
        previous = stamp
        if not valid:
            ticks.clear()
            # A zero-duration barrier invalidates any rolling window spanning this gap.
            yield Sample(stamp, 0., {}, {})
            continue
        ticks.append(tick)
        if len(ticks) == size:
            yield merge_ticks(ticks, metrics)
            ticks.clear()
