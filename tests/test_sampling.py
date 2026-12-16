"""Model-rate adaptation for the standalone Agent, without privileged collection."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from Agent.main import check_model, collector_options
from Agent.Model.features import Sample, UnusableWindow, observation_contract, window_vector
from Agent.Model.sampling import SECOND, model_samples

SCHEMA = observation_contract(pressure_only=True)
METRICS = SCHEMA["metrics"]


def tick(ms, dt=.25, value=10):
    stamp = ms*10**6
    return Sample(stamp, dt, dict.fromkeys(METRICS, value),
                  dict.fromkeys(METRICS, ("ok", stamp-round(dt*SECOND), stamp)))


class SamplingTests(unittest.TestCase):
    def test_equal_five_second_windows_and_no_partial_tail(self):
        for period in (250, 500, 1000):
            samples = [tick(ms, period/1000) for ms in range(1000+period, 6001, period)]
            result = list(model_samples(samples, period*10**6, METRICS))
            self.assertEqual(len(result), 5)
            vector, span = window_vector("default", result, SCHEMA)
            self.assertEqual(vector[:3], [10, 10, 10])
            self.assertEqual(span, (SECOND, 6*SECOND))
            with self.assertRaises(UnusableWindow):
                window_vector("default", result, SCHEMA, bounds=(SECOND+1, 6*SECOND))
            self.assertEqual(len(list(model_samples(samples[:-1], period*10**6, METRICS))), 4)

    def test_rates_preserve_real_time_and_snapshot_uses_last_value(self):
        data = [tick(1400, .4, 0), tick(2000, .6, 40)]
        obs, = model_samples(data, SECOND//2, METRICS)
        self.assertAlmostEqual(obs.values["cpu_usage_mean"], 24.)
        self.assertAlmostEqual(obs.values["cpu_psi_some_pct"], 24.)
        self.assertEqual(obs.values["runnable_per_cpu"], 40.)
        self.assertEqual(obs.windows["cpu_usage_mean"], ("ok", SECOND, 2*SECOND))

    def test_missing_tick_and_bad_source_do_not_bridge(self):
        stream = [tick(ms) for ms in range(1250, 8001, 250) if ms != 3250]
        rows = list(model_samples(stream, SECOND//4, METRICS))
        self.assertEqual(rows[2].dt_s, 0.)
        with self.assertRaises(UnusableWindow):
            window_vector("default", rows, SCHEMA)
        bad = replace(tick(1250), values={"runnable_per_cpu": 0.})
        result, = model_samples([bad, tick(1500), tick(1750), tick(2000)], SECOND//4, METRICS)
        self.assertIsNone(result.values["cpu_psi_some_pct"])
        self.assertEqual(result.values["runnable_per_cpu"], 10)

    def test_pressure_only_collection_does_not_require_scheduler_probe(self):
        pressure = SimpleNamespace(schema=SCHEMA)
        full = SimpleNamespace(schema=observation_contract())
        check_model(pressure, 250)
        with self.assertRaises(ValueError):
            check_model(full, 500)
        with TemporaryDirectory() as path:
            build = Path(path)
            binary = build / "core/wisp-collector"
            binary.parent.mkdir()
            binary.touch(mode=0o700)
            self.assertEqual(collector_options(build, [pressure]), {"binary": str(binary)})
            with self.assertRaisesRegex(RuntimeError, "bpf"):
                collector_options(build, [pressure, full])

    def test_collector_stream_and_offline_replay_agree(self):
        import json
        from Agent.Model.data.records import observation, write_csv
        from Agent.Model.features import write_json
        from Agent.Model.Switcher.online import rows

        with TemporaryDirectory() as path:
            folder = Path(path)
            columns = [dict(name=name, **spec) for name, spec in METRICS.items()]
            write_json(folder / "workload-meta.json", dict(
                clock="CLOCK_MONOTONIC", interval_ns=SECOND//4, columns=columns,
                joint_process_window_ns={"start": SECOND, "end": 6*SECOND},
                collection=dict(status="complete")))
            ticks = [tick(ms) for ms in range(1250, 6001, 250)]
            data = [dict(timestamp_monotonic_ns=t.timestamp_monotonic_ns, dt_s=t.dt_s,
                         **t.values) for t in ticks]
            write_csv(folder / "workload.csv", list(data[0]), data)
            with (folder / "workload-status.jsonl").open("w") as log:
                for t in ticks:
                    print(json.dumps(dict(timestamp_monotonic_ns=t.timestamp_monotonic_ns,
                                          indicators=list(t.windows.values()))), file=log)
            it = iter(ticks)
            live = list(rows(folder, SimpleNamespace(schema=SCHEMA), lambda: next(it, None) is not None))
            offline, bounds = observation(folder, SCHEMA)
            self.assertEqual(len(live), 5)
            self.assertEqual(offline, live)
            self.assertEqual(window_vector("default", live, SCHEMA, bounds=bounds)[1], bounds)
