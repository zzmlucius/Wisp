"""Synthetic archived tables exercise grouped supervision without launching a workload."""
import importlib.util
import math
from pathlib import Path
import tempfile
import unittest

from ..data.records import read_csv, write_csv
from ..features import POLICIES, Sample, observation_contract, read_json, write_json
from ..outcomes.dataset import load_examples
from ..outcomes.models import PressureLookup
from ..predictor import PolicyPredictor
from ..Switcher.mapping import Gate

DEFAULT, LAVD, BPF, RUSTY = POLICIES
NS = 10**9


class OutcomeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dataset = ds = Path(temp.name) / "data"
        (ds / "main").mkdir(parents=True)
        obs = observation_contract()
        write_json(ds / "main/feature_schema.json", {"observation": obs})
        config = dict(kernel=["Linux", "test", "6.18.66-wisp618"], cpus=[0, 1], os_release="openEuler")
        configs = {str(i): config for i in range(6)}
        write_json(ds / "configurations.json", configs)
        write_json(ds / "folds.json", {"mixed": {k: int(k) % 2 for k in configs}})
        runs, windows = [], []
        for cid in configs:
            for batch, passed in (("first", {LAVD, RUSTY}), ("second", set())):
                for name in POLICIES:
                    uid = f"{cid}/{batch}/{name}"
                    valid = name != BPF
                    runs.append(dict(case="mixed", run_id=uid, config_id=cid, scheduler=name,
                                     batch_id=batch, round=1, target_rps=1000, rps_tolerance=.02,
                                     actual_rps=1000 if name in passed else 900, latency_limit_us=30000,
                                     request_p99_us=30000, back_events_s=200 if name == RUSTY else 100,
                                     technical_valid=valid, strict_front_met=name in passed if valid else "",
                                     main_window_start_ns=NS, main_window_end_ns=6*NS))
                    if valid:
                        windows.append(dict(run_id=uid, config_id=cid, case="mixed", current_policy=name,
                                            window_start_ns=NS, window_end_ns=6*NS,
                                            **dict.fromkeys(obs["metrics"], 10 + POLICIES.index(name)),
                                            **{"policy_" + p: int(name == p) for p in POLICIES}))
        write_csv(ds / "run_evidence.csv", list(runs[0]), runs)
        write_csv(ds / "main/windows.csv", list(windows[0]), windows)

    def test_multiple_passes_all_failures_masks_and_batch_boundaries(self):
        schema, _, rows = load_examples(self.dataset, "main")
        self.assertEqual(len(schema["metrics"]), 3)
        first, lavd, rusty, second = rows[:4]
        self.assertEqual(first.vector, [10, 10, 10, 1, 0, 0, 0])
        self.assertEqual(first.targets.keys(), {LAVD, RUSTY})
        self.assertEqual(first.targets[LAVD].rescue, 1)
        self.assertEqual(first.targets[RUSTY].rescue, 1)
        self.assertIsNone(first.targets[RUSTY].log_gain)
        self.assertEqual(lavd.targets[DEFAULT].harm, 1)
        self.assertEqual(lavd.targets[RUSTY].both_pass, 1)
        self.assertAlmostEqual(rusty.targets[LAVD].log_gain, -math.log(2))
        self.assertEqual(second.targets[LAVD].rescue, 0)
        self.assertEqual(second.targets[LAVD].both_pass, 0)

    def test_lookup_counts_distinct_configs_and_rejects_extrapolation(self):
        schema, _, rows = load_examples(self.dataset, "main")
        model = PressureLookup(rows, schema["feature_names"], 2)
        x = rows[0].vector
        result, outside = model.score_many([DEFAULT, DEFAULT], [x, [11, *x[1:]]])
        self.assertEqual(result[LAVD].support, 5)
        self.assertEqual(result[LAVD].rescue, .5)
        self.assertIsNone(result[BPF])
        self.assertTrue(all(o is None for o in outside.values()))

    def test_prevent_candidate_or_duplicate_windows(self):
        path = self.dataset / "main/windows.csv"
        rows = read_csv(path)
        write_csv(path, list(rows[0]), [*rows, rows[0]])
        with self.assertRaisesRegex(ValueError, "Mismatched observation"):
            load_examples(self.dataset, "main")
        rows[0]["policy_default"] = "0"
        write_csv(path, list(rows[0]), rows)
        with self.assertRaisesRegex(ValueError, "Mismatched observation"):
            load_examples(self.dataset, "main")

    @unittest.skipUnless(importlib.util.find_spec("sklearn"), "scikit-learn not installed")
    def test_train_load_and_score_latest_observation(self):
        from ..outcomes.train import train
        out = self.dataset.parent / "model"
        train(self.dataset, out)
        model = PolicyPredictor.load(out)
        obs = model.schema["observation"]
        samples = [Sample(i*NS, 1., dict.fromkeys(obs["metrics"], 10),
                          dict.fromkeys(obs["metrics"], ("ok", (i-1)*NS, i*NS))) for i in range(2, 7)]
        window = model.score_actions(DEFAULT, samples, bounds=(NS, 6*NS))
        self.assertEqual(window.actions[LAVD].support, 6)
        self.assertIsNone(window.actions[BPF])
        self.assertEqual(window.start_ns, NS)
        self.assertEqual(window.end_ns, 6*NS)
        self.assertIsNone(model.predict_policy(DEFAULT, samples[:4])["predicted_policy"])
        self.assertIn(Gate().check(window, DEFAULT, NS, 6*NS), ("wait_second", "unchanged"))
        for result in read_csv(out / "heldout.csv"):
            self.assertEqual(int(result["fold"]), int(result["config_id"]) % 2)
        schema = read_json(out / "feature_schema.json")
        schema["observation"]["feature_names"][:2] = reversed(obs["feature_names"][:2])
        write_json(out / "feature_schema.json", schema)
        with self.assertRaisesRegex(ValueError, "Incompatible"):
            PolicyPredictor.load(out)

    def test_pairs_use_the_source_state_and_balance_directions(self):
        from ..outcomes.joint import pairs, weights

        _, _, rows = load_examples(self.dataset, "main")
        by_direction = pairs(rows)
        first = by_direction[0]
        self.assertEqual(first.source.current, DEFAULT)
        self.assertEqual(first.target, LAVD)
        self.assertEqual(first.vector, [10, 10, 10, 1, 0, 0, 0, 0, 1, 0, 0])
        self.assertEqual(first.outcome.front_gain, 1)
        self.assertEqual(next(p.outcome.front_gain for p in by_direction
                              if p.source.current == LAVD and p.target == DEFAULT), -1)
        self.assertEqual(weights([first, first, by_direction[1], by_direction[-1]]), [.5, .5, 1., 2.])

    @unittest.skipUnless(importlib.util.find_spec("sklearn"), "scikit-learn not installed")
    def test_joint_backends_share_hold_and_export_pair_gains(self):
        from ..outcomes.train import train

        for backend in ("forest", "lightgbm", "xgboost"):
            if backend != "forest" and not importlib.util.find_spec(backend):
                continue
            with self.subTest(backend=backend):
                out = self.dataset.parent / backend
                report = train(self.dataset, out, "joint-" + backend)
                predictor = PolicyPredictor.load(out)
                obs = predictor.schema["observation"]
                samples = [Sample(i*NS, 1., dict.fromkeys(obs["metrics"], 11),
                                  dict.fromkeys(obs["metrics"], ("ok", (i-1)*NS, i*NS))) for i in range(2, 7)]
                scored = predictor.score_actions(LAVD, samples)
                action, result = Gate().evaluate(scored, LAVD, NS, 6*NS)
                self.assertIn(action, ("unchanged", "wait_second"))
                scores = result["raw_scores"]
                self.assertEqual(set(scores), set(POLICIES))
                self.assertIsNone(scores[BPF])
                for candidate in (DEFAULT, RUSTY):
                    estimate = scored.actions[candidate]
                    self.assertAlmostEqual(estimate.hold_score, scores[LAVD])
                    self.assertAlmostEqual(estimate.front_gain, scores[candidate] - scores[LAVD])
                # This tiny fixture verifies the supervised ratio and routing, not an exact fit.
                self.assertTrue(math.isfinite(scored.actions[RUSTY].log_gain))
                self.assertEqual(scored.actions[RUSTY].gain_support, 6)
                self.assertIsNone(scored.actions[DEFAULT].log_gain)
                self.assertEqual(predictor.predict_policy(LAVD, samples)["raw_scores"], scores)
                audit = read_csv(out / "heldout_actions.csv")
                self.assertEqual(len(audit), 72)
                forward = next(a for a in audit if a["run_id"] == f"0/first/{LAVD}" and a["candidate"] == RUSTY)
                self.assertAlmostEqual(float(forward["log_gain"]), math.log(2))
                self.assertGreater(report["gain_error"]["front_gain"]["pairs"], 0)
                # The fixture has no passing default window to learn the harm branch from.
                self.assertTrue(all(o is None for o in predictor.scores_for_vector(
                    DEFAULT, [10, 10, 10, 1, 0, 0, 0]).values()))
