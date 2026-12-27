"""Collector stream consumer shared by the standalone Agent and integration demo."""
# Each prediction uses fresh samples from the current policy epoch and records its evidence window.
import csv
import json
import os
import time
from collections import deque
from dataclasses import asdict
from types import SimpleNamespace

from Agent.Model.data.records import number
from Agent.Model.features import Sample, read_json, write_json
from Agent.Model.sampling import check_interval, model_samples
from .mapping import Gate, MAX_WINDOW_AGE_NS, infer


def fixed_observer(controller, policy, state, mapping):
    """Keep the real policy epoch but expose no apply method to the observer."""
    controller.verify(state)
    return SimpleNamespace(controller=controller, policy=policy, state=state,
                           confirmed_ns=time.monotonic_ns(), samples=deque(maxlen=10),
                           gate=Gate(mapping, initial=policy == "default"))


def observation_schema(predictor):
    return predictor.schema.get('observation', predictor.schema)


def check_environment(model, cpus, *, automatic):
    """Old artifacts have no host metadata. New ones declare their training domain."""
    env = getattr(model, "environment", None)
    if env is None or (sorted(cpus) == env["cpus"] and os.uname().release == env["kernel"]):
        return
    msg = f"{model.model_name} was trained on {env['kernel']} with CPUs {env['cpus']}"
    if automatic:
        raise ValueError(msg)
    print("Warning:", msg, flush=True)


def rows(folder, predictor, alive, *, shadows=()):
    # The schema is ready at startup, but the batch summary is only available on exit.
    meta = read_json(folder / 'workload-meta.json')
    columns = {item['name']: item for item in meta['columns']}
    if meta["clock"] != "CLOCK_MONOTONIC":
        raise ValueError("Collector must use the monotonic clock")
    metrics = set()
    for model in (predictor, *shadows):
        schema = observation_schema(model)
        check_interval(schema, meta["interval_ns"])
        metrics.update(schema["metrics"])
        for name, spec in schema['metrics'].items():
            if name not in columns or any(columns[name][key] != spec[key] for key in ('unit', 'scope', 'source')):
                raise ValueError('Incompatible metric: ' + name)
    yield from model_samples(raw_rows(folder, columns, alive), meta["interval_ns"], metrics)


def raw_rows(folder, columns, alive):
    with (folder / 'workload.csv').open() as data, (folder / 'workload-status.jsonl').open() as status:
        if next(csv.reader([data.readline()])) != ['timestamp_monotonic_ns', 'dt_s', *columns]:
            raise ValueError('Collector header mismatch')
        previous = 0
        deadline = time.monotonic() + 5
        while alive is None or alive():
            offsets = data.tell(), status.tell()
            line, detail = data.readline(), status.readline()
            if alive is None and not line and not detail:
                return
            if not line.endswith('\n') or not detail.endswith('\n'):
                if alive is None:
                    raise ValueError('Incomplete archived Collector record')
                data.seek(offsets[0])
                status.seek(offsets[1])
                if time.monotonic() > deadline:
                    raise RuntimeError('No complete sample for 5 s; check collector.log')
                time.sleep(0.05)
                continue
            stamp, dt, *values = next(csv.reader([line]))
            stamp, detail = int(stamp), json.loads(detail)
            if stamp != detail['timestamp_monotonic_ns'] or stamp <= previous:
                raise ValueError('Unpaired or unordered Collector records')
            previous = stamp
            yield Sample(stamp, float(dt), dict(zip(columns, map(number, values), strict=True)),
                         dict(zip(columns, detail['indicators'], strict=True)))
            deadline = time.monotonic() + 5


def score(predictor, current, samples, bounds):
    try:
        return infer(predictor, current, samples, bounds)
    except Exception as exc:
        return dict(predicted_policy=None, reason="prediction_error: " + str(exc))


# Consume observations continuously while keeping scoring and scheduler authority separate.
def decide_online(folder, predictor, switcher, alive, mode, start, *, shadows=()):
    if mode not in ("observe", "auto"):
        raise ValueError("Expected observe or auto")
    shadow_gates = [Gate(switcher.gate.config, initial=switcher.gate.initial) for _ in shadows]
    hits = changes = 0
    switcher.samples.clear()
    switcher.gate.reset()
    with (folder / "decisions.jsonl").open("x") as log:
        # Keep the recorded residence clock even when an automatic run starts on SCX.
        context = "observation.json" if mode == "observe" else "trajectory.json"
        write_json(folder / context, dict(
            mode=mode, start_ns=start, confirmed_ns=switcher.confirmed_ns, current=switcher.policy,
            initial=switcher.gate.initial, kernel=switcher.state, mapping=asdict(switcher.gate.config),
            environment=getattr(predictor, "environment", None), policy_id=getattr(predictor, "policy_id", None),
            models=[dict(name=m.model_name, task=m.schema.get("task")) for m in (predictor, *shadows)]))
        reset_before = False
        for sample in rows(folder, predictor, alive, shadows=shadows):
            before, old_state = switcher.policy, switcher.state.copy()
            since = max(start, switcher.confirmed_ns)
            now = time.monotonic_ns()
            if (not since < sample.timestamp_monotonic_ns <= now
                    or now - sample.timestamp_monotonic_ns > MAX_WINDOW_AGE_NS):
                switcher.samples.clear()
                switcher.gate.reset()
                reset_before = True
                for gate in shadow_gates:
                    gate.reset()
                continue
            switcher.samples.append(sample)
            switcher.controller.verify(switcher.state)
            args = before, switcher.samples, (since, now)
            started = time.monotonic_ns()
            primary = score(predictor, *args)
            primary_ms = (time.monotonic_ns() - started) / 1e6
            scores = []
            for model in shadows:
                started = time.monotonic_ns()
                result = score(model, *args)
                scores.append((result, (time.monotonic_ns() - started) / 1e6))
            # Compare at one instant. A slow last model must not give earlier
            # shadows a different freshness or residence decision.
            after_prediction = time.monotonic_ns()
            comparisons = []
            for model, gate, (result, elapsed) in zip(shadows, shadow_gates, scores, strict=True):
                status, other = gate.evaluate(result, before, since, after_prediction,
                                              confirmed_ns=switcher.confirmed_ns)
                comparisons.append(dict(model=model.model_name, action=status, inference_ms=elapsed, **other))
            action, pred = switcher.gate.evaluate(primary, before, since, after_prediction,
                                                  confirmed_ns=switcher.confirmed_ns)
            hits += int(action != "discard" and pred["predicted_policy"] is not None)
            if action == "ready":
                if mode == "observe":
                    action = "would_switch"
                elif alive():
                    action = switcher.apply(pred, expires_ns=pred["window_end_ns"] + MAX_WINDOW_AGE_NS)
                    changes += int(action == "switched")
                    switcher.gate.reset()
                else:
                    break
            finished = time.monotonic_ns()
            event = dict(sample_ns=sample.timestamp_monotonic_ns, decision_ns=now,
                         current=before, **pred, action=action, after=switcher.policy,
                         before_kernel=old_state, kernel=switcher.controller.snapshot(),
                         shadows=comparisons, inference_ms=primary_ms, evaluated_ns=after_prediction,
                         predict_ms=(after_prediction-now)/1e6,
                         apply_ms=(finished-after_prediction)/1e6 if action in ("switched", "fallback") else None)
            if action == "switched":
                event["confirmed_ns"] = switcher.confirmed_ns
                if isinstance(getattr(switcher, "first_observed_ns", None), int):
                    event.update(action_started_ns=switcher.action_started_ns,
                                 first_observed_ns=switcher.first_observed_ns)
            if reset_before:
                event["reset_before"] = True
                reset_before = False
            print(json.dumps(event, allow_nan=False), file=log, flush=True)
            print(before, "->", pred["predicted_policy"], action, pred.get("reason", ""), flush=True)
            if action in ("stale", "fallback", "invalid_prediction", "invalid_policy"):
                raise RuntimeError("Stopped after " + action + "; inspect decisions.jsonl")
    print("recommendations:", hits, "switches:", changes)
    if not hits:
        raise RuntimeError("No usable prediction in this phase; inspect decisions.jsonl")
