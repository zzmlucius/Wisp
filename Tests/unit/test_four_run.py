"""No scheduler calls or VM access. Verify the retest design and measured cost pipeline."""
from collections import Counter
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import shlex
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from Agent.Preload.four.artifacts import PINS, PRELOAD, revisions, scheduler_manifest
from Agent.Preload.four.controller import binaries
from Agent.Model.four import DIRECTIONS, load
from Agent.Switcher.gate import PressureGate, nearest
from Agent.Model.features import Sample, observation_contract
from Agent.Model.scoring import Outcome, ScoredWindow
from Agent.Switcher.mapping import MappingConfig, select
from Tests.four import four_matrix as matrix, four_preflight, four_report, four_run
from Tests.preload import preload_study
from Tests.competition import plan
from Tests.competition.response import NS


def inventory():
    specs = plan.read(four_run.CONFIG)['schedulers']
    hashes = {str(PRELOAD/'scx.rev'): sha256(PINS.read_bytes()).hexdigest()}
    for name, spec in specs.items():
        hashes[spec['command'][0]] = sha256(name.encode()).hexdigest()
        hashes[str(PRELOAD/f'{name}_wisp')] = sha256((name + '_wisp').encode()).hexdigest()
    return hashes


def samples():
    rows = []
    for job in matrix.schedule():
        a, b = job['source'], job['target']
        special = (a, b) == ('scx_lavd', 'scx_rusty')
        moves = [dict(source=a, target=b, begin_ns=1, observed_ns=2,
                      confirmed_ns=3)] if a != b else []
        # One extreme replicate must not determine a price.
        events = (100 if job['repeat'] == 2 else 900) if special else 1000
        rows.append(dict(**job, events=events, pass_s=25 if special else 30, handoffs=moves,
                         pressure=[.8, .5 + list(matrix.POINTS).index(job['profile']), .2]))
    return rows


class FourBatch(unittest.TestCase):
    def test_p99_budget_uses_exact_window_and_request_time(self):
        with TemporaryDirectory() as tmp:
            trace = Path(tmp)/'requests.csv'
            trace.write_text('0,50000\n1,30001\n2,30001\n' +
                             ''.join(f'{i},30000\n' for i in range(3, 101)) + '101,50000\n')
            counts = four_report.slow_requests(trace, 1, 101, 30000, 2)
            self.assertEqual(counts, dict(requests=100, slow_total=2, slow_before_request=1,
                                          p99_budget=1, exceeded_before_request=False))
            self.assertTrue(four_report.slow_requests(trace, 1, 101, 30000, 3)['exceeded_before_request'])

    def test_only_roundoff_in_recomputed_pressure_is_tolerated(self):
        x = [0.6161890075837821, 0.6428571428571429, 0.0010072366931210975]
        self.assertTrue(four_report.same_pressure(x, [*x[:2], 0.0010072366931210973]))
        for other in (x[:-1], [*x, 1], [*x[:2], x[2] + 1e-12], [*x[:2], float('inf')],
                      [float('nan'), *x[1:]]):
            self.assertFalse(four_report.same_pressure(x, other))

    def test_wisp_preload_revisions_and_replaced_binary(self):
        common = 'c8ab7bd73b98702e6c49264c774e1b8d48a75886'
        self.assertEqual(revisions(), dict(scx_lavd=common, scx_rusty=common,
                         scx_bpfland='e7b3a219617472cf78880ac424714e52c932db61'))
        manifest = scheduler_manifest(inventory(), plan.read(four_run.CONFIG)['schedulers'])
        self.assertEqual(manifest['scx_bpfland']['effective_args'], ['--primary-domain', 'all'])
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in manifest:
                (root/f'{name}_wisp').write_text(name + '_wisp')

            def rehash():
                (root/'SHA256SUMS').write_text(''.join(
                    f'{sha256(p.read_bytes()).hexdigest()}  {p.name}\n' for p in root.glob('*_wisp')))

            rehash()
            (root/'scx.rev').write_text(common + '\n')
            with self.assertRaisesRegex(ValueError, 'e7b3a21'):
                binaries(root)
            (root/'scx.rev').write_bytes(PINS.read_bytes())
            self.assertEqual(set(binaries(root, manifest)), set(manifest))
            (root/'scx_bpfland_wisp').write_text('different build')
            rehash()
            with self.assertRaisesRegex(ValueError, 'scx_bpfland.*冻结'):
                binaries(root, manifest)
            (root/'scx_bpfland_wisp').write_bytes(b'scx_edq_insert\0')
            rehash()
            with self.assertRaisesRegex(ValueError, 'EDQ'):
                binaries(root)

    def test_guest_python_keeps_system_packages_visible(self):
        launcher = (Path(four_run.__file__).parents[1]/'four.sh').read_text()
        line = next(s for s in launcher.splitlines() if s.startswith('guest_python='))
        command = shlex.split(shlex.split(line)[0].split('=', 1)[1])
        subprocess.run([*command, '-c', 'import sys; assert not sys.flags.no_site'], check=True)
        self.assertIn('$guest_python -m Tests.four.four_run', launcher)
        self.assertLess(launcher.index('< Tests/four/four_preflight.py'), launcher.index('tar -cf -'))

    def test_guest_check_explains_wrong_kernel(self):
        with patch.object(four_preflight.os, 'uname', return_value=SimpleNamespace(release='6.6-test')):
            with self.assertRaisesRegex(SystemExit, '6.6-test.*GRUB.*6.18.66-wisp618'):
                four_preflight.check()

    def test_budget_and_roster(self):
        tracks = preload_study.schedules({}, 'blind')
        jobs = list(preload_study.roster(tracks))
        self.assertEqual(len(jobs), 180)
        self.assertEqual(Counter((n, m) for n, b, m in jobs),
                         {(n, m): 18 for n in ('unseen', 'transfer') for m in plan.MODES})
        periods = sum(len(b['rates']) for n, b, m in jobs)
        self.assertEqual(periods, 360)
        self.assertTrue(set(matrix.POINTS.values()).isdisjoint(tracks['unseen']['points']))
        jobs_matrix = matrix.schedule()
        self.assertEqual(len(jobs_matrix), 144)
        for key in matrix.POINTS:
            arms = [j for j in jobs_matrix if j['profile'] == key]
            self.assertEqual(Counter((a['source'], a['target']) for a in arms),
                             {(a, b): 3 for a in plan.FIXED for b in plan.FIXED})
            self.assertTrue(all(j['point'] == matrix.POINTS[key] for j in arms))
        for data in tracks.values():
            self.assertEqual(data['rounds'], 3)
            for block in data['blocks']:
                self.assertCountEqual(block['order'], plan.MODES)
        seconds = periods*65 + len(jobs)*four_run.COOLDOWN + len(matrix.schedule())*(65+four_run.MATRIX_COOLDOWN)
        self.assertEqual(seconds, 603 * 60)
        self.assertLess(seconds + 3600, 11.5 * 3600)
        self.assertCountEqual([f'{a}->{b}' for a, b in zip(matrix.TOUR, matrix.TOUR[1:])], DIRECTIONS)
        self.assertEqual(matrix.TOUR[0], matrix.TOUR[-1])

    def test_costs_and_missing_arm(self):
        rows = samples()
        costs = matrix.estimate(rows)['costs']
        self.assertEqual(set(costs), DIRECTIONS)
        self.assertEqual(costs['scx_lavd->scx_rusty'], dict(front_loss_s=5, back_loss_s=3))
        self.assertEqual(costs['scx_rusty->scx_lavd'], dict(front_loss_s=0, back_loss_s=0))
        for bad in (rows[:-1], [rows[1], *rows[1:]]):
            with self.assertRaises(ValueError):
                matrix.estimate(bad)
        next(r for r in rows if r['handoffs'])['handoffs'][0]['observed_ns'] = 99
        with self.assertRaises(ValueError):
            matrix.estimate(rows)

    def test_no_cross_load_pairing(self):
        rows = samples()
        for row in rows:
            if row['profile'] == 'foreground' and row['source'] == row['target'] == 'scx_rusty':
                row.update(pass_s=20, events=800)
        study = matrix.estimate(rows)
        key = 'scx_lavd->scx_rusty'
        self.assertEqual(study['profiles']['foreground']['costs'][key], dict(front_loss_s=0, back_loss_s=0))
        self.assertEqual(study['profiles']['steady']['costs'][key], dict(front_loss_s=5, back_loss_s=3))
        self.assertEqual(study['costs'][key], dict(front_loss_s=5, back_loss_s=3))
        rows[0]['point'] = '5/13/320'
        with self.assertRaises(ValueError):
            matrix.estimate(rows)

    def test_cost_centers_ignore_post_action_pressure(self):
        def sample(i, rq):
            readings = dict(cpu_usage_mean=80, runnable_per_cpu=rq, cpu_psi_some_pct=20)
            return Sample(i*NS, 1., readings, dict.fromkeys(readings, ('ok', (i-1)*NS, i*NS)))
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'phase-01').mkdir()
            child = dict(exec_monotonic_ns=NS)
            plan.save(root/'phase-01/execution.json', dict(children=dict(front=child, back=child)))
            plan.save(root/'workload-meta.json', dict(interval_ns=NS,
                      runnable_sampling=four_run.runnable_study.SAMPLING))
            ticks = [sample(i, .75 if 6 < i <= 31 else 3.) for i in range(2, 67)]
            with patch.object(matrix, 'observations', return_value=ticks):
                self.assertEqual(matrix.before_pressure(root, 'default'), [.8, .75, .2])
            with patch.object(matrix, 'observations', return_value=ticks[30:]):
                with self.assertRaises(ValueError):
                    matrix.before_pressure(root, 'default')

    def test_calibration_passes_the_right_config_and_separates_folders(self):
        configs = {}
        for name, point in matrix.POINTS.items():
            rate, back, front = plan.parse_point(point)
            configs[name] = dict(rps=rate, front=dict(worker_threads=front), back=dict(threads=back))
        def measure(folder, job, cfg, *unused):
            self.assertIs(cfg, configs[job['profile']])
            folder.mkdir(parents=True)
            return job
        with TemporaryDirectory() as tmp, patch.object(matrix, 'measure', measure), \
                patch.object(matrix, 'freeze', side_effect=lambda root, base, rows: rows):
            result = four_run.calibration(Path(tmp), dict(matrix=matrix.schedule()), configs, None, {},
                                          {}, lambda *args, **kwargs: None)
            self.assertEqual(len({r['folder'] for r in result}), 144)

    def test_select_with_pressure_and_reset_confirmation(self):
        profiles = matrix.tables(matrix.estimate(samples()))
        source, target = 'default', 'scx_rusty'
        profiles['foreground']['costs'][source+'->'+target]['front_loss_s'] = 5
        self.assertEqual(nearest(profiles, source, [.8, 1., .2]), 'median')
        choices = {p: Outcome(0., 0., 1., 3, .25 if p == target else 0., 3)
                   for p in plan.FIXED if p != source}
        schema = observation_contract(profile='pressure')
        model = SimpleNamespace(model_name='dual-pressure', schema=dict(observation=schema), cost_profiles=profiles)
        ticks = []
        gate = PressureGate(MappingConfig(), model, ticks, initial=True)
        def advance(i, rq):
            values = dict(cpu_usage_mean=80, runnable_per_cpu=rq, cpu_psi_some_pct=20)
            ticks.append(Sample(i*NS, 1., values, dict.fromkeys(values, ('ok', (i-1)*NS, i*NS))))
            if len(ticks) < 5:
                return
            prediction = ScoredWindow(source, (i-5)*NS, i*NS, 'outcomes', choices, history_s=5)
            return gate.evaluate(prediction, source, 0, i*NS)
        for i in range(2, 6):
            advance(i, .5)
        self.assertEqual(advance(6, .5)[0], 'wait_second')
        action, reply = advance(7, 5.5)
        self.assertEqual((action, reply['cost_profile']), ('wait_second', 'background'))
        self.assertEqual(advance(8, .5)[0], 'ready')
        action, reply = advance(9, 5.5)
        self.assertEqual((action, reply['cost_profile']), ('unchanged', 'foreground'))

    def test_steady_cost_can_admit_or_block_background(self):
        cfg = MappingConfig(switch_costs=matrix.estimate(samples())['costs'])
        for a, b, ok in (('scx_lavd', 'scx_rusty', False), ('scx_rusty', 'scx_lavd', True)):
            choices = {p: Outcome(0., 0., 1., 3, .25 if p == b else 0., 3)
                       for p in plan.FIXED if p != a}
            w = ScoredWindow(a, 0, NS, 'outcomes', choices, shared_hold=True)
            self.assertEqual(select(w, cfg)['predicted_policy'], b if ok else a)
            self.assertEqual(select(w, replace(cfg, min_gain=.5))['predicted_policy'], a)

    def test_post_counts_are_exact_and_boundary_is_checked(self):
        from Tests.unit.test_fixed_window import FixedWindowTest
        fixture = FixedWindowTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        origin = fixture.back['exec_monotonic_ns']
        # A late child starts 50 ms after the back process. No interpolation
        # of compressed spans across the actual 30-second switch boundary.
        fixture.events.write_text(''.join(f'0,{t},{t},1\n' for t in (origin+i*NS//2 for i in range(130))))
        phase = fixture.measure()
        action = dict(begin_ns=origin+30*NS, confirmed_ns=origin+35*NS)
        result = matrix.post_window(fixture.stage, phase, action)
        self.assertEqual((result['events'], result['pass_s']), (60, 30))
        with self.assertRaises(ValueError):
            matrix.post_window(fixture.stage, phase, dict(action, begin_ns=origin+31*NS))

    def test_locks_never_cross_pair(self):
        rows = [dict(domain=n, mode=m, phase=1, block=1, passed=True, request_p99_us=1000,
                     back_events_s=1000) for n in ('unseen', 'transfer') for m in plan.MODES]
        self.assertEqual(len(four_report.common(rows)), 2)
        groups = four_report.common(rows[:-1])
        self.assertEqual(len(groups), 1)
        self.assertEqual(four_report.overview(groups)['auto']['n'], 1)
        with self.assertRaises(ValueError):
            four_report.common(rows + rows[:1])

    @unittest.skipUnless(four_run.BASE.is_file(), 'requires local development artifact')
    def test_new_snapshot_only_changes_prices_and_provenance(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = plan.read(four_run.BASE)
            hashes = inventory()
            plan.save(root/'artifacts.json', hashes)
            policy = matrix.freeze(root, four_run.BASE, samples())
            child = plan.read(root/'four.json')
            expected = scheduler_manifest(hashes, plan.read(four_run.CONFIG)['schedulers'])
            self.assertEqual(child['schedulers'], expected)
            self.assertEqual(policy.predictor.schedulers, expected)
            lock = dict(schedulers=expected, kernel='6.18.66-wisp618')
            plan.save(root/'machine.json', dict(uname=['Linux', 'wisp', lock['kernel']]))
            item = dict(sha256={k: v for k, v in hashes.items() if not k.startswith('/')})
            four_report.audit_schedulers(root, item, lock, policy)
            hashes['/usr/local/bin/scx_bpfland'] = '0'*64
            plan.save(root/'artifacts.json', hashes)
            with self.assertRaisesRegex(ValueError, '实测不符'):
                four_report.audit_schedulers(root, item, lock, policy)
            self.assertEqual(child['parent_id'], parent['policy_id'])
            self.assertNotEqual(policy.policy_id, child['parent_id'])
            self.assertEqual(child['banks'], parent['banks'])
            self.assertTrue(all(v.startswith('measured: ') for v in child['cost_sources'].values()))
            self.assertEqual(set(policy.mapping.switch_costs), DIRECTIONS)
            child['cost_sources']['default->scx_rusty'] = 'proxy: forbidden zero'
            child.pop('policy_id')
            plan.save(root/'invalid.json', dict(policy_id=plan.identity(child), **child))
            with self.assertRaises(ValueError):
                load(root/'invalid.json')
            child = plan.read(root/'four.json')
            child.pop('policy_id')
            child['schedulers']['scx_bpfland']['preload_commit'] = revisions()['scx_lavd']
            plan.save(root/'invalid.json', dict(policy_id=plan.identity(child), **child))
            with self.assertRaisesRegex(ValueError, 'scx_bpfland'):
                load(root/'invalid.json')

    def test_auto_and_fixed_are_disjoint(self):
        tracks = preload_study.schedules({}, 'blind')
        with TemporaryDirectory() as tmp, patch.object(four_run, 'workload', return_value={}), \
                patch.object(four_run, 'automatic') as auto, patch.object(four_run.live, 'trial') as fixed:
            root = Path(tmp)
            manifest = scheduler_manifest(inventory(), plan.read(four_run.CONFIG)['schedulers'])
            policy = SimpleNamespace(policy_id='test', mapping=MappingConfig(), interval_ms=1000,
                                     predictor=SimpleNamespace(schedulers=manifest))
            item = dict(tracks=tracks, window=four_run.fixed_window.WINDOW, decision={}, runnable_sampling={})
            cfg = dict(cpus=list(range(14)), front={}, back={})
            with patch.object(four_run, 'VM', four_run.CONFIG):
                four_run.evaluate(root, item, dict(uname=['a', 'b', 'kernel']), policy, cfg,
                                  {}, None, {}, lambda *a, **k: None, 'front', 'back', {})
            self.assertEqual(auto.call_count, 36)
            self.assertEqual(fixed.call_count, 144)
            self.assertEqual({c.args[2] for c in fixed.call_args_list}, set(plan.FIXED))
            self.assertEqual({c.args[4].policy_id for c in auto.call_args_list}, {'test'})
            self.assertTrue(plan.read(root/'unseen/config.json')['front']['locking'])
            self.assertFalse(plan.read(root/'transfer/config.json')['front']['locking'])
            self.assertEqual(plan.read(root/'freeze.json')['policy_id'], 'test')
            self.assertEqual(plan.read(root/'freeze.json')['schedulers'], manifest)
