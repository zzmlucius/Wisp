"""Public release entry points should work before fetching any private results."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from Agent.Model.features import read_json
from Agent.Model.four import FROZEN, DIRECTORY, ROOT
from Agent.Switcher.__main__ import configure
from Tests.four import four_run, verify
from Tests.origins import annotate


def options(**overrides):
    args = dict(policy=FROZEN, residence_s=None, alpha=None, min_gain=None, sample_interval_ms=None)
    return SimpleNamespace(**(args | overrides))


class Release(unittest.TestCase):
    def test_test_catalog_matches_source_notes(self):
        catalog = read_json(ROOT/'TestData/catalog.json')
        for folder, record in catalog.items():
            with self.subTest(folder=folder):
                note = (ROOT/folder/'SOURCE.txt').read_text(encoding='utf-8')
                self.assertIn(record['purpose'], note)
                for entry in record['entry']:
                    self.assertIn(entry, note)
                    if entry.startswith('Tests/'):
                        self.assertTrue((ROOT/entry.split()[0]).exists(), entry)
                for dest in record['data']:
                    self.assertIn(dest, note)
        for project in (ROOT/'Tests/Bench').glob('*'):
            for example in project.glob('*.example.json'):
                actual = (project/read_json(example)['results_dir']).resolve()
                self.assertEqual(actual, ROOT/'TestData/Bench'/project.name/'results')

    def test_release(self):
        verify.verify(read_json(ROOT/'config.json'))
        self.assertFalse(any(f.startswith('TestData/') for f in four_run.sources()))

    def test_tuning_only_changes_runtime(self):
        frozen = FROZEN.read_bytes()
        base, first = configure(options())
        for interval in (250, 500):
            policy, second = configure(options(residence_s=45, alpha=.3, min_gain=.08, sample_interval_ms=interval))
            self.assertEqual(base.policy_id, policy.policy_id)
            self.assertNotEqual(first['runtime_id'], second['runtime_id'])
            self.assertEqual(policy.mapping.residence_s, 45)
            self.assertEqual(policy.interval_ms, interval)
            self.assertTrue(second['customized'])
            self.assertFalse(second['runnable_median'])
        self.assertTrue(first['runnable_median'])
        self.assertFalse(first['customized'])
        self.assertEqual(frozen, FROZEN.read_bytes())

    def test_reject_invalid_settings_before_any_controller(self):
        for args in (options(alpha=0), options(residence_s=-1), options(min_gain=float('inf')),
                     options(sample_interval_ms=100), options(policy=DIRECTORY/'four.json')):
            with self.assertRaises(ValueError):
                configure(args)

    def test_source_on_fetched_folder(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)/'showcase.12345678'
            folder.mkdir()
            (folder/'status.json').write_text('{"study":"four-retest"}')
            annotate(folder)
            self.assertIn('Tests/four.sh', (folder/'SOURCE.txt').read_text())
            (folder/'SOURCE.txt').write_text('previous')
            annotate(folder)
            self.assertEqual('previous', (folder/'SOURCE.txt').read_text())
