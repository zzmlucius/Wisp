from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from Tests.preload.review_candidate import review, tail_counts


class ReviewTests(unittest.TestCase):
    def test_completion_buckets_are_unsorted_and_half_open(self):
        requests = [(20, 31000), (30, 31000), (1, 30000), (10, 31000), (5, 31000)]
        row = tail_counts(requests, 30000, (10, 20, 30))
        self.assertEqual(row, dict(requests=5, over_limit=4, allowance=0, headroom=-4,
                                   before_request=1, loading=1, settling=1, after_confirm=1))

    def test_native_percentile_budget(self):
        for size in (99, 100, 101, 200):
            result = tail_counts([(i, 31000 if i == 0 else 30000) for i in range(size)], 30000)
            self.assertEqual(result['headroom'], size // 100 - 1)
            self.assertNotIn('loading', result)

    def test_invalid_clock_or_missing_data(self):
        with self.assertRaises(ValueError):
            tail_counts([(1, 2)], 30000, (1, 5, 4))
        with self.assertRaises(ValueError):
            tail_counts([], 30000)

    def test_cannot_write_into_sources_or_replace_previous_report(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for out in (root, root/'archive/sub', root/'candidate/sub'):
                with self.assertRaises(ValueError):
                    review(root/'archive', root/'candidate', out)
