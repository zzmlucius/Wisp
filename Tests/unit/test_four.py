"""Private simulated sysfs + real unprivileged control pipes, no scheduler privileges."""
from contextlib import ExitStack
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from Agent.Preload.four.controller import FourController
from Agent.Model.four import DIRECTIONS
from Agent.Model.features import POLICIES
from Agent.Model.scoring import Outcome, ScoredWindow
from Agent.Switcher.mapping import Gate, MappingConfig, select
from Agent.Switcher.switcher import Switcher
from Tests.Bench.Compile.compilebench_runner import policy
from Tests.Bench.Compile.compilebench_runner.interrupts import Interrupts
from Tests.four.four_costs import complete, pairs
from Tests.four.four_matrix import TOUR, handoffs

FIXTURE = r"""#!/usr/bin/env python3
from pathlib import Path
import os, sys
root = Path(__file__).parent
name = Path(__file__).name
assert sys.argv[1:] == ['--wisp-preload']
os.write(0, b'READY 1 2 3\n')
if os.read(0, 1) != b'A':
    sys.exit(0)
if (root/'fail').exists():
    print('ERROR: Arena READ access at unmapped address', file=sys.stderr)
    sys.exit(2)
assert (root/'state').read_text() == 'disabled'
ops = root/'root/ops'
try:
    ops.write_text(name)
    seq = root/'enable_seq'
    seq.write_text(str(int(seq.read_text())+1))
    (root/'switch_all').write_text('1')
    (root/'state').write_text('enabled')
    os.write(0, b'ATTACHED 1\n')
    os.read(0, 1)
finally:
    ops.unlink(missing_ok=True)
    (root/'switch_all').write_text('0')
    (root/'state').write_text('disabled')
"""


def mapping(strict=False):
    measured = {'default->scx_lavd': dict(front_loss_s=10, back_loss_s=.79),
                'scx_lavd->default': dict(front_loss_s=0, back_loss_s=.08)}
    return complete(MappingConfig(), {p: [.2,.3] for p in POLICIES[1:]}, measured,
                    dict.fromkeys(measured, 'measured'), strict=strict)


class FourDecisions(unittest.TestCase):
    def test_all_directions_and_hold(self):
        config, sources, _ = mapping()
        self.assertEqual(len(pairs()), 6)
        self.assertEqual(len(sources), 12)
        self.assertEqual(set(config.switch_costs), DIRECTIONS)
        self.assertEqual(sum(v.startswith('proxy') for v in sources.values()), 10)
        with self.assertRaises(ValueError):
            mapping(strict=True)
        for key in DIRECTIONS:
            a, b = key.split('->')
            choices = {p: Outcome(float(p == b), 0., 0., 3) for p in POLICIES if p != a}
            w = ScoredWindow(a, 0, 10, 'outcomes', choices, shared_hold=True)
            result = select(w, config)
            self.assertEqual(result['predicted_policy'], b)
            self.assertTrue(all(result['gains'].values()))
            self.assertEqual(set(w.policy_scores()), set(POLICIES))
            unchanged = {p: Outcome(0., 0., 1., 3, 0., 3) for p in choices}
            self.assertEqual(select(replace(w, actions=unchanged),config)['predicted_policy'], a)
            gate = Gate(config, initial=False)
            self.assertNotEqual(gate.evaluate(w, a, 0, 10)[0], 'ready')
            self.assertNotEqual(gate.evaluate(replace(w, end_ns=10**9), a, 0, 10**9)[0], 'ready')


class FourWorkers(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        (self.root/'root').mkdir()
        for k, v in dict(state='disabled', switch_all='0', enable_seq='0').items():
            (self.root/k).write_text(v)
        paths = {p:self.root/p.removeprefix('scx_') for p in POLICIES[1:]}
        for path in paths.values():
            path.write_text(FIXTURE)
            path.chmod(0o700)
        read = policy.read

        def fixture(path):
            if str(path).startswith('/proc/'):
                return 'ext.enabled : ' + read(self.root/'switch_all')
            return read(path)

        self.stack.enter_context(patch.object(policy, 'read', fixture))
        specs = {p:dict(ops=path.name) for p,path in paths.items()}
        self.ctrl = FourController(specs, self.root, Interrupts(), paths, prefix=[], timeout=2, settle=.06)
        self.ctrl.root = self.root
        for slot in self.ctrl.slots.values():
            slot.root = self.root
        self.stack.callback(self.ctrl.close)
        self.ctrl.open()
        self.sw = Switcher(self.ctrl, self.root/'scheduler.log', mapping=mapping()[0])

    def switch(self, target):
        return self.sw.apply(dict(predicted_policy=target, window_start_ns=self.sw.confirmed_ns,
                                  window_end_ns=time.monotonic_ns()))

    def test_all_twelve_handoffs(self):
        self.assertTrue(all(s.call('status')['prepared'] for s in self.ctrl.slots.values()))
        for target in TOUR[1:]:
            self.assertEqual(self.switch(target), 'switched')
            self.assertEqual(self.sw.policy, target)
            self.assertEqual(self.switch(target), 'unchanged')
            self.ctrl.verify(self.sw.state)
        self.ctrl.close()
        rows = handoffs(self.root, list(zip(TOUR, TOUR[1:])))
        self.assertEqual({x['source']+'->'+x['target'] for x in rows}, DIRECTIONS)
        self.assertEqual(len(rows), 12)
        self.assertTrue(all(x['begin_ns'] <= x['observed_ns'] <= x['confirmed_ns'] for x in rows))
        self.assertEqual(self.ctrl.initial()['state'], 'disabled')
        for s in self.ctrl.slots.values():
            events = [json.loads(line) for line in (s.directory/'preload.jsonl').read_text().splitlines()]
            self.assertEqual(sum(e.get('hit',False) for e in events), 3)
            self.assertEqual(s.process.poll(), 0)

    def test_attach_failure_recovers_default(self):
        (self.root/'fail').touch()
        with self.assertLogs('Agent.Switcher.switcher', level='ERROR') as logs:
            self.assertEqual(self.switch('scx_bpfland'), 'fallback')
        self.assertRegex(' '.join(logs.output), 'scx_bpfland.*Arena READ.*scheduler-controller.log')
        self.assertFalse(self.ctrl.active)
        self.assertEqual(self.ctrl.initial()['state'], 'disabled')

    def test_exit_while_active(self):
        self.assertEqual(self.switch('scx_rusty'), 'switched')
        self.ctrl.close()
        self.assertEqual(self.ctrl.initial()['state'], 'disabled')
