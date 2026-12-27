"""Use the real online window/gate pipeline with synthetic Collector clocks."""
from contextlib import ExitStack, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from Agent.Model.features import POLICIES, observation_contract, window_vector
from Agent.Model.sampling import SECOND as S
from Agent.Model.scoring import Outcome, ScoredWindow
from Agent.Switcher.observe_replay import compare
from Tests.calibration import sampling_report as report, sampling_study as study
from Tests.competition import live
from Tests.competition.plan import directory, read, save
from Tests.unit.mock_predictor import MockPredictor


OFF = dict(state="disabled", ops=None, switch_all="0", enable_seq="7")


class ObservationModel(MockPredictor):
    def score_actions(self, current, samples, bounds):
        _, (left, right) = window_vector(current, samples, self.schema["observation"], bounds=bounds)
        actions = {p: None for p in POLICIES if p != current}
        actions["scx_lavd"] = Outcome(.12, 0, .1, 4)
        return ScoredWindow(current, left, right, "outcomes", actions)


class StudyTests(unittest.TestCase):
    def test_points_match_closed_loop_even_at_equal_rps(self):
        from Tests.competition.plan import build, phase_settings
        points = ["8/4/300", "4/14/300"]
        tracks = {b["scenario"]: list(phase_settings(b)) for b in build("showcase", 1, 618, points)["blocks"]}
        for b in study.build("full", 618, points)["blocks"]:
            self.assertEqual(list(phase_settings(b)), tracks[b["scenario"]])

    def test_interval_recommendation_requires_repeatable_gain_and_low_overhead(self):
        def trial(speed):
            step = dict(first_valid_s=1., first_full_s=5., first_supported_s=5., first_ready_s=speed,
                        first_target="scx_rusty")
            return dict(agent_cpu_pct=.1, collector_cpu_pct=.2, missing_rate=0., unsupported_rate=0.,
                        change_rate=.01, phases=[step.copy() for _ in range(3)])
        common = [{1000: trial(7), 500: trial(6), 250: trial(5.5)} for _ in range(4)]
        self.assertEqual(report.recommend(common[:3], "full")["interval_ms"], 1000)
        self.assertEqual(report.recommend(common, "smoke")["interval_ms"], 1000)
        self.assertEqual(report.recommend(common, "full")["interval_ms"], 500)
        common[0][500]["phases"][1]["first_target"] = "scx_lavd"
        self.assertEqual(report.recommend(common, "full")["interval_ms"], 250)
        for group in common:
            group[250]["collector_cpu_pct"] = 1.
        self.assertEqual(report.recommend(common, "full")["interval_ms"], 1000)

    def test_schedule_balances_both_paths_and_preserves_a_common_model_clock(self):
        plan = study.build("full", 618)
        self.assertEqual(len(plan["blocks"]), 4)
        self.assertEqual((plan["window_s"], plan["decision_ms"]), (5, 1000))
        for a, b in zip(plan["blocks"][:2], reversed(plan["blocks"][2:])):
            self.assertEqual(a["rates"], b["rates"])
            self.assertEqual(sorted(a["order"]), [250, 500, 1000])
            self.assertEqual(a["order"], b["order"][::-1])
        self.assertNotEqual(plan["blocks"][0]["rates"], plan["blocks"][1]["rates"])

    def test_transition_is_distinct_from_cold_start_support_and_dropouts(self):
        def event(t, action="unchanged", support="model"):
            return dict(sample_ns=t*S, evaluated_ns=t*S, window_start_ns=(t-5)*S, window_end_ns=t*S,
                        predicted_policy="default" if action == "unchanged" else "scx_lavd",
                        action=action, estimate_source=support)
        events = [event(10), event(11), event(15, support="unsupported"),
                  event(16, "would_switch"), event(18)]
        phase = report.phase_metrics(events, S, 10*S, 18*S)
        self.assertEqual([phase[k] for k in ("first_valid_s", "first_full_s", "first_supported_s")], [1, 5, 6])
        self.assertEqual((phase["expected"], phase["missing"], phase["unsupported"]), (4, 1, 1))
        self.assertEqual((phase["changes"], phase["adjacent"]), (1, 1))
        self.assertIsNone(report.phase_metrics([], S, 10*S, 18*S)["first_ready_s"])

    def test_full_monitor_and_report_with_three_intervals_and_an_invalid_trial(self):
        with ExitStack() as stack:
            root = Path(stack.enter_context(TemporaryDirectory()))
            plan = study.build("smoke", 618)
            save(root / "plan.json", plan)
            block, = plan["blocks"]
            model = ObservationModel()
            schema = observation_contract(profile="pressure")
            model.schema = {"observation": schema, "task": "outcomes"}
            stack.enter_context(redirect_stdout(StringIO()))
            clock = stack.enter_context(patch.object(live.time, "monotonic_ns"))
            reader = stack.enter_context(patch.object(live, "Scheduler")).return_value
            reader.initial.return_value = reader.snapshot.return_value = OFF
            scheduler = stack.enter_context(patch.object(live, "BatchScheduler"))
            cpu = stack.enter_context(patch.object(study, "child_cpu", side_effect=[100, 100.25]*3))

            def start(jobs, cfg, out, groups, interrupts):
                step = round(cfg["sample_interval_s"] * S)
                columns = [dict(name=k, **v) for k, v in schema["metrics"].items()]
                save(out / "workload-meta.json", dict(interval_ns=step, clock="CLOCK_MONOTONIC", columns=columns))
                with (out / "workload.csv").open("w") as data, (out / "workload-status.jsonl").open("w") as log:
                    print("timestamp_monotonic_ns,dt_s," + ",".join(schema["metrics"]), file=data)
                    for stamp in range(S, 123*S, step):
                        print(f"{stamp},{0 if stamp == S else step/S},1,2,3", file=data)
                        print(json.dumps(dict(timestamp_monotonic_ns=stamp,
                                              indicators=[["ok", stamp-step, stamp]]*3)), file=log)
                jobs.append(Mock(**{"poll.return_value": None}))

            def phases(folder, configs, owner, interrupts, rows):
                self.assertFalse(hasattr(owner, "apply"))
                for i, cfg in enumerate(configs, 1):
                    begin = ((i-1)*61 + 1)*S
                    for stamp in range(begin, begin + 61*S, int(folder.name)*10**6):
                        clock.return_value = stamp
                        yield True
                    phase = folder / f"phase-{i:02}"
                    phase.mkdir()
                    bounds = dict(exec_monotonic_ns=begin+S//10, last_alive_ns=begin+60*S+S//10)
                    save(phase / "execution.json", dict(status="completed", children=dict(front=bounds, back=bounds)))
                    rows.append(dict(phase=i, target_rps=cfg["rps"], error=""))

            stack.enter_context(patch.object(live.collector, "start", side_effect=start))
            stack.enter_context(patch.object(live.collector, "stop", return_value=0))
            stack.enter_context(patch.object(live, "phases", phases))
            configs = [dict(cpus=[0], rps=r) for r in block["rates"]]
            for ms in block["order"]:
                clock.return_value = S
                study.trial(root, plan, block, ms, configs, model, {}, live.MappingConfig(), live.Interrupts())
            self.assertEqual(cpu.call_count, 6)
            scheduler.assert_not_called()
            self.assertEqual(study.main(["report", str(root)]), 0)
            data = read(root / "report.json")
            self.assertEqual(data["common"], 1)
            for r in data["records"]:
                self.assertEqual(r["median_gap_ms"], r["interval_ms"])
                self.assertEqual(r["missing_rate"], 0)
                self.assertEqual(r["phases"][1]["first_valid_s"], .9)
                self.assertEqual(r["phases"][1]["first_full_s"], 5.9)
                self.assertEqual(r["phases"][1]["valid"], 55)
                self.assertEqual(r["phases"][1]["first_target"], "scx_lavd")
                variants = r["mapping_study"]
                self.assertEqual(variants["baseline"]["first_ready_s"], 6)
                self.assertEqual(variants["confirmations=1"]["first_ready_s"], 5)
                self.assertIsNone(variants["front_margin=0.15"]["first_target"])
                self.assertNotIn("residence_s=15", variants)
                stats = data["mappings"][str(r["interval_ms"])]
                self.assertEqual(stats["front_margin=0.15"]["lost_ready"], 1)
                self.assertEqual(stats["confirmations=3"]["median_delay_delta_s"], 0)
            source = directory(root, block, "250")
            meta = read(source / "observation.json")
            events = [json.loads(line) for line in (source / "decisions.jsonl").read_text().splitlines()]
            with self.assertRaisesRegex(ValueError, "Baseline"):
                compare(dict(meta, mapping=dict(meta["mapping"], confirmations=3)), events)
            events[-1]["after"] = "scx_rusty"
            with self.assertRaisesRegex(ValueError, "Policy"):
                compare(meta, events)
            self.assertEqual(data["vs_1000_ms"]["250"]["first_full_s"]["deltas"], [0.])
            path = directory(root, block, "500") / "result.json"
            record = read(path)
            self.assertEqual(record["collector_cpu_s"], .25)
            record["phases"][1]["error"] = "front timing failure"
            save(path, record)
            self.assertEqual(study.main(["report", str(root)]), 1)
            data = read(root / "report.json")
            self.assertEqual(data["common"], 0)
            self.assertEqual(len(data["records"]), 2)
            self.assertIsNone(data["vs_1000_ms"]["250"]["first_full_s"]["median_delta"])
