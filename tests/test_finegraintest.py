import copy
import contextlib
import io
import json
from itertools import product
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from Tests import Finegraintest as fine


class FinegrainTests(unittest.TestCase):
    def test_hour_groups_cover_matrix_once_and_preserve_complete_rounds(self):
        self.assertEqual(len(fine.GROUPS), 18)
        flattened = [cfg for group in fine.GROUPS for cfg in group]
        self.assertEqual(flattened, list(fine.CONFIGURATIONS))
        self.assertEqual(len(set(flattened)), 72)
        for group in fine.GROUPS:
            self.assertEqual(len(group), 4)
            self.assertEqual(len({(front, back) for front, back, _ in group}), 1)
            attempts = len(group) * fine.queue.ROUNDS_PER_BATCH * len(fine.POLICIES)
            self.assertEqual(attempts, 48)
            self.assertEqual(attempts * (fine.RUNTIME_S + fine.COOLDOWN_S)
                             + (len(group) - 1) * fine.BATCH_REST_S, 3015)

    def test_list_groups_needs_no_privileges_or_preflight(self):
        output = io.StringIO()
        with patch.object(fine.os, 'getuid', return_value=0), \
             patch.object(fine, 'prepare_jobs') as prepare, \
             contextlib.redirect_stdout(output):
            self.assertEqual(fine.main(['--list-groups']), 0)
        prepare.assert_not_called()
        self.assertIn('18 组', output.getvalue())
        self.assertIn('RPS 1250,1500,1750,2000', output.getvalue())

    def test_invalid_or_missing_group_fails_before_preflight(self):
        for args in ([], ['--group', '0'], ['--group', '19'], ['--group', '1', '--all']):
            with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()), \
                 self.assertRaises(SystemExit) as exc:
                fine.main(args)
            self.assertEqual(exc.exception.code, 2)

    def test_selected_group_uses_supplied_config_and_writes_only_four_jobs(self):
        base = {'case': 'mixed', 'front': {}, 'back': {}, 'runtime_s': 60,
                'rps': 1000, 'cpus': [0, 1], 'cooldown_s': 30}
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            source = directory / 'vm.json'
            source.write_text(json.dumps(base))
            with patch.object(fine, 'load_config', side_effect=lambda path: json.loads(path.read_text())) as load, \
                 patch.object(fine.collector, 'prepare', return_value={'files': [str(fine.BPF_OBJECT)]}), \
                 patch.object(fine, 'scheduler_specs', return_value={}), \
                 patch.object(fine.queue, 'commands', return_value={}):
                jobs = fine.prepare_jobs(directory, {'AC/online': '1'},
                    configurations=fine.GROUPS[17], settings_path=source)
            self.assertEqual(load.call_args_list[0].args, (source,))
            self.assertEqual(len(list((directory / 'inputs').glob('*.json'))), 4)
            self.assertEqual([(j['config']['front']['worker_threads'],
                               j['config']['back']['threads'], j['config']['rps']) for j in jobs],
                             list(fine.GROUPS[17]))
            self.assertEqual(json.loads(source.read_text()), base)

    def test_private_configs_cover_the_entire_matrix(self):
        base = {
            'case': 'mixed', 'front': {'worker_threads': 14, 'locking': True},
            'back': {'threads': 14, 'cpu_max_prime': 20000}, 'runtime_s': 60,
            'rps': 1000, 'cooldown_s': 30, 'cpus': [4, 5], 'latency_limit_us': 30000,
        }
        original = copy.deepcopy(base)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            def load(path):
                return copy.deepcopy(base) if path == fine.SETTINGS else json.loads(path.read_text())
            with patch.object(fine, 'load_config', side_effect=load), \
                 patch.object(fine.collector, 'prepare', return_value={'binary': '/bin/false', 'files': [str(fine.BPF_OBJECT)]}), \
                 patch.object(fine, 'scheduler_specs', return_value={}), \
                 patch.object(fine.queue, 'commands', return_value={}):
                jobs = fine.prepare_jobs(root, {'AC/online': '1'})

            self.assertEqual(base, original)
            self.assertEqual(fine.RPS_VALUES, (250, 500, 750, 1000, 1250, 1500, 1750, 2000))
            self.assertEqual(len({j['name'] for j in jobs}), len(jobs))
            self.assertEqual(len(jobs) * len(fine.POLICIES) * 3, 864)
            self.assertEqual([(j['config']['front']['worker_threads'],
                               j['config']['back']['threads'], j['config']['rps']) for j in jobs],
                             list(product(fine.THREADS, fine.THREADS, fine.RPS_VALUES)))
            for job in jobs:
                cfg = job['config']
                self.assertEqual(cfg['runtime_s'], 30)
                self.assertEqual(cfg['cooldown_s'], 30)
                self.assertEqual(cfg['back']['cpu_max_prime'], 20000)
                self.assertEqual(cfg['latency_limit_us'], 30000)
                self.assertEqual(cfg['_collector']['prefix'], fine.PREFIX)
                self.assertTrue(cfg['_collector_required'])
                self.assertTrue(cfg['_collector']['authorized'])
                self.assertFalse(cfg['collector']['runqueue_verified'])
                self.assertEqual(cfg['results_dir'], str(root/'results'))
                self.assertTrue(Path(job['config_file']).is_file())


if __name__ == '__main__':
    unittest.main()
