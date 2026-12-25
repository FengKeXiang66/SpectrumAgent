import numpy as np
import pytest
from pydantic import ValidationError

from spectrumagent.agent.state import AgentStore
from spectrumagent.data import DataError
from spectrumagent.experiments.data_profile import band_scores
from spectrumagent.experiments.inference import InferenceConfig
from spectrumagent.experiments.inference_presentation import pipeline
from spectrumagent.experiments.pipeline import SpectralPipeline
from spectrumagent.experiments.report import wavelength_importance
from spectrumagent.experiments.schema import BandSelect, ExperimentConfig, PCA
from test_experiment_conversation import application
from test_experiment_inference import input_file, wait
from test_experiments import config_for, workspace


@pytest.mark.parametrize("kind", ["plsda", "rf", "plsr"])
def test_explicit_archive_and_unlabelled_inference(application, tmp_path, kind):
    body = config_for(tmp_path)
    if kind == "rf":
        body.update(model=dict(kind="rf", n_estimators=10))
    if kind == "plsr":
        body.update(task_type="regression", classes={}, additional_metrics=[], model=dict(kind=kind, **body["model"]))
        for role in ("train", "test"):
            path = body[role]["paths"][0]
            with np.load(path) as data:
                X = data["X"]
            np.savez(path, X=X, y=X[:, 0] + X[:, 3] * .3, wavelengths_nm=body["wavelengths_nm"])
    body["preprocessing"] = [dict(op="band_select", method="explicit", wavelengths_nm=[1139, 1100, 1115.1])]
    service = application.state.experiments
    result = service.run(ExperimentConfig.model_validate(body))
    mid = result["experiment_id"]
    assert result["wavelength_importance"]["selected_wavelengths_nm"] == [1100, 1115, 1140]
    assert "固定波段（3 个波段，容差 1 nm）" in pipeline(body["preprocessing"])
    assert "固定波段" in service.artifact(mid, "report.html").read_text("utf-8")
    model = service.archive.load_model(mid)
    np.testing.assert_array_equal(model.pipeline.fitted[0], [0, 3, 8])
    with np.load(body["test"]["paths"][0]) as test, np.load(service.folder(mid) / "test_predictions.npz") as saved:
        np.testing.assert_allclose(model.predict(test["X"], body["wavelengths_nm"]), saved["prediction"])
    path, X, waves = input_file(tmp_path)
    np.testing.assert_array_equal(model.pipeline.transform(X), X[:, [0, 3, 8]])
    inf = application.state.agent_tools.experiment_dialogue.inference.service
    owner = AgentStore(service.paths.database).create_session()["id"]
    req = InferenceConfig(model_id=mid, input=dict(kind="npz", paths=[str(path)], spectra_key="X",
        wavelengths_key="wavelengths_nm", input_stage="spectra", neighborhood=1, evaluation_unit="spectrum"))
    with pytest.raises(DataError) as blocked:
        inf.submit(owner, req, inf.inspect(req))
    assert blocked.value.code == "INFERENCE_CONFIRMATION_REQUIRED"
    from test_regression_workflow import _submit_confirmed_inference
    run = _submit_confirmed_inference(application.state.agent_tools.experiment_dialogue, owner, mid, path,
        dict(kind="npz", spectra_key="X", wavelengths_key="wavelengths_nm", input_stage="spectra",
             neighborhood=1, evaluation_unit="spectrum"))
    assert wait(inf, mid, run)["status"] == "succeeded"
    with np.load(inf.artifact(mid, run, "0.npz")) as pred:
        np.testing.assert_allclose(pred["prediction"], model.predict(X, waves))


@pytest.mark.parametrize("params", [
    {}, dict(wavelengths_nm=[1]), dict(wavelengths_nm=[1, 1 + 1e-10]), dict(wavelengths_nm=[0, 2]),
    dict(wavelengths_nm=[1, np.inf]), dict(wavelengths_nm=list(range(1, 258))),
    *[dict(wavelengths_nm=[1, 2], **{key: 2}) for key in ("top_k", "threshold", "n_components")],
])
def test_invalid_explicit(params):
    with pytest.raises(ValidationError):
        BandSelect(op="band_select", method="explicit", **params)


@pytest.mark.parametrize("method", ["vip", "spa"])
def test_legacy_dump(method):
    step = BandSelect(op="band_select", method=method, top_k=2)
    assert {"wavelengths_nm", "tolerance_nm"}.isdisjoint(step.model_dump())
    for params in (dict(wavelengths_nm=[1, 2]), dict(tolerance_nm=1)):
        with pytest.raises(ValidationError):
            BandSelect(**step.model_dump(), **params)


def test_axis_guards():
    X = np.random.default_rng(0).normal(size=(10, 3))
    axis = [1000, 1010, 1020]
    step = BandSelect(op="band_select", method="explicit", wavelengths_nm=[1000, 1010.1], tolerance_nm=0)
    with pytest.raises(DataError, match="1010.1.*最近通道.*容差 0") as error:
        SpectralPipeline([step]).fit_transform(X, wavelengths_nm=axis)
    assert error.value.code == "EXPERIMENT_AXIS_MISMATCH"
    with pytest.raises(DataError, match="物理波长轴"):
        SpectralPipeline([PCA(op="pca", n_components=2), step]).fit_transform(X, wavelengths_nm=axis)
    clash = BandSelect(op="band_select", method="explicit", wavelengths_nm=[1000, 1001])
    with pytest.raises(DataError, match="同一原始波段"):
        SpectralPipeline([clash]).fit_transform(X, wavelengths_nm=axis)


@pytest.mark.parametrize("width", [7, 48])
def test_ranking_caps(width):
    from sklearn.ensemble import RandomForestClassifier
    X = np.random.default_rng(0).normal(size=(20, width))
    axis = np.arange(width) + 1000
    model = RandomForestClassifier(n_estimators=4, random_state=42).fit(X, [1, 2] * 10)
    assert len(wavelength_importance(model, axis, {1: "A", 2: "B"})["top_wavelengths"]) == min(width, 32)
    assert len(band_scores({1: X[::2], 2: X[1::2]}, axis)[1]) == min(width, 32)


def test_selection_uses_aggregated_axis(tmp_path):
    body = config_for(tmp_path)
    config = ExperimentConfig.model_validate({**body, "preprocessing": [
        dict(op="band_aggregate", mode="count", target_bands=3),
        dict(op="band_select", method="explicit", wavelengths_nm=[1135, 1105], tolerance_nm=0),
    ]})
    pipe = SpectralPipeline(config.preprocessing)
    X = np.arange(18).reshape(2, 9)
    expected = X.reshape(2, 3, 3).mean(axis=2)[:, [0, 2]]
    np.testing.assert_array_equal(pipe.fit_transform(X, wavelengths_nm=config.wavelengths_nm), expected)
    np.testing.assert_array_equal(pipe.transform(X), expected)
    assert pipe.output_wavelengths(config.wavelengths_nm) == [1105, 1135]
