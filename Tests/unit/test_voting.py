"""Exercise the actual voting gate without attaching a scheduler or using private data."""
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from Agent.Model.features import Sample, observation_contract
from Agent.Model.outcomes.dual_pressure import DualPressure
from Agent.Model.scoring import Outcome, ScoredWindow
from Agent.Switcher.mapping import MappingConfig, NS
from Agent.Switcher.voting import RULE, VoteGate, VotingSwitcher, settings
from Tests.preload import preload_report, preload_study
from Tests.preload.window_replay import replay


def actions(rescue=.8, *, harm=0, support=3):
    return dict(scx_lavd=Outcome(rescue, harm, 0, support) if rescue is not None else None,
                scx_bpfland=None, scx_rusty=None)


class VoteTests(unittest.TestCase):
    def setUp(self):
        obs = observation_contract(profile='pressure')
        self.samples = []
        for i in [2, 3]:
            values = dict(cpu_usage_mean=99, runnable_per_cpu=1.2, cpu_psi_some_pct=22)
            self.samples.append(Sample(i*NS, 1, values, {k: ('ok', (i-1)*NS, i*NS) for k in values}))
        self.head = Mock()
        self.head.score_many.return_value = [actions(), actions()]
        self.model = DualPressure(self.head, None, dict(observation=obs), {})
        self.window = ScoredWindow('default', NS, 3*NS, 'outcomes', actions(), history_s=2)
        self.mapping = MappingConfig(switch_costs={'default->scx_lavd': dict(front_loss_s=10, back_loss_s=0)})

    def gate(self, initial=True):
        return VoteGate(self.mapping, self.model, self.samples, initial=initial)

    def evaluate(self, gate, window=None, now=3*NS):
        return gate.evaluate(window or self.window, 'default', NS, now, confirmed_ns=NS)

    def test_recent_vote_weighs_more_and_one_vote_cannot_confirm(self):
        for old, new, expected in [(.55, .75, 'ready'), (.75, .55, 'wait_second'),
                                   (.5, .99, 'wait_second'), (.99, None, 'wait_second')]:
            with self.subTest(old=old, new=new):
                self.head.score_many.return_value = [actions(old), actions(new)]
                action, result = self.evaluate(self.gate())
                self.assertEqual(action, expected)
                self.assertEqual(result['decision_rule'], RULE)
                self.assertEqual(result['confirmation_count'], 1)
                self.assertEqual(result['vote']['accepted'], action == 'ready')
                if action == 'ready':
                    self.assertAlmostEqual(result['vote']['weighted_rescue'], .675)

    def test_vetoes_and_fallback_to_two_model_windows(self):
        for unsafe in (actions(.8, harm=.15), actions(.8, support=2), actions(None)):
            self.head.score_many.return_value = [unsafe, actions()]
            gate = self.gate()
            self.assertEqual(self.evaluate(gate)[0], 'wait_second')
            second = replace(self.window, start_ns=2*NS, end_ns=4*NS)
            action, result = self.evaluate(gate, second, 4*NS)
            self.assertEqual(action, 'ready')
            self.assertNotIn('vote', result)

    def test_residence_long_window_cost_and_invalid_data_cannot_be_bypassed(self):
        gate = self.gate(initial=False)
        self.assertEqual(self.evaluate(gate)[0], 'wait_second')
        second = replace(self.window, start_ns=2*NS, end_ns=4*NS)
        self.assertEqual(self.evaluate(gate, second, 4*NS)[0], 'cooldown')
        self.assertEqual(self.evaluate(self.gate(), replace(self.window, history_s=5))[0], 'wait_second')
        for outcome in (actions(.8, harm=.15), actions(.8, support=2), actions(.35), actions(None)):
            self.assertEqual(self.evaluate(self.gate(), replace(self.window, actions=outcome))[0], 'unchanged')
        self.assertEqual(self.evaluate(self.gate(), now=5*NS)[0], 'discard')
        self.samples[0] = replace(self.samples[0], windows={})
        self.assertEqual(self.evaluate(self.gate())[0], 'wait_second')
        self.head.score_many.assert_not_called()

    def test_duplicate_window_and_epoch_reset(self):
        controller = SimpleNamespace(initial=lambda: dict(state='disabled'))
        owner = VotingSwitcher(controller, None, mapping=self.mapping, predictor=self.model)
        owner.samples.extend(self.samples)
        self.assertEqual(self.evaluate(owner.gate)[0], 'ready')
        self.assertEqual(self.evaluate(owner.gate)[0], 'discard')
        owner._record('scx_lavd', dict(state='enabled'))
        self.assertIsInstance(owner.gate, VoteGate)
        self.assertFalse(owner.gate.initial)
        self.assertFalse(owner.samples)
        self.assertIsNone(owner.gate.pending)

    def test_replay_can_only_propose_after_two_new_ticks(self):
        self.head.score_many.side_effect = lambda policies, vectors: [actions() for _ in policies]
        policy = SimpleNamespace(predictor=self.model, mapping=self.mapping)
        meta = dict(current='default', start_ns=NS, confirmed_ns=NS, initial=True)
        samples = {s.timestamp_monotonic_ns: s for s in self.samples}
        events = [dict(current='default', sample_ns=t, decision_ns=t, evaluated_ns=t, action='unchanged')
                  for t in samples]
        args = policy, meta, samples, events, 5, 2
        self.assertFalse(list(replay(*args, runtime=True)))
        proposal, = replay(*args, runtime=True, vote=True)
        self.assertEqual(proposal[1]['at_ns'], 3*NS)
        events[-1]['reset_before'] = True
        self.assertFalse(list(replay(*args, runtime=True, vote=True)))


class VoteStudyTests(unittest.TestCase):
    def test_balanced_preloaded_comparison_and_unchanged_blind_workloads(self):
        base = dict(points=['14/4/650', '4/14/300', '4/8/300'])
        item = dict(base, decision=settings())
        jobs = list(preload_study.roster(preload_study.schedules(item, 'compare')))
        self.assertEqual(len(jobs), 36)
        self.assertEqual({mode for _, _, mode in jobs}, {'baseline', 'vote'})
        self.assertEqual(sum(m == 'vote' for _, _, m in jobs[::2]), 9)
        self.assertEqual(preload_study.schedules(item, 'blind'), preload_study.schedules(base, 'blind'))

    def test_report_uses_decision_time_and_counts_missing_or_unmatched_phases(self):
        rows = []
        for i in range(3):
            for mode in ('baseline', 'vote'):
                row = dict(block=i, phase=1, mode=mode, point='B', switches=0, back_events_s=1,
                           passed=None if i == 2 and mode == 'vote' else True, request_p99_us=20000)
                if i == 0:
                    row.update(switches=1, target='scx_lavd', hit=True, execute_s=.05,
                               decision_s=3 if mode == 'vote' else 4, fast_vote=mode == 'vote')
                rows.append(row)
        stats = preload_report.comparison(rows, vote=True)
        self.assertEqual((stats['b_planned'], stats['b_matched'], stats['b_fast']), (3, 1, 1))
        self.assertEqual(stats['whole']['paired'], 2)
        self.assertEqual(stats['b_saved_s'], 1)
        self.assertEqual(stats['switch_counts']['vote']['B'], 1)
        result = dict(evidence_complete=False, policy_id='demo', domains=dict(compare=dict(stats, costs={})))
        self.assertIn('原决策 4.000 s、投票 3.000 s', preload_report.render(result))
