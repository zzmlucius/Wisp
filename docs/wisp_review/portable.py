"""Optional shadow-test adapter for the Wisp binary pairwise random forest.

Export only from a trusted local training directory. No model selection, live
collection, privileges or scheduler changes. Reading the JSON needs only Python.
"""
import argparse
from array import array
import json
from pathlib import Path

from Agent.Model.features import POLICIES
from Agent.Model.pairwise.rules import candidate_vector, recommendation
from Agent.Model.predictor import PairwisePolicyPredictor, PolicyPredictor


class Forest:
    classes_ = (0, 1)

    def __init__(self, spec):
        self.n_features_in_ = spec["dimensions"]
        self.trees = spec["trees"]
        if not self.trees:
            raise ValueError("Empty forest")
        for tree in self.trees:
            if not tree:
                raise ValueError("Empty tree")
            for i, (feature, cut, left, right, score) in enumerate(tree):
                if left == right == -1 and 0 <= score <= 1:
                    continue
                if not (0 <= feature < self.n_features_in_ and i < left < len(tree) and i < right < len(tree)):
                    raise ValueError("Invalid tree node")

    def score(self, values):
        # sklearn converts dense inputs to float32 before comparing to float64 cuts.
        x = array("f", values)
        total = 0.0
        for tree in self.trees:
            i = 0
            while True:
                feature, cut, left, right, value = tree[i]
                if left == -1:
                    total += value
                    break
                i = left if x[feature] <= cut else right
        return total / len(self.trees)


class Portable(PairwisePolicyPredictor):
    def __init__(self, spec):
        super().__init__(Forest(spec), spec["schema"], "forest", spec["supported"])

    def scores_for_vector(self, current_policy, vector):
        return {p: self.model.score(candidate_vector(vector, p))
                if (current_policy, p) in self.supported else None
                for p in POLICIES if p != current_policy}


def export(model_dir, dataset, output):
    from Agent.Model.pairwise.train_pairwise import load_features, same_scores, score_windows
    from sklearn.ensemble import RandomForestClassifier

    model = PolicyPredictor.load(model_dir)
    if not isinstance(model, PairwisePolicyPredictor) or not isinstance(model.model, RandomForestClassifier):
        raise ValueError("Requires Wisp's binary pairwise RandomForestClassifier")
    trees = []
    for estimator in model.model.estimators_:
        t = estimator.tree_
        probs = t.value[:, 0, 1] / t.value[:, 0, :].sum(axis=1)
        trees.append(list(zip(t.feature.tolist(), t.threshold.tolist(), t.children_left.tolist(),
                              t.children_right.tolist(), probs.tolist(), strict=True)))
    spec = dict(dimensions=int(model.model.n_features_in_), trees=trees, schema=model.schema,
                supported=sorted(model.supported))
    text = json.dumps(spec, allow_nan=False, separators=(",", ":"))
    portable = Portable(json.loads(text))
    windows = [w for w in load_features(dataset / "windows.csv", model.schema["observation"]["feature_names"])
               if w["case"] == "mixed"]
    if not windows:
        raise ValueError("Missing validation windows")
    reference = score_windows((model.model, model.supported), windows)
    for w in windows:
        current = w["current_policy"]
        scores = portable.scores_for_vector(current, w["vector"])
        expected = reference[w["run_id"]]
        if not same_scores(scores, expected) or recommendation(current, scores) != recommendation(current, expected):
            raise ValueError(f"Mismatch on {w['run_id']}")
    with output.open("x", encoding="utf-8") as f:
        f.write(text)
    print("Verified", len(windows), "mixed observations against sklearn before export")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    export(args.model, args.dataset, args.output)


if __name__ == "__main__":
    main()
