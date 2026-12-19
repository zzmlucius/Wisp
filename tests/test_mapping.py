"""Pure mapping tests. No scheduler, Collector or training dependencies."""
from dataclasses import replace
import math
import unittest

from Agent.Model.features import POLICIES
from Agent.Model.scoring import Outcome, ScoredWindow
from Agent.Model.Switcher.mapping import Gate, MappingConfig, select

NS = 10**9
DEFAULT, LAVD, BPF, RUSTY = POLICIES


def window(t, values, *, current=DEFAULT, kind="outcomes"):
    return ScoredWindow(current, (t-5)*NS, t*NS, kind,
                        {p: values.get(p) for p in POLICIES if p != current})


class MappingTests(unittest.TestCase):
    def test_configurable_confirmation_requires_distinct_fresh_windows(self):
        gate = Gate(MappingConfig(confirmations=3, alpha=1))
        def step(t, target=LAVD):
            event = window(t, {target: .9}, kind="pairwise")
            return gate.evaluate(event, DEFAULT, 0, t * NS)
        self.assertEqual(step(6)[0], "wait_confirmation")
        self.assertEqual(step(7)[1]["confirmation_count"], 2)
        self.assertEqual(step(8, BPF)[1]["confirmation_count"], 1)
        self.assertEqual(step(9, BPF)[1]["confirmation_count"], 2)
        self.assertEqual(step(9, BPF)[0], "discard")
        self.assertEqual(step(10, BPF)[1]["confirmation_count"], 1)
        self.assertEqual(step(12, BPF)[1]["confirmation_count"], 1)
        self.assertEqual(step(13, BPF)[0], "wait_confirmation")
        self.assertEqual(step(14, BPF)[0], "ready")

    def test_single_confirmation_still_obeys_residence(self):
        gate = Gate(MappingConfig(confirmations=1))
        self.assertEqual(gate.check(window(6, {LAVD: .9}, kind="pairwise"), DEFAULT, 0, 6*NS), "ready")
        event = window(12, {DEFAULT: .9}, current=LAVD, kind="pairwise")
        self.assertEqual(gate.check(event, LAVD, 7*NS, 12*NS), "cooldown")
        for value in (True, 1.5, 0, -1):
            with self.assertRaises(ValueError):
                MappingConfig(confirmations=value)

    def test_foreground_priority_and_conditional_progress(self):
        rescue = Outcome(.35, .04, .2, 7)
        progress = Outcome(.02, .01, .93, 8, math.log(1.2), 5)
        self.assertEqual(select(window(6, {LAVD: rescue, BPF: progress}))["predicted_policy"], LAVD)
        self.assertEqual(select(window(6, {BPF: progress}))["reason"], "background_gain")
        for bad in (replace(rescue, harm=.11), replace(rescue, support=2), replace(rescue, rescue=.14),
                    replace(progress, gain_support=1), replace(progress, both_pass=.5),
                    replace(progress, harm=.03), replace(progress, log_gain=math.log1p(.05))):
            self.assertEqual(select(window(6, {BPF: bad}))["predicted_policy"], DEFAULT)
        self.assertEqual(select(window(6, {BPF: rescue, RUSTY: rescue}))["reason"], "tied_best_score")

    def test_background_tolerance_preserves_risk_and_net_gain_guards(self):
        cfg = MappingConfig(back_front_tolerance=.02)
        progress = Outcome(0, .02, .85, 8, math.log1p(.1), 5)
        self.assertEqual(select(window(6, {BPF: progress}))["predicted_policy"], DEFAULT)
        self.assertEqual(select(window(6, {BPF: progress}), cfg)["predicted_policy"], BPF)
        for bad in (replace(progress, raw_harm=.11), replace(progress, both_pass=.79),
                    replace(progress, harm=.021), replace(progress, log_gain=math.log1p(.05))):
            self.assertEqual(select(window(6, {BPF: bad}), cfg)["predicted_policy"], DEFAULT)
        costly = replace(cfg, switch_costs={f"{DEFAULT}->{BPF}": dict(front_loss_s=.1, back_loss_s=0.)})
        self.assertEqual(select(window(6, {BPF: progress}), costly)["predicted_policy"], DEFAULT)
        with self.assertRaises(ValueError):
            MappingConfig(back_front_tolerance=.11)

    def test_pairwise_ewma_and_missing_candidate(self):
        gate = Gate()
        def step(t, score):
            w = window(t, {LAVD: score}, kind="pairwise")
            return gate.evaluate(w, DEFAULT, 0, t*NS)
        self.assertEqual(step(6, .1)[0], "unchanged")
        action, reply = step(7, 1.)
        self.assertEqual(action, "unchanged")
        self.assertAlmostEqual(reply["scores"][LAVD], .46)
        self.assertEqual(step(8, None)[0], "unchanged")
        self.assertEqual(step(9, .9)[0], "wait_second")
        self.assertEqual(step(10, .9)[0], "ready")
        self.assertEqual(step(10, 1.)[0], "discard")
        self.assertEqual(step(11, .9)[0], "wait_second")
        self.assertEqual(step(13, .1)[1]["scores"][LAVD], .1)

    def test_harm_veto_invalidity_and_epoch_break_confirmation(self):
        gate = Gate()
        good = Outcome(.6, 0., .3, 5)
        def step(t, value, since=0):
            return gate.check(window(t, {LAVD: value}), DEFAULT, since*NS, t*NS)
        self.assertEqual(step(6, good), "wait_second")
        self.assertEqual(step(7, replace(good, harm=.11, both_pass=.1)), "unchanged")
        self.assertEqual(step(8, good), "wait_second")
        self.assertEqual(step(9, replace(good, rescue=float("nan"))), "discard")
        self.assertEqual(step(10, good), "wait_second")
        self.assertEqual(step(11, good, since=6), "wait_second")
        self.assertEqual(step(12, good, since=6), "cooldown")
        self.assertEqual(step(13, None, since=6), "unchanged")
        self.assertEqual(step(14, good, since=6), "wait_second")

    def test_reverse_to_default_requires_fresh_evidence_after_residence(self):
        gate = Gate()
        def step(t, value):
            w = window(t, {DEFAULT: value}, current=LAVD, kind="pairwise")
            return gate.check(w, LAVD, 8*NS, t*NS)
        self.assertEqual(step(14, .9), "wait_second")
        self.assertEqual(step(15, .9), "cooldown")
        self.assertEqual(step(38, .1), "unchanged")
        self.assertEqual(step(42, .9), "wait_second")
        self.assertEqual(step(43, .9), "ready")

    def test_bad_settings_or_wrong_source_cannot_issue_a_switch(self):
        for kw in (dict(alpha=0), dict(residence_s=-1), dict(min_configs=True), dict(max_harm=float("nan"))):
            with self.assertRaises(ValueError):
                MappingConfig(**kw)
        w = window(6, {BPF: .9}, kind="pairwise")
        self.assertEqual(Gate().check(w, RUSTY, 0, 6*NS), "discard")

    def test_payoff_uses_directional_loss_and_the_expected_horizon(self):
        front = Outcome(.24, .04, .2, 8)
        gain = Outcome(.02, .01, .93, 8, math.log(1.12), 5)
        estimates = window(6, {LAVD: front, RUSTY: gain})
        cfg = MappingConfig(horizon_s=10, switch_costs={
            "default->scx_lavd": dict(front_loss_s=1., back_loss_s=0.),
            "default->scx_rusty": dict(front_loss_s=0., back_loss_s=.8),
        })
        hold = select(estimates, cfg)
        self.assertEqual(hold["predicted_policy"], DEFAULT)
        self.assertEqual(hold["gains"][DEFAULT], {"front": 0., "back": 0.})
        self.assertAlmostEqual(hold["gains"][LAVD]["front"], .10)
        self.assertAlmostEqual(hold["gains"][RUSTY]["back"], .04)
        self.assertEqual(select(estimates, replace(cfg, horizon_s=20))["predicted_policy"], LAVD)
        reverse = window(6, {DEFAULT: front}, current=LAVD)
        self.assertEqual(select(reverse, cfg)["predicted_policy"], LAVD)
        self.assertIsNone(select(reverse, cfg)["gains"][DEFAULT])
        self.assertEqual(select(window(6, {LAVD: .99}, kind="pairwise"), cfg)["predicted_policy"], DEFAULT)

    def test_invalid_payoff_parameters(self):
        for kw in (dict(horizon_s=0), dict(switch_costs={"bad": {}}),
                   dict(switch_costs={"default->scx_lavd": {"front_loss_s": -1, "back_loss_s": 0}})):
            with self.assertRaises(ValueError):
                MappingConfig(**kw)
