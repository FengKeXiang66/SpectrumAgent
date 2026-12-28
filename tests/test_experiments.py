"""Numerical oracles, input boundaries, artifact round trips and real HTTP wiring."""
import copy
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

import joblib
import numpy as np
import pytest
from pydantic import ValidationError
from fastapi.testclient import TestClient
from sklearn.cross_decomposition import PLSRegression
from sklearn.preprocessing import StandardScaler

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src-python")]

from backend.identity import EngineIdentity
from backend.paths import AppPaths
from spectrumagent.data import DataError
from spectrumagent.experiments.inputs import load_input, mapping_weights
from spectrumagent.experiments.inference_presentation import display_groups
from spectrumagent.experiments.pipeline import SpectralPipeline
from spectrumagent.experiments.report import wavelength_importance
from spectrumagent.experiments.schema import Absorbance, BandSelect, Continuum, ExperimentConfig, ImageInput, MSC
from spectrumagent.experiments.service import ExperimentService
from spectrumagent.storage import guard


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    temp = tmp_path / "system-temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    monkeypatch.setattr(guard, "_guards", {})
    monkeypatch.setattr(guard, "_current", None)
    paths = AppPaths(tmp_path / "app")
    paths.create_directories()
    # Numerical/workflow tests explicitly opt into a named test project. Real
    # first-launch behavior is covered separately with an empty workspace.
    from spectrumagent.api.registry import DatasetRegistry
    from spectrumagent.agent.session_migrations import initialize as initialize_sessions
    from spectrumagent.projects import Projects
    DatasetRegistry(paths.database)
    initialize_sessions(paths.database)
    Projects(paths.database).create('默认项目')
    yield paths
    for instance in guard._guards.values():
        instance.close()


def config_for(tmp_path):
    waves = np.arange(1100, 1145, 5, dtype=float)
    rng = np.random.default_rng(43)
    inputs = {}
    for role, count, offset in (("train", 36, 0), ("test", 18, 20)):
        X = rng.normal(size=(count, len(waves))) + offset
        y = np.tile([1, 2], count // 2)
        path = tmp_path / (role + ".npz")
        np.savez(path, X=X, y=y, wavelengths_nm=waves)
        inputs[role] = {"kind": "npz", "paths": [str(path)], "spectra_key": "X", "input_stage": "spectra",
                        "neighborhood": 1, "evaluation_unit": "spectrum"}
    return {"name": "explicit numerical check", **inputs, "wavelengths_nm": waves.tolist(),
            "classes": {1: "A", 2: "B"}, "preprocessing": [{"op": "standard_scale"}],
            "model": {"n_components": 2, "scale": False, "max_iter": 1000},
            "additional_metrics": ["kappa", "weighted_f1"], "test_usage": "independent_test"}


def test_train_only_fit_matches_sklearn_and_artifacts_survive_reload(tmp_path, workspace):
    config = ExperimentConfig.model_validate(config_for(tmp_path))
    service = ExperimentService(workspace)
    result = service.run(config)
    with np.load(config.train.paths[0]) as archive:
        train = {key: archive[key].copy() for key in archive.files}
    with np.load(config.test.paths[0]) as archive:
        test = {key: archive[key].copy() for key in archive.files}
    scaler = StandardScaler().fit(train["X"])
    estimator = PLSRegression(n_components=2, scale=False, max_iter=1000).fit(
        scaler.transform(train["X"]), (train["y"][:, None] == [1, 2]).astype(float))
    expected = estimator.predict(scaler.transform(test["X"]))
    folder = service.folder(result["experiment_id"])
    with np.load(folder / "test_predictions.npz") as archive:
        actual = {key: archive[key].copy() for key in archive.files}
    np.testing.assert_allclose(actual["responses"], expected, rtol=1e-12, atol=1e-12)
    model = joblib.load(service.artifact(result["experiment_id"], "model.joblib"))
    np.testing.assert_allclose(model.pipeline.fitted[0].mean_, train["X"].mean(axis=0))
    np.testing.assert_array_equal(model.predict(test["X"], config.wavelengths_nm), actual["prediction"])
    assert result["metrics"]["train"]["purpose"] == "training_fit"
    assert result["metrics"]["test"]["purpose"] == "independent_test"
    assert "weighted_f1" in result["metrics"]["test"]
    assert ExperimentService(workspace).get(result["experiment_id"]) == result
    curves = json.loads((folder / "curves.json").read_text("utf-8"))
    np.testing.assert_allclose(curves["test_input"]["classes"][0]["mean"], test["X"][test["y"] == 1].mean(axis=0))
    (folder / "report.html").write_text("modified", encoding="utf-8")
    with pytest.raises(DataError) as caught:
        service.artifact(result["experiment_id"], "report.html")
    assert caught.value.code == "EXPERIMENT_ARTIFACT_CHANGED"


def test_replacing_or_removing_holdout_cannot_change_fitted_pipeline(tmp_path, workspace):
    body = config_for(tmp_path)
    body['preprocessing'] = [
        {'op': 'msc'}, {'op': 'standard_scale'},
        {'op': 'band_select', 'method': 'vip', 'top_k': 6},
        {'op': 'pca', 'n_components': 3},
    ]
    other = tmp_path / 'other.npz'
    with np.load(body['test']['paths'][0]) as data:
        # Different values, class assignments and row count, with the training file held fixed.
        np.savez(other, X=data['X'][:12, ::-1] * 3, y=3-data['y'][:12], wavelengths_nm=data['wavelengths_nm'])
    service = ExperimentService(workspace)
    controls = []
    for test in (body['test'], dict(body['test'], paths=[str(other)]), None):
        config = ExperimentConfig.model_validate(dict(body, test=test, test_usage='independent_test' if test else 'none'))
        result = service.run(config)
        folder = service.folder(result['experiment_id'])
        if test:
            assert result['metrics']['test']['n'] == (18 if test == body['test'] else 12)
        else:
            assert set(result['metrics']) == {'train'}
            assert not (folder / 'test_predictions.npz').exists()
        model = joblib.load(folder / 'model.joblib')
        reference, scaler, selected, pca = model.pipeline.fitted
        with np.load(folder / 'train_predictions.npz') as saved:
            controls.append((reference, scaler.mean_, scaler.scale_, selected, pca.components_,
                             saved['responses'], saved['prediction']))
    for alternative in controls[1:]:
        for original, actual in zip(controls[0], alternative, strict=True):
            np.testing.assert_allclose(actual, original, rtol=1e-12, atol=1e-12)


def test_absorbance_clips_and_converts_reflectance_to_float64():
    reflectance = np.array([[1, .1, 0, -.1]], dtype=np.float32)
    pipe = SpectralPipeline([Absorbance(op="absorbance", epsilon=.01)])
    actual = pipe.fit_transform(reflectance)
    assert actual.dtype == np.float64
    assert pipe.fitted == [None]
    np.testing.assert_allclose(actual, [[0, 1, 2, 2]])
    strict = SpectralPipeline([Absorbance(op="absorbance", clip=False)])
    with pytest.raises(DataError, match="反射率严格为正") as caught:
        strict.fit_transform(reflectance)
    assert caught.value.code == "EXPERIMENT_DEGENERATE"
    positive = np.array([[1., .1, 1e-7]])
    np.testing.assert_allclose(strict.fit_transform(positive), -np.log10(positive))


def test_msc_reuses_only_the_frozen_training_reference():
    from spectrumagent.preprocess.operators.scatter import msc

    train = np.array([[.4, .8, .5, .9], [.3, .65, .4, .74], [.45, .83, .61, .95]])
    test = np.array([[.5, .9, .55, 1.], [.7, 1.2, .75, 1.3]])
    reference = train.mean(axis=0)
    pipe = SpectralPipeline([MSC(op="msc")])
    expected_train, _ = msc(train, {"reference": reference})
    np.testing.assert_allclose(pipe.fit_transform(train), expected_train, atol=1e-12)
    for prediction_input in (test, test * 4 + np.array([1, 3, 2, 2])):
        expected, _ = msc(prediction_input, {"reference": reference})
        np.testing.assert_allclose(pipe.transform(prediction_input), expected, atol=1e-12)
        np.testing.assert_array_equal(pipe.fitted[0], reference)
    pipe.fitted[0] = None
    with pytest.raises(DataError) as caught:
        pipe.transform(test)
    assert caught.value.code == "EXPERIMENT_MODEL_INVALID"


@pytest.mark.parametrize(("train", "message"), [
    ([[1., 1., 1.], [2., 2., 2.]], "波段间变化过小"),
    ([[2., 2., 2.], [1., 2., 4.]], "回归斜率为零或过小"),
])
def test_msc_rejects_degenerate_reference_or_slope(train, message):
    with pytest.raises(DataError, match=message) as caught:
        SpectralPipeline([MSC(op="msc")]).fit_transform(train)
    assert caught.value.code == "EXPERIMENT_DEGENERATE"


@pytest.mark.parametrize("method", ["convex_hull", "endpoints"])
def test_continuum_matches_shared_operator_and_rejects_small_baseline(method):
    from spectrumagent.preprocess.operators.continuum import continuum

    spectra = [[.6, .3, .8, .4, .5], [.3, .4, .7, .4, .5]]
    pipe = SpectralPipeline([Continuum(op="continuum", method=method)])
    expected, _ = continuum(spectra, {"method": method})
    np.testing.assert_allclose(pipe.fit_transform(spectra), expected)
    assert pipe.fitted == [None]
    for small in (0, 1e-13):
        with pytest.raises(DataError, match="包络线包含零值或过小值") as caught:
            pipe.transform([[small, .2, .3]])
        assert caught.value.code == "EXPERIMENT_DEGENERATE"


def test_operator_schema_preserves_sg_axis_validation(tmp_path):
    body = config_for(tmp_path)
    sg = {"op": "savgol", "window": 5, "polyorder": 2, "derivative": 1, "delta_nm": 5}
    steps = [{"op": "absorbance"}, {"op": "msc"}, {"op": "continuum"}]
    for chain in ([*steps, sg], [sg, *steps]):
        assert len(ExperimentConfig.model_validate({**body, "preprocessing": chain}).preprocessing) == 4
    body["wavelengths_nm"][1] += .01
    with pytest.raises(ValidationError, match="等间隔波长轴"):
        ExperimentConfig.model_validate({**body, "preprocessing": [*steps, sg]})


def test_absorbance_msc_sg_experiment_predictions_survive_joblib_reload(tmp_path, workspace):
    body = config_for(tmp_path)
    for role in ("train", "test"):
        path = Path(body[role]["paths"][0])
        with np.load(path) as archive:
            values = {key: archive[key] for key in archive.files}
        values["X"] = .1 + .25 / (1 + np.exp(-values["X"] + values["X"].mean()))
        np.savez(path, **values)
    body["preprocessing"] = [
        {"op": "absorbance"}, {"op": "msc"},
        {"op": "savgol", "window": 5, "polyorder": 2, "derivative": 1, "delta_nm": 5},
    ]
    config = ExperimentConfig.model_validate(body)
    service = ExperimentService(workspace)
    result = service.run(config)
    identifier = result["experiment_id"]
    folder = service.folder(identifier)
    saved = ExperimentConfig.model_validate_json((folder / "config.json").read_bytes())
    assert saved.preprocessing == config.preprocessing
    model = joblib.load(service.artifact(identifier, "model.joblib"))
    test = load_input(config.test, config.wavelengths_nm, config.classes)
    with np.load(folder / "test_predictions.npz") as actual:
        np.testing.assert_array_equal(model.predict(test.X, config.wavelengths_nm), actual["prediction"])
        np.testing.assert_array_equal(model.decision_function(test.X, config.wavelengths_nm), actual["responses"])
    steps = [step.model_dump() for step in saved.preprocessing] + [{"op": "continuum"}]
    groups = display_groups({}, {"preprocessing": steps})
    assert groups["光谱处理"]["复用训练预处理"][1] == (
        "吸光度变换 → MSC 散射校正 → SG 一阶导 (W5, 2阶, Δ5 nm) → 连续统去除"
    )


@pytest.mark.parametrize("class_count", [2, 3])
@pytest.mark.parametrize("kernel", ["linear", "rbf"])
def test_svm_response_matrix_matches_native_predictions(tmp_path, class_count, kernel):
    from spectrumagent.experiments.service import ExperimentModel

    body = config_for(tmp_path)
    body.update(classes={2*index+5: str(index) for index in range(class_count)}, preprocessing=[],
                model=dict(kind="svm", kernel=kernel, C=1.))
    config = ExperimentConfig.model_validate(body)
    model = ExperimentModel(config)
    y = np.tile(sorted(config.classes), 12)
    X = np.random.default_rng(62).normal(size=(len(y), len(config.wavelengths_nm))) + y[:, None]
    model.fit(X, y)
    responses = model.decision_function(X, config.wavelengths_nm)
    assert responses.shape == (len(X), class_count)
    np.testing.assert_array_equal(model.classes_[responses.argmax(axis=1)], model.estimator.predict(X))
    if class_count == 2:
        margins = model.estimator.decision_function(X)
        np.testing.assert_array_equal(responses, np.column_stack((-margins, margins)))


def test_binary_svm_exact_boundary_keeps_native_class_order(tmp_path):
    from spectrumagent.experiments.service import ExperimentModel

    body = config_for(tmp_path)
    body.update(preprocessing=[], model=dict(kind="svm", kernel="linear", C=1.))
    config = ExperimentConfig.model_validate(body)
    model = ExperimentModel(config)
    X = np.zeros((4, len(config.wavelengths_nm)))
    X[:, 0] = [-2, -1, 1, 2]
    model.fit(X, np.array([1, 1, 2, 2]))
    boundary = np.zeros_like(X[:1])
    assert model.estimator.decision_function(boundary)[0] == 0
    np.testing.assert_array_equal(model.predict(boundary, config.wavelengths_nm), model.estimator.predict(boundary))


def test_multiclass_vip_ranks_informative_bands_and_reports_fit_scale_coefficients():
    rng = np.random.default_rng(34)
    labels = np.tile([1, 2, 3], 100)
    classes = {1: "A", 2: "B", 3: "C"}
    wavelengths = np.arange(1100, 1160, 5)
    X = rng.normal(size=(len(labels), len(wavelengths)))
    hot = labels[:, None] == [1, 2, 3]
    X[:, :3] = 5 * hot + .1 * X[:, :3]
    estimator = PLSRegression(n_components=2, scale=True).fit(X, hot.astype(float))
    report = wavelength_importance(estimator, wavelengths, classes)
    assert report["method"] == "plsda_vip"
    assert {row["wavelength_nm"] for row in report["top_wavelengths"][:3]} == set(wavelengths[:3])
    assert min(report["vip"][:3]) > 1.5 and max(report["vip"][3:]) < 1
    np.testing.assert_allclose(np.mean(np.square(report["vip"])), 1)
    expected = (estimator.x_rotations_ @ estimator.y_loadings_.T).T
    np.testing.assert_allclose([row["coefficients"] for row in report["coefficients_by_class"]], expected)
    np.testing.assert_allclose(report["mean_absolute_coefficient"], np.abs(expected).mean(axis=0))
    assert wavelength_importance(estimator, None, classes) is None
    assert wavelength_importance(estimator, wavelengths[:-1], classes) is None
    estimator.y_loadings_[:] = 0
    assert wavelength_importance(estimator, wavelengths, classes) is None


@pytest.mark.parametrize("settings", [
    {"method": "spa"}, {"method": "spa", "top_k": 2, "threshold": 1.0},
    {"method": "spa", "top_k": 2, "n_components": 1}, {"method": "vip"},
    {"method": "vip", "top_k": 1}, {"method": "vip", "threshold": 0.},
])
def test_band_selection_requires_method_specific_parameters(settings):
    with pytest.raises(ValidationError):
        BandSelect(op="band_select", **settings)


def test_band_selection_schema_requires_physical_axis_and_sg_first(tmp_path):
    body = config_for(tmp_path)
    select = {"op": "band_select", "method": "spa", "top_k": 3}
    sg = {"op": "savgol", "window": 5, "polyorder": 2, "derivative": 1, "delta_nm": 5}
    pca = {"op": "pca", "n_components": 3}
    ExperimentConfig.model_validate({**body, "preprocessing": [sg, select, pca]})
    for steps, message in (([select, sg], "波段选择前"), ([pca, select], "PCA 前"),
                           ([{**select, "top_k": 10}], "超过输入波段数"),
                           ([select, {**select, "top_k": 4}], "超过输入波段数")):
        with pytest.raises(ValidationError, match=message):
            ExperimentConfig.model_validate({**body, "preprocessing": steps})


def test_spa_selects_independent_bands_and_freezes_the_physical_axis():
    a, b, c = np.array([[1., -1, 1, -1], [1., 1, -1, -1], [1., -1, -1, 1]])
    X = np.column_stack([3*a, 2*a, 2*b, 1.5*c, b+.1*c])
    pipe = SpectralPipeline([BandSelect(op="band_select", method="spa", top_k=3)])
    for _ in range(2):
        np.testing.assert_array_equal(pipe.fit_transform(X), X[:, [0, 2, 3]])
        np.testing.assert_array_equal(pipe.fitted[0], [0, 2, 3])
        assert pipe.fitted[0].dtype == np.int64
    holdout = np.roll(X, 1, axis=1)
    np.testing.assert_array_equal(pipe.transform(holdout), holdout[:, [0, 2, 3]])
    assert pipe.output_wavelengths([100, 110, 120, 130, 140]) == [100, 120, 130]
    tied = SpectralPipeline([BandSelect(op="band_select", method="spa", top_k=2)])
    tied.fit_transform(np.column_stack([a, a, b, b]))
    np.testing.assert_array_equal(tied.fitted[0], [0, 2])
    bound = SpectralPipeline([BandSelect(op="band_select", method="spa", top_k=4)])
    with pytest.raises(DataError, match="线性独立") as caught:
        bound.fit_transform(X)
    assert caught.value.code == "EXPERIMENT_DEGENERATE"
    pipe.fitted[0] = None
    with pytest.raises(DataError) as caught:
        pipe.transform(holdout)
    assert caught.value.code == "EXPERIMENT_MODEL_INVALID"


def test_vip_selection_filters_then_truncates_and_requires_training_labels():
    rng = np.random.default_rng(73)
    y = np.tile([1, 2], 60)
    X = rng.normal(size=(len(y), 8))
    X[:, :3] = (y[:, None] == 1) * 8 + .1 * X[:, :3]
    pipe = SpectralPipeline([BandSelect(op="band_select", method="vip", threshold=1., top_k=2)])
    with pytest.raises(DataError, match="训练子集的标签"):
        pipe.fit_transform(X)
    with pytest.raises(DataError, match="至少有两类"):
        pipe.fit_transform(X, np.ones(len(X)))
    actual = pipe.fit_transform(X, y, default_components=1)
    indices = pipe.fitted[0]
    assert len(indices) == 2 and 0 <= indices[0] < indices[1] < 3
    np.testing.assert_array_equal(actual, X[:, indices])
    holdout = X[:, ::-1]
    np.testing.assert_array_equal(pipe.transform(holdout), holdout[:, indices])
    restrictive = SpectralPipeline([BandSelect(op="band_select", method="vip", threshold=4.)])
    with pytest.raises(DataError, match="少于 2 个波段") as caught:
        restrictive.fit_transform(X, y)
    assert caught.value.code == "EXPERIMENT_DEGENERATE"


@pytest.mark.parametrize("method", ["vip", "spa"])
def test_band_selected_experiment_archives_physical_axes_and_reload_predictions(tmp_path, workspace, method):
    body = config_for(tmp_path)
    body["preprocessing"] = [{"op": "band_select", "method": method, "top_k": 4}]
    config = ExperimentConfig.model_validate(body)
    service = ExperimentService(workspace)
    result = service.run(config)
    identifier = result["experiment_id"]
    folder = service.folder(identifier)
    wavelengths = result["wavelength_importance"]["selected_wavelengths_nm"]
    assert len(wavelengths) == result["wavelength_importance"]["band_count"] == 4
    model = joblib.load(service.artifact(identifier, "model.joblib"))
    expected = np.asarray(config.wavelengths_nm)[model.pipeline.fitted[0]]
    np.testing.assert_array_equal(wavelengths, expected)
    assert wavelengths == result["processed_wavelengths_nm"]
    test = load_input(config.test, config.wavelengths_nm, config.classes)
    with np.load(folder / "test_predictions.npz") as predictions:
        np.testing.assert_array_equal(model.predict(test.X, config.wavelengths_nm), predictions["prediction"])
    curves = json.loads((folder / "curves.json").read_bytes())
    assert curves["train_processed"]["axis"] == curves["test_processed"]["axis"] == wavelengths
    assert curves["test_input"]["axis"] == config.wavelengths_nm
    groups = display_groups({}, {"preprocessing": [step.model_dump() for step in config.preprocessing]})
    assert groups["光谱处理"]["复用训练预处理"][1] == f"特征波段选择 ({method.upper()}, top_k=4)"


def test_pca_result_keeps_component_axis_without_wavelength_importance(tmp_path, workspace):
    body = config_for(tmp_path)
    body["preprocessing"] = [{"op": "pca", "n_components": 3}]
    service = ExperimentService(workspace)
    result = service.run(ExperimentConfig.model_validate(body))
    assert "wavelength_importance" not in result and "processed_wavelengths_nm" not in result
    assert "wavelength_importance.png" not in result["artifacts"]
    folder = service.folder(result["experiment_id"])
    curves = json.loads((folder / "curves.json").read_bytes())
    assert curves["test_processed"]["axis"] == [1, 2, 3]
    assert "wavelength_importance.png" not in (folder / "report.html").read_text("utf-8")


@pytest.mark.parametrize("overlap", ["same_file", "copied_file", "identical_spectra", "same_sample_id"])
def test_overlapping_train_test_inputs_can_train(overlap, tmp_path, workspace, monkeypatch):
    body = config_for(tmp_path)
    if overlap == 'same_file':
        body['test'] = copy.deepcopy(body['train'])
    elif overlap == 'copied_file':
        Path(body['test']['paths'][0]).write_bytes(Path(body['train']['paths'][0]).read_bytes())
    elif overlap == 'identical_spectra':
        with np.load(body['train']['paths'][0]) as train, np.load(body['test']['paths'][0]) as test:
            values = {key: test[key].copy() for key in test.files}
            values['X'][0] = train['X'][0]
        np.savez(body['test']['paths'][0], **values)
    else:
        from spectrumagent.experiments import service
        load = service.load_input

        def with_shared_sample(*args, **kwargs):
            data = load(*args, **kwargs)
            for row in data.origins:
                row['sample_id'] = 'shared-sample'
            return data

        monkeypatch.setattr(service, 'load_input', with_shared_sample)
    if overlap != 'identical_spectra':
        with pytest.raises(DataError) as caught:
            ExperimentService(workspace).run(ExperimentConfig.model_validate(body))
        assert caught.value.code == 'EXPERIMENT_SPLIT_OVERLAP'
    body['test_usage'] = 'development_regression'
    result = ExperimentService(workspace).run(ExperimentConfig.model_validate(body))
    assert result['status'] == 'succeeded'
    assert result['split_checks']['status'] == 'completed'
    assert result['split_checks']['duplicate_test_spectra'] == {
        'same_file':36, 'copied_file':36, 'identical_spectra':1, 'same_sample_id':0}[overlap]
    assert result['split_checks']['physical_sample_independence'] == ('overlap' if overlap == 'same_sample_id' else 'unknown')
    assert (ExperimentService(workspace).folder(result['experiment_id']) / 'model.joblib').is_file()


@pytest.mark.parametrize("problem", ["nan", "wrong_axis", "unknown_class", "missing_class"])
def test_bad_inputs_fail_before_model_fit(problem, tmp_path, workspace, monkeypatch):
    body = config_for(tmp_path)
    path = Path(body["test"]["paths"][0])
    with np.load(path) as archive:
        values = {k: archive[k].copy() for k in archive.files}
    if problem == "nan":
        values["X"][0, 0] = np.nan
    elif problem == "wrong_axis":
        values["wavelengths_nm"] += 1
    elif problem == "unknown_class":
        values["y"][0] = 99
    else:
        path = Path(body["train"]["paths"][0])
        with np.load(path) as train:
            values = {k: train[k].copy() for k in train.files}
        values["y"][:] = 1
    np.savez(path, **values)
    def forbidden(*args):
        pytest.fail("invalid input reached model fitting")
    monkeypatch.setattr("spectrumagent.experiments.service.ExperimentModel.fit", forbidden)
    with pytest.raises(DataError) as caught:
        ExperimentService(workspace).run(ExperimentConfig.model_validate(body))
    identifier = caught.value.payload.context["experiment_id"]
    assert ExperimentService(workspace).get(identifier)["status"] == "failed"


def test_roi_halo_geometry_quality_and_explicit_centers(tmp_path):
    # Centers straddle a 32-line block boundary. Two touching same-class ROIs
    # must stay separate, and one bad DN invalidates all surrounding centers.
    h, w, bands = 68, 10, 9
    waves = np.arange(1100, 1145, 5, dtype=float)
    row, col, band = np.indices((h, w, bands))
    raw = (5000 + row * 10 + col * 2 + band * 100).astype(np.uint16)
    raw[20, 2, 4] = 65535
    header = tmp_path / "cube.hdr"
    header.with_suffix(".img").write_bytes(raw.tobytes())
    header.write_text("ENVI\nlines=68\nsamples=10\nbands=9\ndata type=12\ninterleave=bip\nbyte order=0\n"
                      "reflectance scale factor=10000\nwavelength units=nm\nwavelength={" +
                      ",".join(map(str, waves)) + "}\n", encoding="utf-8")
    regions = np.ones((h, w), np.int32)
    regions[:, 5:] = 2
    roi = tmp_path / "roi.npz"
    np.savez(roi, region_map=regions, label_map=np.ones((h, w), np.int32))
    centers = [(31, 2), (32, 2), (20, 2), (31, 4), (0, 2)]
    center_path = tmp_path / "centers.csv"
    center_path.write_text("row,col\n" + "\n".join(f"{r},{c}" for r, c in centers), encoding="utf-8")
    spec = ImageInput.model_validate({"kind": "roi_images", "members": [{"header_path": str(header),
        "roi_path": str(roi), "centers_path": str(center_path), "sample_id": "sample-a"}], "neighborhood": 3,
        "wavelength_unit": "nm", "mapping_window_nm": 5., "nearest_tolerance_nm": 5.,
        "quality": {"min_mean": .02, "min_std": .002, "max_zero_fraction": .05, "saturation": 65535.}})
    data = load_input(spec, waves, {1: "A", 2: "B"})
    expected = np.stack([(raw[r-1:r+2, c-1:c+2].astype(float)/10000).mean(axis=(0, 1)) for r, c in centers[:2]])
    np.testing.assert_allclose(data.X, expected.astype(np.float32), rtol=0, atol=0)
    assert [(r["row"], r["col"]) for r in data.origins] == centers[:2]
    assert data.excluded == 3
    # Half-open bins differ from interpolating the same target grid.
    weights = mapping_weights([1100., 1101., 1104., 1106.], [1100., 1105.], 5., 5.)
    np.testing.assert_array_equal(weights[:, 0], [.5, .5, 0, 0])


def test_http_entry_auth_validation_and_artifact_links(tmp_path, workspace):
    from spectrumagent.app import create_app
    identity = EngineIdentity()
    app = create_app(workspace, identity)
    with TestClient(app) as client:
        assert client.get("/api/v1/experiments/schema").status_code == 401
        client.headers["Authorization"] = "Bearer " + identity.token
        assert client.get("/api/v1/experiments/schema").status_code == 200
        response = client.post("/api/v1/experiments/run", json=config_for(tmp_path))
        assert response.status_code == 200, response.text
        assert response.headers["X-SpectrumAgent-Boot-Id"] == identity.boot_id
        result = response.json()
        base = "/api/v1/experiments/" + result["experiment_id"]
        assert client.get(base).json() == result
        assert client.get(base + "/artifacts/train_input.png").content.startswith(b"\x89PNG")
        assert client.get(base + "/artifacts/report.html").status_code == 200
        assert client.post("/api/v1/experiments/run", json={}).status_code == 400


def test_raw_json_rois_complete_train_test_run(tmp_path, workspace):
    body = config_for(tmp_path)
    rng = np.random.default_rng(84)
    for role in ("train", "test"):
        header = tmp_path / (role + ".hdr")
        raw = rng.integers(3000, 12000, (9, 10, 9), dtype=np.uint16)
        header.with_suffix(".img").write_bytes(raw.tobytes())
        header.write_text("ENVI\nlines=9\nsamples=10\nbands=9\ndata type=12\ninterleave=bip\nbyte order=0\n"
                          "reflectance scale factor=10000\nwavelength units=nm\nwavelength={" +
                          ",".join(map(str, body["wavelengths_nm"])) + "}\n", encoding="utf-8")
        roi = tmp_path / (role + ".json")
        roi.write_text(json.dumps({"imageHeight": 9, "imageWidth": 10, "material_confirmed": True,
            "source_signature": {"hdr_sha256": hashlib.sha256(header.read_bytes()).hexdigest()}, "shapes": [
                {"label": "A", "shape_type": "rectangle", "points": [[0, 0], [4, 8]]},
                {"label": "B", "shape_type": "polygon", "points": [[5, 0], [9, 0], [9, 8], [5, 8]]}]}), encoding="utf-8")
        body[role] = {"kind": "roi_images", "members": [{"header_path": str(header), "roi_path": str(roi), "sample_id": role}],
                      "neighborhood": 3, "wavelength_unit": "nm", "mapping_window_nm": 5., "nearest_tolerance_nm": 5.,
                      "quality": {"min_mean": .02, "min_std": .002, "max_zero_fraction": .05, "saturation": 65535.}}
    config = ExperimentConfig.model_validate(body)
    result = ExperimentService(workspace).run(config)
    for role in ("train", "test"):
        assert result["datasets"][role]["observations"] == 42
        assert result["datasets"][role]["excluded_centers"] == 48
        assert result["metrics"][role]["evaluation_unit"] == "center_pixel"


def test_changed_source_cannot_publish_success(tmp_path, workspace, monkeypatch):
    from spectrumagent.experiments.service import ExperimentModel
    body = config_for(tmp_path)
    original_fit = ExperimentModel.fit
    def change_after_fit(model, X, y):
        features = original_fit(model, X, y)
        with Path(body["test"]["paths"][0]).open("ab") as stream:
            stream.write(b"changed")
        return features
    monkeypatch.setattr(ExperimentModel, "fit", change_after_fit)
    with pytest.raises(DataError) as caught:
        ExperimentService(workspace).run(ExperimentConfig.model_validate(body))
    assert caught.value.code == "SOURCE_CHANGED"
    result = ExperimentService(workspace).get(caught.value.payload.context["experiment_id"])
    assert result["status"] == "failed"


@pytest.mark.skipif(not os.environ.get("SPECTRUM_FROZEN_RELEASE"), reason="explicit local frozen data path required")
def test_frozen_five_class_predictions(tmp_path, workspace, monkeypatch):
    release = Path(os.environ["SPECTRUM_FROZEN_RELEASE"])
    body = config_for(tmp_path)
    for role, filename in (("train", "训练光谱.npz"), ("test", "测试V2光谱.npz")):
        body[role].update(paths=[str(release / filename)], spectra_key="X3", input_stage="neighborhood_mean",
                          neighborhood=3, evaluation_unit="center_pixel")
    body.update(name="five-class numerical regression", wavelengths_nm=np.arange(1120, 1680, 5, dtype=float).tolist(),
                classes={1: "PE", 2: "PP", 3: "PET", 4: "EPS", 5: "纸"},
                preprocessing=[{"op": "savgol", "window": 15, "polyorder": 2, "derivative": 2, "delta_nm": 5.},
                               {"op": "l2"}, {"op": "center"}],
                model={"n_components": 12, "scale": False, "max_iter": 1000}, test_usage="development_regression")
    files = [release / name for name in ("训练光谱.npz", "测试V2光谱.npz", "model.joblib")]
    before = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    config = ExperimentConfig.model_validate(body)
    service = ExperimentService(workspace)
    result = service.run(config)
    folder = service.folder(result["experiment_id"])
    with np.load(release / "测试V2光谱.npz") as test, np.load(folder / "test_predictions.npz") as actual:
        np.testing.assert_array_equal(actual["prediction"], test["prediction"])
        assert len(actual["prediction"]) == 51025
    monkeypatch.syspath_prepend(str(release.parents[1]))
    reference = joblib.load(release / "model.joblib")["model"]
    with np.load(release / "训练光谱.npz") as train, np.load(folder / "train_predictions.npz") as actual:
        np.testing.assert_array_equal(actual["prediction"], reference.predict(train["X3"]))
        assert len(actual["prediction"]) == 6000
    assert result["metrics"]["train"]["correct"] == 5746
    assert result["metrics"]["test"]["correct"] == 47683
    assert {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in files} == before
    print("FROZEN_RESULT_DIR=" + str(folder))
