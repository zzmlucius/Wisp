from contextlib import ExitStack, redirect_stdout
from hashlib import sha256
from io import StringIO
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch

from Tests.calibration import calibration, sampling_report, transition_report, transition_study
from Tests import delivery
from Tests.calibration.calibration_window import WindowError
from Tests.competition import live, plan, showcase
from Tests.competition.plan import directory, identity, read, save


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "output"
        self.console = stack.enter_context(redirect_stdout(StringIO()))
        stack.enter_context(patch.object(delivery.os, "getuid", return_value=1000))
        self.auth = stack.enter_context(patch.object(live.queue, "Authorization"))
        stack.enter_context(patch.object(live, "Scheduler"))
        self.restored = stack.enter_context(patch.object(live, "default_state"))
        self.binding = dict(id="calibration", policy_id="candidate", source_policy_id="source",
                            points=plan.EXAMPLE_POINTS, sample_interval_ms=500)
        stack.enter_context(patch.object(delivery.selection, "selected", return_value=self.binding))

    def test_preview_and_shared_authentication(self):
        self.assertEqual(delivery.preview(plan.EXAMPLE_POINTS), 150)
        self.auth.assert_not_called()
        calibrate = Mock(return_value=0)
        with patch.object(delivery, "compete", return_value=0) as compete:
            self.assertEqual(delivery.run(self.root, calibrate), 0)
        self.assertEqual(self.console.getvalue().count("启动认证完成，可以离开"), 1)
        self.auth.assert_called_once()
        auth = self.auth.return_value.__enter__.return_value
        calibrate.assert_called_once_with(authorization=auth)
        self.assertIs(compete.call_args.kwargs["authorization"], auth)
        args, = compete.call_args.args
        self.assertEqual(args[args.index("--calibrated") + 1], str(self.root))
        self.assertEqual(args[args.index("--rounds") + 1], "3")
        self.assertIn("--allow-switch", args)
        self.assertNotIn("--mock", args)
        self.restored.assert_called_once()
        self.assertEqual(read(self.root / "delivery.json")["status"], "completed")
        self.auth.return_value.__exit__.assert_called_once()

    def test_failed_authentication_never_announces_readiness(self):
        calibrate = Mock()
        self.auth.return_value.__enter__.side_effect = RuntimeError("no ticket")
        with self.assertRaisesRegex(RuntimeError, "no ticket"):
            delivery.run(self.root, calibrate)
        self.assertNotIn("可以离开", self.console.getvalue())
        calibrate.assert_not_called()

    def test_quality_stop_or_interruption_never_launches_competition(self):
        with patch.object(delivery, "compete") as compete:
            self.assertEqual(delivery.run(self.root, Mock(return_value=1)), 1)
            self.assertEqual(read(self.root / "delivery.json")["status"], "quality_stop")
            other = self.root / "other"
            with self.assertRaises(KeyboardInterrupt):
                delivery.run(other, Mock(side_effect=KeyboardInterrupt))
            self.assertEqual(read(other / "delivery.json")["status"], "interrupted")
            compete.assert_not_called()

    def test_failed_restoration_is_never_delivered(self):
        self.restored.side_effect = RuntimeError("external scheduler")
        with patch.object(delivery, "compete", return_value=0), self.assertRaises(RuntimeError):
            delivery.run(self.root, Mock(return_value=0))
        self.assertEqual(read(self.root / "delivery.json")["status"], "failed")

    def test_only_repeat_whole_pair_on_bad_window_or_prefix_drift(self):
        block, order = dict(id=1), ["ba", "aa", "bb", "ab"]
        calls = []

        def trial(arm):
            calls.append(arm)
            path = directory(self.root, block, arm)
            path.mkdir(parents=True)
            save(path / "result.json", dict(attempt=calls.count(arm)))
            if block["id"] == 1 and arm == "ba" and calls.count("ba") == 1:
                raise WindowError("clock")
            # Losing all post-action bins must not trigger a retry.
            speed = 120 if block["id"] == 2 and arm == "aa" and calls.count(arm) == 1 else 100
            return dict(prefix=dict(estimated_events=speed), horizons={60: dict(pass_s=0)})

        transition_study.run_block(self.root, block, order, trial, retry=True)
        self.assertEqual(calls, order + ["ba", "bb"])
        for arm in ("ba", "bb"):
            path = directory(self.root / "excluded", block, arm)
            self.assertEqual(read(path / "reason.json")["reason"], "clock")
            self.assertEqual(read(path / "result.json")["attempt"], 1)
        with self.assertRaisesRegex(ValueError, "kernel"):
            transition_study.run_block(self.root, block, order, Mock(side_effect=ValueError("kernel")), retry=True)
        block = dict(id=2)
        calls.clear()
        transition_study.run_block(self.root, block, order, trial, retry=True)
        self.assertEqual(calls, order + ["aa", "ab"])

    def test_packaging_recomputes_all_scores_and_rejects_missing_or_demo_trials(self):
        # Temporary test fixtures exercise the live reader without touching a scheduler.
        root, folder = self.root, self.root / "showcase"
        for stage in ("transitions", "sampling", "calibration", "policy/model", "showcase"):
            (root / stage).mkdir(parents=True)
        combined = {"fixture": True}
        self.binding["id"] = identity(combined)
        save(root / "status.json", dict(reused_trials=6))
        save(root / "delivery.json", dict(current="showcase", status="completed", restored=True,
                                           calibration=self.binding))
        mapping = dict(min_gain=.05)
        save(root / "policy/policy.json", dict(mapping=mapping))
        for name in ("model", "model_metadata", "feature_schema"):
            save(root / f"policy/model/{name}.json", {})
        save(root / "calibration/mapping.json", mapping)
        for stage in ("sampling", "transitions", "calibration"):
            for name in ("config.json", "report.md", "report.json", "plan.json"):
                save(root / stage / name, {})
        save(folder / "config.json", {})
        schedule = dict(plan.build("showcase", 3, 618), source="live", model="fixture", runtime_s=60,
                        rps_tolerance=.02, latency_limit_us=30000, policy_id="candidate",
                        sample_interval_ms=500, kernel="6.18.66-wisp618", cpus=list(range(14)),
                        mapping=mapping, calibration=self.binding, response_version=1)
        save(folder / "plan.json", schedule)
        save(folder / "status.json", dict(plan_id=identity(schedule), policy_id="candidate", status="completed"))
        for block, mode in plan.trials(schedule):
            path = directory(folder, block, mode)
            path.mkdir(parents=True)
            showcase.simulate(path, identity(schedule), block, mode, False)
            if mode == "auto":
                save(path / "trajectory.json", dict(mode="auto", policy_id="candidate", mapping=mapping))
                save(path / "workload-meta.json", dict(interval_ns=500_000_000))
        with (patch.object(transition_report, "generate", return_value=0),
              patch.object(sampling_report, "generate", return_value=0),
              patch.object(calibration, "combine", return_value=combined)):
            delivery.export(root)
        archive = root / "Wisp-results.tar.gz"
        self.assertEqual((root / "SHA256SUMS").read_text().split()[0], sha256(archive.read_bytes()).hexdigest())
        with tarfile.open(archive) as bundle:
            names = bundle.getnames()
            self.assertIn("Wisp/showcase/report.html", names)
            self.assertIn("Wisp/policy/policy.json", names)
            self.assertFalse(any("authorization" in name for name in names))
            bundle.extractall(root / "unpacked", filter="data")
        regenerated = delivery.report.generate(root / "unpacked/Wisp/showcase")
        self.assertEqual(regenerated["common"], 24)
        self.assertEqual(delivery.report_status(regenerated), 0)
        self.assertEqual(read(folder / "report.json")["common"], 24)
        save(folder / "block-01/auto/workload-meta.json", dict(interval_ns=1))
        with self.assertRaisesRegex(ValueError, "未完整通过"):
            delivery.verified(root)
        save(folder / "plan.json", dict(schedule, source="synthetic"))
        with self.assertRaisesRegex(ValueError, "实测环境"):
            delivery.verified(root)
