"""Portable short/long pressure, calibration and live protocol regressions."""
from collections import Counter
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from Agent.Model.features import POLICIES, Sample, UnusableWindow, observation_contract
from Agent.Model.outcomes.dual_pressure import DualPressure, PressureHead, short_vector
from Agent.Model.outcomes.replay import runtime_action
from Agent.Model.scoring import Outcome
from Agent.Switcher.mapping import Gate, MappingConfig, NS, infer
from Tests.competition import contract, dashboard, live, plan, recovery, response
from Tests.development.dual_study import same_pair


class DualTests(unittest.TestCase):
    def setUp(self):
        self.obs = observation_contract(profile='pressure')
        self.schema = dict(version=1, task='outcomes', observation=self.obs)
        self.ticks = []
        for i in range(2, 8):
            values = dict(cpu_usage_mean=85, runnable_per_cpu=1, cpu_psi_some_pct=15)
            self.ticks.append(Sample(i*NS, 1, values, {k: ('ok', (i-1)*NS, i*NS) for k in values}))

    def predictor(self, rescue=1., harm=0.):
        def head(o):
            actions = dict.fromkeys(POLICIES[1:])
            actions['scx_lavd'] = o
            return SimpleNamespace(score_many=lambda *_: [actions])
        return DualPressure(head(Outcome(rescue, harm, 0, 3)), head(Outcome(1, 0, 0, 3)), self.schema, {})

    def test_short_rescue_confirmed_no_early_background_or_risk(self):
        for rescue, harm, seconds in [(1., 0, 3), (.49, 0, 6), (.8, .15, 6)]:
            pred = self.predictor(rescue, harm)
            decision = runtime_action(pred, MappingConfig(), 'default', (self.ticks, (NS, 7*NS)))
            self.assertEqual(decision['target'], 'scx_lavd')
            self.assertEqual(decision['first_ready_s'], seconds)
        self.assertEqual(self.obs['window']['samples'], 5)

    def test_missing_tail_epoch_and_gaps_are_rejected(self):
        for ticks, lower in [(self.ticks[:1], NS), (self.ticks, 6*NS), (self.ticks[::2], NS)]:
            with self.assertRaises(UnusableWindow):
                short_vector('default', ticks, self.obs, (lower, 7*NS))
        broken = self.ticks[:-1] + [replace(self.ticks[-1], windows={})]
        self.assertIsNone(infer(self.predictor(), 'default', broken, (NS, 7*NS))['predicted_policy'])

    def test_changing_head_restarts_ema_and_confirmation(self):
        first = self.predictor().score_actions('default', self.ticks[:2], bounds=(NS, 3*NS))
        gate = Gate()
        self.assertEqual(gate.check(first, 'default', NS, 3*NS), 'wait_second')
        long = replace(first, history_s=5, end_ns=4*NS)
        self.assertEqual(gate.check(long, 'default', NS, 4*NS), 'wait_second')
        self.assertEqual(gate.check(replace(long, end_ns=5*NS), 'default', NS, 5*NS), 'ready')

    def test_short_does_not_override_cost_or_residence(self):
        cfg = MappingConfig(switch_costs={'default->scx_lavd': dict(front_loss_s=28, back_loss_s=0)})
        result = runtime_action(self.predictor(), cfg, 'default', (self.ticks, (NS, 7*NS)))
        self.assertEqual(result['target'], 'default')
        gate = Gate(initial=False)
        for t, expected in [(3, 'wait_second'), (4, 'cooldown')]:
            score = self.predictor().score_actions('default', self.ticks[:t-1], bounds=(NS, t*NS))
            self.assertEqual(gate.check(score, 'default', NS, t*NS), expected)

    def test_jitter_relief_is_bounded_and_only_for_scx(self):
        head = PressureHead([], self.obs['feature_names'], 14)
        for mode in ('default', 'scx_lavd'):
            head.history[mode] = [([.9, .4, .1], {})]
            head.radius[mode] = .06
        for mode, value, psi, ok in [('default', .53, 10, False), ('scx_lavd', .53, 10, True),
                                     ('scx_lavd', .55, 10, False), ('scx_lavd', .53, 14, False)]:
            self.assertEqual(not head.outside(mode, [90, value, psi]), ok)

    def test_heads_require_matching_labels_and_rosters(self):
        history = {p: [dict(point=[.7, .8, .3], actions={
            q: asdict(Outcome(1, 0, 0, 1)) for q in POLICIES if q != p})] for p in POLICIES}
        payload = dict(short=deepcopy(history), long=history)
        meta = dict(view='main', features='pressure', environment=dict(cpus=[0]), training_config_ids=['a'])
        self.assertEqual(DualPressure.from_portable(payload, self.schema, meta).to_portable(), payload)
        payload['short']['default'][0]['actions']['scx_lavd']['rescue'] = 0
        with self.assertRaises(ValueError):
            DualPressure.from_portable(payload, self.schema, meta)

    def test_only_estimated_pair_fields_can_differ_by_roundoff(self):
        pair = dict(net_win=True, front_loss_s=10, back_loss_s_est=.7, net_events_est=100.)
        self.assertTrue(same_pair(pair, dict(pair, net_events_est=100.0000000001)))
        for change in (dict(front_loss_s=10.000000001), dict(net_win=1), dict(back_loss_s_est=.700001)):
            self.assertFalse(same_pair(pair, dict(pair, **change)))


class ProtocolTests(unittest.TestCase):
    def test_balanced_live_order_and_no_schedule_edits(self):
        points = [*plan.EXAMPLE_POINTS, contract.CONTROL]
        real = contract.schedule(points, 3)
        check = contract.schedule(points, 1)
        self.assertNotEqual(real['seed'], check['seed'])
        self.assertEqual(len(list(plan.trials(real))), 90)
        self.assertEqual(Counter(b['scenario'] for b in real['blocks']),
                         dict(A=3, B=3, C=3, ABA=3, BAB=3, ACA=3))
        for mode in plan.MODES:
            positions = Counter(b['order'].index(mode) for b in real['blocks'])
            self.assertEqual(sorted(positions.values()), [3, 3, 4, 4, 4])
        item = dict(version=1, scoring=contract.SCORING, points=points, schedules={'3': plan.identity(real)})
        item['id'] = plan.identity(item)
        self.assertEqual(contract.bind(item, 3)['blocks'], real['blocks'])
        item['points'][0] = '8/14/300'
        with self.assertRaises(ValueError):
            contract.bind(item, 3)

    def test_all_action_clocks_are_required_in_order(self):
        event = dict(current='default', action='switched', predicted_policy='scx_lavd', after='scx_lavd',
                     evaluated_ns=5, action_started_ns=6, first_observed_ns=7, confirmed_ns=12)
        self.assertEqual(response.changes([event], 1, require_clocks=True), [(5, 12, 'scx_lavd')])
        for bad in (None, 5, 13):
            with self.assertRaises(ValueError):
                response.changes([dict(event, first_observed_ns=bad)], 1, require_clocks=True)

    def test_no_backdating_or_filling_missing_outcomes(self):
        bins = [dict(end_s=5*i, passed=i > 1) for i in range(1, 5)]
        self.assertEqual(recovery.confirmed(bins), 15)
        self.assertEqual(recovery.confirmed(bins, after_s=6), 20)
        self.assertIsNone(recovery.confirmed(bins, after_s=11))
        rows = [dict(block=1, phase=1, mode=m, passed={'auto': True, 'default': False}.get(m))
                for m in plan.MODES]
        result = recovery.score_bounds(rows)
        self.assertEqual(result['default'], [100, 100])
        self.assertEqual(result['scx_lavd'], [0, 100])

    def test_late_foreground_keeps_native_failure_but_traces_can_be_verified(self):
        with TemporaryDirectory() as td:
            folder = Path(td)/'block-01/default'
            stage = folder/'phase-01'
            stage.mkdir(parents=True)
            sync = plan.read(contract.CONFIG)['synchronization']
            cfg = dict(rps=2, front=dict(worker_threads=1), back=dict(threads=1), case='mixed',
                       runtime_s=60, synchronization=sync, _front=dict(_native_json=False))
            child = dict(exec_monotonic_ns=NS, exec_monotonic_s=1., exit_code=0, reaped=True,
                         last_alive_ns=61*NS, exit_monotonic_s=61.1)
            execution = dict(status='completed', children=dict(front=dict(child, exit_monotonic_s=63.), back=child))
            plan.save(stage/'execution.json', execution)
            path = stage/'requests.csv'
            plan.save(stage/'launch.json', dict(commands=dict(front=['trace']),
                      front_environment=dict(WISP_REQUEST_TRACE=str(path))))
            path.write_text(''.join(f'{NS+i*NS//2},1000\n' for i in range(120)))
            (stage/'front.log').write_text(''.join(
                f'{name} Latencies percentiles (usec) runtime 60 (s) (120 total samples)\n 99.0th: 1000\n'
                for name in ('Request', 'Wakeup')) + 'average rps: 2.00\n')
            (stage/'back.log').write_text('events per second: 2\ntotal time: 60s\ntotal number of events: 120\n')
            phase = live.measure(stage, cfg, execution, 1)
            phase.update(evidence_sha256=recovery.evidence(stage))
            plan.save(stage/'metrics.json', phase)
            trial = dict(status='completed', restored=True, phases=[phase])
            settings = dict(contract.SCORING, probe_binary='trace')
            arm = recovery.measure(folder, trial, 1, settings, sync)
            self.assertTrue(phase['error'] and arm['late_exit'])
            self.assertEqual((arm['stable_s'], arm['pass_s']), (10, 55))
            rendered = dashboard.window_table(dict(arms={'default': arm}, actions=[]))
            self.assertIn('55 s *', rendered)
            path.write_text('')
            with self.assertRaises(ValueError):
                recovery.measure(folder, trial, 1, settings, sync)
