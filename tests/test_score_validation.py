"""Synthetic score and threshold validation at the inference boundary."""

import json
from dataclasses import asdict
from unittest.mock import Mock

import numpy as np
import pytest

from carerisk48h.data.parser import ParsedStay
from carerisk48h.guard import QualityOODGuard
from carerisk48h.inference import predict_stay
from carerisk48h.metrics import select_threshold_at_specificity
from carerisk48h.synthetic import generate_synthetic_cohort


@pytest.fixture(scope="module")
def stay() -> ParsedStay:
    return generate_synthetic_cohort(120, seed=2026)[0][0]


def bundle_for(values: list[float], threshold: object) -> dict:
    guard = Mock(spec=QualityOODGuard)
    guard.assess.return_value = {
        "allow_probability": True,
        "requires_human_review": False,
        "reasons": [],
    }
    models = []
    for value in values:
        model = Mock()
        model.predict_proba.return_value = np.array([[1 - value, value]])
        pre = Mock()
        pre.transform.return_value = [[1.0]]
        pre.get_feature_names_out.return_value = ["synthetic"]
        model.named_steps = {"preprocessor": pre, "classifier": Mock(coef_=[[0.5]])}
        models.append(model)
    return {"guard": guard, "models": models, "feature_columns": [], "threshold": threshold}


@pytest.mark.parametrize("stage", ["model", "calibrator", "threshold"])
@pytest.mark.parametrize("bad", [np.nan, np.inf, -np.inf, -0.1, 1.2, None, True, "bad"])
def test_invalid_score_requires_review(stay: ParsedStay, stage: str, bad: object) -> None:
    bundle = bundle_for([0.6, 0.4], bad if stage == "threshold" else 0.5)
    if stage == "model":
        bundle["models"][1].predict_proba.return_value = np.array([[0.6, bad]], dtype=object)
    calibrator = Mock()
    calibrator.predict.return_value = [bad if stage == "calibrator" else 0.5]
    bundle["calibrator"] = calibrator
    result = predict_stay(bundle, stay)
    assert not result.allow_probability and result.requires_human_review
    assert not result.guard["allow_probability"] and result.guard["requires_human_review"]
    assert result.guard["reasons"]
    assert result.raw_probability is result.calibrated_probability is None
    assert result.threshold is result.above_threshold is None
    assert not result.contributors
    json.dumps(asdict(result), allow_nan=False)
    if stage == "model":
        calibrator.predict.assert_not_called()


@pytest.mark.parametrize("value", [0.0, 1.0])
def test_valid_endpoints_include_equality(stay: ParsedStay, value: float) -> None:
    result = predict_stay(bundle_for([value], value), stay)
    assert result.allow_probability and not result.requires_human_review
    assert result.calibrated_probability == value
    assert result.above_threshold is True


def test_empty_ensemble_requires_review(stay: ParsedStay) -> None:
    result = predict_stay(bundle_for([], 0.5), stay)
    assert result.requires_human_review and not result.allow_probability


def test_selector_can_explicitly_exclude_all_scores(stay: ParsedStay) -> None:
    threshold, _, _ = select_threshold_at_specificity(np.array([0, 1]), np.array([1.0, 1.0]))
    assert threshold == np.nextafter(1.0, np.inf)
    result = predict_stay(bundle_for([1.0], threshold), stay)
    assert result.allow_probability
    assert result.threshold == threshold
    assert result.above_threshold is False


@pytest.mark.parametrize("case", ["no_model", "no_threshold", "one_class", "scalar", "unfit"])
def test_incomplete_model_outputs_request_review(stay: ParsedStay, case: str) -> None:
    bundle = bundle_for([0.6], 0.5)
    if case == "no_model":
        del bundle["models"]
    elif case == "no_threshold":
        del bundle["threshold"]
    elif case == "one_class":
        bundle["models"][0].predict_proba.return_value = np.array([[1.0]])
    elif case == "scalar":
        bundle["calibrator"] = Mock()
        bundle["calibrator"].predict.return_value = np.float64(0.5)
    else:
        bundle["calibrator"] = Mock()
        bundle["calibrator"].predict.side_effect = RuntimeError("internal details")
    result = predict_stay(bundle, stay)
    assert result.requires_human_review and not result.allow_probability
    assert result.above_threshold is result.calibrated_probability is None
    assert "internal details" not in json.dumps(asdict(result), allow_nan=False)


def test_overflowing_guard_diagnostic_is_json_safe(stay: ParsedStay) -> None:
    from dataclasses import replace

    stays, _ = generate_synthetic_cohort(120, seed=2026)
    guard = QualityOODGuard.fit(stays[:100], seed=2026, n_jobs=1)
    observations = dict(stay.observations)
    observations["HR"] = ((0.0, 1e308), (1.0, 1e308))
    with np.errstate(over="ignore"):
        result = predict_stay({"guard": guard}, replace(stay, observations=observations))
    assert result.requires_human_review and not result.allow_probability
    assert result.guard["value_shift_score"] is None
    json.dumps(asdict(result), allow_nan=False)
