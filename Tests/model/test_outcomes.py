"""Synthetic archived tables exercise grouped supervision without launching a workload."""
import importlib.util
import math
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from Agent.Model.data.records import read_csv, write_csv
from Agent.Model.features import POLICIES, Sample, observation_contract, read_json, write_json
from Agent.Model.outcomes.dataset import load_examples
from Agent.Model.outcomes.models import LocalPressure, PressureLookup
from Agent.Model.outcomes.partitions import group_folds
from Agent.Model.outcomes.replay import Trace, first_action, first_actions, rolling_windows
from Agent.Model.predictor import PolicyPredictor
from Agent.Model.scoring import Outcome
from Agent.Switcher.mapping import Gate, MappingConfig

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

    def test_local_pressure_ties_and_repeats_keep_distinct_support(self):
        obs, _, rows = load_examples(self.dataset, "main")
        # All six configurations have the same location. Repeating one raw
        # observation must not break the tie or give it another vote.
        model = LocalPressure(rows + [rows[0]] * 10, obs["feature_names"], 2)
        x = rows[0].vector
        scores = model.score_many([DEFAULT], [x])[0]
        self.assertEqual(scores[LAVD].support, 6)
        self.assertEqual(scores[LAVD].rescue, .5)
        self.assertIsNone(scores[BPF])
        self.assertIsNone(scores[LAVD].log_gain)
        self.assertEqual(model.outside(BPF, x), ["current_policy"])

    def test_local_pressure_rejects_holes_and_ignores_missing_gains(self):
        from dataclasses import replace

        obs, _, rows = load_examples(self.dataset, "main")
        examples = []
        for i, cpu in enumerate([20, 21, 22, 80, 81, 82]):
            y = Outcome(0, 0, 1, 1, .2, 1) if i == 0 else Outcome(0, 1, 0, 1)
            examples.append(replace(rows[0], config_id=str(i), run_id=str(i), passed=True,
                                    vector=[cpu, *rows[0].vector[1:]], targets={LAVD: y}))
        model = LocalPressure(examples, obs["feature_names"], 2)
        x = examples[0].vector
        close, gap = model.score_many([DEFAULT, DEFAULT], [[19.9, *x[1:]], [45, *x[1:]]])
        self.assertTrue(all(v is None for v in gap.values()))
        self.assertEqual(close[LAVD].support, 3)
        self.assertGreater(close[LAVD].both_pass, .5)
        self.assertEqual(close[LAVD].gain_support, 1)
        self.assertAlmostEqual(close[LAVD].log_gain, .2)

    @unittest.skipUnless(importlib.util.find_spec("sklearn"), "scikit-learn not installed")
    def test_local_pressure_snapshot_uses_online_pressure_contract(self):
        from Agent.Model.outcomes.train import train
        from Agent.Model.policy import freeze, load_frozen

        model, policy = self.dataset.parent / "local", self.dataset.parent / "policy"
        train(self.dataset, model, "local-pressure")
        freeze(model, policy, interval_ms=500)
        runtime = load_frozen(policy)
        self.assertEqual(runtime.interval_ms, 500)
        self.assertIsInstance(runtime.predictor.model, LocalPressure)
        self.assertEqual(runtime.predictor.schema["observation"], observation_contract(profile="pressure"))
        self.assertIn(policy / "model/model.json", runtime.files)
        self.assertNotIn(policy / "model/model.joblib", runtime.files)
        before = runtime.predictor.model.to_portable()
        first = before[DEFAULT][0]
        first["actions"][LAVD]["rescue"] = 2.
        write_json(policy / "model/model.json", before)
        with self.assertRaisesRegex(ValueError, "changed"):
            load_frozen(policy)
        with self.assertRaisesRegex(ValueError, "Invalid outcome"):
            PolicyPredictor.load(policy / "model")
        first["point"] = []
        with self.assertRaisesRegex(ValueError, "prototype"):
            LocalPressure.from_portable(before, runtime.predictor.model.names, 2)

    @unittest.skipUnless(importlib.util.find_spec("sklearn"), "scikit-learn not installed")
    def test_policy_snapshot_retains_settings_and_checks_files_before_loading(self):
        from Agent.Model.outcomes.train import train
        from Agent.Model.policy import freeze, load_frozen, load_runtime

        model = self.dataset.parent / "trained"
        folder = self.dataset.parent / "snapshot"
        mapping = MappingConfig(confirmations=3, front_margin=.15, switch_costs={
            "default->scx_lavd": dict(front_loss_s=1., back_loss_s=.5)})
        train(self.dataset, model, "pressure-lookup", mapping=mapping)
        key = freeze(model, folder, interval_ms=500)
        runtime = load_runtime(folder)
        self.assertEqual((runtime.policy_id, runtime.interval_ms, runtime.mapping), (key, 500, mapping))
        self.assertEqual(len(runtime.files), 4)
        self.assertEqual(load_runtime(model).interval_ms, 1000)
        with self.assertRaisesRegex(ValueError, "already specifies"):
            load_runtime(folder, interval_ms=1000)
        with self.assertRaisesRegex(ValueError, "already specifies"):
            load_runtime(folder, mapping_path=folder / "missing.json")
        with self.assertRaisesRegex(ValueError, "new directory"):
            freeze(model, folder)
        with self.assertRaisesRegex(ValueError, "interval"):
            freeze(model, folder.parent / "invalid", interval_ms=123)
        self.assertFalse((folder.parent / "invalid").exists())
        moved = folder.rename(folder.with_name("copied"))
        self.assertEqual(load_frozen(moved).policy_id, key)
        manifest = moved / "policy.json"
        original = manifest.read_bytes()
        data = read_json(manifest)
        data["mapping"]["confirmations"] = 1
        write_json(manifest, data)
        with patch.object(PolicyPredictor, "load") as loader:
            with self.assertRaisesRegex(ValueError, "changed"):
                load_frozen(moved)
            manifest.write_bytes(original)
            (moved / "model/model.joblib").write_bytes(b"partial")
            with self.assertRaisesRegex(ValueError, "changed"):
                load_frozen(moved)
            loader.assert_not_called()

    def test_repeat_forest_only_pools_comparable_runs_in_the_same_branch(self):
        from dataclasses import replace
        from Agent.Model.outcomes.models import RepeatForest

        _, _, rows = load_examples(self.dataset, "main")
        a = rows[0]
        b = replace(rows[3], batch_id=a.batch_id)
        leaves = RepeatForest.front_labels([a, a, b, rows[3], replace(b, period="later"),
                                             replace(b, config_id="other"), rows[2]], LAVD)
        self.assertEqual(leaves[:3], [[.5, 0, 0]] * 3)
        self.assertEqual(leaves[3:6], [[0, 0, 0]] * 3)
        self.assertEqual(leaves[6], [0, 0, 1])

    def test_passing_set_never_treats_unknown_as_a_failure(self):
        from Agent.Model.outcomes.pass_set import marginals, pattern

        _, _, rows = load_examples(self.dataset, "main")
        self.assertEqual([pattern(row) for row in rows[:3]], ["-+?+"] * 3)
        dist = [("++?-", .2), ("+-?+", .1), ("+??+", .1), ("-+?-", .4), ("-??+", .2)]
        result = marginals(DEFAULT, dist)
        self.assertNotIn(BPF, result)
        rescue, harm, both = result[LAVD]
        self.assertAlmostEqual(rescue, .6)
        self.assertAlmostEqual(harm, .4 / 3)
        self.assertAlmostEqual(both, .4 * 2 / 3)
        self.assertAlmostEqual(sum(result[RUSTY][1:]), harm + both)
        self.assertEqual(marginals(BPF, dist), {})
        self.assertNotIn(LAVD, marginals(DEFAULT, [("+???", .5), ("-+++", .5)]))

    @unittest.skipUnless(importlib.util.find_spec("xgboost"), "XGBoost not installed")
    def test_pass_set_predictor_keeps_one_hold_and_conditional_gain(self):
        from Agent.Model.outcomes.train import train

        out = self.dataset.parent / "pass-set"
        train(self.dataset, out, "pass-set-forest")
        model = PolicyPredictor.load(out)
        _, _, rows = load_examples(self.dataset, "main")
        current = model.scores_for_vector(LAVD, rows[1].vector)
        self.assertIsNone(current[BPF])
        self.assertAlmostEqual(current[DEFAULT].hold_score, current[RUSTY].hold_score)
        self.assertIsNone(current[DEFAULT].log_gain)
        # A regularized fit can shrink the two opposing measured gains.
        reverse = model.scores_for_vector(RUSTY, rows[2].vector)
        self.assertGreater(current[RUSTY].log_gain, 0)
        self.assertLess(reverse[LAVD].log_gain, 0)
        self.assertEqual(current[RUSTY].gain_support, 6)

    @unittest.skipUnless(importlib.util.find_spec("xgboost"), "XGBoost not installed")
    def test_shared_gain_does_not_change_forest_front_or_fill_missing_directions(self):
        from Agent.Model.outcomes.models import OutcomeForest, ForestXGBoost

        schema, _, rows = load_examples(self.dataset, "main")
        args = rows, schema["feature_names"], 2
        x = [r.vector for r in rows[:3]]
        policies = [r.current for r in rows[:3]]
        ref = OutcomeForest(*args).score_many(policies, x)
        hybrid = ForestXGBoost(*args).score_many(policies, x)
        for expected, actual in zip(ref, hybrid, strict=True):
            for target, label in expected.items():
                if label is None:
                    self.assertIsNone(actual[target])
                    continue
                gain = actual[target].log_gain
                self.assertEqual(gain is None, label.log_gain is None)
                self.assertEqual(actual[target], Outcome(label.rescue, label.harm, label.both_pass,
                                                         label.support, gain, label.gain_support))
        self.assertGreater(hybrid[1][RUSTY].log_gain, 0)
        self.assertLess(hybrid[2][LAVD].log_gain, 0)

    def test_training_windows_preserve_the_anchor_masks_and_repeat_mass(self):
        from Agent.Model.outcomes.joint import pairs, weights
        from Agent.Model.outcomes.models import head_weights
        from Agent.Model.outcomes.replay import expand_training, training_windows

        _, _, rows = load_examples(self.dataset, "main")
        first, repeat = rows[0], rows[3]
        steps = [([t, *first.vector[1:]], ((t-5)*NS, t*NS)) for t in (5, 6, 10, 11, 12, 16, 21)]
        steps.insert(3, None)
        selected = training_windows(first, Trace(NS, steps, (NS, 6*NS)), 3)
        self.assertEqual([v[0] for v, _ in selected], [10, 11, 16])
        expanded = expand_training([first, repeat], {
            first.run_id: selected, repeat.run_id: [(repeat.vector, (NS, 6*NS))]})
        self.assertEqual(len(expanded), 4)
        self.assertTrue(all(r.targets is first.targets for r in expanded[:3]))
        self.assertNotIn(BPF, expanded[1].targets)
        for w in (head_weights(expanded), weights(expanded),
                  weights([p for p in pairs(expanded) if p.target == LAVD])):
            self.assertAlmostEqual(sum(w[:3]), w[3])
        self.assertAlmostEqual(sum(weights(expanded)), 2)
        self.assertAlmostEqual(sum(weights(pairs(expanded))), 4)

    @unittest.skipUnless(importlib.util.find_spec("sklearn"), "scikit-learn not installed")
    def test_multiwindow_training_expands_only_training_rows_in_each_fold(self):
        from Agent.Model.outcomes.replay import expand_training
        from Agent.Model.outcomes.train import train

        self.staged_runs()
        out = self.dataset.parent / "multi"
        with self.assertRaisesRegex(ValueError, "replay-archive"):
            train(self.dataset, out, train_windows=3)
        with self.assertRaisesRegex(ValueError, "positive"):
            train(self.dataset, out, train_windows=0)

        def stream(folder, config, schema):
            names = schema["metrics"]
            base = 10 + POLICIES.index(folder.name)
            samples = [Sample(i*NS, 1., dict.fromkeys(names, base + (100 if i > 6 else 0)),
                              dict.fromkeys(names, ("ok", (i-1)*NS, i*NS))) for i in range(2, 17)]
            return samples, (NS, 16*NS)

        fits = []
        def track(examples, selected):
            fits.append(expand_training(examples, selected))
            return fits[-1]

        with patch("Agent.Model.outcomes.replay.observed_window", side_effect=stream), \
                patch("Agent.Model.outcomes.train.expand_training", side_effect=track):
            train(self.dataset, out, "pressure-lookup", replay_archive=out.parent, train_windows=3)
        self.assertEqual([len(x) for x in fits], [54, 54, 108])
        self.assertFalse({x.config_id for x in fits[0]} & {x.config_id for x in fits[1]})
        self.assertEqual(len(read_csv(out / "training_windows.csv")), 108)
        self.assertEqual(len(read_csv(out / "heldout_gate.csv")), 36)
        self.assertEqual(read_json(out / "model_metadata.json")["training_rows"], 36)
        self.assertEqual(PolicyPredictor.load(out).model.ranges[DEFAULT][0], (10, 110))

    def test_gate_replay_stops_at_first_confirmed_action(self):
        steps = [([0], ((t-5)*NS, t*NS)) for t in range(6, 12)]
        steps[1] = None
        trace = Trace(NS, steps)
        rescue = {LAVD: Outcome(.65, 0, .1, 4), BPF: None, RUSTY: None}
        later = {LAVD: None, BPF: None, RUSTY: Outcome(.85, 0, .1, 4)}
        first = first_action(DEFAULT, trace, [rescue]*3 + [later]*2, MappingConfig())
        self.assertEqual(first["target"], LAVD)
        self.assertEqual(first["scored_windows"], 3)
        self.assertEqual(first["first_ready_s"], 8)
        none = first_action(DEFAULT, trace, [rescue]*3 + [later]*2, MappingConfig(confirmations=3))
        self.assertEqual(none["target"], DEFAULT)
        self.assertIsNone(none["first_ready_s"])

    def test_replay_never_reuses_a_good_window_or_another_runs_state(self):
        obs, _, rows = load_examples(self.dataset, "main")
        samples = [Sample(i*NS, 1., dict.fromkeys(obs["metrics"], 10),
                          dict.fromkeys(obs["metrics"], ("ok", (i-1)*NS, i*NS))) for i in range(2, 9)]
        samples[6] = Sample(8*NS, 1., {}, {})
        steps = list(rolling_windows(DEFAULT, samples, obs, (NS, 8*NS)))
        self.assertEqual([s is not None for s in steps], [True, True, False])
        model = PressureLookup(rows, obs["feature_names"], 2)
        starts = [r for r in rows if r.current == DEFAULT][:2]
        # Two windows in the first run are outside training support. The
        # second run must receive only its own in-range scores.
        bad = ([99, *steps[0][0][1:]], steps[0][1])
        traces = {starts[0].run_id: Trace(NS, [bad, bad]),
                  starts[1].run_id: Trace(NS, steps)}
        a, b = first_actions(model, starts, traces, MappingConfig())
        self.assertEqual(a["unsupported_windows"], 2)
        self.assertEqual(a["outside_counts"], '{"cpu_usage_mean": 2}')
        self.assertEqual(b["unsupported_windows"], 0)

    @unittest.skipUnless(importlib.util.find_spec("sklearn"), "scikit-learn not installed")
    def test_gate_replay_verifies_archive_and_uses_held_fold(self):
        from Agent.Model.outcomes.train import train

        path, runs = self.staged_runs()
        for r in runs:
            if r["scheduler"] == RUSTY:
                r.update(actual_rps=900, strict_front_met=False)
        write_csv(path, list(runs[0]), runs)

        def stream(folder, config, schema):
            names = schema["metrics"]
            values = dict.fromkeys(names, 10 + POLICIES.index(folder.name))
            samples = [Sample(i*NS, 1., values, dict.fromkeys(names, ("ok", (i-1)*NS, i*NS)))
                       for i in range(2, 8)]
            return samples, (NS, 7*NS)

        out = self.dataset.parent / "checks"
        with patch("Agent.Model.outcomes.replay.observed_window", side_effect=stream):
            train(self.dataset, out, "pressure-lookup", group_checks=("block",), replay_archive=out.parent)
            held = read_csv(out / "heldout_gate_block.csv")
            starts = [r for r in held if r["current"] == DEFAULT]
            self.assertEqual(len(starts), 12)
            for r in starts:
                # Only training on block 1 yields a unique winning action.
                self.assertEqual(r["target"], LAVD if r["fold"] == "2" else DEFAULT)
                self.assertEqual(r["first_ready_s"], "6.0" if r["fold"] == "2" else "")
            windows = self.dataset / "main/windows.csv"
            observations = read_csv(windows)
            observations[0]["cpu_usage_mean"] = "33"
            write_csv(windows, list(observations[0]), observations)
            with self.assertRaisesRegex(ValueError, "Archive differs"):
                train(self.dataset, out, "pressure-lookup", replay_archive=out.parent)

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
    def test_external_archive_excludes_training_configs_and_rejects_environment_mismatch(self):
        from Agent.Model.outcomes.crosscheck import crosscheck
        from Agent.Model.outcomes.train import train

        model, report = self.dataset.parent / "model", self.dataset.parent / "external"
        subset = self.dataset.parent / "subset"
        shutil.copytree(self.dataset, subset)
        for path in [subset / "run_evidence.csv", subset / "main/windows.csv"]:
            rows = [r for r in read_csv(path) if int(r["config_id"]) < 4]
            write_csv(path, list(rows[0]), rows)
        with self.assertRaisesRegex(ValueError, "Pressure tail requires"):
            train(subset, model, "outcome-forest", features="full", pressure_tail=True)
        train(subset, model, "pressure-lookup", pressure_tail=True)
        with self.assertRaisesRegex(ValueError, "No unseen"):
            crosscheck(model, subset, report)
        result = crosscheck(model, self.dataset, report)
        self.assertEqual(result["excluded_configs"], 4)
        self.assertEqual(result["unseen_configs"], 2)
        self.assertEqual({r["config_id"] for r in read_csv(report / "heldout.csv")}, {"4", "5"})
        configs = read_json(self.dataset / "configurations.json")
        for cfg in configs.values():
            cfg["cpus"] = [0]
        write_json(self.dataset / "configurations.json", configs)
        with self.assertRaisesRegex(ValueError, "environments"):
            crosscheck(model, self.dataset, report)
        metadata = read_json(model / "model_metadata.json")
        metadata["pressure_tail"] = False
        write_json(model / "model_metadata.json", metadata)
        with self.assertRaisesRegex(ValueError, "Incompatible"):
            PolicyPredictor.load(model)

    def staged_runs(self):
        path = self.dataset / "run_evidence.csv"
        runs = read_csv(path)
        for r in runs:
            block = 1 if r["batch_id"] == "first" else 2
            stage = "pilot" if r["config_id"] == "0" else "coarse"
            r.update(queue=f"{stage}-block-{block:02}", front_workers=4,
                     back_threads=4 if int(r["config_id"]) < 3 else 8)
        write_csv(path, list(runs[0]), runs)
        return path, runs

    def test_activity_profiles_use_only_observable_metrics(self):
        from Agent.Model.sampling import check_interval

        pressure = observation_contract(pressure_only=True)
        self.assertEqual(observation_contract(profile="pressure"), pressure)
        self.assertEqual(observation_contract(profile="full"), observation_contract())
        for profile in ("events", "activity"):
            obs, _, rows = load_examples(self.dataset, "main", features=profile)
            extra = {"context_switches_per_sec", "sched_wakeups_per_sec"}
            if profile == "activity":
                extra.add("sched_wakeup_latency_p95_us")
            self.assertEqual(set(obs["metrics"]), set(pressure["metrics"]) | extra)
            self.assertEqual(rows[0].vector, [10] * len(obs["metrics"]) + [1, 0, 0, 0])
            with self.assertRaisesRegex(ValueError, "Subsecond"):
                check_interval(obs, NS // 2)
        with self.assertRaisesRegex(ValueError, "profile"):
            observation_contract(profile="typo")

    def test_paired_scores_compare_common_directions_and_reject_mismatches(self):
        from Agent.Model.outcomes.crosscheck import paired_scores

        one = dict(run_id="1", config_id="a", current=DEFAULT, candidate=LAVD, hold_score=.25,
                   candidate_score=.75, hold_passed=False, candidate_passed=True)
        two = dict(one, run_id="2", hold_score=None, candidate_score=None)
        three = dict(one, run_id="3")
        path = self.dataset / "heldout_actions.csv"
        write_csv(path, list(one), [three, two, one])
        audit = [dict(one, candidate_score=.5), dict(one, run_id="2"), dict(two, run_id="3")]
        compare = paired_scores(self.dataset, audit)
        self.assertEqual(compare["common"], 1)
        self.assertEqual(compare["reference"]["candidate"]["brier"], .25**2)
        self.assertEqual(compare["current"]["candidate"]["brier"], .5**2)
        with self.assertRaisesRegex(ValueError, "directions"):
            paired_scores(self.dataset, audit[:-1])
        with self.assertRaisesRegex(ValueError, "labels"):
            paired_scores(self.dataset, [dict(audit[0], candidate_passed=False), *audit[1:]])
        one.update(front_gain=1., predicted_front_gain=.5, log_gain=None, predicted_log_gain=.4)
        two = dict(one, run_id="2", predicted_front_gain=None)
        write_csv(path, list(one), [one, two])
        gains = paired_scores(self.dataset, [dict(one, predicted_front_gain=.9), two])["gains"]
        self.assertEqual(gains["reference"]["front_gain"]["pairs"], 1)
        self.assertAlmostEqual(gains["current"]["front_gain"]["rmse"], .1)
        self.assertNotIn("log_gain", gains["current"])
        with self.assertRaisesRegex(ValueError, "gain labels"):
            paired_scores(self.dataset, [dict(one, front_gain=0), two])

    def test_paired_replay_counts_recovered_support_and_checks_reference(self):
        from Agent.Model.outcomes.crosscheck import paired_replay

        old = dict(run_id="r", config_id="a", current=DEFAULT, passing=LAVD, before=False, complete=True,
                   after=False, target=DEFAULT, first_ready_s=None, scored_windows=5, unsupported_windows=5)
        new = dict(old, after=True, target=LAVD, first_ready_s=7, unsupported_windows=0)
        path = self.dataset / "heldout_gate.csv"
        write_csv(path, list(old), [old])
        args = (self.dataset, [new], {"r": "p1"}, {}, {"r": "round"})
        result = paired_replay(*args)[DEFAULT]
        self.assertEqual((result["added"], result["new_support"], result["lost_support"]), (1, 1, 0))
        self.assertIsNone(result["by_period"]["p1"]["median_delay_delta_s"])
        write_csv(path, list(old), [dict(old, before=True)])
        with self.assertRaisesRegex(ValueError, "labels"):
            paired_replay(*args)

    @unittest.skipUnless(importlib.util.find_spec("sklearn"), "scikit-learn not installed")
    def test_time_subset_preserves_external_cohort_and_checks_features(self):
        from Agent.Model.outcomes.crosscheck import crosscheck
        from Agent.Model.outcomes.train import train

        path, runs = self.staged_runs()
        out = self.dataset.parent / "subset"
        report = self.dataset.parent / "report"
        split = "20261208T081038"
        with self.assertRaisesRegex(ValueError, "UTC queue"):
            train(self.dataset, out, train_since=split)
        for r in runs:
            r["queue"] = "20261201T081038" if int(r["config_id"]) < 2 else split
        write_csv(path, list(runs[0]), runs)
        with self.assertRaisesRegex(ValueError, "both sides"):
            train(self.dataset, out, train_since="20261210T000000")
        train(self.dataset, out, "joint-forest", features="events", train_since=split,
              group_checks=["threads"])
        meta = read_json(out / "model_metadata.json")
        self.assertEqual(meta["training_config_ids"], ["2", "3", "4", "5"])
        self.assertEqual(len(meta["archive_config_ids"]), 6)
        for name in ("heldout.csv", "heldout_threads.csv"):
            self.assertEqual({r["config_id"] for r in read_csv(out / name)}, {"2", "3", "4", "5"})
        with self.assertRaisesRegex(ValueError, "No unseen"):
            crosscheck(out, self.dataset, report)
        meta["features"] = "activity"
        write_json(out / "model_metadata.json", meta)
        with self.assertRaisesRegex(ValueError, "Incompatible"):
            PolicyPredictor.load(out)

    def test_drift_includes_technical_failures_without_scoring_them(self):
        from Agent.Model.outcomes.drift import audit

        path, runs = self.staged_runs()
        new = self.dataset.parent / "new"
        shutil.copytree(self.dataset, new)
        out = self.dataset.parent / "drift"
        split = "20261208T081038"
        for r in runs:
            r["queue"] = "20261201T081038" if int(r["config_id"]) < 2 else split
        write_csv(path, list(runs[0]), runs)
        data = audit(self.dataset, new, out, split)
        exact = [r for r in data["comparisons"] if r["match"] == "exact"]
        self.assertEqual([r["policy_pairs"] for r in exact], [8, 16])
        self.assertEqual([r["measured"] for r in exact], [6, 12])
        profiles = read_csv(out / "profiles.csv")
        for row in profiles:
            if row["current"] == BPF:
                self.assertEqual(row["technical_failures"], "2")
                self.assertEqual(row["pass_rate"], "")
                self.assertEqual(row["back_eps"], "")
        runs[0]["queue"] = "holdout-block-01"
        write_csv(path, list(runs[0]), runs)
        with self.assertRaisesRegex(ValueError, "Blind"):
            audit(self.dataset, new, out, split)

    def test_drift_pairs_prioritize_repeats_and_never_use_outcomes_for_matching(self):
        from Agent.Model.outcomes.drift import matched

        def point(cid, psi, **extra):
            return dict(dict(era="early", current=DEFAULT, config=cid, threads="4x4", windows=2,
                             cpu_usage_mean=90., runnable_per_cpu=1., cpu_psi_some_pct=psi,
                             pass_rate=0., back_eps=10.), **extra)

        old = [point("A", 30), point("B", 15), point("C", 16), point("D", 10)]
        new = [point("A", 15), point("E", 16), point("F", 10, current=LAVD),
               point("G", 10, threads="4x8"), point("H", 21)]
        for score in [0., 1.]:
            pairs = list(matched(old, [dict(p, pass_rate=score, back_eps=5) for p in new]))
            self.assertEqual([(p["old_config"], p["new_config"]) for p in pairs],
                             [("A", "A"), ("C", "E")])
            self.assertEqual(pairs[1]["back_ratio"], .5)
            self.assertEqual(pairs[1]["pass_delta"], score)

    @unittest.skipUnless(importlib.util.find_spec("sklearn"), "scikit-learn not installed")
    def test_external_calibration_replays_both_versions_without_rewriting_model(self):
        from Agent.Model.outcomes.crosscheck import crosscheck
        from Agent.Model.outcomes.train import train

        model, report = self.dataset.parent / "model", self.dataset.parent / "report"
        train(self.dataset, model, "pressure-lookup", calibrate=True)
        saved = {p: p.read_bytes() for p in model.iterdir()}
        configs = read_json(self.dataset / "configurations.json")
        write_json(self.dataset / "configurations.json", {"new" + k: v for k, v in configs.items()})
        split = "20261208T081038"
        for path in [self.dataset / "run_evidence.csv", self.dataset / "main/windows.csv"]:
            rows = read_csv(path)
            for row in rows:
                if path.name == "run_evidence.csv":
                    row["queue"] = "20261207T081038" if int(row["config_id"]) < 4 else split
                row["config_id"] = "new" + row["config_id"]
            write_csv(path, list(rows[0]), rows)
        data = crosscheck(model, self.dataset, report, calibration_before=split)
        self.assertEqual(data["temporal_calibration"]["calibration_configs"], 4)
        self.assertEqual(data["unseen_configs"], 2)
        self.assertEqual(data["windows"], data["unguarded"]["windows"])
        for filename in ("heldout.csv", "heldout_direct.csv"):
            self.assertEqual({r["config_id"] for r in read_csv(report / filename)}, {"new4", "new5"})
        self.assertEqual(saved, {p: p.read_bytes() for p in model.iterdir()})

    @unittest.skipUnless(importlib.util.find_spec("sklearn"), "scikit-learn not installed")
    def test_outer_holdout_cannot_change_inner_calibration_or_reloaded_model_contract(self):
        from Agent.Model.outcomes.train import train

        path, runs = self.staged_runs()
        out = self.dataset.parent / "calibrated"

        def fit():
            return train(self.dataset, out, "pressure-lookup", group_checks=("block",), calibrate=True)

        first = fit()
        checks = first["block_check"]["calibration_by_fold"]
        self.assertEqual(checks["1"]["training_periods"], 1)
        self.assertEqual(checks["1"]["folds"], 3)
        # Flip all measured outcomes of the first period. Its own calibrator
        # must have seen only the second period.
        for r in runs:
            if r["batch_id"] == "first" and r["technical_valid"] == "True":
                passed = r["strict_front_met"] != "True"
                r.update(strict_front_met=passed, actual_rps=1000 if passed else 900)
        write_csv(path, list(runs[0]), runs)
        second = fit()["block_check"]["calibration_by_fold"]
        self.assertEqual(checks["1"], second["1"])
        self.assertNotEqual(checks["2"], second["2"])
        loaded = PolicyPredictor.load(out)
        self.assertEqual(loaded.model.calibration.training_periods, 2)
        meta = read_json(out / "model_metadata.json")
        meta["calibration"]["sources"]["model"]["offset"] = .9
        write_json(out / "model_metadata.json", meta)
        with self.assertRaisesRegex(ValueError, "Incompatible"):
            PolicyPredictor.load(out)

    def test_partition_rounds_before_pair_expansion(self):
        path, runs = self.staged_runs()
        blocks = group_folds(self.dataset, "block")
        threads = group_folds(self.dataset, "threads")
        self.assertEqual(len(blocks), len(runs))  # includes the failed BPF runs
        self.assertEqual({blocks[f"0/first/{p}"] for p in POLICIES}, {1})
        self.assertEqual(blocks[f"0/second/{LAVD}"], 2)
        self.assertEqual({threads[r["run_id"]] for r in runs if int(r["config_id"]) < 3}, {"4x4"})
        self.assertEqual(threads[f"4/second/{DEFAULT}"], "4x8")
        runs[0]["queue"] = "pilot-block-02"
        write_csv(path, list(runs[0]), runs)
        with self.assertRaisesRegex(ValueError, "split round"):
            group_folds(self.dataset, "block")
        with self.assertRaisesRegex(ValueError, "split round"):
            load_examples(self.dataset, "main")
        for stage in ("holdout", "transfer"):
            runs[0]["queue"] = f"{stage}-block-01"
            write_csv(path, list(runs[0]), runs)
            with self.assertRaisesRegex(ValueError, "Blind"):
                group_folds(self.dataset, "threads")
            with self.assertRaisesRegex(ValueError, "Blind"):
                load_examples(self.dataset, "main")

    @unittest.skipUnless(importlib.util.find_spec("sklearn"), "scikit-learn not installed")
    def test_pairwise_baseline_rejects_cross_block_votes(self):
        from Agent.Model.outcomes.pairwise_baseline import replay

        self.staged_runs()
        obs, _, rows = load_examples(self.dataset, "main", pressure_only=False)
        with self.assertRaisesRegex(ValueError, "whole configurations"):
            replay(rows, [], obs, group_folds(self.dataset, "block"))

    @unittest.skipUnless(importlib.util.find_spec("sklearn"), "scikit-learn not installed")
    def test_block_and_thread_replay(self):
        from Agent.Model.outcomes.train import train

        path, runs = self.staged_runs()
        # A candidate can have a measured result without its own valid Collector
        # window. Leave one result missing in block 2 to check the common set.
        for r in runs:
            if r["scheduler"] == BPF and r["run_id"] != f"0/second/{BPF}":
                r.update(technical_valid=True, strict_front_met=False)
        write_csv(path, list(runs[0]), runs)
        out = self.dataset.parent / "checks"
        stats = train(self.dataset, out, "pressure-lookup", group_checks=("block", "threads"))
        self.assertEqual(set(stats["threads_check"]["folds"]), {"4x4", "4x8"})
        check = stats["block_check"]
        self.assertEqual(check[DEFAULT]["windows"], 11)
        self.assertEqual(check["matched"][DEFAULT]["windows"], 10)
        self.assertEqual(check["matched"]["windows"], 30)
        self.assertEqual(check["matched"]["folds"]["1"][DEFAULT]["oracle"], 1)
        self.assertEqual(check["matched"]["folds"]["2"][DEFAULT]["oracle"], 0)
        self.assertEqual(check["matched"][DEFAULT]["oracle"], .5)
        # 6 passing LAVD runs out of 11. One configuration has only its
        # passing run left, and must still weigh the same as the other five.
        self.assertAlmostEqual(check[DEFAULT]["fixed"][LAVD], 3.5 / 6)
        self.assertEqual(check[DEFAULT]["oracle_passes"], 6)
        # A failed default still allows comparing the two passing alternatives.
        self.assertEqual(check[LAVD]["vs_fixed"][RUSTY]["back_pairs"], 6)
        self.assertEqual(check[LAVD]["vs_fixed"][RUSTY]["median_back_gain"], -.5)
        self.assertEqual(check[LAVD]["vs_fixed"][RUSTY]["below_minus_5pct"], 6)
        self.assertIsNone(check[BPF]["oracle"])
        self.assertIsNone(check[BPF]["fixed"][LAVD])
        self.assertEqual(check[DEFAULT]["recoverable"], 6)
        self.assertEqual(check[LAVD]["at_risk"], 6)
        self.assertEqual(check["directions"][f"{DEFAULT}->{LAVD}"]["front_gain"]["pairs"], 12)
        for row in read_csv(out / "heldout_actions_block.csv"):
            # First block has positive rescue labels, second has zero. A model
            # trained without its test block must predict the opposite label.
            if row["current"] == DEFAULT and row["candidate"] == LAVD:
                self.assertEqual(float(row["front_gain"]) + float(row["predicted_front_gain"]), 1)
        for row in read_csv(out / "heldout_threads.csv"):
            self.assertEqual(row["fold"], "4x4" if int(row["config_id"]) < 3 else "4x8")

    @unittest.skipUnless(importlib.util.find_spec("sklearn"), "scikit-learn not installed")
    def test_train_load_and_score_latest_observation(self):
        from Agent.Model.outcomes.train import train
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
        from Agent.Model.outcomes.joint import pairs, weights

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
        from Agent.Model.outcomes.train import train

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
