import contextlib
import csv
from decimal import Decimal
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

from Tests import Finegraintest as fine, stage_report, staged
from Tests.development import policy_report, review_refine
from Tests.development.stage_evaluation import cpu_diagnostics, workload_coverage
from Agent.Switcher.mapping import MappingConfig
from Agent.Model.data.records import read_csv
from Agent.Model.outcomes.dataset import load_examples
from Agent.Model.pairwise import prepare_pairwise
from Agent.Model.pairwise.prepare_pairwise import read_attempts


class StageTests(unittest.TestCase):
    def test_budget_and_counterbalance(self):
        centres = ['4/4/220', '4/8/450', '4/14/800', '8/14/800', '8/8/350', '14/14/1050']
        for stage, batches in zip(staged.STAGES, (6, 29, 20, 11, 11, 6, 8), strict=True):
            focus = centres if stage == 'refine' else []
            first = staged.configurations(stage, 1, focus)
            self.assertEqual(len(first), batches)
            self.assertEqual(first[0], (None, 14 if stage in staged.INDEPENDENT else 8, None))
            self.assertEqual(first[-1], first[0])
            self.assertEqual(len(set(first)), batches - 1)
            self.assertEqual(staged.configurations(stage, 2, focus), first[::-1])
        self.assertEqual(sum(staged.budget_seconds(n) * 2 for n in (6, 29, 11)), 605 * 60)
        self.assertEqual(staged.configurations('transfer', 1), staged.configurations('holdout', 1))
        for f, b in staged.HOLDOUT:
            self.assertNotIn((f, b), {(x, y) for x, y, _ in fine.CONFIGURATIONS})
        self.assertTrue(set(staged.grid()).isdisjoint(staged.PILOT))
        self.assertTrue(set(staged.BOUNDARY).isdisjoint(fine.CONFIGURATIONS))
        self.assertTrue({(f, b, 300) for f in (4, 8) for b in (8, 14)} <= set(staged.BOUNDARY))
        self.assertEqual(set(staged.REBASE) & set(staged.BOUNDARY), {(14, 4, 650)})

    def test_rebase_controls_catch_default_drift_hidden_by_policy_median(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            root = Path(tmp)
            folders = [self.write_queue(root, 'rebase', i, []) for i in (1, 2)]
            self.assertEqual(stage_report.report(folders), 0)
            with self.assertRaisesRegex(ValueError, '训练索引'):
                stage_report.report(folders, write_index=True)
            self.assertFalse((root / 'round-results.csv').exists())
            path = folders[-1] / 'results/0/run-001/default/attempt.json'
            att = json.loads(path.read_text())
            att['execution']['children']['back']['resources']['cpu_time_s'] *= 1.5
            path.write_text(json.dumps(att))
            self.assertEqual(stage_report.report(folders), 1)
            self.assertEqual(stage_report.report(folders[:1]), 0)
            with self.assertRaisesRegex(ValueError, '跨阶段'):
                stage_report.report([folders[0], self.write_queue(root, 'pilot')])
            boundary = [self.write_queue(root, 'boundary', i, []) for i in (1, 2)]
            self.assertEqual(stage_report.report(boundary), 0)
            with self.assertRaisesRegex(ValueError, '跨阶段'):
                stage_report.report([folders[0], boundary[1]])
            with self.assertRaisesRegex(ValueError, '训练索引'):
                stage_report.report(boundary, write_index=True)

    def test_cpu_diagnostics_separate_workload_time_and_machine_steal(self):
        execution = dict(children={'front': {}, 'back': {}}, released_monotonic_s=100,
                         side_samples=[dict(monotonic_s=100+t, front=dict(cpu_time_s=4*t),
                                            back=dict(cpu_time_s=6*t)) for t in (3, 10, 28)],
                         cpu_ticks_start=dict(total=100, steal=10), cpu_ticks_end=dict(total=300, steal=60))
        self.assertEqual(cpu_diagnostics(execution), dict(workload_cpu_cores=10, vm_steal_pct=25))
        execution['cpu_ticks_end']['steal'] = 1
        execution['side_samples'].pop()
        self.assertEqual(cpu_diagnostics(execution), dict(workload_cpu_cores=None, vm_steal_pct=None))

    def test_quality_stop_counts_only_known_opportunities_and_never_scores(self):
        from Agent.Model.outcomes.replay import Trace

        model = Mock()
        model.outside.side_effect = lambda name, vector: ["cpu_psi_some_pct"] if vector[0] else []
        traces, records, blocks = {}, [], {}
        for i, pattern in enumerate(("?---", "----", "+---", "-++-")):
            blocks[str(i)] = {"points": {"14/14/300": pattern}}
            for name, sign in zip(stage_report.POLICIES, pattern, strict=True):
                uid = f"{i}/{name}"
                records.append(dict(point="14/14/300", run_id=uid, policy=name,
                                    outcome={"+": "pass", "-": "p99", "?": "technical_error"}[sign],
                                    front_excess_s=2.2 if sign == "?" else .1, front_limit_s=1.5,
                                    p99_us={"+": 20000, "-": 50000, "?": 120000}[sign]))
                if sign != "?":
                    traces[uid] = Trace(0, [None, ([name == "scx_rusty"], (1, 2))])
        report = workload_coverage(records, {"blocks": blocks}, traces, model)["14/14/300"]
        model.score_with_reference.assert_not_called()
        self.assertEqual(report["complete"], 3)
        self.assertEqual(report["all_fail"], 1)
        self.assertEqual(report["rescue_from_default"], 1)
        self.assertEqual(report["return_to_default"], 1)
        self.assertEqual(report["back_comparable"], 1)
        self.assertEqual(report["p99_ms"], [20., 50.])
        self.assertEqual((report["measured"], report["with_windows"], report["fully_outside"]), (15, 15, 4))
        self.assertEqual([r["run_id"] for r in report["timing_failures"]], ["0/default"])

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

    def write_queue(self, root, stage, block=1, focus=None):
        folder = root / (f"{stage}-block-{block:02}" if focus is not None else stage)
        folder.mkdir(parents=True)
        plan = dict(stage=stage, block=block, focus=focus or [], rounds_per_batch=1)
        (folder / 'group.json').write_text(json.dumps(plan))
        jobs = []
        for i, point in enumerate(staged.configurations(stage, block, focus or [])):
            self.write_batch(folder / 'results' / str(i), point)
            jobs.append(dict(status='completed', result_directories=[f'/vm/results/{i}']))
        (folder / 'status.json').write_text(json.dumps(dict(status='completed', jobs=jobs)))
        return folder

    def test_refine_review_keeps_missing_windows_separate_from_failures_and_exclusions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, dest = Path(tmp) / 'queues', Path(tmp) / 'report'
            focus = ['14/14/1800']
            for block in (1, 2):
                self.write_queue(root, 'refine', block, focus)
            path = root / 'refine-block-01/results/1/run-001/default/attempt.json'
            att = json.loads(path.read_text())
            att['technical_valid'] = False
            path.write_text(json.dumps(att))
            configs, _ = review_refine.read_blocks(root, 'refine', focus)
            reserved = {k for k, cfg in configs.items() if cfg['rps'] == 1800}
            env = dict(kernel='test', os_release='', cpus=[0])
            model = Mock()
            candidate = {'fixture': model}, {}, reserved, {}, env, MappingConfig()
            with patch.object(review_refine, 'candidates', return_value=candidate):
                report = review_refine.evaluate(root, 'refine', focus, dest, dest)
            model.score_with_reference.assert_not_called()
            self.assertEqual(report['attempts'], 40)
            self.assertEqual(len(report['controls']), 8)
            self.assertEqual(set(report['excluded_configs']), reserved)
            self.assertEqual(len(report['issues']), 16)
            self.assertEqual(list(report['issues'].values()).count('missing_outcome'), 1)
            self.assertNotIn('centres', report['models']['fixture'])
            score = report['models']['fixture']['neighbors']['default']
            self.assertEqual((score['windows'], score['no_window'], score['fully_unsupported']), (3, 3, 0))
            self.assertEqual(score['switches'], 0)
            self.assertTrue(all(r['reason'] == 'missing_window' for r in read_csv(dest / 'fixture.csv')))
            self.assertFalse((root / 'round-results.csv').exists())
            with self.assertRaisesRegex(ValueError, 'development'):
                review_refine.read_blocks(root, 'holdout', [])

    def test_quality_stop_inspects_all_attempts_without_model_or_training_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Path(tmp) / 'host'
            name = 'next.j2keth9y'
            archives = host / 'TestData/overnight'
            root = Path(tmp) / 'guest' / name / 'output/queues'
            dest = host / 'results' / name / 'review'
            focus = ['14/14/1800', '14/14/1050']
            folder = self.write_queue(root, 'refine', 1, focus)
            state = dict(status='quality_stop', plan=[['refine', 1], ['refine', 2]],
                         focus=focus, source='night1.Lz0E9F7Q', finished=[folder.name])
            (root.parent / 'status.json').write_text(json.dumps(state))
            for i in (1, 2):
                path = folder / f'results/{i}/run-001/default/attempt.json'
                att = json.loads(path.read_text())
                att.update(technical_valid=False, technical_error='front timing failed')
                path.write_text(json.dumps(att))
            def scp(argv):
                self.assertEqual(argv[:3], ['scp', '-r', '--'])
                self.assertTrue(argv[3].endswith(f'/bench/overnight/{name}/output'))
                shutil.copytree(root.parent, Path(argv[4]) / 'output')
                return 0

            runner = review_refine.after_night1
            with (patch.object(review_refine, 'candidates') as models,
                  patch.object(review_refine, 'ARCHIVES', archives),
                  patch.object(review_refine, 'RESULTS', host / 'results'),
                  patch.object(runner, 'ROOT', host),
                  patch.object(runner.subprocess, 'check_output', return_value=json.dumps([name, state])) as ssh,
                  patch.object(runner.subprocess, 'call', side_effect=scp) as copy,
                  contextlib.redirect_stdout(io.StringIO()) as log):
                review_refine.main([name, '--fetch'])
                review_refine.main([name, '--fetch'])
            copy.assert_called_once()
            ssh.assert_called_once()
            models.assert_not_called()
            self.assertIn('四方可比 4/6', log.getvalue())
            self.assertIn('front timing failed', log.getvalue())
            report = json.loads((dest / 'summary.json').read_text())
            self.assertTrue(report['diagnostic_only'])
            self.assertFalse(report['models'])
            quality = report['quality']
            block = quality['blocks']['refine-block-01']
            self.assertEqual((block['complete'], block['total']), (4, 6))
            self.assertEqual(quality['mixed_by_policy']['default'], {'rps': 4, 'technical_error': 2})
            self.assertEqual(quality['missing'][0]['reason'], 'front timing failed')
            self.assertEqual(list(quality['control_cpu_eps'].values()), [100, 100])
            self.assertEqual(len(read_csv(dest / 'attempts.csv')), 32)
            self.assertFalse((archives / name / 'queues/round-results.csv').exists())

    def test_cross_night_drift_is_detected_even_when_both_new_blocks_are_stable(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, root, dest = (Path(tmp) / n for n in ('night1', 'next', 'report'))
            focus = ['14/14/1800']
            for block in (1, 2):
                self.write_queue(src, 'coarse', block, [])
                folder = self.write_queue(root, 'refine', block, focus)
                for path in folder.glob('results/*/run-001/*/attempt.json'):
                    data = json.loads(path.read_text())
                    if data['case'] == 'back':
                        data['execution']['children']['back']['resources']['cpu_time_s'] *= 3
                    elif data['result']['policy'] == 'default':
                        data['technical_valid'] = False
                    path.write_text(json.dumps(data))
            with patch.object(review_refine, 'candidates') as models:
                report = review_refine.evaluate(root, 'refine', focus, dest, dest, reference=src)
            models.assert_not_called()
            self.assertTrue(report['diagnostic_only'])
            self.assertAlmostEqual(report['comparison']['ratio'], 1/3)
            matched = read_csv(dest / 'matched.csv')
            self.assertEqual(len(matched), 24)  # two controls and one shared point, four policies, twice
            row = next(r for r in matched if r['point'] != 'back' and r['policy'] == 'default')
            self.assertEqual(row['outcome'], 'technical_error')
            self.assertEqual(row['actual_rps'], '')
            self.assertEqual(row['reference_valid'], '2')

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

    def test_policy_report_replays_confirmations_and_guards_blind_stages(self):
        from types import SimpleNamespace
        from Agent.Model.outcomes.replay import Trace
        from Agent.Model.scoring import Outcome

        def score(policies, vectors):
            self.assertEqual(set(policies), {"default"})
            result = [dict(scx_lavd=Outcome(.7, 0., .1, 5), scx_bpfland=None, scx_rusty=None)
                      for _ in vectors]
            return result, result

        def observe(root, configs, records, schema, *, selected):
            traces = {}
            for r in records:
                r["raw_interval_ms"] = None
                if r["policy"] == "default" and r["point"] != "back":
                    r["raw_interval_ms"] = 1000
                    steps = 3 if r["block"].endswith("01") else 2
                    windows = [([1], ((i+1)*10**9, (i+6)*10**9)) for i in range(steps)]
                    traces[r["run_id"]] = Trace(10**9, windows)
            return traces, {}

        env = dict(kernel="test", os_release="", cpus=[0])
        model = SimpleNamespace(score_with_reference=score, outside=lambda *_: [])
        predictor = SimpleNamespace(model=model, model_name="test", schema={"observation": {}}, environment=env)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            queues = root / "queues"
            folders = [self.write_queue(queues, "holdout", i, []) for i in (1, 2)]
            meta = root / "model_metadata.json"
            meta.write_text(json.dumps(dict(training_config_ids=["unrelated"])))
            policy = SimpleNamespace(predictor=predictor, policy_id="frozen", directory=root,
                                     mapping=MappingConfig(confirmations=3), interval_ms=500)
            with (patch.object(policy_report, "load_frozen", return_value=policy),
                  patch.object(policy_report, "observe_traces", observe)):
                dest = root / "report"
                report = policy_report.evaluate(folders, root, dest)
                self.assertEqual(report["matched"]["default"]["passes"], 9)
                self.assertEqual(report["matched"]["default"]["median_first_ready_s"], 7)
                self.assertEqual(report["matched"]["scx_lavd"]["no_window"], 18)
                self.assertEqual(len(read_csv(dest / "decisions.csv")), 72)
                self.assertIn("采集间隔不同", (dest / "report.md").read_text())
                self.assertFalse((queues / "round-results.csv").exists())
                with self.assertRaisesRegex(ValueError, "覆盖"):
                    policy_report.evaluate(folders, root, dest)
                incomplete = policy_report.evaluate(folders[:1], root, root / "partial")
                self.assertTrue(incomplete["diagnostics"])
                self.assertFalse((root / "partial/decisions.csv").exists())
                independent = [self.write_queue(queues, "rebase", i, []) for i in (1, 2)]
                report = policy_report.evaluate(independent, root, root / "independent")
                self.assertEqual(report["matched"]["default"]["windows"], 8)
                self.assertTrue(report["quality"]["rebase"]["stable"])
                boundary = [self.write_queue(queues, "boundary", i, []) for i in (1, 2)]
                report = policy_report.evaluate(boundary, root, root / "boundary")
                self.assertEqual(report["matched"]["default"]["windows"], 12)
                self.assertTrue(report["quality"]["boundary"]["stable"])
                self.assertEqual(report["quality"]["workload_coverage"]["8/8/300"]["rescue_from_default"], 2)
                with self.assertRaisesRegex(ValueError, "不能指定首晚"):
                    policy_report.evaluate(independent, root, root / "ref", reference=root)
                pilot = self.write_queue(queues, "pilot", 2, [])
                with self.assertRaisesRegex(ValueError, "同一阶段"):
                    policy_report.evaluate([folders[0], pilot], root, root / "mixed")
                cid = read_csv(dest / "decisions.csv")[0]["config_id"]
                meta.write_text(json.dumps(dict(training_config_ids=["other"], archive_config_ids=[cid])))
                with self.assertRaisesRegex(ValueError, "开发配置"):
                    policy_report.evaluate(folders, root, root / "leaked")

    def test_shadow_cohort_forecasts_and_blind_guard(self):
        from types import SimpleNamespace
        from Agent.Model.outcomes.replay import Trace
        from Agent.Model.scoring import Outcome

        calls = []

        def snapshot(name, confirmations, excluded):
            folder = root / name
            folder.mkdir()
            (folder / "model_metadata.json").write_text(json.dumps(dict(
                training_config_ids=excluded[:1], archive_config_ids=excluded[1:])))

            def score(policies, vectors):
                calls.append(name)
                result = []
                for current in policies:
                    scores = {p: None for p in stage_report.POLICIES if p != current}
                    scores["scx_rusty"] = Outcome(.8, 0., .1, 5, log_gain=.1, gain_support=3)
                    if name == "base":
                        scores["scx_bpfland"] = Outcome(.1, 0., .1, 5, log_gain=.2, gain_support=3)
                    else:
                        scores["scx_bpfland"] = Outcome(.1, 0., .1, 5)
                        scores["default" if current == "scx_lavd" else "scx_lavd"] = Outcome(0., 0., .1, 5)
                    result.append(scores)
                return result, result

            model = SimpleNamespace(score_with_reference=score, outside=lambda *_: [])
            predictor = SimpleNamespace(model=model, model_name=name, schema={"observation": {}},
                                        environment=dict(kernel="test", os_release="", cpus=[0]))
            return SimpleNamespace(predictor=predictor, policy_id=name, directory=folder,
                                   mapping=MappingConfig(confirmations=confirmations), interval_ms=1000)

        def observe(root, configs, records, schema, *, selected):
            traces = {}
            for r in records:
                r["raw_interval_ms"] = None
                if (r["config_id"] in selected and r["point"] != "back" and
                        r["policy"] in {"default", "scx_lavd"}):
                    r["raw_interval_ms"] = 1000
                    steps = 3 if r["block"].endswith("01") else 2
                    windows = [([1], ((i+1)*10**9, (i+6)*10**9)) for i in range(steps)]
                    traces[r["run_id"]] = Trace(10**9, windows)
            return traces, {}

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            queues = root / "queues"
            folders = [self.write_queue(queues, "rebase", i, []) for i in (1, 2)]
            attempts = policy_report.read_stage(folders)[3]
            excluded = sorted({r["config_id"] for r in attempts.values() if r["case"] == "mixed"})[:2]
            base, shadow = snapshot("base", 3, []), snapshot("shadow", 2, excluded)
            dest = root / "evaluation"
            snapshots = {p.directory: p for p in (base, shadow)}
            with (patch.object(policy_report, "load_frozen", side_effect=snapshots.__getitem__),
                  patch.object(policy_report, "observe_traces", observe)):
                def evaluate(queues, output=dest, other=shadow):
                    return policy_report.evaluate(queues, base.directory, output, shadows=[other.directory],
                                                  mapping_study=True)

                for stage in ("holdout", "transfer"):
                    blind = [self.write_queue(queues, stage, 1, [])]
                    with self.assertRaisesRegex(ValueError, "盲测"):
                        policy_report.evaluate(blind, base.directory, dest, shadows=[shadow.directory])
                    with self.assertRaisesRegex(ValueError, "盲测"):
                        policy_report.evaluate(blind, base.directory, dest, mapping_study=True)
                with self.assertRaisesRegex(ValueError, "重复"):
                    evaluate(folders, other=base)
                shadow.interval_ms = 250
                with self.assertRaisesRegex(ValueError, "采集间隔"):
                    evaluate(folders)
                shadow.interval_ms = 1000
                stopped = evaluate(folders[:1], root / "stopped")
                self.assertTrue(stopped["diagnostics"])
                self.assertNotIn("comparison", stopped)
                self.assertNotIn("mapping_study", stopped)
                self.assertEqual(len(stopped["quality"]["workload_coverage"]), 4)
                self.assertFalse((root / "stopped/comparison.csv").exists())
                report = evaluate(folders)
            self.assertEqual(calls, ["base", "shadow"])  # no second fit or inference for the audit
            self.assertEqual(report["excluded_configs"], excluded)
            a, b = report["comparison"]
            self.assertEqual(a["matched"]["default"]["windows"], 4)
            self.assertEqual(a["missed_rescues"]["default"]["held"], 2)
            self.assertEqual(b["vs_primary"]["default"]["added"], 2)
            self.assertEqual(b["matched"]["scx_bpfland"]["no_window"], 4)
            self.assertEqual(b["available_error"]["front_gain"]["pairs"], 24)
            self.assertEqual(a["available_error"]["log_gain"]["pairs"], 8)
            for item in (a, b):
                self.assertEqual(item["common_error"]["front_gain"]["pairs"], 16)
                self.assertEqual(item["common_error"]["log_gain"]["pairs"], 4)
            self.assertEqual(len(read_csv(dest / "comparison.csv")), 32)
            forecasts = read_csv(dest / "forecasts.csv")
            self.assertEqual(len(forecasts), 96)
            self.assertEqual(sum(r["common_back"] == "True" for r in forecasts), 8)
            self.assertEqual(sum(r["source"] == "missing_window" for r in forecasts), 48)
            self.assertEqual(report["mapping_study"]["confirmations=1"]["added"], 2)
            settings = read_csv(dest / "mapping_study.csv")
            alternatives = [r for r in settings if r["setting"] == "confirmations=1"]
            self.assertEqual(len(alternatives), 16)
            self.assertEqual(sum(r["reason"] == "missing_window" for r in alternatives), 8)
            self.assertTrue(all(r["target"] == r["current"] for r in alternatives
                                if r["reason"] == "missing_window"))
            self.assertFalse((queues / "round-results.csv").exists())

    def test_policy_report_detects_stable_but_slow_controls(self):
        previous = [dict(point="back", policy="default", config_id="same", outcome="control",
                         back_eps=1000, back_events_per_cpu_s=125) for _ in range(4)]
        current = [dict(p, back_eps=340, back_events_per_cpu_s=42.5) for p in previous]
        with (patch.object(policy_report, "read_stage", return_value=("coarse", {1, 2}, {}, {})),
              patch.object(policy_report, "audit_attempts", return_value=(previous, {}))):
            result = policy_report.compare_capacity(Path("night1/queues"), current)
            self.assertFalse(result["comparable"])
            self.assertAlmostEqual(result["ratios"]["events_s"], .34)
            current[0]["config_id"] = "other"
            self.assertIsNone(policy_report.compare_capacity(Path("night1/queues"), current)["comparable"])

    def test_paired_report_resamples_whole_configurations(self):
        # Two opposite outcomes inside each config cancel in every resample.
        rows = [dict(config_id=cfg, current="default", complete=True, fold=block,
                     after=block == 1, passing="default" if block == 2 else "scx_lavd")
                for cfg in ("a", "b", "c") for block in (1, 2)]
        result = policy_report.paired_deltas(rows)["default"]
        self.assertEqual((result["configs"], result["delta_pp"], result["interval_pp"]), (3, 0, [0, 0]))
        self.assertTrue(result["opposite_signs"])
        self.assertIsNone(policy_report.paired_deltas(rows[:2])["default"]["interval_pp"])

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
