"""Summarize suggestions on a fixed-policy stream, without inferring workload outcomes."""
# Shadow variants observe the same stream but never receive control of the kernel scheduler.
from dataclasses import replace
import json
from statistics import median

from .mapping import NS


def variants(base, *, include_residence=False):
    """Vary one setting at a time. Only vary residence when its origin is known."""
    settings = [("alpha", (.2, 1.)), ("confirmations", (1, 3)),
                ("front_margin", (.05, .15)), ("min_gain", (.03, .08)),
                ("back_front_tolerance", (0., .02, .05))]
    if include_residence:
        settings.append(("residence_s", (15, 45)))
    for field, values in settings:
        for value in values:
            if field == "back_front_tolerance" and value > base.max_harm:
                continue
            if value != getattr(base, field):
                yield f"{field}={value:g}", replace(base, **{field: value})


def usable(result):
    return result.get("predicted_policy") is not None and result["action"] != "discard"


def proposed(result):
    return result["predicted_policy"] if result["action"] in ("ready", "would_switch") else None


def summarize(events, names, start_ns):
    """Keep simultaneous recommendations separate from actually switching."""
    if not events or not names:
        raise ValueError("Expected fixed-policy decisions and model names")
    current = events[0]["current"]
    streams = [[] for _ in names]
    previous = start_ns
    for event in events:
        if (event["current"] != current or event["after"] != current
                or event["sample_ns"] <= previous or event["action"] in ("switched", "fallback")):
            raise ValueError("Expected an ordered fixed-policy trajectory")
        previous = event["sample_ns"]
        if [r["model"] for r in event["shadows"]] != list(names[1:]):
            raise ValueError("Shadow models changed during observation")
        for stream, result in zip(streams, (event, *event["shadows"]), strict=True):
            stream.append(result)

    def first(stream, predicate):
        return next(((event["evaluated_ns"] - start_ns) / NS
                     for event, r in zip(events, stream, strict=True) if predicate(r)), None)

    results = []
    for index, (name, stream) in enumerate(zip(names, streams, strict=True)):
        valid = [r for r in stream if usable(r)]
        ready = [proposed(r) for r in valid if proposed(r)]
        info = dict(model=name, valid=len(valid), missing=len(stream) - len(valid),
                    unsupported=sum(r.get("estimate_source") == "unsupported" for r in valid),
                    first_valid_s=first(stream, usable), first_ready_s=first(stream, proposed),
                    first_target=ready[0] if ready else None, ready_windows=len(ready),
                    median_inference_ms=median(r["inference_ms"] for r in stream))
        if index:
            pairs = [(a, b) for a, b in zip(streams[0], stream, strict=True)
                     if usable(a) and usable(b) and a["window_start_ns"] == b["window_start_ns"]
                     and a["window_end_ns"] == b["window_end_ns"]]
            info["vs_primary"] = dict(
                common=len(pairs),
                different_target=sum(a["predicted_policy"] != b["predicted_policy"] for a, b in pairs),
                different_action=sum(proposed(a) != proposed(b) for a, b in pairs))
        results.append(info)
    return dict(current=current, ticks=len(events), models=results)


def phase_report(folder, models, start_ns):
    with (folder / "decisions.jsonl").open(encoding="utf-8") as log:
        events = [json.loads(line) for line in log]
    return summarize(events, [model.model_name for model in models], start_ns)
