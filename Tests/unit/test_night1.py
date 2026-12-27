import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from Tests import night1


class FirstNightTests(unittest.TestCase):
    def test_preview_does_not_authorize_or_run(self):
        for flags, attempts in (([], 140), (['--pilot-only'], 24), (['--two-blocks'], 280),
                                (['--rebase'], 48), (['--boundary'], 64)):
            with contextlib.redirect_stdout(io.StringIO()) as out, \
                    patch.object(night1.fine.queue, 'Authorization') as auth, \
                    patch.object(night1.fine, 'main') as queue:
                self.assertEqual(night1.main(['--preview', *flags]), 0)
                self.assertIn(f'共 {attempts} 次', out.getvalue())
                auth.assert_not_called()
                queue.assert_not_called()

    def simulate(self, *, fault=None, quality=False, mode='--two-blocks'):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'Mixbench').mkdir()
            (root / 'Mixbench/mixtest.vm.json').write_text('{}')
            output = root / 'output'
            calls, reports = [], []

            def execute(args, *, output_dir, authorization):
                self.assertIs(authorization, auth.return_value.__enter__.return_value)
                self.assertIn('--headless', args)
                check = '--check-ready' in args
                calls.append(output_dir.name)
                output_dir.mkdir(parents=True)
                state = 'ready' if check else 'completed_with_invalid_results'
                if fault and not check:
                    state = fault
                (output_dir / 'status.json').write_text(json.dumps({'status': state}))
                return 1  # Exceeding p99 is possible even on a cleanly completed run.

            def report(folders, write_index):
                reports.append(([f.name for f in folders], write_index))
                print('anchor check')
                return int(quality)

            with patch.object(night1.fine, 'BENCH', root), \
                    patch.object(night1.os, 'getuid', return_value=1000), \
                    patch.object(night1.os, 'uname') as uname, \
                    patch.object(night1.fine.queue, 'Authorization') as auth, \
                    patch.object(night1.fine, 'main', side_effect=execute), \
                    patch.object(night1.stage_report, 'report', side_effect=report), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                uname.return_value.release = '6.18.66-wisp618'
                code = night1.main([mode, '--output', str(output)])
                auth.assert_called_once()
            state = json.loads((output / 'status.json').read_text())
            self.assertEqual((output / 'summary.txt').read_text().count('anchor check'), len(reports))
            return code, state, calls, reports

    def test_overnight_uses_one_authentication_and_excludes_readiness_attempt(self):
        code, state, calls, reports = self.simulate()
        self.assertEqual((code, state['status']), (0, 'completed'))
        self.assertEqual(calls, ['check', 'pilot-block-01', 'coarse-block-01',
                                 'pilot-block-02', 'coarse-block-02'])
        self.assertEqual([paths for paths, index in reports if index], [calls[1:]])
        self.assertEqual(reports[-1], (calls[2::2], False))

    def test_quality_stop_does_not_start_coarse(self):
        code, state, calls, reports = self.simulate(quality=True)
        self.assertEqual((code, state['status']), (1, 'quality_stop'))
        self.assertEqual(calls, ['check', 'pilot-block-01'])
        self.assertEqual(len(reports), 1)

    def test_incomplete_block_never_advances(self):
        code, state, calls, reports = self.simulate(fault='failed')
        self.assertEqual((code, state['status']), (2, 'failed'))
        self.assertEqual(calls, ['check', 'pilot-block-01'])
        self.assertEqual(reports, [])

    def test_rebase_never_indexes_or_continues_after_drift(self):
        for stage in ('rebase', 'boundary'):
            for stop in (True, False):
                code, state, calls, reports = self.simulate(mode='--' + stage, quality=stop)
                self.assertEqual(code, int(stop))
                self.assertEqual(calls, ['check', stage + '-block-01'] + ([] if stop else [stage + '-block-02']))
                self.assertFalse(any(index for _, index in reports))
