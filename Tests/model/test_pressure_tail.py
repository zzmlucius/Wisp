"""Pressure-tail supervision, risk controls, and paired replay without live workloads."""
from dataclasses import replace
import unittest

from Agent.Model.features import POLICIES, observation_contract
from Agent.Model.outcomes.dataset import Example
from Agent.Model.outcomes.models import PressureLookup
from Agent.Model.outcomes.replay import Trace, first_actions
from Agent.Model.outcomes.validation import absolute_scores, decision, summary
from Agent.Model.scoring import Outcome, ScoredWindow
from Agent.Switcher.mapping import Gate, MappingConfig, NS, select

DEFAULT, LAVD, BPF, RUSTY = POLICIES
HIGH = [96., 1.3, 18., 1, 0, 0, 0]


def examples():
    rows = []
    for i in range(16):
        state = [80 + i, .5 + i / 20, i + 1, 1, 0, 0, 0]
        # LAVD rescues all four high-pressure configurations, Rusty three.
        labels = {p: Outcome(float(i >= threshold), 0., float(i < 12), 1)
                  for p, threshold in ((LAVD, 12), (RUSTY, 13), (BPF, 15))}
        rows.append(Example(str(i), str(i), DEFAULT, state, i < 12, labels))
    return rows


def build(rows):
    names = observation_contract(pressure_only=True)["feature_names"]
    model = PressureLookup(rows, names, 14)
    model.fit_pressure_tail(rows)
    return model


class PressureTailTests(unittest.TestCase):
    def test_saturated_cpu_roundoff_only_affects_the_support_check(self):
        rows = examples()
        rows[-1].vector[0] = 99.99999999999999
        model = build(rows)
        x = [100.00000000000001, *rows[-1].vector[1:]]
        self.assertEqual(model.outside(DEFAULT, x), [])
        self.assertEqual(x[0], 100.00000000000001)
        self.assertEqual(model.ranges[DEFAULT][0][1], 99.99999999999999)
        self.assertEqual(model.outside(DEFAULT, [100.000001, *x[1:]]), ["cpu_usage_mean"])
        self.assertEqual(model.outside(DEFAULT, [x[0], 2., 80., *x[3:]]),
                         ["runnable_per_cpu", "cpu_psi_some_pct"])
        self.assertEqual(build(examples()).outside(DEFAULT, x), ["cpu_usage_mean"])
        self.assertEqual(model.outside(DEFAULT, [float("nan"), *x[1:]]), ["cpu_usage_mean"])

    def test_absolute_errors_compare_same_pairs_with_equal_configuration_weight(self):
        first = dict(config_id="a", hold_score=.25, hold_passed=False,
                     candidate_score=.75, candidate_passed=True)
        second = dict(first, config_id="b", hold_passed=True, candidate_passed=False)
        result = absolute_scores([first, first, second, dict(first, candidate_score=None)])
        self.assertEqual(result["pairs"], 3)
        self.assertEqual(result["hold"]["bias"], -.25)
        self.assertEqual(result["candidate"]["bias"], .25)
        self.assertEqual(result["candidate"]["brier"], (.25**2 + .75**2) / 2)

    def test_strict_by_default_and_in_range_unchanged(self):
        rows = examples()
        names = observation_contract(pressure_only=True)["feature_names"]
        model = PressureLookup(rows, names, 14)
        policies = [DEFAULT, DEFAULT]
        vectors = [rows[-1].vector, HIGH]
        original, rejected = model.score_many(policies, vectors)
        self.assertFalse(any(rejected.values()))
        model.fit_pressure_tail(rows)
        regular, tail = model.score_many(policies, vectors)
        self.assertEqual(original, regular)
        self.assertEqual(model.pressure_tails[DEFAULT].psi_cut, 13.)
        self.assertIsNone(tail[BPF])
        self.assertEqual(tail[LAVD].source, "pressure_tail")
        self.assertAlmostEqual(tail[LAVD].hold_score, tail[RUSTY].hold_score)
        self.assertAlmostEqual(tail[LAVD].front_gain, 4 / 6)
        self.assertAlmostEqual(tail[LAVD].front_floor, 3 / 5)
        self.assertIsNone(tail[LAVD].log_gain)
        self.assertEqual(tail[LAVD].support, 4)

    def test_vetoes_isolated_spikes_and_unphysical_or_distant_inputs(self):
        model = build(examples())
        for values in ((99, 1.15, 15), (90, 1.3, 18), (96, .7, 18), (96, 5, 18),
                       (96, 1.3, 111), (101, 1.3, 18), (96, 1.3, float("nan"))):
            with self.subTest(values=values):
                pred, = model.score_many([DEFAULT], [[*values, *HIGH[3:]]])
                self.assertFalse(any(pred.values()))
        pred, = model.score_many([LAVD], [HIGH])
        self.assertFalse(any(pred.values()))

    def test_repeated_configurations_do_not_create_support_and_missing_does_not_hide_harm(self):
        rows = examples()
        duplicate = replace(rows[-1], run_id="repeat")
        model = build(rows + [duplicate]*8)
        self.assertEqual(build(rows).pressure_tails, model.pressure_tails)
        # A partial round supplies no positive votes but an observed harm vetoes LAVD.
        partial = replace(duplicate, passed=True, targets={LAVD: Outcome(0., 1., 0., 1)})
        pred, = build(rows + [partial]).score_many([DEFAULT], [HIGH])
        self.assertIsNone(pred[LAVD])
        self.assertEqual(pred[RUSTY].support, 4)
        self.assertIsNone(pred[BPF])
        missing = [replace(r, targets={} if r.passed else r.targets) for r in rows]
        self.assertFalse(build(missing).pressure_tails)

    def test_mapping_uses_floor_costs_and_distinct_confirmation_sources(self):
        actions, = build(examples()).score_many([DEFAULT], [HIGH])
        window = ScoredWindow(DEFAULT, NS, 6*NS, "outcomes", actions)
        cfg = MappingConfig(horizon_s=10, switch_costs={
            f"{DEFAULT}->{LAVD}": dict(front_loss_s=5, back_loss_s=0)})
        reply = select(window, cfg)
        self.assertAlmostEqual(reply["gains"][LAVD]["front"], .10)
        self.assertEqual(reply["predicted_policy"], DEFAULT)
        gate = Gate()
        regular = replace(window, actions={LAVD: Outcome(.8, 0., 0., 4), BPF: None, RUSTY: None})
        self.assertEqual(gate.check(regular, DEFAULT, 0, 6*NS), "wait_second")
        status, reply = gate.evaluate(replace(window, end_ns=7*NS), DEFAULT, 0, 7*NS)
        self.assertEqual(status, "wait_second")
        self.assertEqual(reply["estimate_source"], "pressure_tail")
        self.assertEqual(reply["raw"], reply["filtered"])
        self.assertEqual(gate.check(replace(window, end_ns=8*NS), DEFAULT, 0, 8*NS), "ready")
        for invalid in (replace(actions[LAVD], front_floor=.99),
                        replace(actions[LAVD], log_gain=.1, gain_support=3), regular.actions[LAVD]):
            with self.assertRaises(ValueError):
                select(replace(window, actions={**actions, LAVD: invalid}))

    def test_strict_replay_can_recover_on_later_windows(self):
        rows = examples()
        model = build(rows)
        row = rows[-1]
        vectors = [HIGH, HIGH, row.vector, row.vector]
        trace = Trace(NS, [(x, (i*NS, (i+5)*NS)) for i, x in enumerate(vectors, 1)])
        result, = first_actions(model, [row], {row.run_id: trace}, MappingConfig())
        self.assertEqual(result["target"], LAVD)
        self.assertEqual(result["first_ready_s"], 6)
        self.assertEqual(result["strict_target"], LAVD)
        self.assertEqual(result["strict_ready_s"], 8)
        partial = replace(row, targets={RUSTY: row.targets[RUSTY]})
        report = summary([decision(row, 1, **result),
                          decision(partial, 1, **{**result, "strict_target": DEFAULT})])
        paired = report[DEFAULT]["vs_strict"]
        self.assertEqual(paired["tail_switches"], 1)
        self.assertEqual(paired["rescued"], 0)
        self.assertEqual(paired["incomplete"]["unknown"], 1)
