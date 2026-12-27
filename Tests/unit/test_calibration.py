from contextlib import redirect_stdout
from io import StringIO
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from Tests.calibration import calibration, calibration_run, sampling_study, transition_study
from Tests.competition.plan import identity, phase_settings, read, save
from Tests.competition import live, plan, selection
from Tests.competition.__main__ import main as compare


class CalibrationTests(unittest.TestCase):
    def test_guest_calibration_stops_at_failed_stage_and_keeps_status(self):
        settings = dict(points=["14/4/650", "4/14/300"], other="scx_lavd", policy_id="p")
        runtime = SimpleNamespace(policy_id="p", predictor=object())
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(calibration_run, "load_frozen", return_value=runtime), \
                patch.object(calibration_run, "prepare", return_value=dict(candidate_policy_id="q")) as prepare, \
                patch.object(live.agent, "check_environment"), patch.object(live.agent, "collector_options"), \
                patch.object(live, "machine_info", return_value=dict(available_cpus=list(range(14)))), \
                patch.object(transition_study, "main", side_effect=[1, 0, 0]), \
                patch.object(sampling_study, "main", side_effect=[KeyboardInterrupt(), 0]) as observe, \
                patch.object(calibration, "main", return_value=None) as combine:
            root = Path(temp)
            self.assertEqual(calibration_run.execute(root, root / "first", settings), 1)
            self.assertEqual(read(root / "first/status.json")["status"], "quality_stop")
            observe.assert_not_called()
            with self.assertRaises(KeyboardInterrupt):
                calibration_run.execute(root, root / "second", settings)
            state = read(root / "second/status.json")
            self.assertEqual((state["finished"], state["status"]), (["transitions"], "interrupted"))
            combine.assert_not_called()
            self.assertEqual(calibration_run.execute(root, root / "third", settings), 0)
            self.assertEqual(read(root / "third/status.json")["status"], "completed")
            combine.assert_called_once()
            prepare.assert_called_once_with(runtime, root / "third", settings["points"])
            args = combine.call_args.args[0]
            self.assertEqual(args[args.index("--expected-policy-id")+1], settings["policy_id"])
            self.assertNotIn("--allow-switch", observe.call_args.args[0])

    def test_selection_retimes_a_portable_policy_without_changing_mapping(self):
        from Agent.Model import policy

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            model, result = root / "model", root / "result"
            model.mkdir()
            (result / "calibration").mkdir(parents=True)
            obs = calibration_run.observation_contract(profile="pressure")
            save(model / "feature_schema.json", dict(task="outcomes", version=1, observation=obs))
            save(model / "model_metadata.json", dict(task="outcomes", model_name="local-pressure",
                 serialization=calibration_run.PRESSURE_FORMAT, features="pressure", view="main",
                 training_config_ids=["test"], environment=dict(cpus=list(range(14)), kernel="6.18.66-wisp618")))
            history = {p: [] for p in plan.FIXED}
            label = dict(rescue=1, harm=0, both_pass=0, support=1)
            history["default"].append(dict(point=[.5, 2, .4], actions={"scx_lavd": label}))
            save(model / "model.json", history)
            save(model / "validation.json", dict(mapping=dict(confirmations=3)))
            source = policy.freeze(model, root / "original")
            runtime = policy.load_frozen(root / "original")
            report = dict(source_policy_id=source, points=plan.EXAMPLE_POINTS, transition_ids=["t"],
                          recommendation=dict(interval_ms=500, complete=True))
            save(result / "calibration/report.json", report)
            state = dict(status="completed", finished=["transitions", "sampling", "calibration"],
                         policy_id=source, points=report["points"], **selection.prepare(runtime, result, report["points"]))
            save(result / "status.json", state)
            candidate = policy.load_frozen(result / "policy")
            self.assertNotEqual(candidate.policy_id, source)
            self.assertEqual(candidate.mapping, runtime.mapping)
            self.assertEqual(selection.selected(result)["sample_interval_ms"], 500)
            with redirect_stdout(StringIO()) as out, patch.object(live, "run") as run:
                self.assertEqual(compare(["plan", "--profile", "showcase", "--rounds", "1",
                                          "--calibrated", str(result)]), 0)
                self.assertIn("20 场", out.getvalue())
                run.assert_not_called()
            for changed in [dict(status="quality_stop"), dict(candidate_policy_id="wrong"),
                            dict(source_interval_ms=500), dict(points=report["points"][::-1])]:
                save(result / "status.json", {**state, **changed})
                with self.assertRaises(ValueError):
                    selection.selected(result)
            save(result / "status.json", state)
            report["recommendation"]["interval_ms"] = 250
            save(result / "calibration/report.json", report)
            with self.assertRaises(ValueError):
                selection.selected(result)

    def test_only_use_scenario_bound_to_the_uploaded_policy(self):
        pair = dict(a="14/4/650", b="4/14/300", other="scx_lavd")
        predictor = SimpleNamespace(schema={"observation": calibration_run.observation_contract(profile="pressure")})
        with tempfile.TemporaryDirectory() as temp, patch.object(calibration_run, "load_frozen",
                return_value=SimpleNamespace(policy_id="p", predictor=predictor)):
            root = Path(temp)
            (root / "policy/model").mkdir(parents=True)
            save(root / "policy/model/model_metadata.json", dict(serialization=calibration_run.PRESSURE_FORMAT))
            for key, pairs in [("wrong", [pair]), ("p", []), ("p", [pair, pair])]:
                save(root / "report.json", dict(policy_id=key, pairs=pairs))
                with self.assertRaises(ValueError):
                    calibration_run.selected(root)
            save(root / "report.json", dict(policy_id="p", pairs=[pair]))
            self.assertEqual(calibration_run.selected(root)["points"], [pair["a"], pair["b"]])

    def test_only_match_same_load_and_direction_and_count_execution_once(self):
        points = ["8/4/300", "4/14/300"]
        common = dict(kernel="6.18.66-wisp618", cpus=list(range(14)))
        sampling = dict(sampling_study.build("full", 618, points), source_policy_id="original", **common)
        cost = dict(transition_study.build(points=points), **common,
                    latency_limit_us=30000, rps_tolerance=.02)
        records, pairs = [], []
        for b in sampling["blocks"]:
            for ms in b["order"]:
                phases = []
                for rate, back, front in phase_settings(b):
                    target = "scx_lavd" if back == 14 else None
                    phases.append(dict(front_workers=front, back_threads=back, rps=rate, valid=55,
                                       first_target=target, first_ready_s=7 if target else None))
                records.append(dict(block=b["id"], interval_ms=ms, phases=phases))
        for b in cost["blocks"]:
            for h in cost["horizons"]:
                pairs.append(dict(block=b["id"], direction="default->scx_lavd", rate=300, point=b["point"],
                                  net_win=h >= (15 if b["point"] == points[1] else 5), horizon_s=h, confirm_s=5))
                pairs.append(dict(pairs[-1], direction="scx_lavd->default", net_win=False))
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            a, b = root / "sampling", root / "cost"
            for folder, plan in ((a, sampling), (b, cost)):
                folder.mkdir()
                save(folder / "plan.json", plan)
                save(folder / "config.json", {"runtime_s": 60})
            save(a / "report.json", dict(plan_id=identity(sampling), records=records, common=4, failures=[],
                                         recommendation=dict(interval_ms=1000, complete=True)))
            save(b / "report.json", dict(plan_id=identity(cost), pairs=pairs, errors=[]))
            with self.assertRaisesRegex(ValueError, "策略快照"):
                calibration.combine(a, [b], expected_policy_id="other")
            result = calibration.combine(a, [b], expected_policy_id="original")
            self.assertEqual(result["source_policy_id"], "original")
            self.assertEqual(len(result["estimates"]), 6)
            for row in result["estimates"]:
                self.assertEqual(row["estimated_phase_s"], 22 if row["point"] == points[1] else None)
            with self.assertRaisesRegex(ValueError, "重复"):
                calibration.combine(a, [b, b])
            truncated = read(b / "report.json")
            save(b / "report.json", dict(truncated, pairs=pairs[:-1]))
            with self.assertRaisesRegex(ValueError, "双向代价"):
                calibration.combine(a, [b])
            save(b / "report.json", truncated)
            clock = read(a / "report.json")
            clock["records"][0]["phases"][1]["valid"] = 0
            save(a / "report.json", clock)
            with self.assertRaisesRegex(ValueError, "有效窗口"):
                calibration.combine(a, [b])
            clock["records"][0]["phases"][1]["valid"] = 55
            save(a / "report.json", clock)
            save(b / "config.json", {"runtime_s": 30})
            with self.assertRaisesRegex(ValueError, "配置不同"):
                calibration.combine(a, [b])
