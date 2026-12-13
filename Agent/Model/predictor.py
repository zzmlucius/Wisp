"""Stable policy-prediction interface shared by the Wisp model layer."""
from collections.abc import Sequence
from pathlib import Path
from typing import NotRequired, TypedDict, cast

if __package__:
    from .features import POLICIES, PolicyName, Sample, UnusableWindow, read_json, validate_schema, window_vector
else:
    from features import POLICIES, PolicyName, Sample, UnusableWindow, read_json, validate_schema, window_vector

PREDICTION_API_VERSION = 1


class Recommendation(TypedDict):
    predicted_policy: PolicyName
    window_start_ns: int
    window_end_ns: int
    scores: NotRequired[dict[str, float | None]]
    reason: NotRequired[str]


class NoRecommendation(TypedDict):
    predicted_policy: None
    reason: str
    scores: NotRequired[dict[str, float | None]]


PredictionResult = Recommendation | NoRecommendation


MODEL_DIRECTORIES = {"decision-tree": "tree", "random-forest": "random-forest"}
DEFAULT_MODELS_DIR = Path(__file__).resolve().parent / "results" / "fedora"


class PolicyPredictor:
    def __init__(self, model, schema, model_name="decision-tree"):
        validate_schema(schema)
        if model.n_features_in_ != len(schema["feature_names"]):
            raise ValueError("Model and feature schema have different dimensions")
        self.model, self.schema, self.model_name = model, schema, model_name

    @classmethod
    def load(cls, directory: Path) -> "PolicyPredictor":
        """Load a trusted local model directory created by this training script."""
        import joblib
        import sklearn

        metadata = read_json(directory / "model_metadata.json")
        if metadata["scikit_learn_version"] != sklearn.__version__:
            raise ValueError(f"Model requires scikit-learn {metadata['scikit_learn_version']}")
        name = metadata.get("model_name", "decision-tree")
        model = joblib.load(directory / "model.joblib")
        schema = read_json(directory / "feature_schema.json")
        if metadata.get("task") == "pairwise":
            return PairwisePolicyPredictor(model, schema, name, metadata["supported_combinations"])
        return cls(model, schema, name)

    @classmethod
    def load_selected(cls, model_name: str = "decision-tree",
                      models_dir: Path = DEFAULT_MODELS_DIR) -> "PolicyPredictor":
        """Select a trusted model by name using the standard artifact directories."""
        if model_name not in MODEL_DIRECTORIES:
            raise ValueError(f"Unknown model: {model_name}")
        directory = models_dir / MODEL_DIRECTORIES[model_name]
        if model_name == "decision-tree":
            organized = models_dir / "decision-tree" / "depth-7"
            if organized.is_dir():
                directory = organized
        predictor = cls.load(directory)
        if predictor.model_name != model_name:
            raise ValueError(f"Expected {model_name} artifact, found {predictor.model_name}")
        return predictor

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


class PairwisePolicyPredictor(PolicyPredictor):
    """Use one current observation to score all supported candidate policies."""

    def __init__(self, model, schema, model_name, supported):
        from .pairwise.rules import validate_pair_schema

        validate_pair_schema(schema)
        if model.n_features_in_ != len(schema["feature_names"]) or set(model.classes_) != {0, 1}:
            raise ValueError("Pairwise model does not match the binary feature schema")
        self.supported = {tuple(pair) for pair in supported}
        if not self.supported <= {(a, b) for a in POLICIES for b in POLICIES if a != b}:
            raise ValueError("Invalid pairwise policy combinations")
        self.model, self.schema, self.model_name = model, schema, model_name

    def scores_for_vector(self, current_policy, vector):
        from .pairwise.rules import model_scores

        return model_scores(self.model, self.supported, current_policy, vector)

    def predict_policy(self, current_policy, samples, *, bounds=None) -> PredictionResult:
        from .pairwise.rules import recommendation

        if bounds is not None and not 0 <= bounds[0] < bounds[1]:
            raise ValueError("Prediction bounds must satisfy 0 <= start_ns < decision_ns")
        try:
            vector, (start, end) = window_vector(current_policy, samples, self.schema["observation"],
                                                 bounds=bounds, skip_unusable=True)
        except UnusableWindow as exc:
            return {"predicted_policy": None, "reason": str(exc),
                    "scores": dict.fromkeys(p for p in POLICIES if p != current_policy)}
        scores = self.scores_for_vector(current_policy, vector)
        policy, reason = recommendation(current_policy, scores)
        return {"predicted_policy": policy, "window_start_ns": start, "window_end_ns": end,
                "scores": scores, "reason": reason}
