'''Offline only. No collector, scheduler, sudo or trained model required.'''
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from Agent import main as agent
from Agent.Model.features import POLICIES, Sample, read_json, window_vector, write_json
from Agent.Model.scoring import Outcome, ScoredWindow
from Agent.Model.Switcher import online, online_demo, switcher
from Agent.Model.Switcher.observe_replay import compare
from Agent.Model.Switcher.shadow import phase_report, summarize
from Bench.Compile.compilebench_runner.interrupts import Interrupts
from mock_predictor import MockPredictor

NS = 10**9


def sample(predictor, second):
    metrics = predictor.schema['observation']['metrics']
    return Sample(second*NS, 1.0, dict.fromkeys(metrics, 0.0),
                  dict.fromkeys(metrics, ('ok', (second-1)*NS, second*NS)))


class Controller:
    active = False

    def __init__(self):
        self.changed = []
        self.state = dict(state='disabled', ops=None, enable_seq='7', switch_all='0')

    def initial(self):
        return self.state.copy()

    snapshot = initial

    def verify(self, state):
        if state != self.state:
            raise RuntimeError('unexpected external change')

    def stop(self):
        self.active = False
        self.state.update(state='disabled', ops=None, switch_all='0')

    def select(self, target, path):
        self.changed.append(target)
        if target != 'default':
            self.active = True
            self.state.update(state='enabled', ops=target[4:], switch_all='1',
                              enable_seq=str(int(self.state['enable_seq']) + 1))
        return self.initial()


class AgentTest(unittest.TestCase):
    def setUp(self):
        self.predictor = MockPredictor()
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)

    def test_window_must_follow_switch(self):
        p = self.predictor
        agent.check_model(p)
        data = [sample(p, s) for s in range(2, 7)]
        self.assertIsNone(p.predict_policy('default', data, bounds=(2*NS, 6*NS))['predicted_policy'])
        result = p.predict_policy('default', data, bounds=(NS, 6*NS))
        self.assertEqual(result['window_start_ns'], NS)
        self.assertEqual(result['predicted_policy'], 'scx_lavd')

    def test_automatic_mode_checks_training_kernel_and_cpus(self):
        self.predictor.environment = dict(kernel="6.18.66-wisp618", cpus=[0, 1])
        with patch.object(online.os, "uname", return_value=SimpleNamespace(release="6.18.66-wisp618")):
            online.check_environment(self.predictor, [0, 1], automatic=True)
            with self.assertRaises(ValueError):
                online.check_environment(self.predictor, [0], automatic=True)
        with patch.object(online.os, "uname", return_value=SimpleNamespace(release="unknown")):
            with self.assertRaises(ValueError):
                online.check_environment(self.predictor, [0, 1], automatic=True)
            with redirect_stdout(StringIO()):
                online.check_environment(self.predictor, [0, 1], automatic=False)

    def test_reject_cgroup_model(self):
        self.predictor.schema['observation']['metrics']['fg_cpu_cores_used'] = {}
        with self.assertRaisesRegex(ValueError, 'cgroups'):
            agent.check_model(self.predictor)

    def test_auto_requires_explicit_opt_in(self):
        with patch('sys.argv', ['agent', 'auto', '--seconds', '90', '--config', 'x']), \
                redirect_stderr(StringIO()), self.assertRaises(SystemExit) as caught:
            agent.main(mock=self.predictor)
        self.assertEqual(caught.exception.code, 2)

    def test_experiment_also_requires_switch_opt_in(self):
        for mode in ('auto', *self.predictor.targets[:-1]):
            with self.subTest(mode=mode), patch('sys.argv', ['online_demo', mode]), \
                    redirect_stderr(StringIO()) as output, self.assertRaises(SystemExit):
                online_demo.main()
            self.assertIn('--allow-switch', output.getvalue())

    def simulate(self, mode, *, stall_on_tick=None, bad_tick=None, shadows=()):
        controller = Controller()
        clock = SimpleNamespace(now=NS)
        clock.monotonic_ns = lambda: clock.now
        def stream(*args, **kwargs):
            for second in range(2, 105):
                clock.now = second * NS
                tick = sample(self.predictor, second)
                if second == bad_tick:
                    tick = Sample(tick.timestamp_monotonic_ns, tick.dt_s, {}, {})
                yield tick
        with patch.object(online, 'time', clock), patch.object(online, 'rows', stream), \
                patch.object(switcher, 'monotonic_ns', clock.monotonic_ns), redirect_stdout(StringIO()):
            verify = controller.verify

            def slow_verify(state):
                verify(state)
                if stall_on_tick is not None and clock.now == stall_on_tick * NS:
                    # On this tick, delay the second check, immediately before a switch.
                    if slow_verify.seen:
                        clock.now += 2 * NS
                    slow_verify.seen = True

            slow_verify.seen = False
            controller.verify = slow_verify
            sw = switcher.Switcher(controller, self.out / 'scheduler.log')
            agent.decide_online(self.out, self.predictor, sw, lambda: True, mode, NS, shadows=shadows)
        events = [json.loads(line) for line in (self.out / 'decisions.jsonl').read_text().splitlines()]
        return controller, events

    def test_shadow_never_reaches_controller(self):
        shadow = MockPredictor()
        self.predictor.index = len(self.predictor.targets)
        controller, events = self.simulate('auto', shadows=[shadow])
        self.assertFalse(controller.changed)
        self.assertIn('ready', [event['shadows'][0]['action'] for event in events])

    def test_fixed_scx_observation_compares_models_without_applying(self):
        controller = Controller()
        state = controller.select('scx_lavd', self.out / 'scheduler.log')
        shadow = MockPredictor()
        shadow.targets = ('scx_rusty',)
        clock = SimpleNamespace(now=NS)
        clock.monotonic_ns = lambda: clock.now

        def ticks(*args, **kwargs):
            for second in range(2, 36):
                clock.now = second * NS
                yield sample(self.predictor, second)

        with patch.object(online, 'time', clock), patch.object(online_demo, 'time', clock), \
                patch.object(online, 'rows', ticks), redirect_stdout(StringIO()):
            observer = online_demo.fixed_observer(controller, 'scx_lavd', state, online_demo.MappingConfig())
            self.assertFalse(hasattr(observer, 'apply'))
            online.decide_online(self.out, self.predictor, observer, lambda: True, 'observe', NS,
                                 shadows=[shadow])
        report = phase_report(self.out, [self.predictor, shadow], NS)
        self.assertEqual(controller.changed, ['scx_lavd'])
        self.assertEqual(report['current'], 'scx_lavd')
        first, other = report['models']
        self.assertEqual(first['first_target'], 'scx_bpfland')
        self.assertEqual(other['first_target'], 'scx_rusty')
        self.assertEqual(first['first_ready_s'], 30)
        self.assertEqual(other['first_ready_s'], 30)
        self.assertEqual(other['vs_primary'], dict(common=30, different_target=30, different_action=5))

    def test_scx_replay_uses_real_residence_clock_and_separate_shadow_state(self):
        class Scores(MockPredictor):
            def __init__(self, target):
                super().__init__()
                self.schema["task"] = "outcomes"
                self.target = target

            def score_actions(self, current, samples, bounds):
                _, (left, right) = window_vector(current, samples, self.schema["observation"], bounds=bounds)
                actions = dict.fromkeys(p for p in POLICIES if p != current)
                actions[self.target] = Outcome(.6, 0, .1, 5)
                return ScoredWindow(current, left, right, "outcomes", actions)

        model, other = Scores("default"), Scores("scx_rusty")
        ctl = Controller()
        state = ctl.select("scx_lavd", self.out / "scheduler.log")
        clock = SimpleNamespace(now=NS)
        clock.monotonic_ns = lambda: clock.now

        def ticks(*args, **kwargs):
            for t in range(12, 49):
                clock.now = t * NS
                yield sample(model, t)

        with patch.object(online, "time", clock), patch.object(online, "rows", ticks), redirect_stdout(StringIO()):
            observer = online.fixed_observer(ctl, "scx_lavd", state, online_demo.MappingConfig())
            online.decide_online(self.out, model, observer, lambda: True, "observe", 11*NS, shadows=[other])
        meta = read_json(self.out / "observation.json")
        events = [json.loads(s) for s in (self.out / "decisions.jsonl").read_text().splitlines()]
        primary, shadow = compare(meta, events)["models"]
        self.assertEqual(ctl.changed, ["scx_lavd"])
        self.assertEqual(primary["settings"]["baseline"]["first_ready_s"], 20)
        self.assertEqual(primary["settings"]["baseline"]["first_target"], "default")
        self.assertEqual(shadow["settings"]["baseline"]["first_target"], "scx_rusty")
        self.assertEqual(shadow["settings"]["residence_s=15"]["first_ready_s"], 6)
        self.assertEqual(shadow["settings"]["residence_s=45"]["first_ready_s"], 35)
        events[-1]["shadows"][0].pop("raw")
        with self.assertRaisesRegex(ValueError, "raw"):
            compare(meta, events)

    def test_slow_shadow_cannot_leave_other_models_with_fresh_decisions(self):
        clock = SimpleNamespace(now=NS)
        clock.monotonic_ns = lambda: clock.now
        earlier, slow = MockPredictor(), MockPredictor()
        original = slow.predict_policy

        def delay(*args, **kwargs):
            result = original(*args, **kwargs)
            if clock.now == 7*NS:
                clock.now += 2*NS
            return result

        def ticks(*args, **kwargs):
            for second in range(2, 8):
                clock.now = second*NS
                yield sample(self.predictor, second)

        with patch.object(online, 'time', clock), patch.object(online, 'rows', ticks), \
                patch.object(slow, 'predict_policy', delay), patch.object(online_demo, 'time', clock), \
                redirect_stdout(StringIO()):
            ctl = Controller()
            obs = online_demo.fixed_observer(ctl, 'default', ctl.initial(), online_demo.MappingConfig())
            online.decide_online(self.out, self.predictor, obs, lambda: True, 'observe', NS,
                                 shadows=[earlier, slow])
        event = json.loads((self.out / 'decisions.jsonl').read_text().splitlines()[-1])
        self.assertEqual([r['action'] for r in [event, *event['shadows']]], ['discard'] * 3)
        self.assertEqual(event['shadows'][1]['inference_ms'], 2000)

    def test_comparison_requires_same_window_and_constant_policy(self):
        _, events = self.simulate('observe', shadows=[MockPredictor()])
        names = [self.predictor.model_name] * 2
        baseline = summarize(events, names, NS)['models'][1]['vs_primary']
        self.assertEqual(baseline['different_action'], 0)
        events[-1]['shadows'][0]['window_start_ns'] += 1
        changed = summarize(events, names, NS)['models'][1]['vs_primary']
        self.assertEqual(changed['common'], baseline['common'] - 1)
        events[-1]['after'] = 'scx_rusty'
        with self.assertRaisesRegex(ValueError, 'fixed-policy'):
            summarize(events, names, NS)

    def test_fixed_experiment_shadow_cli(self):
        models = [MockPredictor(), MockPredictor()]
        cmd = ['online_demo', 'scx_rusty', '--model', 'first', '--shadow-model', 'second']
        with patch.object(online_demo.os, 'getuid', return_value=1000), \
                patch.object(online_demo.PolicyPredictor, 'load', side_effect=models), \
                patch.object(online_demo, 'live') as live, redirect_stdout(StringIO()):
            with patch('sys.argv', cmd), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                online_demo.main()
            live.assert_not_called()
            with patch('sys.argv', [*cmd, '--allow-switch']):
                online_demo.main()
            self.assertIs(live.call_args.args[1], models[0])
            self.assertEqual(live.call_args.kwargs['shadows'], models[1:])

    def test_observe_never_switches(self):
        controller, events = self.simulate('observe')
        self.assertIn('would_switch', [e['action'] for e in events])
        self.assertEqual(controller.changed, [])

    def test_bad_replies_break_consecutive_recommendations(self):
        valid = dict(predicted_policy='scx_lavd', window_start_ns=10*NS, window_end_ns=15*NS)
        for bad in (None, {}, [], {'predicted_policy': 'scx_lavd'},
                    dict(valid, window_start_ns=None), dict(valid, window_end_ns=15.0),
                    dict(valid, window_start_ns=True), dict(valid, predicted_policy='unknown'),
                    dict(valid, scores={'scx_lavd': float('nan')})):
            with self.subTest(bad=bad):
                gate = online_demo.Gate()
                self.assertEqual(gate.check(valid, 'default', 0, 15*NS), 'wait_second')
                self.assertEqual(gate.check(bad, 'default', 0, 15*NS), 'discard')
                later = dict(valid, window_end_ns=16*NS)
                self.assertEqual(gate.check(later, 'default', 0, 16*NS), 'wait_second')

    def test_bad_replies_during_active_policy_are_logged_and_recover(self):
        original = self.predictor.predict_policy
        broken = [None, {}, {'predicted_policy': 'scx_rusty'},
                  dict(predicted_policy='scx_rusty', window_start_ns=None, window_end_ns=20*NS)]

        def predict(current, samples, *, bounds):
            if current == 'scx_lavd' and broken:
                return broken.pop(0)
            return original(current, samples, bounds=bounds)

        with patch.object(self.predictor, 'predict_policy', predict):
            controller, events = self.simulate('auto')
        discarded = [e for e in events if e['action'] == 'discard']
        self.assertEqual(len(discarded), 4)
        for event in discarded:
            self.assertEqual(event['after'], 'scx_lavd')
            self.assertEqual(event['kernel'], event['before_kernel'])
            self.assertIsNone(event['predicted_policy'])
            self.assertIn('invalid_prediction:', event['reason'])
        self.assertEqual(controller.changed, list(self.predictor.targets))

    def test_log_fields_cannot_override_agent_state(self):
        original = self.predictor.predict_policy

        def predict(*args, **kwargs):
            return dict(original(*args, **kwargs), action='switched', kernel=object(),
                        scores={'scx_lavd': 0.8, 'scx_rusty': None})

        with patch.object(self.predictor, 'predict_policy', predict):
            controller, events = self.simulate('observe')
        self.assertFalse(controller.changed)
        self.assertNotIn('switched', [e['action'] for e in events])
        self.assertEqual(events[-1]['scores']['scx_lavd'], 0.8)

    def test_all_malformed_replies_are_not_counted_as_success(self):
        with patch.object(self.predictor, 'predict_policy', return_value={}), \
                self.assertRaisesRegex(RuntimeError, 'No usable prediction'):
            self.simulate('auto')
        records = (self.out / 'decisions.jsonl').read_text().splitlines()
        self.assertEqual(len(records), 103)
        self.assertTrue(all(json.loads(line)['action'] == 'discard' for line in records))

    def test_auto_cycle_and_fresh_windows(self):
        controller, events = self.simulate('auto')
        self.assertEqual(controller.changed, list(self.predictor.targets))
        period = NS
        for event in events:
            if event['action'] == 'switched':
                self.assertGreaterEqual(event['confirmed_ns'], event['evaluated_ns'])
                self.assertGreaterEqual(event['window_start_ns'], period)
                if period == NS:
                    self.assertEqual(event['decision_ns'], 7*NS)
                else:
                    self.assertGreaterEqual(event['decision_ns']-period, 30*NS)
                self.assertEqual(event['predicted_policy'], event['after'])
                period = event['decision_ns']
        self.assertEqual(events[-1]['action'], 'unchanged')
        self.assertEqual(controller.state['state'], 'disabled')

    def test_rechecks_expiration_after_kernel_verification(self):
        controller, events = self.simulate('auto', stall_on_tick=7)
        delayed = next(event for event in events if event['decision_ns'] == 7*NS)
        self.assertEqual(delayed['action'], 'expired')
        self.assertEqual(delayed['kernel'], delayed['before_kernel'])
        self.assertIn('scx_lavd', controller.changed)

    def test_unusable_latest_sample_does_not_replay_older_window(self):
        _, events = self.simulate('auto', bad_tick=8)
        result = next(event for event in events if event['sample_ns'] == 8*NS)
        self.assertEqual(result['action'], 'no_recommendation')
        self.assertIsNone(result['predicted_policy'])

    def test_collector_early_exit_stops_and_reports(self):
        col = Mock()
        job = Mock()
        job.poll.return_value = 2
        col.start.side_effect = lambda jobs, *args: jobs.append(job)
        col.stop.return_value = 0
        write_json(self.out / 'workload-meta.json', {'probes': {'scheduler': 'attached'}})
        def decide(folder, predictor, sw, alive, mode, start, **kwargs):
            alive()
        args = SimpleNamespace(mode='observe', seconds=20)
        with patch.object(agent, 'decide_online', decide), self.assertRaisesRegex(RuntimeError, 'early'):
            agent.monitor(args, self.predictor, self.out, None, col, Interrupts(), {})
        col.stop.assert_called_once_with(job)

    def test_interrupt_releases_collector(self):
        col, job = Mock(), Mock()
        col.start.side_effect = lambda jobs, *args: jobs.append(job)
        col.stop.return_value = 0
        write_json(self.out / 'workload-meta.json', {'probes': {'scheduler': 'attached'}})
        args = SimpleNamespace(mode='observe', seconds=20)
        with patch.object(agent, 'decide_online', side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            agent.monitor(args, self.predictor, self.out, None, col, Interrupts(), {})
        col.stop.assert_called_once_with(job)


if __name__ == '__main__':
    unittest.main()
