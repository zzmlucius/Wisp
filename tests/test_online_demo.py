'''Small offline tests. Run from Wisp root, without sudo.'''
import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from Agent.Model.Switcher.online_demo import Gate, observation_schema, rows
from Agent.Model.features import POLICIES, Sample
from Agent.Model.pairwise.rules import SWITCH_THRESHOLD
from Agent.Model.predictor import PairwisePolicyPredictor


class OnlineTest(unittest.TestCase):
    def test_pairwise_window_after_switch(self):
        # No supported candidates: the real predictor must hold, but only after 5 valid samples.
        obs = dict(metrics={'cpu': {'aggregation': 'mean'}}, version=1, policy_order=list(POLICIES),
                   feature_names=['cpu', *('policy_' + name for name in POLICIES)],
                   window=dict(samples=5, min_gap_s=0.5, max_gap_s=1.5))
        schema = dict(observation=obs, task='pairwise', version=1, switch_threshold=SWITCH_THRESHOLD,
                      feature_names=[*obs['feature_names'], *('candidate_' + name for name in POLICIES)])
        predictor = PairwisePolicyPredictor(SimpleNamespace(n_features_in_=9, classes_=[0, 1]),
                                            schema, 'fixture', [])
        self.assertIs(observation_schema(predictor), obs)
        ns = 10**9
        data = [Sample(i*ns, 1.0, {'cpu': 0}, {'cpu': ('ok', (i-1)*ns, i*ns)}) for i in range(2, 8)]
        before = predictor.predict_policy('scx_lavd', data[:-1], bounds=(2*ns, 6*ns))
        self.assertIsNone(before['predicted_policy'])
        after = predictor.predict_policy('scx_lavd', data, bounds=(2*ns, 7*ns))
        self.assertEqual(after['predicted_policy'], 'scx_lavd')
        self.assertEqual(after['window_start_ns'], 2*ns)

    def test_gate(self):
        gate = Gate()

        def observe(second, target='scx_lavd', delay=0):
            end = second * 10**9
            return gate.check(dict(predicted_policy=target, window_start_ns=end - 5*10**9,
                                   window_end_ns=end), 'default', 0, end + delay)

        self.assertEqual(observe(6), 'wait_second')
        self.assertEqual(observe(7), 'cooldown')
        self.assertEqual(observe(10), 'wait_second')
        self.assertEqual(observe(10), 'discard')
        self.assertEqual(observe(11), 'wait_second')
        self.assertEqual(observe(12, None), 'no_recommendation')
        self.assertEqual(observe(13), 'wait_second')
        self.assertEqual(observe(14, 'scx_rusty'), 'wait_second')
        self.assertEqual(observe(15, 'scx_rusty'), 'ready')
        self.assertEqual(observe(16, 'default'), 'unchanged')
        self.assertEqual(observe(16), 'discard')
        self.assertEqual(observe(17, delay=2*10**9), 'discard')

    def test_pairing(self):
        with TemporaryDirectory() as temp:
            path = Path(temp)
            metric = dict(unit='%', scope='machine', source='test')
            schema = dict(window=dict(interval_ns=10**9), metrics=dict(cpu=metric))
            meta = dict(clock='CLOCK_MONOTONIC', interval_ns=10**9, columns=[dict(name='cpu', **metric)])
            (path / 'workload-meta.json').write_text(json.dumps(meta))
            with (path / 'workload.csv').open('w', newline='') as f:
                csv.writer(f).writerows([['timestamp_monotonic_ns', 'dt_s', 'cpu'], [20, 1, 0],
                                         [30, 1, ''], [40, 1, 2]])
            with (path / 'workload-status.jsonl').open('w') as f:
                for t in (20, 30, 41):
                    print(json.dumps(dict(timestamp_monotonic_ns=t, indicators=[['ok', t-1, t]])), file=f)
            stream = rows(path, SimpleNamespace(schema=schema), lambda: True)
            self.assertEqual(next(stream).values['cpu'], 0)
            self.assertIsNone(next(stream).values['cpu'])
            with self.assertRaisesRegex(ValueError, 'Unpaired'):
                next(stream)


if __name__ == '__main__':
    unittest.main()
