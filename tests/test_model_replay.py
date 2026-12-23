"""Reproduce observation and real-policy epochs offline using synthetic CPU measurements."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from Agent.Model.features import POLICIES, observation_contract, window_vector, write_json
from Agent.Model.scoring import Outcome, ScoredWindow
from Agent.Model.Switcher import model_replay, online, switcher
from Agent.Model.Switcher.mapping import NS
from test_online_agent import Controller


class Model:
    environment = dict(cpus=[0, 1], kernel="6.18.66-wisp618")
    schema = dict(task="outcomes", observation=observation_contract(profile="pressure"))

    def __init__(self, target):
        self.target = self.model_name = target

    def score_actions(self, current, data, bounds):
        v, (start, end) = window_vector(current, data, self.schema["observation"], bounds=bounds)
        target = self.target if current == "default" else "default"
        choices = dict.fromkeys(p for p in POLICIES if p != current)
        choices[target] = Outcome(.6, 0, v[0] / 100, 5)
        return ScoredWindow(current, start, end, "outcomes", choices)


class ReplayTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.primary, self.other = Model("scx_lavd"), Model("scx_rusty")

    def record(self, mode, step=NS, *, stale=False):
        root = self.root
        columns = [dict(name=k, **v) for k, v in self.primary.schema["observation"]["metrics"].items()]
        write_json(root / "workload-meta.json", dict(interval_ns=step, clock="CLOCK_MONOTONIC", columns=columns))
        with (root / "workload.csv").open("w") as data, (root / "workload-status.jsonl").open("w") as log:
            print("timestamp_monotonic_ns,dt_s," + ",".join(c["name"] for c in columns), file=data)
            for stamp in range(NS+step, 43*NS+step, step):
                print(f"{stamp},{step/NS},1,2,3", file=data)
                print(json.dumps(dict(timestamp_monotonic_ns=stamp, indicators=[["ok",stamp-step,stamp]]*3)), file=log)
        samples = list(online.rows(root, self.primary, None))
        clock = SimpleNamespace(now=NS)
        clock.monotonic_ns = lambda: clock.now

        def stream(*args, **kwargs):
            for sample in samples:
                t = sample.timestamp_monotonic_ns
                clock.now = max(clock.now, t + (2*NS if stale and t == 6*NS else 0))
                yield sample

        with (patch.object(online, "time", clock), patch.object(online, "rows", stream),
              patch.object(switcher, "monotonic_ns", clock.monotonic_ns), redirect_stdout(StringIO())):
            ctl = Controller()
            owner = switcher.Switcher(ctl, root / "log")
            online.decide_online(root, self.primary, owner, lambda: True, mode, NS)
        return ctl

    def test_compare_after_each_real_switch_and_preserve_residence(self):
        ctl = self.record("auto", NS//4)
        self.assertEqual(ctl.changed, ["scx_lavd", "default"])
        before = (self.root / "decisions.jsonl").read_bytes()
        out = model_replay.compare(self.root, self.primary, [self.other], overrides={"residence_s": 15})
        first, second, third = out["segments"]
        self.assertEqual([x["current"] for x in out["segments"]], ["default", "scx_lavd", "default"])
        self.assertTrue(first["comparisons"][1]["target_changed"])
        self.assertEqual(first["comparisons"][1]["first"]["target"], "scx_rusty")
        self.assertEqual(second["baseline"]["first"]["ready_s"], 30)
        self.assertEqual(second["comparisons"][0]["delay_delta_s"], -15)
        self.assertIsNone(third["baseline"]["first"])
        self.assertEqual(before, (self.root / "decisions.jsonl").read_bytes())

    def test_stale_ticks_and_distinct_confirmation(self):
        self.record("observe", NS//2, stale=True)
        report = model_replay.compare(self.root, self.primary, [self.other])
        part, = report["segments"]
        self.assertFalse(part["switched"])
        self.assertEqual(part["baseline"]["first"]["ready_s"], 11)
        log = self.root / "decisions.jsonl"
        events = [json.loads(row) for row in log.read_text().splitlines()]
        next(e for e in events if e.get("reset_before")).pop("reset_before")
        log.write_text("".join(json.dumps(e)+"\n" for e in events))
        with self.assertRaisesRegex(ValueError, "reset"):
            model_replay.compare(self.root, self.primary)

    def test_reject_modified_baseline_and_broken_tail(self):
        self.record("observe")
        data = self.root / "workload.csv"
        original = data.read_text()
        data.write_text(original.replace(",1,2,3", ",4,2,3"))
        with self.assertRaisesRegex(ValueError, "disagrees"):
            model_replay.compare(self.root, self.primary)
        data.write_text(original+"1,")
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            model_replay.compare(self.root, self.primary)
        data.write_text(original)
        self.other.environment = dict(cpus=[0], kernel="other")
        with self.assertRaisesRegex(ValueError, "environment"):
            model_replay.compare(self.root, self.primary, [self.other])

    def test_reject_different_policy_despite_matching_model_name(self):
        self.primary.policy_id = "original"
        self.record("observe")
        self.primary.policy_id = "different"
        with self.assertRaisesRegex(ValueError, "snapshot"):
            model_replay.compare(self.root, self.primary)
