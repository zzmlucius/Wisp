"""Exercise the VM adapter without any privileges, workload or model artifact."""
from contextlib import ExitStack, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from Tests.competition import live, plan, report, response
from Tests.competition.__main__ import main
from Tests.competition.test_portable import PortableTests


DISABLED = dict(state='disabled', ops=None, switch_all='0', enable_seq='1')


def fake_phases(folder, configs, owner, interrupts, rows):
    for i, cfg in enumerate(configs, 1):
        stage = folder / f'phase-{i:02}'
        stage.mkdir()
        child = dict(exec_monotonic_ns=i*100*response.NS, last_alive_ns=(i*100+60)*response.NS)
        plan.save(stage / 'execution.json', dict(status='completed', children=dict(front=child, back=child)))
        yield True
        rows.append(dict(phase=i, target_rps=cfg['rps'], actual_rps=cfg['rps'], back_threads=cfg.get('back', {}).get('threads'),
                         front_workers=cfg.get('front', {}).get('worker_threads'),
                         request_p99_us=20000, back_events_s=1000, error=''))


class AdapterTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory()))
        self.schedule = plan.build('full', 1, 123)
        self.schedule.update(source='rehearsal', latency_limit_us=30000, rps_tolerance=.02,
                             kernel='6.18.66-wisp618', cpus=list(range(4)), model='mock')
        plan.save(self.root / 'plan.json', self.schedule)
        self.reader = stack.enter_context(patch.object(live, 'Scheduler')).return_value
        self.reader.initial.return_value = DISABLED
        self.batch = stack.enter_context(patch.object(live, 'BatchScheduler')).return_value
        self.batch.initial.return_value = DISABLED
        self.batch.stop.return_value = None
        stack.enter_context(patch.object(live, 'scheduler_specs', return_value={}))
        stack.enter_context(patch.object(live, 'phases', fake_phases))
        stack.enter_context(patch.object(live.time, 'sleep'))
        self.monitor = stack.enter_context(patch.object(live.agent, 'monitor'))

    def run_trial(self, block, mode):
        configs = [dict(rps=r, scheduler_timeout_s=30, scheduler_settle_s=5, cpus=[0, 1, 2, 3])
                   for r in block['rates']]
        live.trial(self.schedule, block, mode, self.root, configs, None,
                   live.MappingConfig(), {}, Mock())

    def test_only_auto_runs_agent_once_per_trajectory(self):
        self.schedule['sample_interval_ms'] = 250
        plan.save(self.root / 'plan.json', self.schedule)
        def monitor(args, predictor, folder, switcher, collector, interrupts, cfg, *, keep_running):
            self.assertEqual(cfg['sample_interval_s'], .25)
            events = []
            while keep_running():
                events.append(json.dumps(dict(action='switched', predicted_policy='default')))
            self.assertEqual(len(events), 3)
            (folder / 'decisions.jsonl').write_text('\n'.join(events))

        self.monitor.side_effect = monitor
        for block, mode in plan.trials(self.schedule):
            self.run_trial(block, mode)
        self.assertEqual(self.monitor.call_count, 2)
        self.assertEqual(self.batch.select.call_count, 6)
        self.assertEqual(self.batch.close.call_count, 8)
        with redirect_stdout(StringIO()):
            summary = report.generate(self.root)
        self.assertEqual((summary['common'], summary['switches']), (6, 6))
        self.assertIn('虚拟机联调', (self.root / 'report.md').read_text(encoding='utf-8'))

    def test_interrupt_still_closes_and_preserves_failure(self):
        block = self.schedule['blocks'][0]
        self.monitor.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.run_trial(block, 'auto')
        self.batch.close.assert_called_once()
        record = plan.read(plan.directory(self.root, block, 'auto') / 'result.json')
        self.assertTrue(record['restored'])
        self.assertEqual(record['status'], 'failed')
        self.assertEqual(record['error'], 'KeyboardInterrupt')

    def test_unrestored_trial_fails(self):
        block = self.schedule['blocks'][0]
        self.reader.initial.side_effect = [DISABLED, dict(DISABLED, state='enabled')]
        with self.assertRaisesRegex(RuntimeError, '默认调度器'):
            self.run_trial(block, 'default')
        record = plan.read(plan.directory(self.root, block, 'default') / 'result.json')
        self.assertFalse(record['restored'])
        self.assertEqual(record['status'], 'failed')

    def test_refuse_external_scheduler(self):
        self.reader.initial.return_value = dict(DISABLED, state='enabled')
        with self.assertRaises(RuntimeError):
            self.run_trial(self.schedule['blocks'][0], 'scx_lavd')
        self.batch.open.assert_not_called()
        self.batch.stop.assert_not_called()

    def test_mock_cli_uses_local_vcpu_count_and_no_model(self):
        output = self.mock_cli('smoke', 4)
        self.assertEqual(plan.read(output / 'plan.json')['cpus'], list(range(4)))
        summary = plan.read(output / 'report.json')
        self.assertEqual((summary['source'], summary['common'], summary['switches']), ('rehearsal', 1, 1))

    def test_return_runs_each_thread_setting_across_all_five_modes(self):
        output = self.mock_cli('return', 14)
        schedule, rows, _ = report.load(output)
        for b in schedule['blocks']:
            for mode in plan.MODES:
                self.assertEqual([r['back_threads'] for r in rows if r['block'] == b['id'] and r['mode'] == mode],
                                 b['back_threads'])
        summary = plan.read(output / 'report.json')['response']
        self.assertEqual((summary['usable'], summary['first_s'], summary['no_advantage']), (6, 12, 4))
        self.assertEqual(summary['errors'], [])

    def test_snapshot_identity_settings_and_interval_reach_the_competition(self):
        from Agent.Model.features import observation_contract
        from Agent.Model.policy import RuntimePolicy
        predictor = SimpleNamespace(model_name='fixture', schema=dict(
            task='outcomes', observation=observation_contract(profile='pressure')))
        policy = RuntimePolicy(predictor, live.MappingConfig(confirmations=3), 250,
                               self.root / 'snapshot/model', 'snapshot-id')
        output = self.mock_cli('smoke', 14, policy=policy)
        saved = plan.read(output / 'plan.json')
        self.assertEqual(saved['mapping']['confirmations'], 3)
        self.assertEqual(saved['sample_interval_ms'], 250)
        self.assertIn(str(self.root / 'snapshot/policy.json'), saved['sha256'])
        self.assertEqual(plan.read(output / 'report.json')['policy_id'], 'snapshot-id')
        self.assertIn('snapshot-id', (output / 'report.md').read_text())

    def test_showcase_applies_both_worker_counts_to_every_arm(self):
        output = self.mock_cli('showcase', 14)
        schedule, rows, _ = report.load(output)
        self.assertEqual(len(rows), 120)
        for b in schedule["blocks"]:
            for mode in plan.MODES:
                self.assertEqual([(r["target_rps"], r["back_threads"], r["front_workers"]) for r in rows
                                  if r["block"] == b["id"] and r["mode"] == mode], list(plan.phase_settings(b)))

    def test_calibrated_run_verifies_the_live_clock_mapping_and_policy_per_trial(self):
        from Agent.Model.features import observation_contract
        from Agent.Model.policy import RuntimePolicy
        predictor = SimpleNamespace(model_name='fixture', schema=dict(
            task='outcomes', observation=observation_contract(profile='pressure')))
        policy = RuntimePolicy(predictor, live.MappingConfig(confirmations=3), 500,
                               self.root / 'snapshot/model', 'snapshot-id')
        binding = dict(id='calibration-id', source_policy_id='original', policy_id=policy.policy_id,
                       points=plan.EXAMPLE_POINTS, sample_interval_ms=500)
        with patch('Tests.competition.selection.selected', return_value=binding):
            output = self.mock_cli('showcase', 14, policy=policy, calibrated=True)
        self.assertEqual(plan.read(output / 'status.json')['status'], 'completed')
        summary = plan.read(output / 'report.json')
        self.assertEqual((summary['calibration'], summary['common']), (binding, 24))
        folder = output / 'block-01/auto'
        for name, changes in [('workload-meta', {'interval_ns': 250000000}),
                              ('trajectory', {'policy_id': 'other'}), ('trajectory', {'mapping': {}})]:
            path = folder / (name + '.json')
            original = plan.read(path)
            plan.save(path, {**original, **changes})
            with redirect_stdout(StringIO()):
                self.assertEqual(main(['report', str(output)]), 1)
            summary = plan.read(output / 'report.json')
            self.assertEqual(len(summary['failed_trials']), 1)
            self.assertLess(summary['common'], 24)
            self.assertEqual(summary['missing']['default'], 0)
            plan.save(path, original)

    def mock_cli(self, profile, cpus, policy=None, calibrated=False):
        config = Path(__file__).resolve().parents[1] / 'docs/openeuler-sp3-wisp618/mixtest.vm.json'
        cfg = plan.read(config)
        cfg['cpus'] = list(range(cpus))
        machine = dict(uname=['Linux', 'vm', '6.18.66-wisp618'], os_release='openEuler 24.03 (LTS-SP3)',
                       available_cpus=cfg['cpus'], power={})
        output = self.root / profile

        def load_config(path, *, rps, bg_threads, output, front_workers=None):
            return dict(cfg, rps=rps, back=dict(cfg['back'], threads=bg_threads or cfg['back']['threads']),
                        front=dict(cfg['front'], worker_threads=front_workers or cfg['front']['worker_threads']))

        def monitor(*args, keep_running):
            if policy:
                self.assertIs(args[1], policy.predictor)
                self.assertEqual(args[3].mapping, policy.mapping)
                self.assertEqual(args[6]['sample_interval_s'], policy.interval_ms/1000)
                if calibrated:
                    from dataclasses import asdict
                    plan.save(args[2] / 'trajectory.json', dict(mode='auto', policy_id=policy.policy_id,
                                                               mapping=asdict(policy.mapping)))
                    plan.save(args[2] / 'workload-meta.json', dict(interval_ns=policy.interval_ms * 10**6))
            phases = 0
            while keep_running():
                phases += 1
            event = dict(action='switched', current='default', predicted_policy='scx_lavd', after='scx_lavd',
                         evaluated_ns=107*response.NS, confirmed_ns=112*response.NS)
            events = [event]
            for i in range(2, phases + 1):
                events.append(dict(action='hold', current='scx_lavd', predicted_policy='scx_lavd',
                                   after='scx_lavd', evaluated_ns=(100*i+7)*response.NS))
            (args[2] / 'decisions.jsonl').write_text(''.join(json.dumps(e)+'\n' for e in events))

        self.monitor.side_effect = monitor
        with ExitStack() as stack:
            for target, name, value in [
                (live.os, 'getuid', 1000), (live, 'machine_info', machine),
                (live.agent, 'collector_options', dict(binary='collector')),
                (live, 'digest', 'hash'), (live, 'power_state', {}), (live, 'power_error', None),
                (live, 'acquire_lock', os.open(os.devnull, os.O_RDONLY)),
            ]:
                stack.enter_context(patch.object(target, name, return_value=value))
            stack.enter_context(patch.object(live.configuration, 'load_config', load_config))
            stack.enter_context(patch.object(live.queue, 'Authorization'))
            stack.enter_context(patch.object(live.queue, 'DesktopGuard'))
            loader = stack.enter_context(patch.object(live.agent.PolicyPredictor, 'load'))
            stack.enter_context(redirect_stdout(StringIO()))
            selection = ['--mock']
            if policy:
                selection = ['--calibrated' if calibrated else '--model', str(policy.directory.parent)]
                stack.enter_context(patch.object(live, 'load_runtime', return_value=policy))
            self.assertEqual(main(['run', '--profile', profile, '--config', str(config), *selection, '--allow-switch',
                                   '--output', str(output)]), 0)
            loader.assert_not_called()
        return output


class ResponseTests(unittest.TestCase):
    def test_return_needs_a_real_opportunity_and_cannot_include_cleanup(self):
        fixed = {p: dict(passed=p == 'default', back_events_s=100) for p in plan.FIXED}
        switches = [(1, 2, 'scx_lavd'), (40, 45, 'default')]
        def evaluate():
            return response.phase_response(10, 30, switches, fixed, .05)
        row = evaluate()
        self.assertEqual(row['return_case'], 'only_default')
        self.assertIsNone(row['return_s'])
        self.assertEqual(response.phase_response(1, 10, switches, fixed, .05)['return_case'], 'already_default')
        self.assertEqual(response.phase_response(2, 10, switches, fixed, .05)['status'], 'boundary')
        self.assertEqual(response.phase_response(10, 43, switches, fixed, .05)['status'], 'boundary')
        fixed['scx_lavd']['passed'] = True
        fixed['default']['back_events_s'] = 105
        self.assertEqual(evaluate()['return_case'], 'no_advantage')
        fixed['default']['back_events_s'] = 106
        self.assertEqual(evaluate()['return_case'], 'faster_default')
        fixed['scx_rusty']['passed'] = None
        self.assertEqual(evaluate()['return_case'], 'missing')

    def test_clock_alignment_and_invalid_sequences(self):
        events = [dict(current=before, action='switched', after=after, predicted_policy=after,
                       evaluated_ns=(sec-1)*response.NS, confirmed_ns=sec*response.NS)
                  for before, after, sec in [('default', 'scx_lavd', 30), ('scx_lavd', 'default', 92),
                                            ('default', 'scx_lavd', 125)]]
        with self.assertRaises(ValueError):
            response.changes(events[::-1], 3)
        with self.assertRaises(ValueError):
            response.changes(events, 2)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            schedule = plan.build('full', 1, 618)
            block = schedule['blocks'][0]
            schedule.update(blocks=[block], mapping={'min_gain': .05})
            path = plan.directory(root, block, 'auto')
            path.mkdir(parents=True)
            plan.save(path / 'result.json', dict(status='completed', restored=True, switches=3))
            (path / 'decisions.jsonl').write_text('\n'.join(json.dumps(e) for e in events))
            rows = []
            for i, t in enumerate([10, 80, 150], 1):
                stage = path / f'phase-{i:02}'
                stage.mkdir()
                child = dict(exec_monotonic_ns=t*response.NS, last_alive_ns=(t+60)*response.NS)
                plan.save(stage / 'execution.json', dict(status='completed', children=dict(front=child, back=child)))
                for m in plan.MODES:
                    passed = m == 'default' or i == 2 and m in ('scx_lavd', 'auto')
                    speed = {'default': 120, 'auto': 110}.get(m, 100)
                    rows.append(dict(block=1, phase=i, mode=m, passed=passed, back_events_s=speed))
            result = response.analyze(root, schedule, rows)
            self.assertEqual(result['opportunities'], 2)
            self.assertEqual((result['only_default'], result['back_n'], result['passed']), (1, 1, 1))
            self.assertAlmostEqual(result['back_vs_start_pct'], 10)
            self.assertEqual(result['return_s'], 12)
            self.assertEqual((result['returned'], result['stayed']), (1, 0))
            self.assertEqual(result['reversals'], 1)
            self.assertEqual((result['risk'], result['risk_n']), (1, 2))
            self.assertEqual(result['first_s'], 16)
            (path / 'decisions.jsonl').write_text('')
            result = response.analyze(root, schedule, rows)
            self.assertEqual(result['usable'], 0)
            self.assertTrue(result['errors'])
