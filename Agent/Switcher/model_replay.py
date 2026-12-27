"""Re-score real Collector data on the policy path actually observed. No controller."""
# Re-evaluate scores only within policy epochs that actually occurred in the recording.
import argparse
from collections import deque
from dataclasses import asdict, replace
import json
from pathlib import Path

from Agent.Model.features import POLICIES, read_json
from Agent.Model.policy import load_runtime
from .mapping import Gate, MappingConfig, MAX_WINDOW_AGE_NS, NS, infer
from .online import observation_schema, rows


def segments(meta, events, samples):
    """Split only at confirmed transitions. Missing or stale ticks interrupt the window."""
    current, kernel = meta["current"], meta["kernel"]
    confirmed, initial = meta["confirmed_ns"], meta["initial"]
    previous, clock = 0, meta["start_ns"]
    segment = []
    for event in events:
        stamp, decision, now = event["sample_ns"], event["decision_ns"], event["evaluated_ns"]
        since = max(meta["start_ns"], confirmed)
        if (event["current"] != current or event["before_kernel"] != kernel
                or not max(since, previous) < stamp <= decision <= now
                or decision < clock or decision - stamp > MAX_WINDOW_AGE_NS):
            raise ValueError(f"Invalid policy or decision clock at {stamp}")
        skipped = False
        for sample in samples:
            if sample.timestamp_monotonic_ns >= stamp:
                break
            skipped = True
        else:
            raise ValueError(f"Missing Collector tick at {stamp}")
        if sample.timestamp_monotonic_ns != stamp or (skipped and not event.get("reset_before")):
            raise ValueError(f"Collector tick or reset mismatch at {stamp}")
        previous, clock = stamp, now
        segment.append((event, sample))
        if event["action"] == "switched":
            after, end = event["after"], event["confirmed_ns"]
            if (meta["mode"] != "auto" or after not in POLICIES or after == current
                    or after != event["predicted_policy"] or end < now or event["kernel"] == kernel):
                raise ValueError(f"Unconfirmed transition at {stamp}")
            yield current, confirmed, initial, segment
            current, kernel, confirmed, initial = after, event["kernel"], end, False
            clock, segment = end, []
        elif (event["after"] != current or event["kernel"] != kernel
              or event["action"] in ("fallback", "stale", "invalid_prediction", "invalid_policy")):
            raise ValueError(f"Invalid policy boundary at {stamp}")
    if segment:
        yield current, confirmed, initial, segment


def evaluate(model, mapping, meta, segment, *, verify=False):
    current, confirmed, initial, ticks = segment
    start = max(meta["start_ns"], confirmed)
    gate = Gate(mapping, initial=initial)
    samples = deque(maxlen=10)
    valid = supported = 0
    first = None
    for event, sample in ticks:
        if event.get("reset_before"):
            samples.clear()
            gate.reset()
        samples.append(sample)
        prediction = infer(model, current, samples, (start, event["decision_ns"]))
        action, reply = gate.evaluate(prediction, current, start, event["evaluated_ns"], confirmed_ns=confirmed)
        if verify:
            expected = action
            if action == "ready" and meta["mode"] == "auto" and event["action"] == "expired":
                # The controller rechecked freshness after evaluation, then reset this gate.
                expected = "expired"
                gate.reset()
            elif action == "ready":
                expected = "would_switch" if meta["mode"] == "observe" else "switched"
            keys = ("predicted_policy", "reason", "window_start_ns", "window_end_ns",
                    "confirmation_count", "raw", "filtered")
            if expected != event["action"] or any(reply.get(k) != event.get(k) for k in keys):
                raise ValueError(f'Primary replay disagrees at {event["sample_ns"]}')
        if reply.get("predicted_policy") is not None and action != "discard":
            valid += 1
            supported += int(reply.get("estimate_source") != "unsupported")
        if action == "ready" and first is None:
            first = dict(target=reply["predicted_policy"], reason=reply["reason"],
                         ready_s=(event["evaluated_ns"] - start) / NS, sample_ns=event["sample_ns"])
    return dict(model=model.model_name, valid=valid, supported=supported, first=first)


def compare(folder, primary, shadows=(), *, overrides=None):
    """Reconstruct the original model and mapping before comparing any other advice."""
    contexts = [folder / f for f in ("observation.json", "trajectory.json") if (folder / f).is_file()]
    if len(contexts) != 1:
        raise ValueError("Expected one fixed observation or one automatic trajectory")
    meta = read_json(contexts[0])
    if meta.get("policy_id") and meta["policy_id"] != getattr(primary, "policy_id", None):
        raise ValueError("The primary policy snapshot differs from the recorded policy")
    if (meta["mode"] != ("observe" if contexts[0].name == "observation.json" else "auto")
            or meta["models"][0] != dict(name=primary.model_name, task="outcomes")
            or meta["current"] not in POLICIES or type(meta["initial"]) is not bool):
        raise ValueError("Unexpected recording mode or primary model")
    for model in (primary, *shadows):
        if (model.schema.get("task") != "outcomes" or observation_schema(model) != observation_schema(primary)
                or model.environment != primary.environment
                or meta.get("environment", primary.environment) != primary.environment):
            raise ValueError("Replay requires the same outcome observation schema and training environment")
    events = [json.loads(line) for line in (folder / "decisions.jsonl").read_text().splitlines()]
    samples = rows(folder, primary, None)
    history = list(segments(meta, events, samples))
    # Collector shutdown can append unused rows. Still validate that the files end together.
    for _ in samples:
        pass
    base = MappingConfig(**meta["mapping"])
    mapping = replace(base, **(overrides or {}))
    reference = [evaluate(primary, base, meta, part, verify=True) for part in history]
    if not any(item["valid"] for item in reference):
        raise ValueError("No verifiable primary predictions")
    models = (primary, *shadows) if mapping != base else shadows
    results = []
    for part, baseline in zip(history, reference, strict=True):
        current, confirmed, _, ticks = part
        others = [evaluate(m, mapping, meta, part) for m in models]
        for other in others:
            a, b = baseline["first"], other["first"]
            other["target_changed"] = (a and a["target"]) != (b and b["target"])
            other["delay_delta_s"] = b["ready_s"] - a["ready_s"] if a and b and a["target"] == b["target"] else None
        results.append(dict(current=current, confirmed_ns=confirmed, ticks=len(ticks),
                            expired=sum(e["action"] == "expired" for e, _ in ticks),
                            switched=ticks[-1][0]["action"] == "switched", baseline=baseline, comparisons=others))
    return dict(mode=meta["mode"], policy_id=meta.get("policy_id"), ticks=len(events), baseline_mapping=asdict(base),
                comparison_mapping=asdict(mapping), segments=results,
                scope="Recorded policy periods and evaluation clocks only. No simulated trajectory or performance.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--model", type=Path, required=True, help="Trusted original outcome model directory")
    parser.add_argument("--shadow-model", type=Path, action="append", default=[])
    parser.add_argument("--mapping", type=Path, help="Override selected settings for comparison only")
    args = parser.parse_args(argv)
    primary = load_runtime(args.model).predictor
    others = [load_runtime(path).predictor for path in args.shadow_model]
    result = compare(args.folder, primary, others, overrides=read_json(args.mapping) if args.mapping else None)
    result["model_dirs"] = [str(p.resolve()) for p in (args.model, *args.shadow_model)]
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
