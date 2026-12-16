import contextlib
import csv
from decimal import Decimal
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from Tests import Finegraintest as fine, stage_report, staged
from Agent.Model.outcomes.dataset import load_examples
from Agent.Model.pairwise import prepare_pairwise
from Agent.Model.pairwise.prepare_pairwise import read_attempts


class StageTests(unittest.TestCase):
    def test_budget_and_counterbalance(self):
        centres = ['4/4/220', '4/8/450', '4/14/800', '8/14/800', '8/8/350', '14/14/1050']
        for stage, batches in zip(staged.STAGES, (6, 29, 20, 11, 11), strict=True):
            focus = centres if stage == 'refine' else []
            first = staged.configurations(stage, 1, focus)
            self.assertEqual(len(first), batches)
            self.assertEqual(first[0], staged.ANCHOR)
            self.assertEqual(first[-1], staged.ANCHOR)
            self.assertEqual(len(set(first)), batches - 1)
            self.assertEqual(staged.configurations(stage, 2, focus), first[::-1])
        self.assertEqual(sum(staged.budget_seconds(n) * 2 for n in (6, 29, 11)), 605 * 60)
        self.assertEqual(staged.configurations('transfer', 1), staged.configurations('holdout', 1))
        for f, b in staged.HOLDOUT:
            self.assertNotIn((f, b), {(x, y) for x, y, _ in fine.CONFIGURATIONS})
        self.assertTrue(set(staged.grid()).isdisjoint(staged.PILOT))

    def test_preview_does_not_prepare_or_launch(self):
        out = io.StringIO()
        with patch.object(fine, 'prepare_jobs') as jobs, contextlib.redirect_stdout(out):
            self.assertEqual(fine.main(['--stage', 'pilot', '--preview']), 0)
        jobs.assert_not_called()
        self.assertIn('42.5', out.getvalue())
        with contextlib.redirect_stderr(io.StringIO()):
            for args in (['--stage', 'pilot', '--all'], ['--stage', 'coarse', '--baseline', 'back'],
                         ['--stage', 'pilot', '--block', '0'], ['--stage', 'refine'],
                         ['--stage', 'refine', '--focus', '6/10/620'], ['--block', '1']):
                with self.assertRaises(SystemExit):
                    fine.main([*args, '--preview'])

    def test_transfer_prepares_isolated_control_configs(self):
        template = fine.ROOT / 'docs/openeuler-sp3-wisp618/mixtest.vm.json'
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(fine, 'load_config', side_effect=lambda path, **_: json.loads(path.read_text())), \
                patch.object(fine.collector, 'prepare', return_value={'files': [str(fine.BPF_OBJECT)]}), \
                patch.object(fine, 'scheduler_specs', return_value={}), \
                patch.object(fine.queue, 'commands', return_value={}):
            jobs = fine.prepare_jobs(Path(temp), {}, settings_path=template, stage='transfer',
                                     configurations=staged.configurations('transfer', 1))
            self.assertEqual(len(set(j['name'] for j in jobs)), 11)
            self.assertEqual(jobs[0]['config'], jobs[-1]['config'])
            self.assertEqual(jobs[0]['config']['case'], 'back')
            self.assertTrue(jobs[0]['config']['front']['locking'])
            self.assertIsNone(jobs[0]['config']['rps'])
            self.assertTrue(all(j['config']['case'] == 'mixed' and not j['config']['front']['locking']
                                for j in jobs[1:-1]))

    @staticmethod
    def group(passed):
        return {p: dict(strict_front_met=p in passed, back_events_s=Decimal(100),
                        config_id='same', run_id=p) for p in stage_report.POLICIES}

    def test_refine_prioritizes_splits_and_avoids_missing_and_redundant_points(self):
        a = {(4, 4, 220): self.group(['default']), (4, 4, 450): self.group([]),
             (4, 8, 450): self.group([]), (8, 4, 350): self.group(stage_report.POLICIES),
             (8, 8, 800): self.group([]), (8, 14, 800): self.group(['default'])}
        b = dict(a)
        del b[8, 14, 800]
        b[4, 4, 450] = self.group(['default'])
        b[8, 8, 800] = self.group(stage_report.POLICIES)
        self.assertEqual(stage_report.select_focus([a, b]), ['4/4/220', '8/8/800'])

    def test_replay_reads_only_source_and_counts_harm_and_rescue(self):
        model = Mock(schema={})
        model.predict_policy.return_value = {'predicted_policy': 'scx_lavd'}
        groups = {1: self.group(['default']), 2: self.group(['scx_lavd'])}
        with patch.object(stage_report, 'observation', return_value=([], (0, 100))) as obs, \
                patch.object(stage_report, 'window_vector', return_value=([], (2, 7))) as window, \
                contextlib.redirect_stdout(io.StringIO()):
            stats = stage_report.replay(Path('/test'), groups, model, 'default')
        self.assertTrue(all(call.args[0] == Path('/test/default') for call in obs.call_args_list))
        self.assertTrue(window.call_args.kwargs['first'])
        self.assertEqual(model.predict_policy.call_args.kwargs['bounds'], (2, 7))
        self.assertEqual((stats['harm'], stats['rescued'], stats['passed']), (1, 1, 1))

    def write_queue(self, root, stage):
        folder = root / stage
        folder.mkdir(parents=True)
        plan = dict(stage=stage, block=1, focus=[], rounds_per_batch=1)
        (folder / 'group.json').write_text(json.dumps(plan))
        jobs = []
        for i, point in enumerate(staged.configurations(stage, 1)):
            self.write_batch(folder / 'results' / str(i), point)
            jobs.append(dict(status='completed', result_directories=[f'/vm/results/{i}']))
        (folder / 'status.json').write_text(json.dumps(dict(status='completed', jobs=jobs)))
        return folder

    def test_one_block_supports_joint_targets_without_stable_pair_winners(self):
        def vector(current, samples, schema, **options):
            return ([0] * (len(schema['feature_names']) - 4)
                    + [int(p == current) for p in stage_report.POLICIES], (1, 2))
        with tempfile.TemporaryDirectory() as temp, contextlib.redirect_stdout(io.StringIO()), \
                patch.object(prepare_pairwise, 'observed_window', return_value=([], (0, 3))), \
                patch.object(prepare_pairwise, 'window_vector', side_effect=vector):
            root, dataset = Path(temp) / 'source', Path(temp) / 'dataset'
            folder = self.write_queue(root, 'coarse')
            self.assertEqual(stage_report.report([folder], write_index=True), 0)
            prepare_pairwise.prepare(root, dataset)
            self.assertEqual(len((dataset / 'main/pairs.csv').read_text().splitlines()), 1)
            _, _, examples = load_examples(dataset, 'main')
            self.assertEqual(len(examples), 27 * 4)
            self.assertTrue(all(len(e.targets) == 3 for e in examples))

    def test_holdout_is_never_indexed_for_training(self):
        with tempfile.TemporaryDirectory() as temp, contextlib.redirect_stdout(io.StringIO()):
            holdout = self.write_queue(Path(temp), 'holdout')
            with self.assertRaisesRegex(ValueError, '盲测'):
                stage_report.report([holdout], write_index=True)
            self.assertFalse((Path(temp) / 'round-results.csv').exists())

    def test_report_and_training_index_roundtrip(self):
        # A tiny native archive, including a p99 pass that misses its RPS target.
        with tempfile.TemporaryDirectory() as temp, contextlib.redirect_stdout(io.StringIO()):
            root = Path(temp)
            folder = self.write_queue(root, 'pilot')
            self.assertEqual(stage_report.report([folder], write_index=True), 0)
            _, rows = read_attempts(root)
            self.assertEqual(len(rows), 24)
            self.assertEqual(sum(r['strict_front_met'] is False for r in rows.values()), 4)
            with self.assertRaises(FileExistsError):
                stage_report.report([folder], write_index=True)
            with self.assertRaises(ValueError):
                stage_report.report([folder, folder])
            path = folder / 'results/0/run-001/default/attempt.json'
            data = json.loads(path.read_text())
            data['technical_valid'] = False
            path.write_text(json.dumps(data))
            self.assertEqual(stage_report.report([folder]), 1)

    @staticmethod
    def write_batch(batch, point):
        f, b, r = point
        cfg = dict(case='mixed' if f else 'back', cpus=[0], runtime_s=30, schedulers={},
                   synchronization={}, front_mode='fixed_rps', rps=r, rps_tolerance=0.02,
                   latency_limit_us=30000, front=dict(worker_threads=f, locking=True), back=dict(threads=b))
        snapshot = dict(parameters=cfg, machine=dict(cpuinfo='', uname=['Linux', 'vm', 'test'], os_release='', power={}),
                        program_sha256={}, timing_validation={}, online_cpus='0')
        batch.mkdir(parents=True)
        (batch / 'mixtest.json').write_text(json.dumps(cfg))
        (batch / 'snapshot.json').write_text(json.dumps(snapshot))
        with (batch / 'summary.csv').open('w', newline='') as stream:
            for i, p in enumerate(stage_report.POLICIES):
                result = dict(run=1, policy=p, avg_rps=r if i else (0 if f else None),
                              request_p99_us=200 if f else None, back_events_s=100, valid=True, error='')
                if not i:
                    writer = csv.DictWriter(stream, fieldnames=result)
                    writer.writeheader()
                writer.writerow(result)
                att = dict(case=cfg['case'], cpu_affinity=[0], parameters=cfg, technical_valid=True,
                           technical_error='', result=result, back_native=dict(total_events=3000),
                           execution=dict(children=dict(back=dict(resources=dict(cpu_time_s=30)))))
                path = batch / 'run-001' / p
                path.mkdir(parents=True)
                (path / 'attempt.json').write_text(json.dumps(att))
