"""Collector stream consumer shared by the standalone Agent and integration demo."""
import csv
import json
import os
import time

from ..data.records import number
from ..features import Sample, read_json
from ..sampling import check_interval, model_samples
from .mapping import Gate, MAX_WINDOW_AGE_NS, infer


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
        while alive():
            offsets = data.tell(), status.tell()
            line, detail = data.readline(), status.readline()
            if not line.endswith('\n') or not detail.endswith('\n'):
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


def decide_online(folder, predictor, switcher, alive, mode, start, *, shadows=()):
    if mode not in ("observe", "auto"):
        raise ValueError("Expected observe or auto")
    shadow_gates = [Gate(switcher.gate.config, initial=switcher.gate.initial) for _ in shadows]
    hits = changes = 0
    switcher.samples.clear()
    switcher.gate.reset()
    with (folder / "decisions.jsonl").open("x") as log:
        for sample in rows(folder, predictor, alive, shadows=shadows):
            before, old_state = switcher.policy, switcher.state.copy()
            since = max(start, switcher.confirmed_ns)
            now = time.monotonic_ns()
            if (not since < sample.timestamp_monotonic_ns <= now
                    or now - sample.timestamp_monotonic_ns > MAX_WINDOW_AGE_NS):
                switcher.samples.clear()
                switcher.gate.reset()
                for gate in shadow_gates:
                    gate.reset()
                continue
            switcher.samples.append(sample)
            switcher.controller.verify(switcher.state)
            args = before, switcher.samples, (since, now)
            primary = score(predictor, *args)
            comparisons = []
            for model, gate in zip(shadows, shadow_gates, strict=True):
                result = score(model, *args)
                status, other = gate.evaluate(result, before, since, time.monotonic_ns(),
                                              confirmed_ns=switcher.confirmed_ns)
                comparisons.append(dict(model=model.model_name, action=status, **other))
            # Shadow inference and kernel verification can consume the freshness budget.
            after_prediction = time.monotonic_ns()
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
                         shadows=comparisons, predict_ms=(after_prediction-now)/1e6,
                         apply_ms=(finished-after_prediction)/1e6 if action in ("switched", "fallback") else None)
            print(json.dumps(event, allow_nan=False), file=log, flush=True)
            print(before, "->", pred["predicted_policy"], action, pred.get("reason", ""), flush=True)
            if action in ("stale", "fallback", "invalid_prediction", "invalid_policy"):
                raise RuntimeError("Stopped after " + action + "; inspect decisions.jsonl")
    print("recommendations:", hits, "switches:", changes)
    if not hits:
        raise RuntimeError("No usable prediction in this phase; inspect decisions.jsonl")
