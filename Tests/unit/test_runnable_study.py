"""The new study must change only the run-queue sampling rule."""
import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from Agent.Switcher.voting import settings
from Tests.preload import preload_study, preload_report, runnable_study
from Tests.competition import plan


class SnapshotTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.meta = dict(interval_ns=10**9, columns=[dict(name='runnable_per_cpu')],
                         runnable_sampling=runnable_study.SAMPLING)
        self.t0 = 10**9
        self.t1 = 2*10**9
        self.first = dict(timestamp_monotonic_ns=self.t0, indicators=[['baseline', self.t0, self.t0+1]],
                          runnable_samples=[])
        times = [self.t0 + i*250_000_000 for i in range(1, 5)]
        self.entry = dict(timestamp_monotonic_ns=self.t1, indicators=[['ok', times[0], self.t1+1]],
                          runnable_samples=[[t, t+1, x] for t, x in zip(times, [1.3, .4, .3, 1.3])])

    def check(self, value=.4):
        with (self.root/'workload.csv').open('w', newline='') as stream:
            csv.writer(stream).writerows([['timestamp_monotonic_ns', 'runnable_per_cpu'],
                                          [self.t0, ''], [self.t1, value]])
        with (self.root/'workload-status.jsonl').open('w') as stream:
            for record in [self.first, self.entry]:
                print(json.dumps(record), file=stream)
        return runnable_study.check_trace(self.root, self.meta, True)

    def test_exact_lower_median_and_full_span(self):
        self.assertEqual(self.check(), dict(complete=1, incomplete=0))
        for value in (1.3, .85, .3):
            with self.assertRaises(ValueError):
                self.check(value)
        self.entry['indicators'][0][1] = self.t1
        with self.assertRaises(ValueError):
            self.check()

    def test_corruption_and_wrong_mode_are_rejected(self):
        self.check()
        with self.assertRaises(ValueError):
            runnable_study.check_trace(self.root, self.meta, False)
        self.entry['runnable_samples'][1] = self.entry['runnable_samples'][0]
        with self.assertRaises(ValueError):
            self.check()
        self.entry['runnable_samples'].pop()
        with self.assertRaises(ValueError):
            self.check()

    def test_missed_first_slot_and_incomplete_second(self):
        self.entry['runnable_samples'][0][0] = self.t0 + 100_000_000
        self.entry['indicators'][0][1] = self.t0 + 100_000_000
        with self.assertRaises(ValueError):
            self.check()
        self.entry['indicators'][0][0] = 'incomplete'
        with self.assertRaisesRegex(ValueError, '没有完整运行队列记录'):
            self.check('')


class ComparisonTest(unittest.TestCase):
    def setUp(self):
        self.base = dict(points=['14/4/650', '4/14/300', '4/8/300'], decision=settings(), window={})
        self.item = dict(self.base, runnable_sampling=runnable_study.SAMPLING)

    def test_arms_and_blind_plan(self):
        study = preload_study
        jobs = list(study.roster(study.schedules(self.item, 'compare')))
        self.assertEqual(len(jobs), 36)
        self.assertEqual(sum(m == 'median' for _, _, m in jobs[::2]), 9)
        self.assertEqual({m for _, _, m in jobs}, {'snapshot', 'median'})
        self.assertEqual(sum(block['scenario'].count('BA') for _, block, m in jobs if m == 'median'), 6)
        self.assertEqual(study.schedules(self.item, 'blind'), study.schedules(self.base, 'blind'))
        self.assertIn('ABA', [b['scenario'] for b in study.schedules(self.item, 'smoke')['smoke']['blocks']])

    def test_lost_return_does_not_count_cleanup(self):
        rows = []
        for mode in ('snapshot', 'median'):
            for i, point in enumerate('ABA', 1):
                lost = i == 3 and mode == 'median'
                current = 'scx_lavd' if i == 3 else 'default'
                after = 'scx_lavd' if i == 2 or lost else 'default'
                rows.append(dict(mode=mode, block=1, phase=i, point=point, from_b=i == 3,
                                 decisions=60, unsupported=60 if lost else 0, initial=current, after=after,
                                 switches=int(current != after), target=after if current != after else None,
                                 hit=i == 2, decision_s=3, passed=not lost, request_p99_us=1000, back_events_s=5))
        s = preload_report.comparison(rows, vote=True, rq=True)
        self.assertEqual(s['sampling']['median']['misses'], [[1, 3]])
        self.assertEqual(s['sampling']['median']['unsupported'], 1)
        self.assertEqual(s['sampling']['snapshot']['returned'], 1)
        self.assertEqual(s['whole']['harmed'], 1)
        self.assertNotIn('可进入', s['assessment'])
        rows[-1].update(target='default', after='default', switches=1, unsupported=0, passed=True)
        self.assertIn('可进入', preload_report.comparison(rows, rq=True)['assessment'])
        rows[-1].update(initial='default', target=None, switches=0)
        self.assertNotIn('可进入', preload_report.comparison(rows, rq=True)['assessment'])

    def test_preload_both_use_vote_only_one_aggregates(self):
        from unittest.mock import patch
        from types import SimpleNamespace
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for mode in ('snapshot', 'median', 'auto'):
                folder = root/mode
                data = dict(self.item, study='compare')
                def fake(*args, **kwargs):
                    for name in ('workload.csv', 'workload-status.jsonl', 'workload-meta.json'):
                        (folder/name).touch()
                    (folder/'decisions.jsonl').write_text('{"action":"unchanged","predicted_policy":"default"}\n')
                    list(kwargs['driver'](None))
                    return dict(wall_s=1, startup_s=0)

                def phases(folder, configs, owner, interrupts, rows):
                    rows.append({})
                    yield True

                with patch('Tests.competition.live.default_state', return_value={}), \
                     patch('Tests.competition.live.phases', side_effect=phases), \
                     patch('Agent.Preload.runtime.run', side_effect=fake) as run:
                    preload_study.automatic(folder, data, dict(id=1), mode, [{}], SimpleNamespace(), {}, None)
                self.assertTrue(run.call_args.kwargs['vote'])
                self.assertTrue(run.call_args.kwargs['warm'])
                self.assertEqual(run.call_args.kwargs['runnable_median'], mode != 'snapshot')
                self.assertTrue(plan.read(folder/'result.json')['restored'])
                saved = plan.read(folder/'result.json')['trace_sha256']
                self.assertEqual(saved, runnable_study.trace_digests(folder))
                (folder/'workload.csv').write_text('modified')
                self.assertNotEqual(saved, runnable_study.trace_digests(folder))
