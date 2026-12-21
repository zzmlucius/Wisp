"""Run from either the standalone kit or the Wisp checkout, without Linux APIs."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from . import plan, report
from .__main__ import main


class PortableTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'demo'
        self.schedule = plan.build('full', None, 618)

    def test_interrupted_auto_preserves_completed_trials(self):
        schedule = plan.build('smoke', 1, 618)
        order = ['scx_bpfland', 'default', 'auto', 'scx_lavd', 'scx_rusty']
        schedule['blocks'][0]['order'] = order
        plan.demo(schedule, self.root)
        block = self.root / 'block-01'
        path = block / 'auto' / 'result.json'
        trial = plan.read(path)
        trial.update(status='failed', error='KeyboardInterrupt', restored=True,
                     phases=[], decisions=0, switches=0)
        plan.save(path, trial)
        for mode in order[3:]:
            (block / mode).rename(self.root / mode)

        with redirect_stdout(StringIO()):
            self.assertEqual(main(['report', str(self.root)]), 1)
        summary = plan.read(self.root / 'report.json')
        self.assertEqual((summary['planned'], summary['common']), (1, 0))
        self.assertEqual(summary['missing'], {
            'scx_bpfland': 0, 'default': 0, 'auto': 1, 'scx_lavd': 1, 'scx_rusty': 1})
        self.assertEqual(summary['best_fixed'], [])
        self.assertEqual(summary['best_comparisons'], {})
        self.assertEqual(summary['worst_vs_default'], {})
        self.assertIn('无法定位退化', (self.root / 'report.md').read_text(encoding='utf-8'))
        errors = {t['mode']: t['error'] for t in summary['failed_trials']}
        self.assertEqual(set(errors), set(order[2:]))
        interrupted = [m for m in errors if errors[m] == 'KeyboardInterrupt']
        self.assertEqual(interrupted, ['auto'])
        stages = (self.root / 'report.md').read_text(encoding='utf-8').split('## 分阶段对照')[1]
        self.assertIn('| default | 0 | 0 | 0 | — | 0 / 0 | 0 | — | — |', stages)
        self.assertNotIn('### 升压', stages)
        self.assertNotIn('### 降压', stages)

    def _first_block(self):
        plan.demo(plan.build('full', 1, 618), self.root)
        return [r for r in report.load(self.root)[1] if r['block'] == 1]

    def test_best_fixed_tie_uses_only_common_phases(self):
        rows = self._first_block()
        outcomes = {'auto': (True, True, True), 'default': (True, False, True),
                    'scx_lavd': (False, True, False), 'scx_rusty': (False, False, None),
                    'scx_bpfland': (False, False, False)}
        for row in rows:
            row['passed'] = outcomes[row['mode']][row['phase'] - 1]
        s = report.summarize(rows)
        self.assertEqual(s['common'], 2)
        self.assertEqual(s['common_pass']['auto'], 2)
        self.assertCountEqual(s['best_fixed'], ['default', 'scx_lavd'])
        self.assertEqual(s['comparisons']['default']['paired'], 3)
        self.assertCountEqual(s['best_comparisons'], s['best_fixed'])
        for r in s['best_comparisons'].values():
            self.assertEqual((r['paired'], r['delta_pp']), (2, 50))

    def test_zero_denominators_skip_only_affected_ratios(self):
        self.assertIsNone(report.paired([])['delta_pp'])
        auto = dict(passed=True, back_events_s=110, request_p99_us=8000)
        zero = dict(passed=True, back_events_s=0, request_p99_us=0)
        r = report.paired([(auto, zero)])
        self.assertEqual((r['both_pass'], r['progress_n'], r['latency_n']), (1, 0, 0))
        self.assertIsNone(r['back_gain_pct'])
        self.assertIsNone(r['p99_drop_pct'])
        r = report.paired([(auto, dict(zero, back_events_s=100)),
                           (auto, dict(zero, request_p99_us=10000))])
        self.assertEqual((r['progress_n'], r['latency_n']), (1, 1))
        self.assertAlmostEqual(r['back_gain_pct'], 10)
        self.assertAlmostEqual(r['p99_drop_pct'], 20)

    def test_repeated_rps_pairs_by_phase(self):
        rows = self._first_block()
        for row in rows:
            row['passed'] = row['phase'] != (3 if row['mode'] == 'auto' else 1)
        auto = [r for r in rows if r['mode'] == 'auto']
        self.assertEqual(auto[0]['target_rps'], auto[2]['target_rps'])
        s = report.summarize([r for r in rows if r['mode'] != 'auto'] + auto[::-1])
        self.assertEqual((s['planned'], s['common']), (3, 3))
        r = s['comparisons']['default']
        self.assertEqual((r['paired'], r['rescued'], r['harmed'], r['both_pass']), (3, 1, 1, 1))
        self.assertEqual(r['delta_pp'], 0)

    def test_stage_report_preserves_missing_pairs(self):
        plan.demo(self.schedule, self.root, missing=True)
        with redirect_stdout(StringIO()):
            report.generate(self.root)
        stages = plan.read(self.root / 'report.json')['by_stage']
        self.assertEqual(set(stages), {'start', 'up', 'down'})
        for s in stages.values():
            self.assertEqual(s['planned'], 6)
            self.assertEqual(s['comparisons']['default']['paired'], 6)
            self.assertEqual(s['comparisons']['scx_rusty']['paired'], s['common'])
            self.assertNotIn('best_fixed', s)
        self.assertEqual(sum(s['common'] for s in stages.values()), 17)

    def test_return_stages_follow_thread_direction(self):
        rows = self._first_block()
        for row in rows:
            row.update(target_rps=1050, back_threads=(14, 4, 14)[row['phase'] - 1],
                       passed=row['mode'] != 'auto' or row['phase'] != 2)
        stages = report.summarize_stages('return', rows[::-1])
        self.assertEqual(stages['down']['comparisons']['default']['harmed'], 1)
        self.assertEqual(stages['up']['comparisons']['default']['harmed'], 0)

    def test_stage_markdown_matches_missing_pairs(self):
        plan.demo(self.schedule, self.root, missing=True)
        with redirect_stdout(StringIO()):
            summary = report.generate(self.root)
        text = (self.root / 'report.md').read_text(encoding='utf-8')
        sections = text.split('## 分阶段对照')[1].split('\n### ')[1:]
        self.assertEqual(len(sections), 3)
        for section, key, title in zip(sections, ('start', 'up', 'down'), ('起始', '升压', '降压')):
            stage = summary['by_stage'][key]
            self.assertTrue(section.startswith(f"{title}（计划 6 段，五方可比 {stage['common']} 段）"))
            for mode in plan.FIXED:
                r = stage['comparisons'][mode]
                self.assertIn(f"| {mode} | {r['paired']} | {r['auto_pass']} | {r['fixed_pass']} | "
                              f"{r['delta_pp']:+.2f} 个百分点 |", section)

    def test_stage_markdown_labels_return_by_threads(self):
        plan.demo(self.schedule, self.root)
        config, rows, stats = report.load(self.root)
        for row in rows:
            row.update(target_rps=1050, back_threads=(14, 4, 14)[row['phase'] - 1])
        summary = dict(**stats, **report.summarize(rows), by_stage=report.summarize_stages('return', rows))
        text = report.render(dict(config, profile='return'), summary)
        self.assertIn('按后台线程数的变化方向分类', text)
        self.assertIn('### 升压', text)
        self.assertIn('### 降压', text)
        self.assertNotIn('### 持平', text)

    def test_report_highlights_use_distinct_denominators(self):
        plan.demo(self.schedule, self.root, missing=True)
        with redirect_stdout(StringIO()):
            report.generate(self.root)
        data = plan.read(self.root / 'report.json')
        text = (self.root / 'report.md').read_text(encoding='utf-8')
        first, best = text.split('## 总体对照')[0].split('### 全程最佳固定策略')
        self.assertIn('### 默认策略', first)
        self.assertIn(f"对比 `default`，Agent 达标 {data['comparisons']['default']['auto_pass']}/18", first)
        self.assertEqual(data['common_default']['paired'], 17)
        self.assertEqual(data['common_default']['fixed_pass'], data['common_pass']['default'])
        self.assertIn(f"对比 `default`，Agent 达标 {data['common_pass']['auto']}/17", first)
        self.assertTrue(data['best_fixed'])
        for mode in data['best_fixed']:
            self.assertIn(f"对比 `{mode}`，Agent 达标 {data['common_pass']['auto']}/17", best)
        for stage in data['by_stage'].values():
            self.assertNotIn('best_comparisons', stage)

    def test_named_workloads_do_not_assume_rps_is_pressure(self):
        plan.demo(plan.build('full', 1, 618), self.root)
        config, rows, stats = report.load(self.root)
        for r in rows:
            track = 'ABA' if r['block'] == 1 else 'BAB'
            is_a = track[r['phase'] - 1] == 'A'
            r.update(scenario=track, front_workers=14 if is_a else 8, back_threads=4 if is_a else 14,
                     target_rps=650 if is_a or r['block'] == 2 else 300,
                     passed=is_a or r['mode'] != 'auto', actual_rps=650 if is_a or r['block'] == 2 else 300,
                     request_p99_us=42000 if not is_a and r['mode'] == 'auto' else 20000)
        stages = report.summarize_stages('showcase', rows[::-1])
        self.assertEqual(set(stages), {'start', 'to_A', 'to_B'})
        self.assertEqual(stages['to_A']['comparisons']['default']['harmed'], 0)
        self.assertEqual(stages['to_B']['comparisons']['default']['harmed'], 2)
        worst = report.worst_vs_default(config, rows)
        summary = dict(**stats, **report.summarize(rows), by_stage=stages, worst_vs_default=worst)
        text = report.render(dict(config, profile='showcase'), summary)
        self.assertIn('### 转入 B', text)
        self.assertIn('轨迹 ABA，第 1 组第 2 段，目标 300 RPS，前台 8 线程，后台 14 线程', text)
        rows[0]['scenario'] = 'BAB'
        with self.assertRaisesRegex(ValueError, '负载标记不一致'):
            report.summarize_stages('showcase', rows)

    def test_undefined_ratios_are_not_reported_as_no_loss(self):
        plan.demo(plan.build('smoke', 1, 618), self.root)
        config, rows, stats = report.load(self.root)
        for r in rows:
            r.update(passed=True, back_events_s=0, request_p99_us=0)

        def render():
            return report.render(config, dict(**stats, **report.summarize(rows),
                                 by_stage=report.summarize_stages('smoke', rows),
                                 worst_vs_default=report.worst_vs_default(config, rows)))

        text = render()
        self.assertIn('无有效比率', text)
        self.assertIn('| 1 | —（0 段） | —（0 段） |', text)
        for r in rows:
            r['passed'] = False
        self.assertIn('四个固定策略均为零达标', render())

    def test_worst_front_losses_link_to_both_trials(self):
        plan.demo(plan.build('full', 1, 618), self.root)
        for folder in sorted(self.root.glob('block-*')):
            for mode in ('auto', 'default'):
                path = folder / mode / 'result.json'
                trial = plan.read(path)
                for p in trial['phases']:
                    p.update(actual_rps=p['target_rps'], request_p99_us=20000, back_events_s=100)
                if mode == 'auto':
                    trial['phases'][0].update(actual_rps=0, error='missing')
                    trial['phases'][1]['actual_rps'] *= 0.9
                    trial['phases'][2]['request_p99_us'] = 42000
                plan.save(path, trial)
        with redirect_stdout(StringIO()):
            report.generate(self.root)
        worst = plan.read(self.root / 'report.json')['worst_vs_default']
        text = (self.root / 'report.md').read_text(encoding='utf-8')
        for metric, phase, loss in [('rps_error_pp', 2, 10), ('p99_rise_ms', 3, 22)]:
            item = worst[metric]
            self.assertEqual((item['block'], item['phase']), (1, phase))
            self.assertAlmostEqual(item['loss'], loss)
            for mode in ('auto', 'default'):
                path = item[mode + '_path']
                self.assertEqual(path, f'block-01/{mode}/result.json')
                self.assertTrue((self.root / path).is_file())
                self.assertIn(f'[{mode}]({path})', text)

    def test_worst_common_pass_skips_invalid_ratios(self):
        rows = self._first_block()
        for row in rows:
            row.update(passed=True, back_events_s=100, request_p99_us=10000)
            if row['mode'] == 'default' and row['phase'] == 1:
                row.update(back_events_s=0, request_p99_us=0)
            if row['mode'] == 'auto' and row['phase'] == 2:
                row.update(back_events_s=70, request_p99_us=11000)
            if row['mode'] == 'auto' and row['phase'] == 3:
                row.update(back_events_s=90, request_p99_us=15000)
        worst = report.worst_vs_default(plan.read(self.root / 'plan.json'), rows[::-1])
        self.assertEqual(worst['back_drop_pct']['phase'], 2)
        self.assertAlmostEqual(worst['back_drop_pct']['loss'], 30)
        self.assertEqual(worst['p99_rise_pct']['phase'], 3)
        self.assertAlmostEqual(worst['p99_rise_pct']['loss'], 50)

    def test_schedule(self):
        self.assertEqual(self.schedule, plan.build('full', 3, 618))
        self.assertEqual(len(self.schedule['blocks']), 6)
        for block in self.schedule['blocks']:
            self.assertCountEqual(block['order'], plan.MODES)
        plan.demo(self.schedule, self.root)
        rows = report.load(self.root)[1]
        self.assertEqual(len(rows), 90)
        self.assertEqual(report.summarize(rows)['common'], 18)

    def test_missing_does_not_change_other_pairs(self):
        plan.demo(self.schedule, self.root, missing=True)
        summary = report.summarize(report.load(self.root)[1])
        self.assertEqual(summary['common'], 17)
        self.assertEqual(summary['comparisons']['scx_rusty']['paired'], 17)
        self.assertEqual(summary['comparisons']['default']['paired'], 18)

    def test_return_uses_thread_trajectory_even_when_every_rate_is_equal(self):
        schedule = plan.build('return', None, 618)
        self.assertCountEqual([b['back_threads'] for b in schedule['blocks']], plan.RETURN_THREADS)
        plan.demo(schedule, self.root)
        rows = report.load(self.root)[1]
        self.assertEqual(len(rows), 30)
        self.assertEqual(sum(r['back_threads'] == 4 for r in rows), 15)
        self.assertEqual({r['target_rps'] for r in rows}, {1050})
        path = self.root / 'block-01/default/result.json'
        trial = plan.read(path)
        trial['phases'][0]['back_threads'] = 1
        plan.save(path, trial)
        with self.assertRaisesRegex(ValueError, '线程'):
            report.load(self.root)
        schedule['blocks'][0]['back_threads'] = schedule['blocks'][1]['back_threads']
        with self.assertRaisesRegex(ValueError, '轨迹'):
            report.validate_plan(schedule)

    def test_showcase_reports_cold_steady_and_changing_scenarios_separately(self):
        run = plan.build('showcase', None, 618, ['8/4/300', '8/14/300'])
        self.assertEqual(len(run['blocks']), 12)
        plan.demo(run, self.root)
        with redirect_stdout(StringIO()):
            data = report.generate(self.root)
        self.assertEqual((data['common'], data['planned']), (24, 24))
        self.assertEqual({k: s['planned'] for k, s in data['by_stage'].items()},
                         {'start': 12, 'to_A': 6, 'to_B': 6})
        cases = data['scenarios']
        self.assertTrue(all('best_fixed' not in s for s in cases.values()))
        self.assertEqual((cases['A']['held'], cases['A']['hold_cases']), (3, 3))
        self.assertEqual((cases['B']['switches'], cases['B']['changes']), (3, 0))
        self.assertEqual((cases['ABA']['within_15s'], cases['ABA']['changes']), (6, 6))
        self.assertEqual((cases['BAB']['within_15s'], cases['BAB']['changes']), (5, 6))
        self.assertEqual(cases['BAB']['apply_median_s'], 5)
        self.assertLess(cases['BAB']['actual_pass'], cases['BAB']['reached'])
        page = (self.root / 'report.html').read_text()
        self.assertIn('模拟数据', page)
        self.assertEqual(page.count('class="phase"'), 24)
        block = next(b for b in run['blocks'] if b['scenario'] == 'A')
        log = plan.directory(self.root, block, 'auto') / 'decisions.jsonl'
        log.write_text(log.read_text().replace('"action": "hold"', '"action": "hold", "estimate_source": "unsupported"'))
        with redirect_stdout(StringIO()):
            a = report.generate(self.root)['scenarios']['A']
        self.assertEqual((a['unsupported'], a['held'], a['hold_cases']), (1, 2, 2))
        path = plan.directory(self.root, block, 'auto') / 'result.json'
        trial = plan.read(path)
        trial['phases'][0]['front_workers'] += 1
        plan.save(path, trial)
        with self.assertRaisesRegex(ValueError, '前台线程'):
            report.load(self.root)

    def test_showcase_missing_action_log_does_not_count_as_holding(self):
        run = plan.build('showcase', 1, 0)
        plan.demo(run, self.root)
        block = next(b for b in run['blocks'] if b['scenario'] == 'A')
        log = plan.directory(self.root, block, 'auto') / 'decisions.jsonl'
        log.write_text(log.read_text() * 2)
        with redirect_stdout(StringIO()):
            self.assertEqual(main(['report', str(self.root)]), 1)
        data = plan.read(self.root / 'report.json')
        self.assertEqual(data['common'], 8)
        self.assertEqual(data['scenarios']['A']['hold_cases'], 0)
        self.assertIn('有效决策次数', data['response']['errors'][0]['error'])

    def test_showcase_missing_and_invalid_loads(self):
        for points in (['1/4/300']*2, ['0/4/300', '8/8/300'], ['14/8/300', '15/8/300']):
            with self.assertRaises(ValueError):
                plan.build('showcase', 1, 0, points)
        run = plan.build('showcase', 1, 0)
        plan.demo(run, self.root, missing=True)
        with redirect_stdout(StringIO()):
            data = report.generate(self.root)
        self.assertEqual((data['common'], data['planned']), (7, 8))
        self.assertIn('缺测', (self.root / 'report.html').read_text())

    def test_thresholds_are_inclusive(self):
        schedule = plan.build('smoke', 1, 0)
        plan.demo(schedule, self.root)
        path = self.root / 'block-01/default/result.json'
        trial = plan.read(path)
        for rps, us, expected in [(784, 30000, True), (816, 30000, True),
                                  (817, 30000, False), (800, 30001, False)]:
            trial['phases'][0].update(actual_rps=rps, request_p99_us=us)
            plan.save(path, trial)
            rows = report.load(self.root)[1]
            self.assertIs(next(r for r in rows if r['mode'] == 'default')['passed'], expected)

    def test_reject_cross_run_and_fixed_inference(self):
        plan.demo(self.schedule, self.root)
        path = self.root / 'block-01/default/result.json'
        trial = plan.read(path)
        for bad in [dict(plan_id='another run'), dict(decisions=1), dict(mode='auto')]:
            plan.save(path, {**trial, **bad})
            with self.assertRaises(ValueError):
                report.load(self.root)

    def test_paired_directions(self):
        good = dict(passed=True, request_p99_us=10000, back_events_s=100)
        improved = dict(passed=True, request_p99_us=8000, back_events_s=110)
        bad = dict(passed=False, request_p99_us=40000, back_events_s=200)
        r = report.paired([(good, bad), (bad, good), (improved, good), (good, bad)])
        self.assertEqual((r['rescued'], r['harmed'], r['both_pass']), (2, 1, 1))
        self.assertEqual(r['delta_pp'], 25)
        self.assertAlmostEqual(r['back_gain_pct'], 10)
        self.assertAlmostEqual(r['p99_drop_pct'], 20)

    def test_rebuild_is_repeatable_and_labelled(self):
        with redirect_stdout(StringIO()):
            self.assertEqual(main(['demo', '--output', str(self.root)]), 0)
            paths = [self.root / name for name in ('report.md', 'report.json', 'phases.csv')]
            before = [p.read_bytes() for p in paths]
            self.assertEqual(main(['report', str(self.root)]), 0)
            self.assertEqual(before, [p.read_bytes() for p in paths])
            self.assertIn('模拟数据', before[0].decode('utf-8'))
            self.assertEqual(plan.read(paths[1])['source'], 'synthetic')


if __name__ == '__main__':
    unittest.main()
