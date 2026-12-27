"""Stable policy-prediction interface shared by the Wisp model layer."""
# Adapters expose one scoring interface while keeping model-specific serialization behind it.
from collections.abc import Sequence
from pathlib import Path
from typing import NotRequired, TypedDict, cast

if __package__:
    from .features import POLICIES, PolicyName, Sample, UnusableWindow, read_json, validate_schema, window_vector
else:
    from features import POLICIES, PolicyName, Sample, UnusableWindow, read_json, validate_schema, window_vector

PREDICTION_API_VERSION = 1
DUAL_FORMAT = "dual-pressure-json-v1"
PRESSURE_FORMAT = "local-pressure-json-v1"


def model_filename(metadata):
    encoding = metadata.get("serialization", "joblib")
    if encoding == "joblib":
        return "model.joblib"
    if (metadata.get("task") == "outcomes" and (encoding, metadata.get("model_name")) in
            ((PRESSURE_FORMAT, "local-pressure"), (DUAL_FORMAT, "dual-pressure"))):
        return "model.json"
    raise ValueError("Model serialization does not match the predictor")


class Recommendation(TypedDict):
    predicted_policy: PolicyName
    window_start_ns: int
    window_end_ns: int
    raw_scores: NotRequired[dict[str, float | None]]
    gains: NotRequired[dict[str, dict[str, float | None] | None]]
    scores: NotRequired[dict[str, float | None]]
    reason: NotRequired[str]


class NoRecommendation(TypedDict):
    predicted_policy: None
    reason: str
    scores: NotRequired[dict[str, float | None]]


PredictionResult = Recommendation | NoRecommendation


MODEL_DIRECTORIES = {"decision-tree": "tree", "random-forest": "random-forest"}
DEFAULT_MODELS_DIR = Path(__file__).resolve().parents[2] / "TestData/models/fedora"


class PolicyPredictor:
    def __init__(self, model, schema, model_name="decision-tree"):
        validate_schema(schema)
        if model.n_features_in_ != len(schema["feature_names"]):
            raise ValueError("Model and feature schema have different dimensions")
        self.model, self.schema, self.model_name = model, schema, model_name

    @classmethod
    def load(cls, directory: Path) -> "PolicyPredictor":
        """Load a trusted local model directory created by this training script."""
        metadata = read_json(directory / "model_metadata.json")
        artifact = directory / model_filename(metadata)
        if metadata.get("serialization") == DUAL_FORMAT:
            from .outcomes.dual_pressure import DualPressure
            return DualPressure.from_portable(read_json(artifact), read_json(directory / "feature_schema.json"),
                                              metadata)
        if metadata.get("serialization") == PRESSURE_FORMAT:
            from .outcomes.models import LocalPressure
            from .scoring import ScoredWindow
            from Agent.Switcher.mapping import validate

            schema = read_json(directory / "feature_schema.json")
            model = LocalPressure.from_portable(read_json(artifact), schema["observation"]["feature_names"],
                                                len(metadata["environment"]["cpus"]))
            for p, entries in model.history.items():
                for _, labels in entries:
                    actions = {q: labels.get(q) for q in POLICIES if q != p}
                    validate(ScoredWindow(p, 0, 1, "outcomes", actions))
            return OutcomePredictor(model, schema, metadata["model_name"], metadata)

        import joblib
        import sklearn

        if metadata["scikit_learn_version"] != sklearn.__version__:
            raise ValueError(f"Model requires scikit-learn {metadata['scikit_learn_version']}")
        name = metadata.get("model_name", "decision-tree")
        backend = {"joint-lightgbm": "lightgbm", "joint-xgboost": "xgboost",
                   "pass-set-forest": "xgboost", "forest-xgboost": "xgboost"}.get(name)
        if backend:
            from importlib import import_module

            try:
                version = import_module(backend).__version__
            except ImportError as exc:
                raise ValueError("Install Agent/Model/requirements-boost.txt for this artifact") from exc
            if metadata.get("backend_version") != version:
                raise ValueError(f"Model requires {backend} {metadata.get('backend_version')}")
        model = joblib.load(artifact)
        schema = read_json(directory / "feature_schema.json")
        task = metadata.get("task", "multiclass")
        if task != schema.get("task", "multiclass"):
            raise ValueError("Model task and schema disagree")
        if task == "outcomes":
            return OutcomePredictor(model, schema, name, metadata)
        if task == "pairwise":
            return PairwisePolicyPredictor(model, schema, name, metadata["supported_combinations"])
        if task != "multiclass":
            raise ValueError(f"Unknown model task: {task}")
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


class ActionPredictor(PolicyPredictor):
    """Scoring API for live mapping, plus a stateless v1 compatibility adapter."""

    def score_actions(self, current_policy, samples, *, bounds=None):
        from .scoring import ScoredWindow

        if bounds is not None and not 0 <= bounds[0] < bounds[1]:
            raise ValueError("Prediction bounds must satisfy 0 <= start_ns < decision_ns")
        obs = self.schema["observation"]
        vector, (start, end) = window_vector(current_policy, samples, obs, bounds=bounds,
                                             skip_unusable=True)
        return ScoredWindow(current_policy, start, end, self.schema["task"],
                            self.scores_for_vector(current_policy, vector),
                            shared_hold=getattr(self.model, "shared_hold", False))

    def predict_policy(self, current_policy, samples, *, bounds=None) -> PredictionResult:
        from Agent.Switcher.mapping import select

        try:
            window = self.score_actions(current_policy, samples, bounds=bounds)
        except UnusableWindow as exc:
            return {"predicted_policy": None, "reason": str(exc),
                    "scores": dict.fromkeys(p for p in POLICIES if p != current_policy)}
        reply = select(window)
        if window.shared_hold:
            reply["raw_scores"] = window.policy_scores()
        return reply


class PairwisePolicyPredictor(ActionPredictor):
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


class OutcomePredictor(ActionPredictor):
    def __init__(self, model, schema, name, metadata):
        from dataclasses import asdict
        from .features import FEATURE_PROFILES, observation_contract
        from .outcomes.models import MODELS

        obs = schema["observation"]
        validate_schema(obs)
        if (schema["version"] != 1 or schema["task"] != "outcomes"
                or name not in MODELS or not isinstance(model, MODELS[name])
                or model.names != obs["feature_names"]
                or metadata.get("calibration") != (asdict(model.calibration) if hasattr(model, "calibration") else None)
                or metadata.get("pressure_tail", False) is not hasattr(model, "pressure_tails")
                or (metadata.get("pressure_tail") and (metadata["view"], metadata["features"]) != ("main", "pressure"))
                or metadata["view"] not in ("main", "cgroup") or metadata["features"] not in FEATURE_PROFILES
                or obs != observation_contract(include_cgroup=metadata["view"] == "cgroup",
                                               profile=metadata["features"])):
            raise ValueError("Incompatible outcome model or observation schema")
        self.model, self.schema, self.model_name = model, schema, name
        self.artifact = model_filename(metadata)
        self.environment = metadata["environment"]

    def scores_for_vector(self, current_policy, vector):
        return self.model.score_many([current_policy], [vector])[0]
