"""Synthetic clocks and native-format data only. No workload, SSH or kernel control."""
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from Tests import transition_probe, transition_report as report, transition_study as study
from Tests.competition import live
from Tests.competition.plan import directory, identity, read, save


OFF = dict(state="disabled", ops=None, switch_all="0", enable_seq="1")
ON = dict(state="enabled", ops="lavd_test", switch_all="1", enable_seq="2")
S = study.NS


class TransitionTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.plan = dict(study.build("smoke"), ops=ON["ops"], kernel="6.18.66-wisp618",
                         latency_limit_us=30000, rps_tolerance=.02, back_threads=14)
        self.block, = self.plan["blocks"]
        save(self.root / "plan.json", self.plan)

    def test_schedule_and_explicit_authorization(self):
        plan = study.build()
        self.assertEqual(len(plan["blocks"]), 6)
        for rate in (300, 1400):
            blocks = [b for b in plan["blocks"] if b["rate"] == rate]
            self.assertEqual([b["repeat"] for b in blocks], [1, 2, 3])
            for block in blocks:
                self.assertCountEqual(block["order"], study.ARMS)
        with patch.object(study, "run") as run, redirect_stderr(StringIO()), redirect_stdout(StringIO()):
            self.assertEqual(study.main(["plan"]), 0)
            with self.assertRaises(SystemExit):
                study.main(["run", "--output", "ignored"])
            run.assert_not_called()
        with self.assertRaisesRegex(ValueError, "源码"):
            transition_probe.build(self.root / "plan.json", self.root)

    def test_hold_never_restarts_a_scheduler_and_reverse_stops_first(self):
        controller = Mock(active=True)
        controller.stop.return_value = None
        controller.select.return_value = OFF
        owner = SimpleNamespace(controller=controller, state=ON)
        study.transition(owner, "scx_lavd", "scx_lavd", self.root)
        controller.stop.assert_not_called()
        controller.select.assert_not_called()
        action = study.transition(owner, "scx_lavd", "default", self.root)
        controller.stop.assert_called_once()
        self.assertEqual(action["after"], OFF)
        self.assertLessEqual(action["begin_ns"], action["confirmed_ns"])

    def test_failure_retains_kernel_recovery_evidence(self):
        with patch.object(live, "Scheduler") as reader, patch.object(study, "measure", side_effect=KeyboardInterrupt):
            reader.return_value.initial.return_value = OFF
            with self.assertRaises(KeyboardInterrupt):
                study.trial(self.plan, self.block, "ab", self.root, {}, None)
        record = read(directory(self.root, self.block, "ab") / "result.json")
        self.assertEqual(record["status"], "failed")
        self.assertEqual(record["final"], OFF)

    def test_measure_times_one_change_from_the_later_exec(self):
        record = dict(phases=[])
        stage = self.root / "phase-01"
        stage.mkdir()
        save(stage / "execution.json", dict(children=dict(
            front=dict(exec_monotonic_ns=10*S), back=dict(exec_monotonic_ns=10*S + 50_000_000))))
        due = (10 + study.PREFIX_S)*S + 50_000_000
        cfg = dict(scheduler_timeout_s=30, scheduler_settle_s=5)

        def fake_phases(folder, configs, owner, interrupts, rows, *, front_environment):
            self.assertEqual(front_environment["WISP_REQUEST_TRACE"], str(folder / "requests.csv"))
            yield True
            self.assertEqual(owner.state, OFF)
            yield True
            self.assertEqual(owner.state, ON)
            yield True
            rows.append(dict(error=""))

        with (patch.object(live, "BatchScheduler") as scheduler, patch.object(live, "scheduler_specs"),
              patch.object(live, "phases", fake_phases), patch.object(study.time, "sleep"),
              patch.object(study.time, "monotonic_ns", side_effect=[due-1, due, due, due+S])):
            controller = scheduler.return_value
            controller.initial.return_value = OFF
            controller.active = False
            controller.select.return_value = ON
            controller.stop.return_value = None
            study.measure(self.root, "default", "scx_lavd", cfg, None, record)
        controller.select.assert_called_once_with("scx_lavd", self.root / "switch.log")
        controller.close.assert_called_once()
        self.assertEqual(read(self.root / "action.json")["begin_ns"], due)

    def write_arm(self, arm):
        path = directory(self.root, self.block, arm)
        stage = path / "phase-01"
        stage.mkdir(parents=True)
        start, end = 10*S, (10+study.RUNTIME_S)*S
        begin = start + study.PREFIX_S*S
        action = dict(begin_ns=begin, confirmed_ns=begin+5*S, after=ON if arm[1] == "b" else OFF)
        save(path / "action.json", action)
        child = dict(exec_monotonic_ns=start, last_alive_ns=end, exit_monotonic_s=end/S+.01, exit_code=0)
        save(stage / "execution.json", dict(status="completed", children=dict(front=child, back=child)))
        # A→B and A→A miss the first bin, but only A→A keeps missing later bins.
        bad = {"aa": 60, "ab": 5, "ba": 60, "bb": 0}[arm]
        with (path / "requests.csv").open("w") as log:
            for i in range(study.RUNTIME_S):
                stamp = start + i*S
                p99 = 40000 if begin <= stamp < begin+bad*S else 5000
                log.write(f"{stamp},{p99}\n"*300)
        rates = [900 if arm == "ab" and 30 <= sec < 35 else 1000 for sec in range(study.RUNTIME_S)]
        phase = dict(target_rps=300, actual_rps=300., request_p99_us=40000 if bad else 5000,
                     total_events=sum(rates), back_threads=14, error="")
        save(stage / "metrics.json", phase)
        save(stage / "launch.json", {"commands": {}})
        (stage / "front.log").write_text("average rps: 300.00\n")
        with (stage / "back.log").open("w") as log:
            for i, value in enumerate(rates[:-1], 1):
                print(f"[ {i}s ] thds: 14 eps: {value}.00 lat (ms,95%): 1.55", file=log)
        record = dict(plan_id=identity(self.plan), block=1, arm=arm, status="completed", phases=[phase],
                      initial=OFF, final=OFF, before=ON if arm[0] == "b" else OFF, action=action,
                      evidence_sha256=report.evidence_hashes(path))
        save(path / "result.json", record)
        return path, record

    def test_end_to_end_and_partial_missing_direction(self):
        for arm in study.ARMS:
            self.write_arm(arm)
        with redirect_stdout(StringIO()):
            self.assertEqual(report.generate(self.root), 0)
        out = read(self.root / "report.json")
        self.assertEqual(len(out["pairs"]), 8)
        row, = [r for r in out["summary"] if r["direction"] == "default->scx_lavd" and r["horizon_s"] == 30]
        self.assertEqual(row["net_pass_s"], 25)
        self.assertEqual(row["front_loss_s"], 5)
        self.assertAlmostEqual(row["back_loss_s_est"], .5)
        self.assertEqual(row["net_events_est"], -500)
        self.assertNotIn("switch_costs", out)
        path = directory(self.root, self.block, "ab") / "requests.csv"
        path.write_text("")
        with redirect_stdout(StringIO()):
            self.assertEqual(report.generate(self.root), 1)
        out = read(self.root / "report.json")
        self.assertEqual(len(out["errors"]), 1)
        self.assertIn("校验", out["errors"][0]["error"])
        self.assertEqual({r["direction"] for r in out["summary"]}, {"scx_lavd->default"})

    def test_reject_invalid_timing_and_missing_background_bins(self):
        path, record = self.write_arm("ab")
        record["action"]["begin_ns"] += S
        save(path / "action.json", record["action"])
        with self.assertRaisesRegex(ValueError, "定时"):
            report.audit(path, self.plan, self.block, "ab", record)
        log = path / "phase-01/back.log"
        log.write_text(log.read_text().replace("[ 4s ]", "[ 5s ]"))
        with self.assertRaisesRegex(ValueError, "不连续"):
            report.back_rates(log, 14, record["phases"][0])
        self.assertAlmostEqual(report.events([100, 200, 300], .5, 2.25), 325)

    def test_rate_drift_rejects_pair_and_does_not_clamp_signed_loss(self):
        group = {a: dict(prefix=dict(estimated_events=200, pass_s=25), confirm_s=2.,
                         horizons={h: dict(pass_s=h, estimated_events=100*h) for h in study.HORIZONS})
                 for a in study.ARMS}
        group["ab"]["horizons"][5]["estimated_events"] = 600
        row = report.paired(group, self.plan, self.block, "ab")[0]
        self.assertAlmostEqual(row["back_loss_s_est"], -1)
        group["bb"]["horizons"][5]["estimated_events"] = 750
        row = report.paired(group, self.plan, self.block, "ab")[0]
        self.assertAlmostEqual(row["back_loss_s_est"], 1.5)
        # Steady improvement minus cost equals the measured net improvement over holding A.
        self.assertAlmostEqual(750/500 - 1 - row["back_loss_s_est"]/5, row["net_events_est"]/500)
        group["ab"]["prefix"]["estimated_events"] = 66
        with self.assertRaisesRegex(ValueError, "前缀"):
            report.paired(group, self.plan, self.block, "ab")

    def test_partial_thread_teardown_only_allowed_in_unused_final_second(self):
        path, record = self.write_arm("aa")
        log = path / "phase-01/back.log"
        with log.open("a") as out:
            print(f"[ {study.RUNTIME_S}s ] thds: 13 eps: 1000.00 lat (ms,95%): 1.55", file=out)
        phase = record["phases"][0]
        self.assertEqual(len(report.back_rates(log, 14, phase)), study.RUNTIME_S - 1)
        log.write_text(log.read_text().replace("thds: 14", "thds: 13", 1))
        with self.assertRaisesRegex(ValueError, "线程"):
            report.back_rates(log, 14, phase)
