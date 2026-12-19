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
