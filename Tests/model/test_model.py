import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from Agent.Model.multiclass.compare_models import compare
from Agent.Model.features import POLICIES, feature_schema, window_vector, write_json
from Agent.Model.multiclass.prepare_dataset import REGISTRY, prepare
from Agent.Model.data.records import observation, read_csv, read_runs, write_csv
from Agent.Model.multiclass.train_tree import PREDICTION_API_VERSION, PolicyPredictor, train


class ModelTests(unittest.TestCase):
    def make_batch(self, root, target, fastest):
        batch = root / str(target)
        batch.mkdir()
        config = {
            "case": "mixed", "front_mode": "fixed_rps", "runtime_s": 30, "cpus": [0],
            "rps": target, "rps_tolerance": 0.02, "latency_limit_us": 30000,
            "synchronization": {}, "schedulers": {},
            "front": {"worker_threads": 4}, "back": {"threads": 4},
        }
        snapshot = {
            "machine": {"uname": ["Linux"], "os_release": "fixture",
                        "cpuinfo": "model name: fixture", "power": {"profile": "balanced"}},
            "online_cpus": [0], "program_sha256": {"front": "a", "back": "b"}, "timing_validation": {},
        }
        write_json(batch / "mixtest.json", config)
        write_json(batch / "snapshot.json", snapshot)
        summary = []
        columns = [{"name": name, **metadata} for name, metadata in self.schema["metrics"].items()]
        for run in (1, 2, 3):
            for index, policy in enumerate(POLICIES):
                request_p99 = 34000 if target == 750 else 22000
                rps = target + 40 if policy == "scx_rusty" else target
                if target == 500 and policy == "default":
                    rps = 499
                if fastest is None:
                    if index == run - 1:
                        throughput = 500
                    else:
                        throughput = 100
                else:
                    throughput = 500 if policy == fastest else 100
                if policy == "scx_rusty":
                    throughput = 900
                result = {"run": run, "policy": policy, "valid": request_p99 <= 30000, "exit_code": 0,
                          "avg_rps": rps, "request_p99_us": request_p99, "back_events_s": throughput}
                summary.append(result)
                path = batch / f"run-{run:03}" / policy
                path.mkdir(parents=True)
                write_json(path / "attempt.json", {"result": result, "technical_valid": True,
                                                    "cpu_affinity": [0], "parameters": config})
                write_json(path / "workload-meta.json", {
                    "collection": {"status": "complete"}, "columns": columns, "interval_ns": 10**9,
                    "joint_process_window_ns": {"start": 10**9, "end": 8 * 10**9},
                })
                rows, statuses = [], []
                for tick in range(2, 8):
                    ts = tick * 10**9
                    values = {col["name"]: float(index) for col in columns}
                    if target == 250 and run == 1 and index == 0:
                        values["cpu_usage_mean"] = None
                    rows.append({"timestamp_monotonic_ns": ts, "dt_s": 1.0, **values})
                    statuses.append({"timestamp_monotonic_ns": ts,
                                     "indicators": [["ok", ts - 10**9, ts]] * len(columns)})
                write_csv(path / "workload.csv", list(rows[0]), rows)
                (path / "workload-status.jsonl").write_text(
                    "".join(json.dumps(status) + "\n" for status in statuses))
        write_csv(batch / "summary.csv", list(summary[0]), summary)

    def setUp(self):
        self.schema = feature_schema(REGISTRY)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.results = self.root / "input"
        self.results.mkdir()
        self.dataset = self.root / "dataset"
        for target, fastest in ((250, "scx_lavd"), (500, None), (750, "scx_bpfland")):
            self.make_batch(self.results, target, fastest)

    def test_association_label_missing_and_feature_order(self):
        coverage = prepare(self.results, self.dataset)
        self.assertEqual((coverage["labeled_configs"], coverage["trainable_runs"]), (3, 35))
        rows = read_csv(self.dataset / "dataset.csv")
        self.assertEqual(list(rows[0])[4:], self.schema["feature_names"])
        self.assertEqual({row["target_policy"] for row in rows if row["run_id"].startswith("250/")},
                         {"scx_lavd"})
        self.assertNotIn("250/run-001/default", {row["run_id"] for row in rows})
        self.assertTrue(any(row["run_id"] == "750/run-001/scx_rusty" for row in rows))
        fallback = [row for row in rows if row["run_id"].startswith("500/")]
        self.assertEqual(len(fallback), 12)
        self.assertEqual({row["target_policy"] for row in fallback}, {"default"})
        labels = read_csv(self.dataset / "label_evidence.csv")
        self.assertTrue(any(row["label_method"] == "min_median_actual_rps"
                            and row["policy"] == row["target_policy"] == "default"
                            and float(row["median_actual_rps"]) == 499
                            and not row["label_limit_us"] for row in labels))
        self.assertTrue(any(row["target_policy"] == "scx_bpfland" and row["label_limit_us"] == "35000"
                            for row in labels))
        path = self.results / "250/run-001/default/attempt.json"
        attempt = json.loads(path.read_text())
        attempt["result"]["policy"] = "scx_lavd"
        write_json(path, attempt)
        with self.assertRaisesRegex(ValueError, "attempt ID"):
            read_runs(self.results)

    @unittest.skipUnless(importlib.util.find_spec("sklearn"), "scikit-learn not installed")
    def test_prediction_vectors_and_grouped_validation(self):
        prepare(self.results, self.dataset)
        destination = self.root / "trained"
        train(self.dataset, destination, folds=2)
        model = PolicyPredictor.load(destination)
        rows = read_csv(self.dataset / "dataset.csv")
        predictions = read_csv(destination / "predictions.csv")
        self.assertEqual({row["run_id"] for row in rows}, {row["run_id"] for row in predictions})
        grouped = {}
        for prediction in predictions:
            config, fold = prediction["config_id"], prediction["fold"]
            self.assertEqual(grouped.setdefault(config, fold), fold)
        row = rows[0]
        samples, bounds = observation(self.results / row["run_id"], self.schema)
        vector, (start, end) = window_vector(row["current_policy"], samples, self.schema, bounds=bounds, first=True)
        self.assertEqual(vector, [float(row[name]) for name in self.schema["feature_names"]])
        self.assertEqual(PREDICTION_API_VERSION, 1)
        result = model.predict_policy(row["current_policy"], samples, bounds=(start, end))
        self.assertEqual(result, {"predicted_policy": str(model.model.predict([vector])[0]),
                                  "window_start_ns": start, "window_end_ns": end})
        self.assertIn(result["predicted_policy"], POLICIES)
        with self.assertRaisesRegex(ValueError, "Prediction bounds"):
            model.predict_policy(row["current_policy"], samples, bounds=(end, start))
        with patch.object(model.model, "predict", return_value=["unknown"]):
            with self.assertRaisesRegex(ValueError, "unknown policy"):
                model.predict_policy(row["current_policy"], samples, bounds=(start, end))
        train_vector, _ = window_vector(row["current_policy"], samples, self.schema, bounds=(start, end))
        self.assertEqual(vector, train_vector)
        unavailable = model.predict_policy(row["current_policy"], samples[:2])
        self.assertEqual(set(unavailable), {"predicted_policy", "reason"})
        self.assertIsNone(unavailable["predicted_policy"])
        self.assertTrue(unavailable["reason"])

    @unittest.skipUnless(importlib.util.find_spec("sklearn"), "scikit-learn not installed")
    def test_select_model_and_compare_identical_folds(self):
        prepare(self.results, self.dataset)
        tree = self.root / "tree"
        forest = self.root / "random-forest"
        train(self.dataset, tree, folds=2, max_depth=3)
        forest_report = train(self.dataset, forest, folds=2, model_name="random-forest")
        self.assertEqual(forest_report["model"]["fitted_trees"], 100)
        self.assertEqual(forest_report["reload_verified_records"], 35)
        self.assertEqual(forest_report["by_label_method"]["min_median_actual_rps"]["records"], 12)
        report = compare(tree, forest)
        self.assertEqual(report["overall"]["records"], 35)
        self.assertEqual(report["by_label_method"]["round_majority"]["configs"], 2)

        row = read_csv(self.dataset / "dataset.csv")[0]
        samples, bounds = observation(self.results / row["run_id"], self.schema)
        for name in ("decision-tree", "random-forest"):
            predictor = PolicyPredictor.load_selected(name, self.root)
            prediction = predictor.predict_policy(row["current_policy"], samples, bounds=bounds)
            self.assertIn(prediction["predicted_policy"], POLICIES)
            self.assertIsNone(predictor.predict_policy(row["current_policy"], [])["predicted_policy"])
        with self.assertRaisesRegex(ValueError, "Unknown model"):
            PolicyPredictor.load_selected("unknown", self.root)

        path = forest / "predictions.csv"
        predictions = read_csv(path)
        predictions[0]["fold"] = "9"
        write_csv(path, list(predictions[0]), predictions)
        with self.assertRaisesRegex(ValueError, "fold assignment"):
            compare(tree, forest)
