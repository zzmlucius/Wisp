"""Verify the Fedora follow-up commands without SSH, sudo or scheduler changes."""
from contextlib import chdir, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import shlex
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from Tests import after_night1 as runner, night1, review_refine


class FollowupTests(unittest.TestCase):
    def test_capacity_checks_both_cpu_efficiency_and_wall_throughput(self):
        baseline = [dict(events_per_cpu_s=2677.5, events_s=21349.7)] * 4
        for speed, eps, ok in [(2676, 21354, True), (910.7, 7260, False),
                               (2676, 13500, False), (3200, 21349, False)]:
            measured = dict(events_per_cpu_s=speed, events_s=eps)
            self.assertEqual(runner.capacity_comparison(baseline, measured)['comparable'], ok)

    def test_capacity_stops_before_authorization_or_queue_creation(self):
        with TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
            work = Path(tmp) / 'night1.ABCD1234'
            (work / 'output').mkdir(parents=True)
            first = dict(status='completed', finished=['check-block-01', 'pilot-block-01',
                         'coarse-block-01', 'pilot-block-02', 'coarse-block-02'])
            (work / 'output/status.json').write_text(json.dumps(first))
            for args, passed in [(['capacity', work.name], True),
                                 (['refine', work.name, '--check-capacity', '--focus', '14/14/1800'], False)]:
                launch = (runner.host_capacity, 'run') if args[0] == 'capacity' else (runner.subprocess, 'call')
                with patch.object(runner.sys.stdin, 'isatty', return_value=True), \
                        patch.object(*launch, return_value=0) as call:
                    runner.main(args)
                code = shlex.split(call.call_args.args[0][-1])[-1]
                code = code.replace('raise SystemExit(guest_run(', f'guest_capacity = lambda **kw: {passed}\nraise SystemExit(guest_run(')
                with chdir(work), patch.object(os, 'getuid', return_value=1000), \
                        patch.object(os, 'uname') as uname, patch.object(night1.fine.queue, 'Authorization') as auth:
                    uname.return_value.release = '6.18.66-wisp618'
                    with self.assertRaises(SystemExit) as result:
                        exec(code, {})
                    self.assertEqual(result.exception.code, int(not passed))
                    auth.assert_not_called()
                    self.assertFalse(list(Path(tmp).glob('next.*')))

    def test_summary_excludes_idle_cpus_and_unknown_sensors(self):
        samples = []
        for i, mhz in enumerate((4600, 4600, 2300, 2300)):
            samples.append(dict(monotonic_ns=i * 10**9, package_temp_mc=66000 - i * 1000, cpus={
                'cpu0': dict(total=i * 100, busy=i * 90, khz=mhz * 1000),
                'cpu1': dict(total=i * 100, busy=i * 5, khz=800000),
                'cpu2': dict(total=i * 100, busy=i * 99, khz=None)}))
        log = '[ 1s ] thds: 8 eps: 12259.77 lat\n[ 4s ] thds: 8 eps: 7100.2 lat\n[ 5s ] thds: 8 eps: 7100.4 lat'
        summary = runner.host_capacity.summarize(samples, log)
        self.assertAlmostEqual(summary.pop('guest_steady_eps'), 7100.3)
        self.assertEqual(summary,
                         dict(sample_count=4, early_busy_mhz=4600, steady_busy_mhz=2300, peak_temp_c=66,
                              guest_first_eps=12259.77))
        self.assertIsNone(runner.host_capacity.summarize([])['early_busy_mhz'])

    def test_capacity_capture_preserves_failed_check_without_terminal_text(self):
        source, name = 'night1.Lz0E9F7Q', 'capacity.7n1c23w9'
        report = dict(source=source, comparable=False)
        payload = json.dumps(dict(report=report, log='actual sysbench log\n'))
        with TemporaryDirectory() as tmp, redirect_stdout(StringIO()), \
                patch.object(runner.host_capacity, 'sample', return_value={'cpus': {}, 'monotonic_ns': 42}), \
                patch.object(runner.subprocess, 'Popen') as popen:
            process = popen.return_value.__enter__.return_value
            process.stdout = ['terminal banner\n', f'WISP_CAPACITY_BEGIN {name}\n',
                              f'WISP_CAPACITY_RESULT {payload}\n']
            process.wait.return_value = 1
            self.assertEqual(runner.host_capacity.run(['fake'], Path(tmp), source), 1)
            path = Path(tmp) / name
            self.assertEqual(json.loads((path / 'capacity.json').read_text()), report)
            self.assertEqual((path / 'back.log').read_text(), 'actual sysbench log\n')
            self.assertNotIn('terminal banner', (path / 'host.json').read_text())
            with self.assertRaises(FileExistsError):
                runner.host_capacity.run(['fake'], Path(tmp), source)

    def test_fetch_old_capacity_uses_its_own_directory(self):
        name = 'capacity.7n1c23w9'
        def copy(argv):
            self.assertTrue(argv[-2].endswith('/' + name))
            (Path(argv[-1]) / name).mkdir()
            return 0
        with TemporaryDirectory() as tmp, patch.object(runner, 'ROOT', Path(tmp)), \
                patch.object(runner.subprocess, 'call', side_effect=copy), redirect_stdout(StringIO()):
            self.assertEqual(runner.main(['fetch', name]), 0)
            self.assertTrue((Path(tmp) / 'bench/overnight' / name).is_dir())

    def test_fetch_only_completed_refine_and_reuse_local_results(self):
        state = dict(status='completed', finished=review_refine.BLOCKS,
                     plan=[['refine', 1], ['refine', 2]])
        name = 'next.ABCd1245'
        with TemporaryDirectory() as tmp:
            parent = Path(tmp)
            def fetch(argv):
                self.assertEqual(argv, ['fetch', name])
                (parent / name).mkdir()
                (parent / name / 'status.json').write_text(json.dumps(state))
                return 0

            remote = {name: state, 'next.HOLDOUT1': dict(state, plan=[['holdout', 1]]),
                      'next.OLD00001': dict(state, status='quality_stop', finished=[])}
            with patch.object(runner, 'guest_followups', return_value=remote) as query, \
                    patch.object(runner, 'main', side_effect=fetch) as copy:
                with self.assertRaises(ValueError):
                    review_refine.select_archive(parent)
                query.assert_not_called()
                self.assertEqual(review_refine.select_archive(parent, fetch=True), parent / name)
                self.assertEqual(review_refine.select_archive(parent, fetch=True), parent / name)
                query.assert_called_once()
                copy.assert_called_once()
                with self.assertRaises(ValueError):
                    review_refine.select_archive(parent, '../elsewhere', fetch=True)

    def test_quality_stop_is_available_for_diagnostics_without_second_block(self):
        state = dict(status='quality_stop', finished=['refine-block-01'],
                     plan=[['refine', 1], ['refine', 2]])
        name = 'next.j2keth9y'
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / name
            path.mkdir()
            (path / 'status.json').write_text(json.dumps(state))
            self.assertEqual(review_refine.select_archive(Path(tmp), name), path)
            self.assertFalse(review_refine.eligible(dict(state, status='running')))
            self.assertFalse(review_refine.eligible(dict(state, status='completed')))
            self.assertFalse(review_refine.eligible(dict(state, plan=[['holdout', 1]])))

    def test_ambiguous_remote_results_do_not_pick_the_best_or_latest(self):
        state = dict(status='completed', finished=review_refine.BLOCKS,
                     plan=[['refine', 1], ['refine', 2]])
        with TemporaryDirectory() as tmp, patch.object(runner, 'main') as copy, \
                patch.object(runner, 'guest_followups', return_value={
                    'next.ABCDEFGH': state, 'next.ABCDEFGI': state}):
            with self.assertRaisesRegex(ValueError, '唯一'):
                review_refine.select_archive(Path(tmp), fetch=True)
            copy.assert_not_called()

    def test_preview_stays_local(self):
        for action, count in [('refine', 40), ('holdout', 88), ('transfer', 88), ('both', 176)]:
            args = [action, '--preview']
            if action == 'refine':
                args += ['--focus', '8/14/800']
            with redirect_stdout(StringIO()) as out, patch.object(runner.subprocess, 'call') as command:
                self.assertEqual(runner.main(args), 0)
                self.assertIn(f'总计 {count} 次', out.getvalue())
                command.assert_not_called()

    def simulate(self, action, *, quality_stop=False, complete=True):
        # Exercise the actual code and arguments sent to python -c.
        with TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
            work = Path(tmp) / 'night1.ABCD1234'
            (work / 'output').mkdir(parents=True)
            steps = ['check-block-01', 'pilot-block-01', 'coarse-block-01',
                     'pilot-block-02', 'coarse-block-02']
            (work / 'output/status.json').write_text(json.dumps(dict(
                status='completed', finished=steps if complete else steps[:3])))
            args = [action, work.name]
            if action == 'refine':
                args += ['--focus', '8/14/800']
            with patch.object(runner.sys.stdin, 'isatty', return_value=True), \
                    patch.object(runner.subprocess, 'call', return_value=0) as command:
                runner.main(args)
            service = shlex.split(command.call_args.args[0][-1])
            self.assertIn('User=wisp', service)
            self.assertEqual(service[-2], '-c')

            def execute(args, *, output_dir, authorization):
                if action == 'refine':
                    self.assertEqual(args[-2:], ['--focus', '8/14/800'])
                output_dir.mkdir(parents=True)
                (output_dir / 'status.json').write_text('{"status":"completed_with_invalid_results"}')
                return 1

            with chdir(work), patch.object(os, 'getuid', return_value=1000), \
                    patch.object(os, 'uname') as uname, patch.object(night1.fine.queue, 'Authorization'), \
                    patch.object(night1.fine, 'main', side_effect=execute), \
                    patch.object(night1, 'audit', return_value=int(quality_stop)) as audit:
                uname.return_value.release = '6.18.66-wisp618'
                with self.assertRaises(SystemExit) as result:
                    exec(service[-1], {})
            if not complete:
                self.assertIn('未全部通过', str(result.exception))
                audit.assert_not_called()
                return
            state = json.loads(next(Path(tmp).glob('next.*/output/status.json')).read_text())
            self.assertEqual(result.exception.code, int(quality_stop))
            self.assertEqual(state['status'], 'quality_stop' if quality_stop else 'completed')
            return state['finished'], [c.kwargs['index'] for c in audit.call_args_list]

    def test_blind_queues_never_enter_training(self):
        self.assertEqual(self.simulate('both'), (['holdout-block-01', 'transfer-block-01',
                         'transfer-block-02', 'holdout-block-02'], [False] * 4))

    def test_refine_writes_one_index(self):
        self.assertEqual(self.simulate('refine'),
                         (['refine-block-01', 'refine-block-02'], [False, True]))

    def test_quality_stop_and_incomplete_first_night(self):
        self.assertEqual(self.simulate('holdout', quality_stop=True), (['holdout-block-01'], [False]))
        self.simulate('holdout', complete=False)
