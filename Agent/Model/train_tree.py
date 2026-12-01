"""Train and validate the Wisp scheduler decision tree."""
import argparse
from collections import Counter
from collections.abc import Sequence
import math
from pathlib import Path
from statistics import mean
from typing import TypedDict, cast

if __package__:
    from .features import IDS, POLICIES, PolicyName, Sample, UnusableWindow, read_json, validate_schema, window_vector, write_json
    from .records import read_csv, write_csv
else:
    from features import IDS, POLICIES, PolicyName, Sample, UnusableWindow, read_json, validate_schema, window_vector, write_json
    from records import read_csv, write_csv

PREDICTION_API_VERSION = 1
MODEL_PARAMS = {"max_depth": 3, "min_samples_leaf": 15, "random_state": 42}


class Recommendation(TypedDict):
    predicted_policy: PolicyName
    window_start_ns: int
    window_end_ns: int


class NoRecommendation(TypedDict):
    predicted_policy: None
    reason: str


PredictionResult = Recommendation | NoRecommendation


class PolicyPredictor:
    def __init__(self, model, schema):
        validate_schema(schema)
        if model.n_features_in_ != len(schema["feature_names"]):
            raise ValueError("Model and feature schema have different dimensions")
        self.model, self.schema = model, schema

    @classmethod
    def load(cls, directory: Path) -> "PolicyPredictor":
        """Load a trusted local model directory created by this training script."""
        import joblib
        import sklearn

        metadata = read_json(directory / "model_metadata.json")
        if metadata["scikit_learn_version"] != sklearn.__version__:
            raise ValueError(f"Model requires scikit-learn {metadata['scikit_learn_version']}")
        return cls(joblib.load(directory / "model.joblib"), read_json(directory / "feature_schema.json"))

    def predict_policy(
        self,
        current_policy: PolicyName,
        samples: Sequence[Sample],
        *,
        bounds: tuple[int, int] | None = None,
    ) -> PredictionResult:
        """Predict from time-ordered Sample objects from the current policy period."""
        if bounds is not None and not 0 <= bounds[0] < bounds[1]:
            raise ValueError("Prediction bounds must satisfy 0 <= start_ns < decision_ns")
        try:
            vector, (start, end) = window_vector(current_policy, samples, self.schema, bounds=bounds)
        except UnusableWindow as exc:
            return {"predicted_policy": None, "reason": str(exc)}
        prediction = str(self.model.predict([vector])[0])
        if prediction not in POLICIES:
            raise ValueError(f"Model returned an unknown policy: {prediction}")
        return {"predicted_policy": cast(PolicyName, prediction),
                "window_start_ns": start, "window_end_ns": end}


def training_rows(dataset, schema):
    records = read_csv(dataset / "dataset.csv")
    samples, target, groups = [], [], []
    expected = [*IDS, *schema["feature_names"]]
    known_ids, known_configs = set(), {}
    for row in records:
        if list(row) != expected:
            raise ValueError("dataset.csv columns or order differ from feature_schema.json")
        run_id, config_id, current, label = (row[name] for name in IDS)
        if not run_id or not config_id or run_id in known_ids:
            raise ValueError(f"Missing or duplicate run/config ID: {run_id}")
        if current not in POLICIES or label not in POLICIES:
            raise ValueError(f"Invalid scheduler in {run_id}")
        if known_configs.setdefault(config_id, label) != label:
            raise ValueError(f"Inconsistent labels in {config_id}")
        known_ids.add(run_id)
        vector = [float(row[name]) for name in schema["feature_names"]]
        if not all(math.isfinite(value) for value in vector):
            raise ValueError(f"Nonfinite input feature in {run_id}")
        if vector[-len(POLICIES):] != [int(current == policy) for policy in POLICIES]:
            raise ValueError(f"Invalid scheduler encoding in {run_id}")
        samples.append(vector)
        target.append(label)
        groups.append(config_id)
    return records, samples, target, groups


def policy_counts(values):
    counts = Counter(values)
    return {policy: counts[policy] for policy in POLICIES}


def paired_performance(predictions):
    comparable = [row for row in predictions if row["current_front_met"] != ""
                  and row["predicted_front_met"] != ""]
    common = [row for row in comparable if row["current_front_met"] and row["predicted_front_met"]]
    metrics = {"paired_records": len(comparable), "without_comparable_pair": len(predictions) - len(comparable),
               "both_pass_records": len(common)}
    for side in ("current", "predicted"):
        metrics[f"{side}_front_pass_rate"] = (
            mean(row[f"{side}_front_met"] for row in comparable) if comparable else None)
        metrics[f"{side}_mean_back_events_s_both_pass"] = (
            mean(row[f"{side}_back_events_s"] for row in common) if common else None)
    return metrics


def train(dataset, output, folds):
    import joblib
    import sklearn
    from sklearn.model_selection import GroupKFold
    from sklearn.tree import DecisionTreeClassifier, export_text

    dataset, output = dataset.resolve(), output.resolve()
    if output.is_relative_to(dataset) or dataset.is_relative_to(output):
        raise ValueError("Choose a model directory separate from the dataset")
    schema = read_json(dataset / "feature_schema.json")
    validate_schema(schema)
    records, samples, target, groups = training_rows(dataset, schema)
    distinct = len(set(groups))
    if folds < 2 or distinct < folds or len(set(target)) < 2:
        raise ValueError(f"Need ≥2 label classes and ≥{folds} distinct configs for grouped validation. "
                         f"Found {len(set(target))} classes and {distinct} configs.")
    measured, by_id = {}, {}
    for row in read_csv(dataset / "run_evidence.csv"):
        key = row["batch_id"], row["run"], row["current_policy"]
        if row["run_id"] in by_id or key in measured:
            raise ValueError(f"Duplicate evidence row: {row['run_id']}")
        measured[key] = row
        by_id[row["run_id"]] = row

    predictions, fold_reports, validation_groups = {}, [], set()
    for fold, (train_rows, test_rows) in enumerate(GroupKFold(n_splits=folds).split(samples, target, groups), 1):
        train_groups = {groups[i] for i in train_rows}
        test_groups = {groups[i] for i in test_rows}
        if train_groups & test_groups or validation_groups & test_groups:
            raise ValueError(f"Configuration appears in multiple validation folds: fold {fold}")
        validation_groups |= test_groups
        model = DecisionTreeClassifier(**MODEL_PARAMS).fit(
            [samples[i] for i in train_rows], [target[i] for i in train_rows])
        predicted = model.predict([samples[i] for i in test_rows])
        fold_predictions = []
        for i, recommendation in zip(test_rows, predicted, strict=True):
            ids = {name: records[i][name] for name in IDS}
            recommendation = str(recommendation)
            run_id = ids["run_id"]
            current = by_id[run_id]
            if any(current[key] != value for key, value in ids.items()) or current["skip_reason"]:
                raise ValueError(f"Evidence does not match training record: {run_id}")
            counterfactual = measured.get((current["batch_id"], current["run"], recommendation))
            if counterfactual and counterfactual["config_id"] != ids["config_id"]:
                raise ValueError(f"Compared configuration differs: {run_id}")
            row = {**ids, "predicted_policy": recommendation, "fold": fold,
                   "predicted_policy_evidence_run_id": counterfactual["run_id"] if counterfactual else ""}
            for side, evidence in (("current", current), ("predicted", counterfactual)):
                if evidence and evidence["strict_front_met"] in {"True", "False"}:
                    row[f"{side}_front_met"] = evidence["strict_front_met"] == "True"
                    row[f"{side}_back_events_s"] = float(evidence["back_events_s"])
                else:
                    row[f"{side}_front_met"] = row[f"{side}_back_events_s"] = ""
            if run_id in predictions:
                raise ValueError(f"Duplicate validation prediction: {run_id}")
            predictions[run_id] = row
            fold_predictions.append(row)
        fold_reports.append({
            "fold": fold, "train_configs": len(train_groups), "validation_configs": len(test_groups),
            "validation_config_ids": sorted(test_groups), "train_records": len(train_rows),
            "validation_records": len(test_rows),
            "accuracy": mean(row["target_policy"] == row["predicted_policy"] for row in fold_predictions),
            "train_target_counts": policy_counts(target[i] for i in train_rows),
            "validation_target_counts": policy_counts(target[i] for i in test_rows),
            "predicted_policy_counts": policy_counts(predicted),
            "performance": paired_performance(fold_predictions),
        })

    ordered = [predictions[row["run_id"]] for row in records]
    final = DecisionTreeClassifier(**MODEL_PARAMS).fit(samples, target)
    metadata = {"scikit_learn_version": sklearn.__version__, "parameters": MODEL_PARAMS,
                "tree_depth": int(final.get_depth()), "leaf_count": int(final.get_n_leaves()),
                "feature_count": len(schema["feature_names"]), "target_counts": policy_counts(target)}
    report = {
        "data_coverage": read_json(dataset / "coverage.json"), "model": metadata,
        "accuracy": mean(row["target_policy"] == row["predicted_policy"] for row in ordered),
        "current_policy_accuracy": mean(row["target_policy"] == row["current_policy"] for row in ordered),
        "current_policy_counts": policy_counts(row["current_policy"] for row in ordered),
        "predicted_policy_counts": policy_counts(row["predicted_policy"] for row in ordered),
        "performance_basis": "Original RPS and p99 limits; actual fixed-policy results in the same "
                             "held-out batch and round; estimates per validation input, with repeated "
                             "use of the same benchmark attempt possible.",
        "performance": paired_performance(ordered),
        "folds": fold_reports,
    }
    output.mkdir(parents=True, exist_ok=True)
    joblib.dump(final, output / "model.joblib")
    write_json(output / "feature_schema.json", schema)
    write_json(output / "model_metadata.json", metadata)
    write_json(output / "validation.json", report)
    write_csv(output / "predictions.csv", list(ordered[0]), ordered)
    (output / "tree.txt").write_text(export_text(final, feature_names=schema["feature_names"]), encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--folds", type=int, default=5)
    args = parser.parse_args()
    try:
        report = train(args.dataset_dir, args.output_dir, args.folds)
    except (OSError, ValueError, ImportError, KeyError) as exc:
        parser.exit(2, f"Training failed: {exc}\n")
    print(f"Tree depth: {report['model']['tree_depth']}; "
          f"grouped accuracy: {report['accuracy']:.2%}")


if __name__ == "__main__":
    main()
