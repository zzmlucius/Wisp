"""Stable policy-prediction interface shared by the Wisp model layer."""
from collections.abc import Sequence
from pathlib import Path
from typing import TypedDict, cast

if __package__:
    from .features import POLICIES, PolicyName, Sample, UnusableWindow, read_json, validate_schema, window_vector
else:
    from features import POLICIES, PolicyName, Sample, UnusableWindow, read_json, validate_schema, window_vector

PREDICTION_API_VERSION = 1


class Recommendation(TypedDict):
    predicted_policy: PolicyName
    window_start_ns: int
    window_end_ns: int


class NoRecommendation(TypedDict):
    predicted_policy: None
    reason: str


PredictionResult = Recommendation | NoRecommendation


MODEL_DIRECTORIES = {"decision-tree": "tree", "random-forest": "random-forest"}
DEFAULT_MODELS_DIR = Path(__file__).resolve().parent / "results"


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
        return cls(joblib.load(directory / "model.joblib"), read_json(directory / "feature_schema.json"), name)

    @classmethod
    def load_selected(cls, model_name: str = "decision-tree",
                      models_dir: Path = DEFAULT_MODELS_DIR) -> "PolicyPredictor":
        """Select a trusted model by name using the standard artifact directories."""
        if model_name not in MODEL_DIRECTORIES:
            raise ValueError(f"Unknown model: {model_name}")
        predictor = cls.load(models_dir / MODEL_DIRECTORIES[model_name])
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
