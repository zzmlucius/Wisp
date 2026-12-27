"""Fold isolation, calibration math and mapping safety on synthetic outcomes."""
from dataclasses import replace
from unittest import TestCase

from Agent.Model.features import POLICIES
from Agent.Model.outcomes.calibration import (Correction, fit_calibration, fit_correction, inner_splits,
                                    period_moments, temporal_check)
from Agent.Model.outcomes.dataset import Example
from Agent.Model.scoring import Outcome, ScoredWindow
from Agent.Switcher.mapping import Gate, NS, select


DEFAULT, LAVD, BPF, RUSTY = POLICIES
EARLY, LATE = "20261201T000000", "20261202T000000"
FAIL = Outcome(0., 0., 0., 1)
PASS = Outcome(0., 0., 1., 1)


def examples(label, period):
    return [Example(f"{period}/{i}", str(i), DEFAULT, [i], bool(label.hold_score),
                    {LAVD: label}, period) for i in range(6)]


class Overconfident:
    def __init__(self, train):
        self.trained_on = {r.config_id for r in train}

    def score_with_reference(self, policies, vectors):
        if self.trained_on.intersection(str(x[0]) for x in vectors):
            raise AssertionError("Training configuration reused for calibration")
        # A previous calibration must not influence fitting a new one.
        return [{LAVD: FAIL} for _ in policies], [{LAVD: PASS} for _ in policies]


class CalibrationTests(TestCase):
    def test_purge_configuration_and_period_before_fitting(self):
        rows = examples(FAIL, EARLY) + examples(PASS, LATE)
        seen = []
        for train, held in inner_splits(rows):
            for key in ("config_id", "period"):
                self.assertTrue({getattr(r, key) for r in train}.isdisjoint(getattr(r, key) for r in held))
            seen.extend(r.run_id for r in held)
        self.assertCountEqual(seen, [r.run_id for r in rows])
        correction = fit_calibration(rows, Overconfident)
        self.assertEqual(correction.folds, 6)
        self.assertEqual(correction.sources["model"].configs, 6)
        self.assertEqual(correction.sources["model"].periods, 2)
        self.assertEqual(correction.sources["pressure_tail"].pairs, 0)
        # Lowering PASS helps the early group but hurts the later group.
        self.assertLess(correction.proposed["model"].slope, 1)
        self.assertEqual(correction.sources["model"].slope, 1)
        self.assertEqual(correction.selection["model"], "training_brier_regression")
        one = fit_calibration(rows[:6], Overconfident)
        self.assertEqual(one.folds, 3)
        self.assertEqual(one.training_periods, 1)
        self.assertEqual(one.selection["model"], "accepted")
        self.assertLess(one.sources["model"].slope, 1)
        self.assertEqual(one.selection["pressure_tail"], "insufficient_configurations")

    def test_low_support_and_replication_do_not_overweight_one_configuration(self):
        data = {"a": {EARLY: [(PASS, FAIL)], LATE: [(PASS, PASS)]},
                "b": {EARLY: [(PASS, FAIL)]}}
        self.assertIs(fit_correction(data).apply(PASS), PASS)
        data["c"] = {EARLY: [(PASS, FAIL)]}
        before = fit_correction(data)
        self.assertAlmostEqual(before.slope, 1/3.5)
        data["a"][EARLY] *= 100
        after = fit_correction(data)
        self.assertAlmostEqual(before.slope, after.slope)
        self.assertAlmostEqual(before.offset, after.offset)
        self.assertAlmostEqual(period_moments(data)[EARLY + "/hold_score"].loss(after), after.slope**2)

    def test_joint_probabilities_and_conservative_floor(self):
        c = Correction(8, 24, 2, slope=.5, offset=.15)
        for raw in (Outcome(.4, .05, .2, 8, .2, 6),
                    Outcome(.2, .03, .22, 8, source="pressure_tail", front_floor=.1)):
            adjusted = c.apply(raw)
            self.assertAlmostEqual(adjusted.hold_score, .275)
            self.assertAlmostEqual(adjusted.candidate_score, .5*raw.candidate_score + .15)
            self.assertAlmostEqual(adjusted.front_gain, .5*raw.front_gain)
            self.assertLessEqual(adjusted.rescue + adjusted.harm + adjusted.both_pass, 1.)
            self.assertEqual(adjusted.log_gain, raw.log_gain)
        self.assertAlmostEqual(adjusted.front_floor, .05)
        with self.assertRaises(ValueError):
            Correction(8, 24, 2, .9, .2)

    def test_calibration_cannot_bypass_harm_veto(self):
        adjusted = Correction(6, 24, 2, .5).apply(Outcome(.65, .15, .1, 6))
        window = ScoredWindow(DEFAULT, NS, 6*NS, "outcomes", {LAVD: adjusted, BPF: None, RUSTY: None})
        self.assertLess(adjusted.harm, .1)
        self.assertGreater(adjusted.front_gain, .1)
        self.assertEqual(select(window)["predicted_policy"], DEFAULT)
        self.assertEqual(Gate().check(window, DEFAULT, 0, 6*NS), "unchanged")

    def test_transfer_checks_all_reference_periods_and_never_uses_later_labels(self):
        reference = fit_calibration(examples(PASS, EARLY) + examples(PASS, LATE), Overconfident)
        past = examples(FAIL, EARLY)
        future = [replace(examples(PASS, LATE)[0], config_id="0")]
        proposal, held, stats = temporal_check(Overconfident([]), past + future, LATE)
        self.assertEqual(held, future)
        self.assertEqual(stats["purged_windows"], 1)
        self.assertEqual(proposal.sources["model"].configs, 5)
        changed, _, _ = temporal_check(Overconfident([]), past + examples(FAIL, LATE)[:1], LATE)
        self.assertEqual(proposal, changed)
        selected = reference.checked(proposal)
        self.assertEqual(selected.sources, reference.sources)
        self.assertEqual(selected.selection["model"], "training_brier_regression")
        self.assertEqual(selected.selection["pressure_tail"], "insufficient_configurations")
        self.assertEqual(proposal.checked(proposal).selection["model"], "accepted")
        with self.assertRaisesRegex(ValueError, "disjoint"):
            temporal_check(Overconfident([]), past + examples(PASS, LATE), LATE)
