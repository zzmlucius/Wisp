"""Synthetic monotonic clocks only. No VM, scheduler changes or real-time waits."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from Tests.preload import preload_study
from Tests.competition import contract, dashboard, fixed_window, live, plan, recovery, response
from Tests.competition.response import NS


class FixedWindowTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)/'block-01/default'
        self.stage = stage = self.folder/'phase-01'
        stage.mkdir(parents=True)
        self.sync = plan.read(contract.CONFIG)['synchronization']
        self.cfg = dict(rps=2, front=dict(worker_threads=1), back=dict(threads=1, program='/usr/bin/sysbench'),
                        runtime_s=60, synchronization=self.sync, _front=dict(workload=dict(runtime_s=60)))
        fixed_window.configure(self.cfg, 'events.so')
        self.settings = dict(contract.SCORING, runtime_s=65, probe_binary='trace', back_probe='events.so',
                             window=fixed_window.WINDOW)
        commands = dict(front=['trace', '-t', '1', '-r', '65', '-R', '2'],
                        back=['/usr/bin/sysbench', 'cpu', '--threads=1', '--time=65', 'run'])
        plan.save(stage/'launch.json', dict(commands=commands, back_probe='events.so',
                  front_environment=dict(WISP_REQUEST_TRACE=str(stage/'requests.csv'))))
        start = self.start = NS + NS//20
        end = self.end = start + 60*NS
        child = dict(exit_code=0, reaped=True, last_alive_ns=66*NS, exit_monotonic_s=66.1)
        self.front = dict(child, exec_monotonic_ns=start, exec_monotonic_s=start/NS, command=commands['front'],
                          exit_monotonic_s=68.)
        self.back = dict(child, exec_monotonic_ns=NS, exec_monotonic_s=1., command=commands['back'])
        self.execution = dict(status='completed', children=dict(front=self.front, back=self.back))
        plan.save(stage/'execution.json', self.execution)
        # 120 in-window completions. A slow first sample is included, ten slow tail samples excluded.
        self.trace = stage/'requests.csv'
        self.trace.write_text(''.join(f'{start+i*NS//2},{80000 if i >= 120 else 20000 if i == 0 else 1000}\n'
                                      for i in reversed(range(130))))
        (stage/'front.log').write_text(''.join(
            f'{key} Latencies percentiles (usec) runtime 65 (s) (130 total samples)\n 99.0th: 80000\n'
            for key in ('Request', 'Wakeup')) + 'average rps: 2.00\n')
        (stage/'back.log').write_text('events per second: 2\ntotal time: 65s\ntotal number of events: 130\n')
        self.events = stage/'events.csv'
        self.events.write_text(f'0,{start-1},{start-1},1\n0,{start},{start},1\n'
                               f'0,{start+NS},{end-1},119\n0,{end},{end+4*NS},9\n')

    def measure(self):
        return live.measure(self.stage, self.cfg, self.execution, 1)

    def test_exact_common_window_and_native_recheck(self):
        self.assertEqual(self.cfg['_front']['workload']['runtime_s'], 65)
        self.assertEqual(self.cfg['runtime_s'], 65)
        phase = self.measure()
        self.assertEqual(phase['error'], '')
        self.assertEqual(phase['window'], dict(start_ns=self.start, end_ns=self.end, requests=120, events=120))
        self.assertEqual((phase['request_p99_us'], phase['actual_rps'], phase['back_events_s']), (1000, 2, 2))
        self.assertEqual(phase['native']['front']['request_p99_us'], 80000)
        self.assertEqual(phase['native']['back']['total_events'], 130)
        self.assertTrue(phase['native']['issues'])
        phase['evidence_sha256'] = recovery.evidence(self.stage)
        plan.save(self.stage/'metrics.json', phase)
        trial = dict(status='completed', restored=True, phases=[phase])

        def verify():
            return recovery.measure(self.folder, trial, 1, self.settings, self.sync)

        arm = verify()
        self.assertEqual(len(arm['bins']), 12)
        self.assertEqual(arm['bins'][0]['p99_us'], 20000)
        self.assertEqual(arm['pass_s'], 60)
        self.assertTrue(arm['late_exit'])
        html = dashboard.window_table(dict(arms={'default': arm}, actions=[], span_s=60))
        self.assertIn('<th>60</th>', html)
        self.assertIn('60 s *', html)
        phase['window']['events'] += 1
        plan.save(self.stage/'metrics.json', phase)
        with self.assertRaisesRegex(ValueError, '窗口成绩'):
            verify()
        phase['window']['events'] -= 1
        plan.save(self.stage/'metrics.json', phase)
        self.events.write_text('')
        with self.assertRaisesRegex(ValueError, '原始记录'):
            verify()

    def test_initial_slow_requests_are_scored(self):
        rows = self.trace.read_text().splitlines()
        for i in (-1, -2):
            rows[i] = rows[i].split(',')[0] + ',80000'
        self.trace.write_text('\n'.join(rows))
        self.assertEqual(self.measure()['request_p99_us'], 80000)

    def test_back_total_and_boundary_must_be_unambiguous(self):
        events = self.events.read_text()
        for bad in (events.replace(',119\n', ',118\n'),
                    events.replace(str(self.end-1), str(self.end)),
                    events.replace(str(self.start+NS), str(self.start-1)),
                    'invalid\n', ''):
            self.events.write_text(bad)
            self.assertTrue(self.measure()['error'])
        self.events.unlink()
        self.assertTrue(self.measure()['error'])

    def test_reject_incomplete_exits_skew_and_short_runtime(self):
        for child, change in [(self.front, dict(exit_code=1)), (self.front, dict(reaped=False)),
                              (self.front, dict(exit_monotonic_s=64., last_alive_ns=63*NS)),
                              (self.front, dict(terminated_by_coordinator=True)),
                              (self.back, dict(exit_monotonic_s=68.)),
                              (self.back, dict(exec_monotonic_ns=NS//2, exec_monotonic_s=.5)),
                              (self.back, dict(last_alive_ns=self.end-1))]:
            old = child.copy()
            child.update(change)
            self.assertTrue(self.measure()['error'], change)
            child.clear()
            child.update(old)
        self.trace.write_text(self.trace.read_text().split('\n', 1)[1])
        self.assertTrue(self.measure()['error'])

    def test_response_excludes_tail_and_does_not_credit_crossing_switches(self):
        start, end = response.boundaries(self.folder, 1, score_s=60)[0]
        self.assertEqual((start, end), (self.start, self.end))
        fixed = {m: dict(passed=True, back_events_s=2) for m in plan.FIXED}
        row = response.phase_response(start, end, [(end, end+1, 'scx_lavd')], fixed, .03)
        self.assertEqual(row['actions'], [])
        row = response.phase_response(start, end, [(end-1, end, 'scx_lavd')], fixed, .03)
        self.assertEqual(row['status'], 'boundary')
        self.front['last_alive_ns'] = end - 1
        plan.save(self.stage/'execution.json', self.execution)
        with self.assertRaises(ValueError):
            response.boundaries(self.folder, 1, score_s=60)

    def test_new_smoke_includes_control_and_dynamic_arms(self):
        item = dict(points=[*plan.EXAMPLE_POINTS, contract.CONTROL], window=fixed_window.WINDOW, decision={})
        jobs = list(preload_study.roster(preload_study.schedules(item, 'smoke')))
        self.assertEqual([b['scenario'] for _, b, _ in jobs], ['C', 'C', 'BAB', 'BAB'])
        self.assertEqual({m for _, _, m in jobs}, {'baseline', 'vote'})

    def test_five_way_report_uses_same_window_and_preserves_full_decision_count(self):
        import json
        from Tests.competition import report

        root = self.folder.parents[1]/'synthetic'
        root.mkdir()
        schedule = dict(plan.build('showcase', 1, 620, ['1/1/2', '2/1/2']), **self.settings,
                        source='synthetic', study='unseen', execution_id='fixture', response_version=1,
                        mapping=dict(min_gain=.02), policy_id='fixture', sample_interval_ms=1000)
        plan.save(root/'plan.json', schedule)
        plan.save(root/'config.json', dict(synchronization=self.sync))
        for block, mode in plan.trials(schedule):
            folder = plan.directory(root, block, mode)
            phases, decisions = [], []
            for i, (_, _, workers) in enumerate(plan.phase_settings(block), 1):
                stage = folder/f'phase-{i:02}'
                stage.mkdir(parents=True)
                offset = 70 * i
                start = self.start + offset*NS
                launch = plan.read(self.stage/'launch.json')
                launch['commands']['front'][2] = str(workers)
                launch['front_environment']['WISP_REQUEST_TRACE'] = str(stage/'requests.csv')
                plan.save(stage/'launch.json', launch)
                execution = plan.read(self.stage/'execution.json')
                for k, child in execution['children'].items():
                    child['command'] = launch['commands'][k]
                    child['exec_monotonic_ns'] += offset*NS
                    child['exec_monotonic_s'] = child['exec_monotonic_ns']/NS
                    child['last_alive_ns'] += offset*NS
                    child['exit_monotonic_s'] += offset
                plan.save(stage/'execution.json', execution)
                for name in ('front.log', 'back.log'):
                    (stage/name).write_bytes((self.stage/name).read_bytes())
                (stage/'requests.csv').write_text(''.join(f'{start+j*NS//2},{80000 if j >= 120 else 1000}\n'
                                                          for j in range(130)))
                (stage/'events.csv').write_text(f'0,{start},{start+59*NS},120\n0,{start+60*NS},{start+64*NS},10\n')
                metric = live.measure(stage, dict(self.cfg, front=dict(worker_threads=workers)), execution, i)
                metric['evidence_sha256'] = recovery.evidence(stage)
                plan.save(stage/'metrics.json', metric)
                phases.append(metric)
                if mode == 'auto':
                    for sec in (1, 60):
                        decisions.append(dict(evaluated_ns=start+sec*NS, current='default', action='hold',
                                              predicted_policy='default', after='default'))
            if decisions:
                (folder/'decisions.jsonl').write_text(''.join(json.dumps(e)+'\n' for e in decisions))
                plan.save(folder/'trajectory.json', dict(mode='auto', policy_id='fixture', mapping=schedule['mapping']))
                plan.save(folder/'workload-meta.json', dict(interval_ns=NS))
            plan.save(folder/'result.json', dict(plan_id=plan.identity(schedule), block=block['id'], mode=mode,
                      status='completed', restored=True, switches=0, decisions=len(decisions), phases=phases))
        summary = report.generate(root)
        self.assertEqual(summary['recovery']['errors'], [])
        self.assertEqual(summary['common_pass'], {m: 8 for m in plan.MODES})
        self.assertEqual((summary['decisions'], summary['logged_decisions']), (8, 16))
        self.assertIn('native_p99_us', (root/'phases.csv').read_text())
        self.assertIn('前 60 秒计分', (root/'report.html').read_text())
        self.assertIn('12 个 5 秒窗', (root/'report.md').read_text())
