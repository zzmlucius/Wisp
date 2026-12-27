"""Offline checks for the Wisp development-only model comparison."""
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from Agent.Model.outcomes.dataset import Example
from Agent.Model.outcomes.replay import Trace
from Tests.development import boundary_study as study


class BoundaryTests(unittest.TestCase):
    def setUp(self):
        self.rows = [Example(f"{period}/{cfg}/{start}", cfg, start, [0], False, {}, period)
                     for period in ("01", "02") for cfg in ("a", "b", "c", "d")
                     for start in ("default", "scx_lavd")]

    def test_splits_never_share_pairs_or_holdout_configurations(self):
        for split in study.CHECKS:
            seen = []
            for fold, training, held in study.partitions(self.rows, split):
                seen.extend(r.run_id for r in held)
                self.assertFalse({r.run_id for r in training} & {r.run_id for r in held})
                if split == "period":
                    self.assertTrue(all(r.period != fold for r in training))
                    self.assertTrue(all(r.period == fold for r in held))
                else:
                    self.assertTrue(all(r.config_id != fold for r in training))
                    self.assertTrue(all(r.config_id == fold for r in held))
                if split == "forward":
                    self.assertEqual({r.period for r in training}, {"01"})
                    self.assertEqual({r.period for r in held}, {"02"})
            self.assertCountEqual(seen, [r.run_id for r in self.rows if split != "forward" or r.period == "02"])

    def test_one_training_representative_per_source_and_no_future_window(self):
        row = self.rows[0]
        traces = {row.run_id: Trace(0, [([2], (1, 2)), None, ([6], (3, 4)), ([100], (4, 5))])}
        result, = study.representatives(self.rows, traces)
        self.assertEqual(result.vector, [6])
        self.assertEqual(row.vector, [0])

    def test_no_blind_or_incomplete_development_run(self):
        folders = [Path("/example/queues/first"), Path("/example/queues/second")]
        with patch.object(study, "read_stage", return_value=("holdout", {1, 2}, {}, {})) as read:
            with self.assertRaisesRegex(ValueError, "boundary"):
                study.development(folders, [])
            read.assert_called_once_with(folders, allow_blind=False)
        with patch.object(study, "read_stage", return_value=("boundary", {1, 2}, {}, {})), \
                patch.object(study, "read_json", return_value={"status": "quality_stop"}):
            with self.assertRaisesRegex(ValueError, "boundary"):
                study.development(folders, [])

    def test_stable_scenario_needs_supported_holds_and_both_directions(self):
        rows = [dict(point=p, fold=b, current=c, target=target, before=c == target,
                     after=True, scored_windows=4, unsupported_windows=0)
                for p, target in (("x", "default"), ("y", "scx_lavd"))
                for b in (1, 2) for c in ("default", "scx_lavd")]
        self.assertEqual(study.scenario_pairs(rows), [dict(a="x", b="y", other="scx_lavd")])
        self.assertFalse(study.scenario_pairs(rows[:-1]))
        for update in (dict(unsupported_windows=4), dict(after=False), dict(target="default")):
            self.assertFalse(study.scenario_pairs(rows[:-1] + [dict(rows[-1], **update)]))

    def test_historical_overlap_is_rejected_before_window_scoring(self):
        obs = study.observation_contract(profile="pressure")
        env = dict(kernel="6.18.66-wisp618", cpus=list(range(14)), os_release="openEuler 24.03 (LTS-SP3)")
        predictor = SimpleNamespace(schema={"observation": obs}, environment=env, model_name="ref")
        ref = SimpleNamespace(predictor=predictor, interval_ms=1000, mapping=None, directory=Path("/example/model"))
        with patch.object(study, "read_stage", return_value=("boundary", {1, 2}, {"seen": {}}, {})), \
                patch.object(study, "read_json", side_effect=[{"status": "completed"},
                             {"training_config_ids": [], "archive_config_ids": ["seen"]}]), \
                patch.object(study, "audit_attempts", return_value=([], {})), \
                patch.object(study, "quality_issues", return_value=[]), \
                patch.object(study, "rebase_controls", return_value={"stable": True}), \
                patch.object(study, "observe_traces") as observe:
            with self.assertRaisesRegex(ValueError, "已见过"):
                study.development([Path("/example/queues/first")], [ref])
            observe.assert_not_called()
