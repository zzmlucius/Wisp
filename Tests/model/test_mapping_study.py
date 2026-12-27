"""Paired mapping comparisons on artificial, fixed-policy timelines."""
from math import log1p
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from Agent.Model.data.records import read_csv
from Agent.Model.features import POLICIES
from Agent.Model.outcomes.crosscheck import crosscheck
from Agent.Model.outcomes.dataset import Example
from Agent.Model.outcomes.mapping_study import MappingStudy, reciprocal_pairs
from Agent.Model.outcomes.replay import Trace, first_actions
from Agent.Model.outcomes.validation import decision
from Agent.Model.scoring import Outcome
from Agent.Switcher.mapping import MappingConfig, NS

DEFAULT, LAVD, BPF, RUSTY = POLICIES


class MappingStudyTests(unittest.TestCase):
    def replay(self, row, predictions, rates):
        windows = [([0], ((t-5)*NS, t*NS)) if p else None for t, p in enumerate(predictions, 6)]
        scores = [p for p in predictions if p]
        model = SimpleNamespace(score_with_reference=Mock(return_value=(scores, scores)), outside=None)
        study = MappingStudy(MappingConfig())
        traces = {row.run_id: Trace(NS, windows)}
        choices = list(first_actions(model, [row], traces, study.base, compare=study))
        model.score_with_reference.assert_called_once()
        baseline = [decision(row, "external", **choices[0])]
        with TemporaryDirectory() as output:
            report = study.export(Path(output), baseline, {row.run_id: rates}, {row.run_id: ("config", "batch", 1)})
            alternatives = read_csv(Path(output) / "mapping_study.csv")
        self.assertEqual(len(alternatives), 10)
        return report, {r["setting"]: r for r in alternatives}

    def test_comparison_continues_after_baseline_and_resets_at_gaps(self):
        row = Example("run", "config", DEFAULT, [0], False, {
            LAVD: Outcome(1, 0, 0, 1), BPF: Outcome(0, 0, 0, 1), RUSTY: Outcome(0, 0, 0, 1)
        }, "block-01")
        a = {LAVD: Outcome(.65, 0, .1, 4), BPF: None, RUSTY: None}
        b = {LAVD: None, BPF: None, RUSTY: Outcome(.8, 0, .1, 4)}
        report, changes = self.replay(row, [a, None, a, a, b, b, b], {LAVD: 100})
        self.assertEqual(changes["confirmations=1"]["baseline_target"], LAVD)
        self.assertEqual(float(changes["confirmations=1"]["baseline_ready_s"]), 8)
        self.assertEqual(float(changes["confirmations=1"]["first_ready_s"]), 5)
        self.assertEqual(changes["confirmations=3"]["target"], RUSTY)
        later = report["results"]["confirmations=3"][DEFAULT]["by_period"]["block-01"]
        self.assertEqual(later["lost"], 1)
        self.assertIsNone(later["median_delay_delta_s"])
        self.assertEqual(report["baseline"]["confirmations"], 2)

    def test_observed_opportunities_are_distinct_from_predicted_switches(self):
        gain = log1p(.1)
        row = Example("run", "config", DEFAULT, [0], True, {
            LAVD: Outcome(0, 0, 1, 1, gain, 1), BPF: Outcome(0, 0, 1, 1, gain, 1),
            RUSTY: Outcome(0, 1, 0, 1)
        }, "block-01")
        a = {LAVD: Outcome(0, .05, .9, 5, gain, 4), BPF: Outcome(0, 0, .9, 5, log1p(.04), 4),
             RUSTY: None}
        report, changes = self.replay(row, [a, a], {DEFAULT: 100, BPF: 110, LAVD: 110})
        self.assertEqual(report["observed_back_above_5pct"], dict(
            starts=1, directions=2, baseline_chosen=0,
            baseline_first_window_routes={"negative_front": 1, "small_gain": 1}))
        self.assertEqual(report["baseline_triggers"], {})
        self.assertEqual(changes["min_gain=0.03"]["target"], BPF)
        self.assertEqual(report["results"]["min_gain=0.03"]["triggers"], {"background_gain": 1})
        self.assertEqual(changes["back_front_tolerance=0.02"]["target"], DEFAULT)
        self.assertEqual(changes["back_front_tolerance=0.05"]["target"], LAVD)
        self.assertEqual(report["results"]["back_front_tolerance=0.05"]["chosen_back_above_5pct"], 1)

    def test_incomplete_measurement_is_neither_a_loss_nor_an_opportunity(self):
        row = Example("run", "config", DEFAULT, [0], True, {}, "block-01")
        a = {LAVD: Outcome(.65, 0, .1, 4), BPF: None, RUSTY: None}
        report, _ = self.replay(row, [a], {})
        earlier = report["results"]["confirmations=1"]
        self.assertEqual(earlier["missing_target"], 1)
        self.assertEqual(earlier[DEFAULT]["vs_baseline"]["pairs"], 0)
        self.assertEqual(report["observed_back_above_5pct"]["directions"], 0)

    def test_reciprocal_targets_must_share_an_actual_round(self):
        rows = [dict(run_id="one", current=DEFAULT, target=LAVD, complete=True),
                dict(run_id="two", current=LAVD, target=DEFAULT, complete=True)]
        keys = {"one": ("cfg", "batch", 1), "two": ("cfg", "batch", 2)}
        self.assertEqual(reciprocal_pairs(rows, keys), [])
        keys["two"] = keys["one"]
        self.assertEqual(reciprocal_pairs(rows, keys), [["one", "two"]])
        rows[1]["complete"] = False
        self.assertEqual(reciprocal_pairs(rows, keys), [])

    def test_requires_development_replay(self):
        with self.assertRaisesRegex(ValueError, "replay-archive"):
            crosscheck(None, None, None, mapping_study=True)
