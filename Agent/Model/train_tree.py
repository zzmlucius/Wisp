"""Compatibility entry point for the original multiclass training and predictor imports."""
# Preserve old imports while delegating training to the multiclass implementation.
if not __package__:
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from Agent.Model.multiclass.train_tree import (
    FOREST_PARAMS, MODEL_PARAMS, PREDICTION_API_VERSION, NoRecommendation,
    PolicyPredictor, PredictionResult, Recommendation, main, train,
)

if __name__ == "__main__":
    main()
