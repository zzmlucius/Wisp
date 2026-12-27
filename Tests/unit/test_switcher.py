import importlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from Agent.Switcher import switcher
from Tests.Bench.Compile.compilebench_runner.control import BatchScheduler
from Tests.Bench.Compile.compilebench_runner.interrupts import Interrupts
from Tests.Bench.Compile.compilebench_runner.policy import PolicyError


class Controller:
    def __init__(self):
        self.state = {'state': 'disabled', 'ops': None, 'enable_seq': '0', 'switch_all': '0'}
        self.active = False
        self.selections = []
        self.stops = 0
        self.fail_select = False

    def initial(self):
        return self.state.copy()

    def verify(self, expected):
        if self.state != expected:
            raise PolicyError('scheduler changed')

    def select(self, policy, logfile):
        self.selections.append(policy)
        if self.fail_select:
            self.active = True
            raise PolicyError('loading failed')
        self.active = policy != 'default'
        self.state = {
            'state': 'enabled' if self.active else 'disabled',
            'ops': policy.removeprefix('scx_') if self.active else None,
            'enable_seq': str(int(self.state['enable_seq']) + int(self.active)),
            'switch_all': str(int(self.active)),
        }
        return self.initial()

    def stop(self):
        self.stops += 1
        crashed = self.active and self.state['state'] == 'disabled'
        self.active = False
        self.state.update(state='disabled', ops=None, switch_all='0')
        return 'scheduler exited' if crashed else None


class SwitcherTests(unittest.TestCase):
    def setUp(self):
        self.now = 100
        self.clock = patch.object(switcher, 'monotonic_ns', side_effect=lambda: self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.logging = patch.object(switcher, 'LOG')
        self.logging.start()
        self.addCleanup(self.logging.stop)
        self.controller = Controller()
        self.switcher = switcher.Switcher(self.controller, '/tmp/switcher-test-unused.log')

    def prediction(self, policy):
        start = self.switcher.confirmed_ns
        self.now = max(self.now, start + 10)
        return {'predicted_policy': policy, 'window_start_ns': start, 'window_end_ns': self.now}

    def test_normal_switch_unchanged_and_no_recommendation(self):
        self.assertEqual(self.switcher.apply({'predicted_policy': None, 'reason': 'too few samples'}),
                         'no_recommendation')
        self.assertEqual(self.switcher.apply(self.prediction('default')), 'unchanged')
        self.switcher.samples.append(object())
        self.assertEqual(self.switcher.apply(self.prediction('scx_lavd')), 'switched')
        self.assertFalse(self.switcher.samples)
        self.assertEqual(self.switcher.apply(self.prediction('scx_lavd')), 'unchanged')
        self.assertEqual(self.switcher.apply(self.prediction('default')), 'switched')
        self.assertEqual(self.controller.stops, 1)

    def test_both_controller_import_paths_handle_external_change(self):
        compile_path = str(Path(sys.modules[BatchScheduler.__module__].__file__).resolve().parents[1])
        with patch.object(sys, 'path', [compile_path, *sys.path]):
            legacy = importlib.import_module('compilebench_runner.control')
            legacy_interrupts = importlib.import_module('compilebench_runner.interrupts')
        for controller_type, interrupts_type in ((BatchScheduler, Interrupts),
                                                 (legacy.BatchScheduler, legacy_interrupts.Interrupts)):
            with self.subTest(module=controller_type.__module__), tempfile.TemporaryDirectory() as temp:
                c = controller_type({}, temp, interrupts_type(), inhibit=False)
                original = self.controller.initial()
                c.snapshot = Mock(return_value=original)
                s = switcher.Switcher(c, Path(temp) / 'scheduler.log')
                c.snapshot.return_value = {'state': 'enabled', 'ops': 'foreign',
                                          'enable_seq': '1', 'switch_all': '1'}
                c.stop = Mock()
                self.assertEqual(s.decide(Mock()), 'stale')
                self.assertIsNone(s.confirmed_ns)
                c.stop.assert_not_called()

    def test_owned_scheduler_crash_recovers_and_next_decision_works(self):
        self.switcher.apply(self.prediction('scx_lavd'))
        self.controller.state.update(state='disabled', ops=None, switch_all='0')
        self.switcher.samples.append(object())
        self.now += 20
        predictor = Mock()
        predictor.predict_policy.return_value = {'predicted_policy': None, 'reason': 'new window needed'}
        self.assertEqual(self.switcher.decide(predictor), 'stale')
        predictor.predict_policy.assert_not_called()
        self.assertEqual(self.switcher.policy, 'default')
        self.assertIsNotNone(self.switcher.confirmed_ns)
        self.assertFalse(self.controller.active)
        self.assertEqual(self.controller.stops, 1)
        self.assertFalse(self.switcher.samples)
        self.now += 10
        self.assertEqual(self.switcher.decide(predictor), 'no_recommendation')
        self.assertEqual(self.switcher.apply(self.prediction('scx_bpfland')), 'switched')

    def test_external_cycle_back_to_default_resets_epoch(self):
        old = self.prediction('scx_lavd')
        self.controller.state['enable_seq'] = '2'
        self.assertEqual(self.switcher.apply(old), 'stale')
        self.assertEqual(self.controller.stops, 0)
        self.assertEqual(self.switcher.state['enable_seq'], '2')
        self.now += 10
        self.assertEqual(self.switcher.apply(old), 'stale')
        self.assertFalse(self.controller.selections)

    def test_recommendation_from_previous_policy_period_is_rejected(self):
        old = self.prediction('scx_rusty')
        self.now += 10
        self.switcher.apply(self.prediction('scx_lavd'))
        self.switcher.apply(self.prediction('default'))
        selections = list(self.controller.selections)
        self.assertEqual(self.switcher.apply(old), 'stale')
        self.assertEqual(self.controller.selections, selections)

    def test_invalid_and_future_windows_never_switch(self):
        cases = [None, {}, {'predicted_policy': 'scx_lavd'},
                 {'predicted_policy': 'scx_lavd', 'window_start_ns': True, 'window_end_ns': 110},
                 {'predicted_policy': 'scx_lavd', 'window_start_ns': 110, 'window_end_ns': 100}]
        for result in cases:
            with self.subTest(result=result):
                self.assertEqual(self.switcher.apply(result), 'invalid_prediction')
        self.assertEqual(self.switcher.apply({'predicted_policy': 'scx_lavd',
                         'window_start_ns': 100, 'window_end_ns': 200}), 'stale')
        self.assertFalse(self.controller.selections)
        self.assertEqual(self.switcher.apply({'predicted_policy': 'unknown'}), 'invalid_policy')

    def test_direct_decision_also_requires_two_fresh_windows(self):
        predictor = Mock()
        second = 10**9
        self.now += 5*second
        predictor.predict_policy.return_value = self.prediction("scx_lavd")
        self.assertEqual(self.switcher.decide(predictor), "wait_second")
        self.assertEqual(self.switcher.decide(predictor), "discard")
        self.assertFalse(self.controller.selections)
        for expected in ("wait_second", "switched"):
            self.now += second
            predictor.predict_policy.return_value = self.prediction("scx_lavd")
            self.assertEqual(self.switcher.decide(predictor), expected)
        self.assertEqual(self.controller.selections, ["scx_lavd"])

    def test_expiry_is_enforced_even_if_caller_omits_deadline(self):
        stale = self.prediction("scx_rusty")
        self.now += 2*10**9
        self.assertEqual(self.switcher.apply(stale), "expired")
        self.assertFalse(self.controller.selections)

    def test_kernel_change_during_prediction_discards_result(self):
        prediction = self.prediction('scx_rusty')
        def predict(*args, **kwargs):
            self.controller.state = {'state': 'enabled', 'ops': 'foreign',
                                     'enable_seq': '1', 'switch_all': '1'}
            return prediction
        self.assertEqual(self.switcher.decide(Mock(predict_policy=predict)), 'stale')
        self.assertFalse(self.controller.selections)
        self.assertEqual(self.controller.stops, 0)

    def test_failed_select_returns_confirmed_default(self):
        self.controller.fail_select = True
        self.assertEqual(self.switcher.apply(self.prediction('scx_lavd')), 'fallback')
        self.assertEqual(self.switcher.policy, 'default')
        self.assertIsNotNone(self.switcher.confirmed_ns)
        self.assertEqual(self.controller.stops, 1)
        self.assertFalse(self.controller.active)

    def test_recovery_failure_keeps_observation_invalid(self):
        self.switcher.apply(self.prediction('scx_lavd'))
        self.controller.state.update(state='disabled', ops=None, switch_all='0')
        self.controller.stop = Mock(side_effect=PolicyError('supervisor unavailable'))
        self.assertEqual(self.switcher.decide(Mock()), 'stale')
        self.assertIsNone(self.switcher.confirmed_ns)
        self.assertFalse(self.switcher.samples)

    def test_prediction_error_keeps_current_policy(self):
        predictor = Mock()
        predictor.predict_policy.side_effect = ValueError('bad model')
        self.assertEqual(self.switcher.decide(predictor), 'prediction_error')
        self.assertEqual(self.switcher.policy, 'default')
        self.assertFalse(self.controller.selections)


if __name__ == '__main__':
    unittest.main()
