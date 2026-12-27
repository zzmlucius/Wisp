"""No scheduler privileges. The fake child only updates a private sysfs fixture."""
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from Agent.Preload.controller import LavdController, ControlError
from Tests.Bench.Compile.compilebench_runner.interrupts import Interrupts
from Tests.Bench.Compile.compilebench_runner import policy


FAKE = """#!/usr/bin/env python3
from pathlib import Path
import os, signal, sys, time
root = Path(__file__).parent
assert sys.argv[1:] == ['--wisp-preload']
def set_state(active):
    ops = root/'root/ops'
    if active:
        ops.write_text('lavd')
        seq = root/'enable_seq'
        seq.write_text(str(int(seq.read_text()) + 1))
    else:
        ops.unlink(missing_ok=True)
    (root/'switch_all').write_text(str(int(active)))
    (root/'state').write_text('enabled' if active else 'disabled')
if (root/'fail').exists():
    sys.exit(1)
os.write(0, b'REA')
time.sleep(.01)
os.write(0, b'DY 10 20 30\\n')
assert os.read(0, 1) == b'A'
signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
try:
    set_state(True)
    os.write(0, b'ATTACHED 42\\n')
    os.read(0, 1)
finally:
    set_state(False)
"""


class ControllerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root/'root').mkdir()
        for name, value in dict(state='disabled', switch_all='0', enable_seq='0').items():
            (self.root/name).write_text(value)
        self.binary = self.root/'fake'
        self.binary.write_text(FAKE)
        self.binary.chmod(0o700)
        read = policy.read

        def fixture(path):
            if str(path).startswith('/proc/'):
                return 'ext.enabled : ' + read(self.root/'switch_all')
            return read(path)

        mock = patch.object(policy, 'read', fixture)
        mock.start()
        self.addCleanup(mock.stop)

    def controller(self, warm=True):
        c = LavdController({'scx_lavd': {'ops': 'lavd'}}, self.root, Interrupts(),
                           binary=self.binary, warm=warm, prefix=[], timeout=3, settle=.12)
        c.root = self.root
        self.addCleanup(c.close)
        c.open()
        return c

    def events(self, kind):
        rows = (self.root/'preload.jsonl').read_text().splitlines()
        return [r for r in map(json.loads, rows) if r['event'] == kind]

    def test_return_and_second_activation(self):
        c = self.controller()
        log = self.root/'scheduler.log'
        self.assertEqual(c.initial()['enable_seq'], '0')
        with self.assertRaises(ControlError):
            c.select('scx_rusty', log)
        for i in (1, 2):
            self.assertEqual(c.select('scx_lavd', log)['enable_seq'], str(i))
            with self.assertRaises(ControlError):
                c.call('start', index=0)
            self.assertIsNone(c.stop())
            self.assertEqual(c.select('default', log)['state'], 'disabled')
        self.assertEqual([r['hit'] for r in self.events('request')], [True, True])
        self.assertEqual(len(set(r['pid'] for r in self.events('attached'))), 2)
        self.assertEqual([r['attach_us'] for r in self.events('attached')], [42, 42])
        c.close()
        self.assertEqual(c.initial()['enable_seq'], '2')

    def test_cold_on_demand(self):
        c = self.controller(False)
        self.assertFalse(c.call('status')['alive'])
        c.select('scx_lavd', self.root/'log')
        self.assertFalse(self.events('request')[0]['hit'])
        c.close()
        self.assertEqual(c.initial()['state'], 'disabled')

    def test_dead_standby(self):
        import os
        import signal
        c = self.controller()
        os.kill(self.events('ready')[0]['pid'], signal.SIGKILL)
        for _ in range(100):
            if not c.call('status')['alive']:
                break
            time.sleep(.01)
        c.select('scx_lavd', self.root/'log')
        self.assertEqual(len(self.events('cold_fallback')), 1)
        self.assertFalse(self.events('request')[0]['hit'])

    def test_failed_load_never_attaches(self):
        (self.root/'fail').touch()
        with self.assertRaises(ControlError):
            self.controller()
        self.assertEqual((self.root/'enable_seq').read_text(), '0')


class StudyTest(unittest.TestCase):
    def setUp(self):
        self.item = dict(points=['14/4/650', '4/14/300', '4/8/300'])

    def test_overnight_order_and_same_blind_plan(self):
        from Tests.preload.preload_study import schedules, roster
        jobs = list(roster(schedules(self.item, 'overnight')))
        self.assertEqual(jobs[:36], list(roster(schedules(self.item, 'compare'))))
        self.assertEqual(jobs[36:], list(roster(schedules(self.item, 'blind'))))
        self.assertEqual(len(jobs), 216)
        self.assertEqual(sum(len(b['rates']) for _, b, _ in jobs), 432)
        self.assertEqual(sum(m == 'auto' for _, _, m in jobs[36:]), 36)

    def test_overnight_handoff(self):
        from Tests.preload.preload_study import check_handoff, plan
        meta = dict(policy_id='p', execution_id='e', binary_sha256='b')
        counts = dict(unexpected_exits=0, fallbacks=0)
        domain = dict(b_hits=3, costs=dict(warm=counts), phases=[dict(decisions=10)])
        with tempfile.TemporaryDirectory() as tmp, patch('Tests.preload.preload_report.analyze', return_value=False):
            root = Path(tmp)
            (root/'compare').mkdir()
            path = root/'compare'/'preload.json'
            record = dict(meta, domains=dict(compare=domain))
            plan.save(path, record)
            check_handoff(root, meta)
            with self.assertRaises(ValueError):
                check_handoff(root, dict(meta, binary_sha256='changed'))
            for key in ('fallbacks', 'unexpected_exits'):
                counts[key] = 1
                plan.save(path, record)
                with self.assertRaises(RuntimeError):
                    check_handoff(root, meta)
                counts[key] = 0
            domain['b_hits'] = 0
            plan.save(path, record)
            with self.assertRaises(RuntimeError):
                check_handoff(root, meta)

    def test_blind_is_separate_and_crossed(self):
        from Tests.preload import preload_study as study
        from Tests.competition import plan, report
        tracks = study.schedules(self.item, 'blind')
        self.assertEqual(len(list(study.roster(tracks))), 180)
        self.assertEqual(tracks['unseen'], tracks['transfer'])
        self.assertFalse(set(self.item['points']) & set(tracks['unseen']['points']))
        for point in study.UNSEEN:
            _, b, f = plan.parse_point(point)
            self.assertNotIn((f, b), study.staged.HOLDOUT)
            self.assertNotIn((f, b), {(x, y) for x, y, _ in study.staged.BOUNDARY})
        for data in tracks.values():
            report.validate_plan(dict(data, source='live', response_version=1,
                                      rps_tolerance=.02, latency_limit_us=30000))

    def test_schedule_balances_cold_warm(self):
        from Tests.preload.preload_study import schedules, roster
        jobs = list(roster(schedules(self.item, 'compare')))
        self.assertEqual(len(jobs), 36)
        self.assertEqual(sum(len(b['rates']) for _, b, _ in jobs), 72)
        self.assertEqual(sum(m == 'warm' for _, _, m in jobs[::2]), 9)
        self.assertEqual([b['scenario'] for _, b, _ in roster(schedules(self.item, 'smoke'))],
                         ['BAB', 'BAB'])

    def test_no_switch_and_missing_are_not_zero_latency_or_fabricated_wins(self):
        from Tests.preload.preload_report import comparison
        rows = []
        for i in range(3):
            for mode in ('cold', 'warm'):
                row = dict(mode=mode, block=i, phase=1, point='B', hit=mode == 'warm',
                           passed=mode == 'warm', request_p99_us=20000, back_events_s=1000)
                if i == 0:
                    row.update(target='scx_lavd', execute_s=5 if mode == 'cold' else .2)
                if i == 1 and mode == 'warm':
                    row['passed'] = False
                if i == 2 and mode == 'cold':
                    row['passed'] = None
                rows.append(row)
        result = comparison(rows)
        self.assertEqual(result['b_matched'], 1)
        self.assertEqual(result['b_saved_s'], 4.8)
        self.assertEqual(result['whole']['paired'], 2)
        self.assertEqual(result['whole']['delta_pp'], 50)
        self.assertEqual(result['planned'], 3)
