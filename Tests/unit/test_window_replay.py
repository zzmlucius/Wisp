from types import SimpleNamespace
import unittest

from Agent.Model.features import Sample, observation_contract
from Agent.Model.scoring import Outcome
from Agent.Switcher.mapping import MappingConfig, NS
from Tests.preload.window_replay import replay


class WindowReplayTests(unittest.TestCase):
    def setUp(self):
        obs = observation_contract(profile="pressure")
        def predict(current, vector):
            return dict(scx_lavd=Outcome(1, 0, 0, 3), scx_bpfland=None, scx_rusty=None)
        predictor = SimpleNamespace(schema={"observation": obs}, scores_for_vector=predict)
        self.policy = SimpleNamespace(predictor=predictor, mapping=MappingConfig())
        self.meta = dict(current="default", start_ns=NS, confirmed_ns=NS, initial=True)
        self.events = []
        self.samples = {}
        for sec in range(2, 8):
            t = sec * NS
            windows = {name: ("ok", t-NS, t) for name in obs["metrics"]}
            self.samples[t] = Sample(t, 1, dict.fromkeys(windows, 1), windows)
            self.events.append(dict(current="default", sample_ns=t, decision_ns=t, evaluated_ns=t,
                                    action="switched" if sec == 7 else "unchanged",
                                    confirmed_ns=t, after="scx_lavd" if sec == 7 else "default"))

    def test_shorter_history_records_first_proposal_only_and_keeps_original_contract(self):
        args = self.policy, self.meta, self.samples, self.events
        self.assertEqual(list(replay(*args, 5, 2, verify=True))[0][1]["at_ns"], 7*NS)
        alternate, = replay(*args, 2, 2)
        self.assertEqual(alternate[1], dict(at_ns=4*NS, target="scx_lavd"))
        self.assertEqual(self.policy.predictor.schema["observation"]["window"]["samples"], 5)

    def test_break_in_observations_resets_the_confirmation_and_baseline_must_match(self):
        self.events[2]["reset_before"] = True
        args = self.policy, self.meta, self.samples, self.events
        self.assertEqual(list(replay(*args, 2, 2))[0][1]["at_ns"], 6*NS)
        with self.assertRaisesRegex(ValueError, "无法复现"):
            list(replay(*args, 5, 2, verify=True))
