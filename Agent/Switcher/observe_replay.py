"""Re-evaluate mapping choices on a fixed-policy observation. No model or kernel access."""
# A fixed-policy trace can compare recommendations but cannot reveal post-switch performance.
import argparse
import json
from pathlib import Path

from Agent.Model.features import POLICIES, read_json
from Agent.Model.scoring import Outcome, ScoredWindow
from .mapping import Gate, MappingConfig, NS
from .shadow import proposed, variants


def check_stream(meta, events):
    current = meta["current"]
    if (meta["mode"] != "observe" or current not in POLICIES or not events or not meta["models"]
            or type(meta["initial"]) is not bool):
        raise ValueError("Expected fixed-policy observation metadata and events")
    previous = max(meta["start_ns"], meta["confirmed_ns"])
    shadows = [m["name"] for m in meta["models"][1:]]
    for event in events:
        if (event["current"] != current or event["after"] != current
                or event["before_kernel"] != meta["kernel"] or event["kernel"] != meta["kernel"]
                or event["action"] in ("switched", "fallback")
                or [r["model"] for r in event["shadows"]] != shadows
                or not previous < event["sample_ns"] <= event["decision_ns"] <= event["evaluated_ns"]):
            raise ValueError("Policy, clock or models changed in observation")
        previous = event["sample_ns"]


def replay_model(meta, events, index, config, *, verify=False):
    """Keep the original evaluation timestamps and all breaks in confirmation."""
    gate = Gate(config, initial=meta["initial"])
    current, confirmed = meta["current"], meta["confirmed_ns"]
    since = max(meta["start_ns"], confirmed)
    for event in events:
        stored = event["shadows"][index-1] if index else event
        if event.get("reset_before"):
            gate.reset()
        tick = dict(sample_ns=event["sample_ns"], evaluated_ns=event["evaluated_ns"])
        if stored["action"] in ("discard", "no_recommendation") and stored["predicted_policy"] is None:
            gate.reset()
            yield dict(tick, predicted_policy=None, action=stored["action"])
            continue
        if "raw" not in stored:
            raise ValueError("Missing raw outcome predictions")
        actions = {p: Outcome(**o) if o is not None else None for p, o in stored["raw"].items()}
        window = ScoredWindow(current, stored["window_start_ns"], stored["window_end_ns"], "outcomes", actions,
                              history_s=stored.get("history_s"))
        action, reply = gate.evaluate(window, current, since, event["evaluated_ns"], confirmed_ns=confirmed)
        if action == "discard":
            raise ValueError(f'Invalid recorded window at {event["sample_ns"]}')
        if not index and action == "ready":
            action = "would_switch"
        if verify and (action != stored["action"] or any(
                reply.get(k) != stored.get(k) for k in ("predicted_policy", "reason", "confirmation_count"))):
            raise ValueError(f'Baseline replay disagrees at {event["sample_ns"]}')
        yield dict(tick, action=action, predicted_policy=reply["predicted_policy"],
                   window_start_ns=window.start_ns, window_end_ns=window.end_ns, estimate_source=window.source)


def summarize(stream, baseline, start):
    ready = [e for e in stream if proposed(e)]
    return dict(first_target=proposed(ready[0]) if ready else None,
                first_ready_s=(ready[0]["evaluated_ns"] - start) / NS if ready else None,
                ready_windows=len(ready), cooldown_windows=sum(e["action"] == "cooldown" for e in stream),
                different_ready_windows=sum(proposed(a) != proposed(b)
                                            for a, b in zip(baseline, stream, strict=True)))


def compare(meta, events, *, phase_scores=None):
    """Replay the full stream first. Optional phase boundaries belong only to the evaluator."""
    check_stream(meta, events)
    config = MappingConfig(**meta["mapping"])
    resident = not meta["initial"] or meta["current"] != "default"
    settings = dict(variants(config, include_residence=resident))
    results = []
    for i, model in enumerate(meta["models"]):
        if model["task"] != "outcomes":
            continue
        baseline = list(replay_model(meta, events, i, config, verify=True))
        if not any(r["predicted_policy"] is not None for r in baseline):
            raise ValueError(f'No usable outcomes for model {i}')
        scores = {}
        for name, cfg in [("baseline", config), *settings.items()]:
            stream = baseline if name == "baseline" else list(replay_model(meta, events, i, cfg))
            scores[name] = summarize(stream, baseline, meta["start_ns"])
            if phase_scores is not None:
                scores[name]["phases"] = phase_scores(stream)
        results.append(dict(index=i, model=model["name"], settings=scores))
    return dict(current=meta["current"], ticks=len(events), mapping=meta["mapping"], models=results)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="Observe directory or a single fixed-policy phase")
    args = parser.parse_args()
    meta = read_json(args.folder / "observation.json")
    with (args.folder / "decisions.jsonl").open(encoding="utf-8") as log:
        report = compare(meta, [json.loads(line) for line in log])
    if not report["models"]:
        parser.error("No outcome model in this observation")
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
