"""Training-only Study, inference foreground proposals and business exclusions."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
from threading import Event
import time
from uuid import uuid4

import numpy as np
import pytest
from fastapi.testclient import TestClient

from backend.database import connect_database
from backend.identity import EngineIdentity
from test_experiment_conversation import application, session_for, patch_for, ScriptedModel, tool, wait_task, workspace
from test_experiment_conversation import confirm_current
from test_experiments import config_for
from test_experiment_inference import train, wait
from test_group_split import demo_data
from spectrumagent.agent.state import AgentStore
from spectrumagent.data import DataError
from spectrumagent.agent.tools.experiments import DraftUpdate
from spectrumagent.agent.tools.inference import InferenceUpdate
from spectrumagent.app import create_app
from spectrumagent.experiments.group_split import scan
from spectrumagent.experiments.exclusions import ExclusionRules
from spectrumagent.experiments.inference import filtered_files
from spectrumagent.experiments.pairing import inventory
from spectrumagent.experiments import inputs, study
from spectrumagent.experiments.inputs import load_input
from spectrumagent.experiments.pipeline import SpectralPipeline
from spectrumagent.experiments.schema import ExperimentConfig, ImageInput
from spectrumagent.experiments.service import ExperimentService, write_json
from spectrumagent.storage import guard


def grouped_draft(app, tmp_path):
    body, patch = patch_for(tmp_path)
    training, test = (Path(body[role]['paths'][0]) for role in ('train','test'))
    waves = np.array(body['wavelengths_nm'])
    rng = np.random.default_rng(71)
    labels = np.tile([1,2],48)
    groups = np.repeat(np.arange(12),8).astype(str)
    curve = np.linspace(-1,1,len(waves))**2
    X = rng.normal(0,.01,(len(labels),len(waves))) + (labels[:,None]==2)*curve + 3
    for group in range(12):
        X[groups==str(group)] += group*.5
    np.savez(training,X=X,y=labels,wavelengths_nm=waves,physical_group=groups)
    patch['train']['groups_key'] = 'physical_group'
    base = app.state.agent_tools.experiment_dialogue
    owner = AgentStore(base.database).create_session()['id']
    base.capture(owner,f'训练数据 "{training}" 测试数据 "{test}"')
    base.update(owner,DraftUpdate.model_validate(patch))
    return base,owner,training,test


def until(manager,owner,identifier):
    deadline = time.monotonic()+20
    while time.monotonic()<deadline:
        state = manager.status(owner,identifier)
        if state['status'] not in {'queued','running'}:
            return state
        time.sleep(.025)
    raise AssertionError('Study did not reach a terminal state')


def action(app, owner, kind, **fields):
    return list(session_for(app, owner, ScriptedModel()).message(ui_action={'kind': kind, **fields}))


def chat(app, owner, text, *replies):
    return list(session_for(app, owner, ScriptedModel(*replies)).message(content=text))


@pytest.mark.parametrize('review', ['取消寻优', '查看当前训练方案', '请帮我重新审阅本次训练方案。'])
def test_review_restores_training_confirmation(application,tmp_path,review):
    base, owner, *_ = grouped_draft(application, tmp_path)
    assert base.presented(owner, str(uuid4()))['can_run']
    if review == '取消寻优':
        base.study.prepare_structured(owner, str(uuid4()), dict(folds=2, profiles=['raw'],
            normalizations=['none'], components_min=1, components_max=1), structured=True)
        assert base.confirmation(owner)[0] == 'study'
    else:
        base.invalidate_review(owner)
        assert not base.confirmation(owner)
    if review == '取消寻优':
        events = action(application,owner,'study_cancel',study_preview_id=base.confirmation(owner)[2])
    else:
        events = chat(application, owner, review, tool('experiments.draft_resume', {}))
    card = next(row['result_summary'] for event,row in events
                if event == 'step' and row['tool'] == 'experiments.draft_presentation')
    assert card['draft_ready'] and base.confirmation(owner)[0] == 'experiment'
    events = confirm_current(application, owner)
    assert any(event == 'step' and row['tool'] == 'experiments.run' for event,row in events)
    task = wait_task(base.tasks, owner, base.tasks.latest(owner))
    assert task['status'] == 'succeeded', task
    archived = action(application, owner, 'experiment_resume')
    assert not next(row['result_summary']['draft_ready'] for event,row in archived
                    if event == 'step' and row['tool'] == 'experiments.draft_presentation')
    assert not base.confirmation(owner)


def test_large_scale_svm_is_bounded_and_only_converged_study_candidates_rank(tmp_path):
    from sklearn.svm import LinearSVC, SVC
    from spectrumagent.experiments.service import ExperimentModel
    from spectrumagent.experiments.report import wavelength_importance

    settings = dict(kind='svm', kernel='linear', C=10.)
    config = ExperimentConfig.model_validate({**config_for(tmp_path), 'model':settings,
        'preprocessing':[], 'wavelengths_nm':list(range(1100,1116))})
    y = np.tile([1, 2],128)
    noise = np.random.default_rng(72).normal(0,.1,(len(y),16))
    X = (noise + 3 + (y[:,None]==2)*np.linspace(-.1,.1,16))*10_000
    halves = [np.arange(128), np.arange(128,256)]
    # Linear SVM uses LinearSVC(dual='auto') and converges cleanly even on 10,000x raw scale.
    model = ExperimentModel(config)
    assert isinstance(model.estimator, LinearSVC)
    started = time.monotonic()
    np.testing.assert_array_equal(model.fit(X,y), X)
    assert time.monotonic() - started < 5
    assert model.estimator.max_iter == config.model.max_iter == 20_000 and not model.fit_warnings
    imp = wavelength_importance(model.estimator, config.wavelengths_nm, config.classes)
    assert imp and imp['method'] == 'svm_linear_weight' and imp['band_count'] == 16
    # Non-converged SVM candidates (hit max_iter) are still flagged and excluded from ranking.
    capped = dict(kind='svm', kernel='linear', C=10., max_iter=1)
    options = dict(model_kinds=['svm'],components=[], other_models=[capped, dict(settings)],
        preparations=[dict(name='原谱',steps=[]),dict(name='标准化',steps=[dict(op='standard_scale')])])
    result = study.evaluate(config, SimpleNamespace(X=X, y=y), [tuple(halves),tuple(halves[::-1])],
                            options, lambda **_: None)
    failed = [row for row in result['candidates'] if row.get('error_code') == 'svm_not_converged']
    ranked = [row for row in result['candidates'] if 'rank' in row]
    assert failed and ranked and all('cv_f1' not in row and '第 1 折' in row['error'] and 'SNV' in row['error'] for row in failed)
    assert result['best'] == ranked[0]['id']
    # RBF kernel keeps SVC with larger cache_size and warns on large pixel counts only.
    rbf_model = ExperimentModel(config.model_copy(update={'model':config.model.model_copy(update={'kernel':'rbf', 'max_iter':100})}))
    assert isinstance(rbf_model.estimator, SVC) and rbf_model.estimator.cache_size == 1024 and rbf_model.estimator.max_iter == 100
    assert 'RBF 核 SVM' in study.svm_rbf_sample_warning(
        {'kind': 'roi_images', 'members': [{'roi_ref': 'r1'}]},
        workspace_selection=[{'roi_ref': 'r1', 'counts': {'A': 8000, 'B': 8000}}],
    )
    assert study.svm_rbf_sample_warning(
        {'kind': 'roi_images', 'region_method': 'region_mean', 'members': [{'roi_ref': 'r1'}]},
        workspace_selection=[{'roi_ref': 'r1', 'counts': {'A': 8000, 'B': 8000}}],
    ) == ''


def test_group_study_isolates_holdout_and_applies_recommendation(application,tmp_path,monkeypatch):
    base,owner,training,test = grouped_draft(application,tmp_path)
    manager = base.study
    real_load = np.load
    real_fit = SpectralPipeline.fit_transform
    fitting = []
    block_holdout = True
    def load(file,*args,**kwargs):
        if isinstance(file,(str,Path)) and Path(file)==test:
            assert not block_holdout, 'Study opened the holdout'
        return real_load(file,*args,**kwargs)
    def fit(pipe,array,*args,**kwargs):
        fitting.append(np.array(array))
        return real_fit(pipe,array,*args,**kwargs)
    monkeypatch.setattr(np,'load',load)
    monkeypatch.setattr(SpectralPipeline,'fit_transform',fit)
    proposal = chat(application, owner, '比较原谱、SG1 与 L2 的准确率，三折，潜变量 1-3',
                    tool('experiments.study_prepare', dict(folds=3, components_min=1, components_max=3,
                         profiles=['raw','sg1'], normalizations=['none','l2'])))
    assert proposal[-1][0]=='clarify' and '确认寻优' in proposal[-1][1]['question'],proposal
    assert manager.latest(owner) is None
    submitted = confirm_current(application, owner, 'study')
    identifier = next(payload['result_summary']['study_id'] for kind,payload in submitted if kind=='step')
    completed = until(manager,owner,identifier)
    assert completed['status']=='succeeded',completed
    result = manager.result(owner,identifier)
    assert result['folds']==3 and result['group_count']==12 and len(result['candidates'])==12
    recommended = next(row for row in result['candidates'] if row['id']==result['recommended'])
    assert result['recommended']==result['best'] and result['one_se_threshold'] is None
    assert result['recommendation_rule']=='best_cv_f1'
    valid = [row for row in result['candidates'] if 'cv_f1' in row]
    assert len({round(row['cv_f1'],4) for row in valid})>1
    assert [row['cv_f1'] for row in valid]==sorted([row['cv_f1'] for row in valid],reverse=True)
    with real_load(manager.folder(identifier)/'training_cache.npz') as cache:
        assignment, groups, X = cache['fold_assignment'], cache['groups'], cache['X']
        assert all(len(set(assignment[groups==group]))==1 for group in set(groups))
        assert len(fitting)==12
        for observed in fitting:
            assert any(np.array_equal(observed,X[assignment!=fold]) for fold in range(1,4))
    assert str(test) not in json.loads((manager.folder(identifier)/'sources.json').read_bytes())
    # Exercise old saved candidates and plans, both of which lacked a model tag.
    folder = manager.folder(identifier)
    legacy = json.loads((folder/'result.json').read_bytes())
    for row in legacy['candidates']:
        for key in ('model_kind','model_params','model_label','model_complexity'):
            row.pop(key)
    write_json(folder/'result.json',legacy)
    plan = json.loads((folder/'plan.json').read_bytes())
    plan['config']['model'].pop('kind')
    for key in ('model_kinds','other_models'):
        plan['options'].pop(key)
    write_json(folder/'plan.json',plan)
    state = json.loads((folder/'status.json').read_bytes())
    state.update(result_sha256=study.sha256(folder/'result.json'), plan_sha256=study.sha256(folder/'plan.json'))
    write_json(folder/'status.json',state)
    block_holdout = False
    identity = EngineIdentity()
    fresh = create_app(base.service.paths,identity)
    stored = fresh.state.agent_tools.experiment_dialogue
    with TestClient(fresh) as client:
        client.headers['Authorization'] = 'Bearer '+identity.token
        url = f'/api/v1/agent/sessions/{owner}/studies/{identifier}/result'
        assert client.get(url).json()['recommended']==result['recommended']
    view = chat(fresh,owner,'采用推荐方案新建正式训练', tool('experiments.study_adopt', dict(study_id=identifier, candidate_id=result['recommended'])))
    assert view[-1][0]=='done' and stored.view(owner)['can_run'],view
    assert stored.tasks.latest(owner) is None
    config = stored._config(stored._read(owner))
    assert config.train.groups_key=='physical_group' and config.model.n_components==recommended['n_components']
    confirm_current(fresh, owner)
    task = wait_task(stored.tasks,owner,stored.tasks.latest(owner))
    assert task['status']=='succeeded',task


def test_study_classifier_grid_is_explicit_and_model_parameters_have_defaults(tmp_path):
    config = ExperimentConfig.model_validate(config_for(tmp_path))
    waves = config.wavelengths_nm
    default = study.options("寻优，潜变量 1-3；SVM C：无效", waves, [])
    models = study.model_candidates(config, default)
    assert [(model["kind"], model["n_components"]) for model in models] == [("plsda", 1), ("plsda", 2), ("plsda", 3)]
    explicit = study.options("模型候选：SVM、随机森林；SVM C：0.1、1、10；RF 树数：5、10；RF 最大深度：不限、3", waves, [])
    models = study.model_candidates(config, explicit)
    assert explicit["components"] == []
    assert [(model["kernel"], model["C"]) for model in models if model["kind"]=="svm"] == [
        (kernel,cost) for kernel in ("linear","rbf") for cost in (.1,1.,10.)]
    assert [(model["n_estimators"], model["max_depth"]) for model in models if model["kind"]=="rf"] == [
        (5,None), (5,3), (10,None), (10,3)]
    assert all(model["random_state"]==42 for model in models if model["kind"]=="rf")
    with pytest.raises(ValueError):
        study.options("模型候选：RF；RF 树数：1001", waves, [])


@pytest.mark.parametrize(("option", "message"), [
    ("SVM 核函数：poly", "SVM 核函数只支持 linear 或 rbf。"),
    ("SVM C：0", "SVM C 须为大于 0 的有限数。"),
    ("SVM C：nan", "SVM C 须为大于 0 的有限数。"),
    ("RF 树数：1001", "随机森林树数须为 1–1000 的整数。"),
    ("RF 树数：2.5", "随机森林树数须为 1–1000 的整数。"),
    ("RF 最大深度：-1", "随机森林最大深度须为正整数或“不限”。"),
])
def test_classifier_options_report_invalid_values_in_chinese(option, message):
    with pytest.raises(ValueError) as caught:
        study.classifier_options(f"模型候选：SVM、RF；{option}")
    assert type(caught.value) is ValueError and str(caught.value) == message


def test_invalid_classifier_study_shows_only_the_safe_parameter_error(application, tmp_path):
    base, owner, _, _ = grouped_draft(application, tmp_path)
    invalid = tool('experiments.study_prepare', {'model_kinds': ['rf'], 'rf_n_estimators': [1001]})
    from test_single_loop_agent import say
    model = ScriptedModel(invalid, invalid, say('请重新选择树数。'))
    events = list(session_for(application, owner, model).message(content='模型候选 RF，树数 1001'))
    assert events[-1][0] == 'done' and 'rf_n_estimators' in str(model.requests[-1][0])
    correction = model.requests[1][0][-1]['content']
    assert 'rf_n_estimators' in correction and '1000' in correction
    assert 'ValidationError' not in str(events) and base.study.latest(owner) is None


def test_pixel_study_compares_models_reuses_folds_and_adopts_non_pls(application,tmp_path,monkeypatch):
    base,owner,training,holdout = grouped_draft(application,tmp_path)
    base.update(owner, DraftUpdate(expected_revision=base._read(owner)['revision'],
                                  name='分组划分 PLS-DA 基线 多模型测试'))
    manager = base.study
    calls = []
    fit = SpectralPipeline.fit_transform
    load = np.load
    block_holdout = True
    def observe_fit(pipe, X, y=None, **kwargs):
        calls.append((X.copy(), y.copy()))
        return fit(pipe, X, y, **kwargs)
    def observe_load(path,*args,**kwargs):
        assert not block_holdout or not isinstance(path,(str,Path)) or Path(path)!=holdout
        return load(path,*args,**kwargs)
    monkeypatch.setattr(SpectralPipeline,'fit_transform',observe_fit)
    monkeypatch.setattr(np,'load',observe_load)

    events = chat(application, owner, '按原谱比较 PLS-DA、线性 SVM 和随机森林',
                  tool('experiments.study_prepare', dict(folds=3, components_min=1, components_max=2,
                       profiles=['raw'], normalizations=['none'], model_kinds=['plsda','svm','rf'],
                       svm_kernels=['linear'], svm_c=[1.0], rf_n_estimators=[8], rf_max_depths=[3])))
    assert 'SVM · linear · C=1' in events[-1][1]['question'] and 'RF · 8树' in events[-1][1]['question']
    identifier = base.confirmation(owner)[2]
    confirm_current(application, owner, 'study')
    completed = until(manager,owner,identifier)
    assert completed['status']=='succeeded',completed
    result = manager.result(owner,identifier)
    assert len(result['candidates'])==4 and len(calls)==3
    with load(manager.folder(identifier)/'training_cache.npz') as archive:
        for index,(X,y) in enumerate(calls,1):
            training_side=archive['fold_assignment']!=index
            np.testing.assert_array_equal(X,archive['X'][training_side])
            np.testing.assert_array_equal(y,archive['y'][training_side])
    assert result['evaluation_target']=='pixel'
    assert all('cv_f1' in row for row in result['candidates'])

    block_holdout = False
    for kind in ('svm','rf'):
        candidate = next(row for row in result['candidates'] if row['model_kind']==kind)
        assert candidate['n_components'] is None
        events = action(application,owner,'study_adopt', study_id=identifier, candidate_id=candidate['id'])
        assert base.view(owner)['can_run'] and base.confirmation(owner)[0] == 'experiment',events
        assert base._config(base._read(owner)).model.model_dump()==candidate['model_params']
        name = 'SVM' if kind == 'svm' else '随机森林'
        assert base._read(owner)['document']['name'] == f'分组划分 {name} 基线 多模型测试'
        confirm_current(application, owner)
        task = wait_task(base.tasks,owner,base.tasks.latest(owner))
        assert task['status']=='succeeded',task
        assert base.service.get(task['experiment_id'])['config']['model']==candidate['model_params']


def test_study_new_operators_are_opt_in():
    waves = np.arange(1100, 1175, 5)
    options = study.options("", waves, [])
    expected = []
    for profile in ("原谱", "SG1(W9)", "SG1(W15)", "SG2(W9)", "SG2(W15)"):
        spectral = []
        if profile.startswith("SG"):
            spectral = [dict(op="savgol", polyorder=2, derivative=int(profile[2]),
                             delta_nm=5., window=int(profile[5:-1]))]
        for name, normalization in (("无", []), ("L2", [{"op": "l2"}]), ("SNV", [{"op": "snv"}])):
            expected.append({"name": f"{profile} / {name}", "steps": spectral + normalization + [{"op": "center"}]})
    assert options["preparations"] == expected
    native = waves.astype(float)
    native[1] += .01
    assert study.options("", native, [])["preparations"] == expected[:3]


def test_study_fits_msc_for_each_training_fold_with_explicit_operators(tmp_path, monkeypatch):
    config = ExperimentConfig.model_validate(config_for(tmp_path))
    waves = config.wavelengths_nm
    opts = study.options("预处理候选：原谱、吸光度、连续统、SG1；归一化候选：无、MSC；"
                         "SG窗口 5、9；潜变量 1-1", waves, [])
    preparations = opts["preparations"]
    assert len(preparations) == 10
    assert [prep["name"] for prep in preparations if any(step["op"] == "msc" for step in prep["steps"])] == [
        "原谱 / MSC", "吸光度 / MSC", "连续统 / MSC", "SG1(W5) / MSC", "SG1(W9) / MSC",
    ]
    assert [step["window"] for prep in preparations for step in prep["steps"] if step["op"] == "savgol"] == [5, 5, 9, 9]
    assert all("window" not in step for prep in preparations for step in prep["steps"] if step["op"] != "savgol")

    rng = np.random.default_rng(479)
    labels = np.tile([1, 2], 24)
    X = np.linspace(.25, .8, len(waves)) + rng.normal(0, .03, (len(labels), len(waves)))
    X += (labels[:, None] == 2) * .05 * np.sin(np.arange(len(waves)))
    origins = [{"sample_id": f"object-{index // 4}"} for index in range(len(labels))]
    data = inputs.Samples(X, labels, origins, {}, "spectrum")
    _, folds, _, _ = study.make_folds(data, "npz_group", opts, config)

    expected = []
    for prep in preparations:
        steps = ExperimentConfig.model_validate({**config.model_dump(), "preprocessing": prep["steps"]}).preprocessing
        for index, step in enumerate(steps):
            if step.op == "msc":
                for train, _ in folds:
                    before_msc = SpectralPipeline(steps[:index]).fit_transform(X[train])
                    expected.append(before_msc.mean(axis=0))

    references = []
    apply = SpectralPipeline._step
    def observe(array, step, fitted=None):
        transformed, result = apply(array, step, fitted)
        if step.op == "msc":
            references.append((fitted is None, result.copy()))
        return transformed, result

    monkeypatch.setattr(SpectralPipeline, "_step", staticmethod(observe))
    result = study.evaluate(config, data, folds, opts, lambda **_: None)
    assert len(references) == 2 * len(expected)
    assert len(expected) == 5 * len(folds)
    assert not np.allclose(expected[0], expected[1])
    for index, reference in enumerate(expected):
        fit, validation = references[2*index:2*index+2]
        assert fit[0] and not validation[0]
        np.testing.assert_allclose(fit[1], reference)
        np.testing.assert_array_equal(validation[1], fit[1])
    assert len(result["candidates"]) == 10
    assert all("cv_f1" in candidate and "error" not in candidate for candidate in result["candidates"])
    assert result["best"] == result["candidates"][0]["id"]


@pytest.mark.parametrize("method", ["vip", "spa", "explicit"])
def test_study_band_selection_freezes_each_training_fold_without_validation(tmp_path, monkeypatch, method):
    from spectrumagent.experiments import band_selection

    config = ExperimentConfig.model_validate(config_for(tmp_path))
    rng = np.random.default_rng(52)
    labels = np.tile([1, 2], 24)
    X = rng.normal(size=(len(labels), len(config.wavelengths_nm)))
    X[:, :3] += 2 * (labels[:, None] == 2)
    origins = [{"sample_id": f"object-{index // 4}"} for index in range(len(labels))]
    data = inputs.Samples(X, labels, origins, {}, "spectrum")
    opts = study.options("折数 3，潜变量 1-2", config.wavelengths_nm, [])
    params = dict(wavelengths_nm=[1135, 1100, 1125, 1110]) if method == "explicit" else dict(top_k=4)
    opts["preparations"] = [{"name": method, "steps": [dict(op="band_select", method=method, **params)]}]
    _, folds, _, _ = study.make_folds(data, "npz_group", opts, config)

    actual = []
    real_select = band_selection.select_bands
    def observed(fold_X, step, fold_y, default_components, *, wavelengths_nm):
        indices = real_select(fold_X, step, fold_y, default_components, wavelengths_nm=wavelengths_nm)
        if method == "explicit":
            np.testing.assert_array_equal(indices, [0, 2, 5, 7])
        actual.append((fold_X.copy(), fold_y.copy(), default_components, indices))
        return indices

    slices = []
    real_step = SpectralPipeline._step
    def observed_slice(matrix, step, fitted=None):
        values, saved = real_step(matrix, step, fitted)
        slices.append((matrix.copy(), values.copy()))
        return values, saved

    monkeypatch.setattr(band_selection, "select_bands", observed)
    monkeypatch.setattr(SpectralPipeline, "_step", staticmethod(observed_slice))
    result = study.evaluate(config, data, folds, opts, lambda **_: None)
    expected = [(lv, train, validation) for lv in ([1, 2] if method == "vip" else [1]) for train, validation in folds]
    assert len(actual) == len(expected) and len(slices) == 2 * len(expected)
    for i, ((features, truth, components, indices), (lv, train, validation)) in enumerate(zip(actual, expected)):
        assert components == lv
        np.testing.assert_array_equal(features, X[train])
        np.testing.assert_array_equal(truth, labels[train])
        np.testing.assert_array_equal(slices[2*i+1][0], X[validation])
        np.testing.assert_array_equal(slices[2*i+1][1], X[validation][:, indices])
    assert all("cv_f1" in row for row in result["candidates"])


def test_pixel_precision_recall_follow_fold_and_pooled_sklearn_metrics(tmp_path,monkeypatch):
    from sklearn import cross_decomposition
    from sklearn.metrics import precision_recall_fscore_support
    from test_study_sample_scoring import synthetic, RuleEstimator

    config,data,folds,opts=synthetic(tmp_path)
    class Asymmetric(RuleEstimator):
        def predict(self,X):
            pred=np.where(X[:,2]==0,1,X[:,0])
            return np.column_stack((pred==1,pred==2)).astype(float)
    monkeypatch.setattr(cross_decomposition,'PLSRegression',Asymmetric)
    row=study.evaluate(config,data,folds,{**opts,'components':[1],'evaluation_target':'pixel'},lambda **_:None)['candidates'][0]
    predictions=Asymmetric(1).predict(data.X).argmax(axis=1)+1
    def metrics(indices):
        return precision_recall_fscore_support(data.y[indices],predictions[indices],labels=[1,2],average='macro',zero_division=0)[:2]
    per_fold=np.array([metrics(validation) for _,validation in folds])
    pooled=metrics(slice(None))
    for col,metric in enumerate(('precision','recall')):
        for prefix in ('cv_','pixel_fold_'):
            assert row[prefix+metric]==pytest.approx(per_fold[:,col].mean())
            assert row[prefix+metric+'_sd']==pytest.approx(per_fold[:,col].std(ddof=1))
        assert row['pixel_oof_'+metric]==pytest.approx(pooled[col])


def test_study_cancel_recovery_and_exploratory_confirmation(application,tmp_path,monkeypatch):
    base,owner,_,_ = grouped_draft(application,tmp_path)
    base.update(owner,DraftUpdate(expected_revision=1,train={'kind':'npz','groups_key':None}))
    manager = base.study
    view = chat(application,owner,'寻优，潜变量 1-2',
                tool('experiments.study_prepare', {'components_min': 1, 'components_max': 2}))
    assert '缺少实物／批次分组' in view[-1][1]['question']
    preview_id = next(p['result_summary']['study_preview_id'] for kind,p in view if kind=='step')
    confirmation = base.confirmation(owner)
    for command in ('调整寻优，步长 1，每类上限 1200','修改寻优，潜变量 1-2'):
        rejected = chat(application, owner, command, tool('experiments.study_prepare', {'edit': True, 'components_min': 1, 'components_max': 2}))
        steps = [p for kind,p in rejected if kind=='step']
        assert steps[-1]['tool'] == 'experiments.study_preview_retained'
        assert steps[-1]['result_summary']['retained_study_preview_id']==preview_id
        assert '上一张寻优方案仍待确认' in rejected[-1][1]['question']
        assert base.confirmation(owner)==confirmation
    from test_single_loop_agent import say
    assert not any(k=='step' and d['tool']=='experiments.study' for k,d in
                   chat(application, owner, '确认执行', say('请在预览卡确认。')))
    rejected = action(application, owner, 'study_confirm', study_preview_id=str(uuid4()))
    assert not any(k == 'step' and d['tool'] == 'experiments.study' for k, d in rejected)
    assert base.study.latest(owner) is None and base.confirmation(owner)==confirmation
    entered,release = Event(),Event()
    original = SpectralPipeline.fit_transform
    def blocked(pipe,X,*args,**kwargs):
        entered.set()
        assert release.wait(7)
        return original(pipe,X,*args,**kwargs)
    monkeypatch.setattr(SpectralPipeline,'fit_transform',blocked)
    task = confirm_current(application, owner, 'study')
    identifier = next(payload['result_summary']['study_id'] for kind,payload in task if kind=='step')
    assert identifier==preview_id
    try:
        assert entered.wait(7)
        manager.cancel(owner,identifier)
    finally:
        release.set()
    assert until(manager,owner,identifier)['status']=='cancelled'
    stale = str(uuid4())
    # Pre-project archive fixture: startup, not a permissive folder lookup,
    # establishes its owner from the saved session receipt.
    legacy_folder = manager.root/stale
    guard.mkdir(legacy_folder,parents=True)
    write_json(legacy_folder/'status.json',dict(study_id=stale,session_id=owner,status='running',
                                                        started_at=time.time(),finished_at=None))
    fresh = create_app(base.service.paths,EngineIdentity())
    # Another engine still owns the workspace. A second app must not sweep its jobs.
    assert not fresh.state.agent_sessions.exclusive_startup
    assert fresh.state.agent_tools.experiment_dialogue.study.status(owner,stale)['status']=='running'
    from spectrumagent import projects
    with projects.maintenance():
        manager.recover()
    assert manager.status(owner,stale)['status']=='interrupted'
    assert manager.status(owner,identifier)['status']=='cancelled'


def envi_scene(path,waves):
    shape = (64,40,len(waves))
    X = np.broadcast_to(25+np.arange(len(waves)),shape).copy()
    X[4:60,10:30] += 700
    X[:,0:2] += 2100
    path.write_text('ENVI\nsamples=40\nlines=64\nbands='+str(len(waves))+
                    '\nheader offset=0\nfile type=ENVI Standard\ndata type=12\ninterleave=bip\nbyte order=0\n'
                    'reflectance scale factor=10000\nwavelength units=Nanometers\nwavelength={'+
                    ','.join(str(value) for value in waves)+'}\n',encoding='ascii')
    path.with_suffix('.img').write_bytes(X.astype('<u2').tobytes())


@pytest.mark.parametrize('via_model', [False, True])
def test_probe_confirm_exclusions_and_verified_preset(application,tmp_path,via_model):
    model,inference = train(application,tmp_path,image=True)
    folder = tmp_path/'envi'
    folder.mkdir()
    path = folder/'scene.hdr'
    envi_scene(path, np.arange(1100,1145,5))
    (folder/'omit_scene.hdr').write_text('not an ENVI file')
    rule = tmp_path/'排除范围.json'
    rule.write_text(json.dumps({'prefixes':['omit_']}),encoding='utf-8')
    owner = AgentStore(inference.database).create_session()['id']
    inference.capture(owner,f'使用模型 {model} 推理 "{folder}"，排除规则 "{rule}"')
    revision = inference.read(owner)['revision']
    inference.update(owner,InferenceUpdate(expected_revision=revision,input={
        'kind':'envi','source_refs':['I1'],'exclusions_ref':'I2','wavelength_unit':'nm',
        'mapping_window_nm':5.,'nearest_tolerance_nm':2.,
        'quality':{'min_mean':0.,'min_std':0.,'max_zero_fraction':1.,'saturation':None}}))
    view = inference.presented(owner,'probe-auto')
    assert view['probe'] and not view['can_run']
    assert not view['presentation']['ready'] and '请选择' in view['presentation']['todo']
    probe = inference.probe_result(owner)
    assert probe['suggestion']['top_min']==probe['suggestion']['bottom_min']==0 and probe['png_base64'] and probe['estimated_left']>=2
    assert probe['excluded_files'][0]['reason']=='前缀 omit_'
    denied = action(application,owner,'inference_probe', action='adopt')
    assert denied[-1][0] == 'clarify' and not inference.read(owner)['run_id']
    action(application, owner, 'inference_probe', action='probe', revision=probe['revision'])
    probe = inference.probe_result(owner)
    if via_model:
        from test_experiment_conversation import ScriptedModel, session_for, tool
        model_turn = ScriptedModel(tool('experiments.inference_update',
            dict(expected_revision=probe['revision'], probe_id=probe['probe_id'])))
        adopted = list(session_for(application,owner,model_turn).message(content='把刚才探查给出的建议放进方案，先不跑'))
        assert model_turn.requests and probe['probe_id'] in str(model_turn.requests[0])
    else:
        adopted = action(application,owner,'inference_probe', action='adopt', revision=probe['revision'], probe_id=probe['probe_id'])
        assert adopted[0] == ('progress', {'phase':'tool','tool':'experiments.inference_inspect'})
    assert '确认推理' in adopted[-1][1]['question'] and '按范围排除 1 幅' in adopted[-1][1]['question']
    card = json.loads(next(data['result_summary']['inference_card_json'] for kind,data in adopted
                           if kind=='step' and data['tool']=='experiments.inference_presentation'))
    assert card['ready'] and card['checked_files']==1 and card['excluded_files']==1
    assert {'label':'前景规则','before':'待选择','after':'亮度与四边屏蔽'} in card['changes']
    assert str(folder) not in json.dumps(card,ensure_ascii=False)
    assert inference.read(owner)['run_id'] is None
    confirm_current(application, owner, 'inference')
    run = inference.read(owner)['run_id']
    assert wait(inference.service,model,run)['status']=='succeeded'
    assert inference.service.result(model,run)['excluded_files'][0]['file']=='omit_scene.hdr'
    inference.update(owner,InferenceUpdate(expected_revision=inference.read(owner)['revision'],reset=True,input={
        'kind':'envi','source_refs':['I1'],'exclusions_ref':'I2'}))
    preset = inference.presented(owner,'reuse-review')
    assert preset['can_run'] and '上次已核验的 ENVI 预设' in preset['plan']
    assert inference.config(owner).input.foreground.model_dump()==probe['suggestion']
    from test_experiment_conversation import ScriptedModel, session_for, tool
    revised = ScriptedModel(tool('experiments.inference_update', {
        'expected_revision':inference.read(owner)['revision'],
        'input':{'kind':'envi','foreground':{'mode':'brightness_edges','threshold':.11}}}))
    events = list(session_for(application,owner,revised).message(content='把推理亮度阈值改为 0.11'))
    change = json.loads(next(data['result_summary']['inference_card_json'] for kind,data in events
                             if kind=='step' and data['tool']=='experiments.inference_presentation'))
    assert change['ready'] and len(change['changes'])==1
    assert change['changes'][0]['label']=='亮度阈值' and change['changes'][0]['after']=='0.11'
    assert 'foreground' not in json.loads(inference.read(owner)['previous_document_json'])['input']
    reprobe = action(application,owner,'inference_probe', action='probe', revision=inference.read(owner)['revision'])
    card = json.loads(next(data['result_summary']['inference_card_json'] for kind,data in reprobe
                           if kind=='step' and data['tool']=='experiments.inference_presentation'))
    assert not card['ready'] and not card['changes'] and inference.base.confirmation(owner) is None


def test_inline_inference_edit_uses_current_probe_without_model_and_requires_new_confirmation(application,tmp_path):
    model,inference = train(application,tmp_path,image=True)
    header = tmp_path/'scene.hdr'
    envi_scene(header,np.arange(1100,1145,5))
    owner = AgentStore(inference.database).create_session()['id']
    inference.capture(owner,f'使用模型 {model} 推理 "{header}"')
    inference.update(owner,InferenceUpdate(expected_revision=1,input={
        'kind':'envi','source_refs':['I1'],'wavelength_unit':'nm','mapping_window_nm':5.,
        'nearest_tolerance_nm':2.,'quality':{'min_mean':0.,'min_std':0.,'max_zero_fraction':1.,'saturation':5000.}}))
    initial = inference.presented(owner,'first')
    assert initial['probe'] and not initial['can_run']
    action(application, owner, 'inference_probe', action='probe', revision=2)
    suggested = inference.probe_result(owner)['suggestion']

    def apply(revision, **patch):
        if (patch.get('foreground') or {}).get('mode') == 'brightness_edges':
            patch['probe_id'] = inference.probe_result(owner)['probe_id']
        events = action(application,owner,'inference_adjust',expected_revision=revision,**patch)
        card = next(json.loads(data['result_summary']['inference_card_json']) for kind,data in events
                    if kind=='step' and data['tool']=='experiments.inference_presentation')
        return card

    card = apply(2, quality={'max_zero_fraction':.8},foreground={'mode':'brightness_edges','threshold':.11})
    assert card['ready'] and card['revision']==3
    config = inference.config(owner)
    assert config.input.foreground.model_dump()=={**suggested,'threshold':.11}
    assert config.input.quality.model_dump()==dict(min_mean=0.,min_std=0.,max_zero_fraction=.8,saturation=5000.)
    assert {row['label'] for row in card['changes']} >= {'前景规则','亮度阈值','零值比例上限'}
    assert inference.read(owner)['run_id'] is None
    assert not inference.service.history(model)

    stale = apply(2,quality={'saturation':None})
    assert '草稿已更新' in stale['todo'] and stale['revision']==3 and stale['ready']
    invalid = apply(3,quality={'max_zero_fraction':2.})
    assert 'max_zero_fraction' in invalid['todo'] and invalid['revision']==3
    assert inference.config(owner).input.quality.max_zero_fraction==.8
    off = apply(3,quality={'saturation':None},foreground={'mode':'none'})
    assert off['ready'] and off['revision']==4
    assert inference.config(owner).input.quality.saturation is None
    assert inference.config(owner).input.foreground.mode=='none'
    assert not inference.probe_result(owner)['current']
    previous, target = inference.read(owner), inference.base.confirmation(owner)
    blocked = apply(4,foreground={'mode':'brightness_edges','threshold':.11})
    assert blocked['ready'] and blocked['revision']==4 and '探查建议已变化' in blocked['todo']
    assert inference.read(owner)==previous and inference.base.confirmation(owner)==target
    action(application,owner,'inference_probe', action='probe', revision=inference.read(owner)['revision'])
    assert inference.probe_result(owner)['current']
    reopened = apply(4,foreground={'mode':'brightness_edges','threshold':.11})
    assert reopened['ready'] and reopened['revision']==5 and inference.config(owner).input.foreground.threshold==.11
    assert inference.read(owner)['run_id'] is None
    confirm_current(application, owner, 'inference')
    run = inference.read(owner)['run_id']
    assert run and wait(inference.service,model,run)['status']=='succeeded'


@pytest.mark.parametrize("explicit", [False, True])
def test_capped_roi_only_materializes_selected_spectra(tmp_path, monkeypatch, explicit):
    from spectrumagent.experiments import inputs
    waves = np.arange(1100, 1145, 5, dtype=float)
    members = []
    for i in range(3):
        hdr = tmp_path/f'object{i}.hdr'
        envi_scene(hdr, waves)
        roi = hdr.with_suffix('.json')
        roi.write_text(json.dumps({'imageWidth':40,'imageHeight':64,'shapes':[
            {'label':'PE','shape_type':'rectangle','points':[[0,0],[18,63]]},
            {'label':'PP','shape_type':'rectangle','points':[[20,0],[39,63]]}]}),encoding='utf8')
        member = dict(header_path=str(hdr), roi_path=str(roi), sample_id=f'obj{i}', batch='A')
        if explicit:
            centers = hdr.with_suffix('.csv')
            centers.write_text('row,col\n'+''.join(f'{r},{c}\n' for r in range(62,0,-1) for c in [35,5]),encoding='utf8')
            member.update(centers_path=str(centers))
        members.append(member)
    spec = ImageInput(kind='roi_images', members=members, neighborhood=3, wavelength_unit='nm',
                      mapping_window_nm=5., nearest_tolerance_nm=0., sampling_seed=42,
                      quality=dict(min_mean=0.,min_std=0.,max_zero_fraction=1.,saturation=None))
    classes = {1:'PE',2:'PP'}
    with pytest.raises(DataError, match='同一图片'):
        load_input(spec, waves, classes)
    for i, member in enumerate(members):
        path = Path(member['roi_path'])
        data = json.loads(path.read_bytes())
        for shape in data['shapes']:
            shape['label'] = 'PE' if i % 2 == 0 else 'PP'
        path.write_text(json.dumps(data), encoding='utf8')
    full = load_input(spec, waves, classes)
    rng = np.random.default_rng(42)
    chosen = sorted(np.concatenate([rng.choice(np.flatnonzero(full.y == k), 23, replace=False) for k in classes]))
    calls = []
    original = inputs._center_spectrum
    def count(*args):
        calls.append(1)
        return original(*args)
    monkeypatch.setattr(inputs, '_center_spectrum', count)
    capped = load_input(spec.model_copy(update={'max_per_class':23}), waves, classes)
    assert len(calls) == 46 < len(full.y)
    np.testing.assert_array_equal(capped.X, full.X[chosen])
    np.testing.assert_array_equal(capped.y, full.y[chosen])
    assert capped.origins == [full.origins[i] for i in chosen]
    assert capped.excluded == full.excluded and capped.sources == full.sources


def test_roi_sampling_cap_and_split_preview_exclusions(tmp_path,workspace):
    hdr = tmp_path/'uneven.hdr'
    waves = np.arange(1100,1145,5,dtype=float)
    envi_scene(hdr,waves)
    roi = tmp_path/'uneven.json'
    roi.write_text(json.dumps({'imageWidth':40,'imageHeight':64,'shapes':[
        {'label':'PE','shape_type':'rectangle','points':[[1,3],[18,58]]},
        {'label':'PP','shape_type':'rectangle','points':[[21,6],[24,14]]}]}),encoding='utf8')
    common = dict(kind='roi_images',members=[dict(header_path=str(hdr),roi_path=str(roi),sample_id='object1')],
                  neighborhood=1,wavelength_unit='nm',mapping_window_nm=5.,nearest_tolerance_nm=0.,
                  quality=dict(min_mean=0.,min_std=0.,max_zero_fraction=1.,saturation=None))
    with pytest.raises(DataError, match='同一图片'):
        load_input(ImageInput(**common),waves,{1:'PE',2:'PP'})
    def single_class_pair(first_header, first_roi, offset, prefix):
        members = []
        data = json.loads(first_roi.read_bytes())
        for index, shape in enumerate(data['shapes']):
            header = tmp_path/f'{prefix}{index}.hdr'
            envi_scene(header, waves)
            binary = header.with_suffix('.img')
            binary.write_bytes((np.fromfile(first_header.with_suffix('.img'),dtype='<u2')+index+offset).tobytes())
            label = header.with_suffix('.json')
            label.write_text(json.dumps(dict(data, shapes=[shape])), encoding='utf8')
            members.append(dict(header_path=str(header), roi_path=str(label), sample_id=header.stem))
        return members
    common['members'] = single_class_pair(hdr, roi, 0, 'train')
    first = load_input(ImageInput(**common,max_per_class=15,sampling_seed=9),waves,{1:'PE',2:'PP'})
    second = load_input(ImageInput(**common,max_per_class=15,sampling_seed=9),waves,{1:'PE',2:'PP'})
    full = load_input(ImageInput(**common),waves,{1:'PE',2:'PP'})
    assert first.origins==second.origins and len(first.y)==30 and len(full.y)>len(first.y)
    assert first.sampling['class_counts']['1']['eligible']>first.sampling['class_counts']['2']['eligible']
    test_hdr = tmp_path/'holdout.hdr'
    test_roi = tmp_path/'holdout.json'
    envi_scene(test_hdr,waves)
    shifted = np.fromfile(test_hdr.with_suffix('.img'),dtype='<u2')+13
    test_hdr.with_suffix('.img').write_bytes(shifted.tobytes())
    test_roi.write_bytes(roi.read_bytes())
    service = ExperimentService(workspace)
    result = service.run(ExperimentConfig(name='only cap train',wavelengths_nm=waves.tolist(),classes={1:'PE',2:'PP'},
        train={**common,'max_per_class':15,'sampling_seed':9},
        test={**common,'members':single_class_pair(test_hdr, test_roi, 0, 'test')},
        preprocessing=[],model=dict(n_components=1,scale=False,max_iter=1000),test_usage='independent_test'))
    archive = service.folder(result['experiment_id'])
    assert result['config']['training_sampling']==first.sampling
    assert result['metrics']['test']['n']==len(full.y)
    assert len(json.loads((archive/'train_origins.json').read_bytes())['origins'])==30
    assert '训练类别抽样上限 15' in (archive/'report.html').read_text('utf8')
    _, mapping = demo_data(tmp_path/'split')
    images = list((mapping.parent/'原图').iterdir())
    annotations = next(path for path in mapping.parent.iterdir() if path.is_dir() and path.name!='原图')
    rows,_,excluded = scan({'原图':[str(images[0].parent)],'标注':[str(annotations)],'分组表':[str(mapping)]},
                           {'prefixes':['PE-1-']})
    assert rows and len(excluded)==2 and all(item['reason']=='前缀 PE-1-' for item in excluded)


def test_exclusion_matches_scanned_subfolders_and_ignores_ancestors(tmp_path):
    root = tmp_path/'黑色测试工作区'
    excluded = root/'103061黑色PP餐盒'/'001.hdr'
    included = root/'pe'/'001.hdr'
    labels = tmp_path/'标注'
    labels.mkdir()
    for path in (excluded,included):
        path.parent.mkdir(parents=True)
        envi_scene(path,np.arange(1100,1145,5))
        record = dict(source_hdr=str(path),imageWidth=40,imageHeight=64,
                      shapes=[dict(label='PE',shape_type='rectangle',points=[[0,0],[3,3]])])
        (labels/(path.parent.name+'.json')).write_text(json.dumps(record),encoding='utf8')
    rules = ExclusionRules(codes={'103061':'黑色PP餐盒'},name_fragments=['黑色'])
    assert rules.reason(excluded,root)=='关键词 黑色、编码 103061（黑色PP餐盒）'
    assert not rules.reason(included,root) and not rules.reason(excluded)
    report = inventory({'待划分原图':[root],'待划分标注':[labels]},roles=('待划分',),exclusions=rules)
    assert not report['issues'] and [row['hdr'] for row in report['pairs']]==[str(included)]
    assert report['excluded'][0]['relative_file']=='103061黑色PP餐盒/001.hdr'
    spec = SimpleNamespace(kind='envi',paths=[str(root)],exclusions=rules)
    files,removed = filtered_files(spec)
    assert files==[included] and removed[0]['file']=='103061黑色PP餐盒/001.hdr'
    spec.paths = [str(excluded)]
    assert filtered_files(spec)==([excluded],[])


def test_multiple_sg_windows_are_default_and_selectable():
    waves = np.arange(1100.,1205.,5.)
    def windows(options):
        return {step['window'] for item in options['preparations'] for step in item['steps'] if step['op']=='savgol'}
    default = study.options('寻优，潜变量 2-16',waves,[])
    assert windows(default)=={9,15} and len(default['preparations'])==15
    chosen = study.options('SG窗口：5、11；预处理候选：SG1；归一化候选：SNV',waves,[])
    assert windows(chosen)=={5,11} and len({item['name'] for item in chosen['preparations']})==2
    assert windows(study.options('SG窗口：9、15\n调整寻优，SG窗口：7',waves,[]))=={7}
    with pytest.raises(ValueError,match='奇数'):
        study.options('SG窗口：9、14',waves,[])


def test_upper_bound_hint_and_progress_write_throttle(application,tmp_path,monkeypatch):
    base,owner,_,_ = grouped_draft(application,tmp_path)
    manager = base.study
    tick = 0.
    writes = []
    real_write = study.write_json
    monkeypatch.setattr(study,'monotonic',lambda:tick)
    def observe(path,payload):
        if path.name=='status.json':
            writes.append((payload['phase'],payload['status'],payload.get('fold')))
        return real_write(path,payload)
    monkeypatch.setattr(study,'write_json',observe)
    def fixed_results(config,data,folds,opts,progress,groups=None):
        assert groups is not None
        nonlocal tick
        for fold,elapsed in enumerate((0.,.24,.25,.49,.50),1):
            tick = elapsed
            progress(candidate=1,total=2,component=2,fold=fold,folds=5)
        return {'best':1,'recommended':1,'component_upper_reached':True,'candidates':[]}
    monkeypatch.setattr(study,'evaluate',fixed_results)
    chat(application, owner, '寻优，潜变量 1-2',
         tool('experiments.study_prepare', {'components_min':1, 'components_max':2}))
    submitted = confirm_current(application, owner, 'study')
    identifier = next(payload['result_summary']['study_id'] for kind,payload in submitted if kind=='step')
    assert until(manager,owner,identifier)['status']=='succeeded'
    assert writes==[('checking','queued',None),('preparing','running',None),('evaluating','running',None),
                    ('evaluating','running',3),('evaluating','running',5),('reporting','succeeded',5)]
    from spectrumagent.agent.llm import ChatResult
    def read_hint(messages):
        summary = json.loads(messages[-1]['content'])
        return ChatResult(content=summary['component_hint'], finish_reason='stop')
    reply = chat(application,owner,'查看寻优结果',tool('experiments.study_result', {}), read_hint)
    assert study.UPPER_BOUND_HINT in reply[-1][1]['content']


def test_only_best_at_expandable_upper_bound_sets_flag(tmp_path,monkeypatch):
    body,_ = patch_for(tmp_path)
    config = ExperimentConfig.model_validate(body)
    y = np.tile([1,2],4)
    X = np.column_stack((y,np.arange(len(y)),np.zeros((len(y),7))))
    data = SimpleNamespace(X=X,y=y)
    folds = [(np.arange(4),np.arange(4,8)),(np.arange(4,8),np.arange(4))]
    class Estimator:
        def __init__(self,n_components,**_):
            self.components=n_components
        def fit(self,*_):
            return self
        def predict(self,X):
            success = (X[:,0]==2) if self.components>1 else np.zeros(len(X),bool)
            return np.column_stack((~success,success))
    from sklearn import cross_decomposition
    monkeypatch.setattr(cross_decomposition,'PLSRegression',Estimator)
    opts = {'components':[1,2],'preparations':[{'name':'原谱','steps':[]}]}
    assert study.evaluate(config,data,folds,opts,lambda **_:None)['component_upper_reached']
    opts['components'] = [1,2,3]
    assert not study.evaluate(config,data,folds,opts,lambda **_:None)['component_upper_reached']


@pytest.mark.parametrize('text,expected',[
    ('把实验方案改为 1120-1675nm',('1120','1675')),
    ('波段裁到 1120 至 1675 纳米',('1120','1675')),
    ('设为：1120.5–1675 nm',('1120.5','1675')),
    ('范围改为 1120nm-1675nm',('1120','1675')),
    ('范围改为 1120nm-1675',('1120','1675')),
    ('波段裁到 1120-1675',None),
    ('设为 1120-1675 nm，再改步长为 5 nm',None),
])
def test_wavelength_crop_requires_a_single_range_with_units(text,expected):
    from spectrumagent.experiments.wavelength_proposal import CROP
    match = CROP.fullmatch(text)
    assert (match.groups() if match else None)==expected


def test_paired_preview_through_image_study_and_formal_training(application,tmp_path,monkeypatch):
    base = application.state.agent_tools.experiment_dialogue
    owner = AgentStore(base.database).create_session()['id']
    roots = {}
    for role, count in (('训练',4),('测试',2)):
        for kind in ('原图','标注'):
            roots[role+kind] = tmp_path/(role+kind)
            roots[role+kind].mkdir()
        for i in range(count):
            hdr = roots[role+'原图']/f'image{i}.hdr'
            axis = [1100,1104.18,1108.37,1112.55,1116.73,1120.92]
            if role=='测试':
                axis = [v+0.2 for v in axis]
            hdr.write_text('ENVI\nsamples=8\nlines=8\nbands=6\ninterleave=bip\ndata type=12\nbyte order=0\n'
                           'wavelength units=nm\nwavelength={'+','.join(map(str,axis))+'}\n')
            rng = np.random.default_rng(i+(10 if role=='测试' else 0))
            pixels = rng.integers(10,20,(8,8,6),dtype=np.uint16)
            pixels[:,:,i%2] += 100
            pixels.tofile(hdr.with_suffix('.img'))
            annotation = dict(imagePath=hdr.stem+'.png',imageWidth=8,imageHeight=8,shapes=[
                dict(shape_type='rectangle',label=('PE','EPS')[i%2],points=[[0,0],[8,8]])])
            if i:
                annotation['source_hdr'] = str(hdr)
            (roots[role+'标注']/(hdr.stem+'.json')).write_text(json.dumps(annotation),'utf8')
    def answer(text, *replies):
        event = chat(application,owner,text, *replies)[-1][1]
        return event.get('content') or event['question']
    from spectrumagent.experiments.pairing import TRAIN_COMMAND
    from spectrumagent.experiments.group_split import manifest_path
    msg = '配对预览；'+'；'.join(f'{k}：“{path}”' for k,path in roots.items())
    assert TRAIN_COMMAND in answer(msg)
    review_events = chat(application,owner,TRAIN_COMMAND)
    review = review_events[-1][1]['question']
    card = next(event['result_summary'] for kind,event in review_events if kind=='step')
    detail = card['draft_split_detail']
    assert detail['strategy'] == '外部显式配对'
    assert detail['train_class_counts'] == {'PE':2, 'EPS':2} and detail['test_class_counts'] == {'PE':1, 'EPS':1}
    assert '[训练]' in card['draft_images'] and '[测试]' in card['draft_images']
    assert str(tmp_path) not in str(detail)
    proposal = json.loads(card['wavelength_details'])
    assert '1105–1120 nm' in card['wavelength_label']
    assert proposal['overlap_start'] == pytest.approx(1100.2)
    assert proposal['step'] == proposal['window'] == proposal['tolerance'] == 5.
    assert proposal['bands'] == 4 and str(tmp_path) not in card['wavelength_details']
    assert '非严格等步长' in review and '共同目标' in review and 'image0.hdr' not in review
    record = base._read(owner)
    path = manifest_path(base.service.paths.exports,record['document']['split_id'])
    manifest = json.loads(path.read_text('utf8'))
    assert manifest['one_image_one_sample'] is False and all(r['img_sha256'] for r in manifest['rows'])
    assert not record['document']['train'].get('members')
    with monkeypatch.context() as m:
        m.setattr(study,'load_input',lambda *a,**kw: pytest.fail('preflight extracted spectra'))
        preview_events = chat(application, owner, '帮我寻优', tool('experiments.study_prepare', {}))
        preview_card = next(data['result_summary'] for kind,data in preview_events
                            if kind=='step' and data['tool']=='experiments.study_preview')
        assert preview_card['study_confirm']=='确认探索性寻优'
        assert '2 折' in preview_card['study_overview'] and 'EPS' in preview_card['study_fold_note']
        assert preview_card['study_sampling']=='采样步长 3 像元 · 每类上限 不限'
        for command, fields in [('整寻优，步长1，每类上限1200', dict(sampling_stride=1,max_per_class=1200)),
                                ('改寻优，折数 2', dict(folds=2)), ('调整寻优，未识别参数 9',dict(unknown=9))]:
            invalid = tool('experiments.study_prepare', dict(edit=True, **fields))
            from test_single_loop_agent import say
            feedback = chat(application, owner, command, invalid, invalid, say('参数不合法。'))
            if 'folds' not in fields:
                assert feedback[-1][0] == 'done' and sum(k=='step' and p['status']=='rejected'
                                                         for k,p in feedback) == 2, feedback
            assert base.confirmation(owner)[2] == preview_card['study_preview_id']
            assert not base.study.latest(owner) and not base.tasks.latest(owner)
            if 'folds' in fields:
                assert '未重发寻优方案' in feedback[-1][1]['question']
                assert [p['tool'] for kind,p in feedback if kind=='step'][-1] == 'experiments.study_preview_retained'
            else:
                assert not any(k=='step' and p['tool']=='experiments.study_preview' for k,p in feedback)
        revised = chat(application, owner, '整寻优，潜变量 1-2',
                       tool('experiments.study_prepare', {'edit': True, 'components_min': 1, 'components_max': 2}))
        revised_card = next(data['result_summary'] for kind,data in revised if kind=='step')
        assert revised_card['study_sampling']==preview_card['study_sampling']
        assert '潜变量 1 至 2' in revised[-1][1]['question']
        failure = answer('寻优，折数 3', tool('experiments.study_prepare', {'folds': 3}))
        assert '改为 2' in failure and 'EPS 2 组' in failure and '非严格等步长' in failure
        assert base.confirmation(owner)[2]==revised_card['study_preview_id']
        assert revised_card['study_preview_id']!=preview_card['study_preview_id']
        ready = answer('寻优，折数 2', tool('experiments.study_prepare', {'folds': 2}))
        assert '确认探索性寻优' in ready and '按原图分组' in ready
        from test_single_loop_agent import say
        token = base.confirmation(owner, 'study')
        answer('确认寻优', say('请点击确认探索性寻优。'))
        stale = action(application, owner, 'study_confirm', study_preview_id=revised_card['study_preview_id'])
        assert not any(k == 'step' and d['tool'] == 'experiments.study' for k, d in stale)
        assert token and base.study.latest(owner) is None and base.confirmation(owner, 'study')==token
    revision = record['revision']
    with monkeypatch.context() as m:
        m.setattr(inputs,'sha256',lambda *args,**kwargs: pytest.fail('cached review rehashed a source'))
        adopted = chat(application,owner,f'采用波长建议 {revision}')
    assert any(kind=='step' for kind,_ in adopted), adopted
    summary = next(event['result_summary'] for kind,event in adopted if kind=='step')
    assert summary['draft_ready'] is True and summary['study_folds'] == 2
    assert '或直接确认当前训练方案' in summary['draft_todo']
    assert '须明确测试集' not in summary['draft_todo']
    assert summary['study_label'] == '2 折 · 按原图分组 · 含 SG1/SG2'
    record = base._read(owner)
    assert record['document']['axis'] == dict(kind='grid', start_nm=1105.,stop_nm=1120.,step_nm=5.)
    assert '已过期' in answer(f'采用波长建议 {revision}')
    preview = action(application, owner, 'study_auto_start', revision=record['revision'], folds=2)
    assert '确认探索性寻优' in preview[-1][1]['question']
    assert base.study.latest(owner) is None
    def crop_patch(session, start):
        return tool('experiments.draft_update', dict(expected_revision=base._read(session)['revision'],
                    axis=dict(kind='crop',start_nm=start,stop_nm=1115.)))
    assert chat(application, owner, '把实验方案改为 1105–1115 nm', crop_patch(owner,1105.))[-1][0] == 'done'
    assert base.confirmation(owner, 'experiment')
    record = base._read(owner)
    assert base._config(record).wavelengths_nm == [1105.,1110.,1115.]
    from backend.database import connect_database
    cropped_owner = AgentStore(base.database).create_session()['id']
    with connect_database(base.database) as db:
        db.execute('INSERT INTO experiment_pairing(session_id,report_json) '
                   'SELECT ?,report_json FROM experiment_pairing WHERE session_id=?', (cropped_owner,owner))
    chat(application,cropped_owner,TRAIN_COMMAND)
    before_crop = base._read(cropped_owner)
    rejected_crop = chat(application,cropped_owner,'改为 1099–1115 nm',crop_patch(cropped_owner,1099.), say('请核对范围。'))
    assert base._read(cropped_owner) == before_crop
    assert '共同范围' in str(rejected_crop[:-1]) and rejected_crop[-1][0]=='done'
    assert 'step_nm' not in str(rejected_crop[:-1])
    saved_native = base._read(cropped_owner)
    sg = tool('experiments.draft_update', {
        'expected_revision': saved_native['revision'],
        'unapplied_requests': [{'topic':'savgol', 'requested':'加一阶 SG 导数', 'reason':'原生波长轴非等距'}],
    })
    edited = list(session_for(application,cropped_owner,ScriptedModel(sg)).message(content='添加一阶 SG 导数'))
    note = next(payload['result_summary']['draft_unapplied'] for kind,payload in edited
                if kind=='step' and payload['tool']=='experiments.draft_presentation')
    assert all(value in note for value in ('一阶 SG', '等间距目标波长网格', '映射窗口', '最近波长容差'))
    assert edited[-1][0] == 'done'
    assert base._read(cropped_owner)['document'] == saved_native['document']
    view = base.update(cropped_owner, DraftUpdate(expected_revision=saved_native['revision'],
        preprocessing_edits=[{'action':'append', 'step':{'op':op}} for op in ('l2','savgol')]))
    assert [step['op'] for step in base._read(cropped_owner)['document']['preprocessing']] == ['l2']
    assert 'SG 步骤未应用' in view['unapplied_notes'] and '其余合法预处理步骤' in view['unapplied_notes']
    saved_native = base._read(cropped_owner)
    base.update(cropped_owner, DraftUpdate(expected_revision=saved_native['revision'],
                train={'kind':'roi_images','mapping_window_nm':3.,'nearest_tolerance_nm':2.}))
    record_with_mapping = base._read(cropped_owner)
    action(application,cropped_owner,'experiment_resume')
    from spectrumagent.experiments import wavelength_proposal

    real_recommend = wavelength_proposal.recommend
    def recommend_with_concurrent_write(*args, **kwargs):
        # A second connection can save while the first request checks the HDRs.
        if base._read(cropped_owner)['revision'] == record_with_mapping['revision']:
            base.update(cropped_owner, DraftUpdate(expected_revision=record_with_mapping['revision'], name='并发保存'))
        return real_recommend(*args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(wavelength_proposal, 'recommend', recommend_with_concurrent_write)
        with pytest.raises(DataError) as conflict:
            base.update(cropped_owner, DraftUpdate(expected_revision=record_with_mapping['revision'],
                        axis={'kind':'crop','start_nm':1105.,'stop_nm':1115.}))
        assert conflict.value.code == 'EXPERIMENT_DRAFT_CONFLICT'
    updated = base._read(cropped_owner)
    assert updated['document']['name'] == '并发保存'
    assert updated['document']['axis']['kind'] == 'saved_native'
    action(application,cropped_owner,'experiment_resume')
    crop = chat(application,cropped_owner,'范围改为 1105nm-1115nm',crop_patch(cropped_owner,1105.))
    assert crop[-1][0] == 'done' and base.confirmation(cropped_owner, 'experiment')
    config = base._config(base._read(cropped_owner))
    assert config.wavelengths_nm == [1105.,1110.,1115.]
    assert config.train.mapping_window_nm == config.test.mapping_window_nm == 3.
    assert config.train.nearest_tolerance_nm == config.test.nearest_tolerance_nm == 2.
    edited_owner = AgentStore(base.database).create_session()['id']
    with connect_database(base.database) as db:
        db.execute('INSERT INTO experiment_pairing(session_id,report_json) '
                   'SELECT ?,report_json FROM experiment_pairing WHERE session_id=?', (edited_owner, owner))
    chat(application,edited_owner,TRAIN_COMMAND)
    initial = base._read(edited_owner)
    assert initial['document']['axis']['kind'] == 'saved_native'
    revision = initial['revision']
    update = tool('experiments.draft_update', {
        'expected_revision': revision, 'axis': {'kind':'crop','start_nm':1105.,'stop_nm':1115.},
        'train': {'kind':'roi_images','sampling_stride':1,'max_per_class':1200},
    })
    edited = list(session_for(application,edited_owner,ScriptedModel(update)).message(
        content='改为采样步长1，每类上限1200，范围改为1105-1115nm'))
    assert edited[-1][0] == 'done' and base.confirmation(edited_owner, 'experiment')
    cropped = base._read(edited_owner)
    assert cropped['revision'] == revision + 1
    assert cropped['document']['train']['max_per_class'] == 1200
    assert cropped['document']['train']['sampling_stride'] == cropped['document']['test']['sampling_stride'] == 1
    assert base._config(cropped).wavelengths_nm == [1105.,1110.,1115.]
    update = tool('experiments.draft_update', {
        'expected_revision': cropped['revision'], 'axis': {'kind':'crop','start_nm':1110.,'stop_nm':1115.},
        'train': {'kind':'roi_images','mapping_window_nm':4.,'nearest_tolerance_nm':3.},
    })
    edited = list(session_for(application,edited_owner,ScriptedModel(update)).message(
        content='映射窗口 4 nm，最近波长容差 3 nm，范围改为1110nm-1115nm'))
    assert edited[-1][0] == 'done' and base.confirmation(edited_owner, 'experiment')
    config = base._config(base._read(edited_owner))
    assert config.wavelengths_nm == [1110.,1115.]
    assert config.train.mapping_window_nm == config.test.mapping_window_nm == 4.
    assert config.train.nearest_tolerance_nm == config.test.nearest_tolerance_nm == 3.
    extraction = dict(kind='roi_images',mapping_window_nm=5.,nearest_tolerance_nm=3.)
    grid_update = dict(expected_revision=record['revision'],axis=dict(kind='grid',start_nm=1101.,stop_nm=1117.,step_nm=4.),
                       train=extraction, test={**extraction, 'wavelength_unit':'nm'})
    conflicting_update = {**grid_update, 'test':{**grid_update['test'], 'nearest_tolerance_nm':2.}}
    with pytest.raises(DataError) as conflict:
        base.update(owner,DraftUpdate.model_validate(conflicting_update))
    assert conflict.value.code == 'SPLIT_EXTRACTION_CONFLICT'
    assert base._read(owner)['revision'] == record['revision']
    model = ScriptedModel(tool('experiments.draft_update', grid_update))
    with monkeypatch.context() as m:
        m.setattr(inputs,'sha256',lambda *args,**kwargs: pytest.fail('review rehashed a source'))
        edited = list(session_for(application,owner,model).message(content='把目标波长改为 1101 到 1117 nm，间隔 4 nm，映射窗口 5 nm，最近容差 3 nm'))
        assert edited[-1][0] == 'done' and base.confirmation(owner, 'experiment') and model.requests
    config = base._config(base._read(owner))
    assert config.train.mapping_window_nm == config.test.mapping_window_nm == 5.
    assert config.train.wavelength_unit == config.test.wavelength_unit == 'nm'
    edited_sampling = base.update(owner,DraftUpdate(expected_revision=base._read(owner)['revision'],
                                                    train={'kind':'roi_images','sampling_stride':1,'max_per_class':1200}))
    changes = base.draft_presentation(owner,edited_sampling)['draft_changes']
    assert '训练采样步长 · 3 → 1' in changes and '每类上限 · 不限 → 1200' in changes
    limited = chat(application, owner, '寻优，折数 2，SG窗口：3；潜变量 1-1',
                   tool('experiments.study_prepare', {'folds': 2, 'sg_windows': [3], 'components_min': 1, 'components_max': 1}))
    limited_card = next(data['result_summary'] for kind, data in limited
                        if kind == 'step' and data['tool'] == 'experiments.study_preview')
    assert limited_card['study_sampling']=='空间邻域：3×3 · 每类上限 1200 · 抽样种子 42'
    proposal = limited[-1][1]['question']
    assert 'SG1' in proposal and 'SG2' in proposal and '确认探索性寻优' in proposal
    confirm_current(application, owner, 'study')
    sid = base.study.latest(owner)['study_id']
    assert until(base.study,owner,sid)['status']=='succeeded'
    assert base.study.result(owner,sid)['grouping']=='image'
    with np.load(base.study.folder(sid)/'training_cache.npz') as cache:
        for group in np.unique(cache['groups']):
            assert len(set(cache['fold_assignment'][cache['groups']==group]))==1
    hashes = []
    def track_hash(file, check=None):
        hashes.append(str(file))
        return real_hash(file, check)
    real_hash = inputs.sha256
    with monkeypatch.context() as m:
        m.setattr(inputs,'sha256',track_hash)
        candidate = base.study.result(owner,sid)['recommended']
        answer('采用推荐方案新建正式训练', tool('experiments.study_adopt', dict(study_id=sid, candidate_id=candidate)))
        assert base.view(owner)['can_run'] and base.confirmation(owner)[0] == 'experiment'
    assert sorted(hashes) == sorted(row[key] for row in manifest['rows'] if row['split']=='训练'
                                   for key in ('hdr','img','annotation'))
    confirm_current(application, owner)
    task = wait_task(base.tasks,owner,base.tasks.latest(owner))
    assert task['status']=='succeeded', task
    result = base.service.get(task['experiment_id'])
    assert result['split_checks']['physical_sample_independence']=='unknown'
    assert (base.service.folder(task['experiment_id'])/'split_plan.json').read_bytes()==path.read_bytes()
    button = action(application,owner,'study_from_archive',experiment_id=task['experiment_id'])
    card = next(data['result_summary'] for kind,data in button if kind=='step' and data['tool']=='experiments.study_preview')
    assert '2 折' in card['study_overview'] and card['study_confirm']=='确认探索性寻优'
    # Keep size and mtime fixed: only the execution-time byte hash catches this.
    img = Path(manifest['rows'][0]['img'])
    original = img.stat()
    with img.open('r+b') as stream:
        byte = stream.read(1)
        stream.seek(0)
        stream.write(bytes([byte[0] ^ 1]))
    os.utime(img, ns=(original.st_atime_ns, original.st_mtime_ns))
    sources, _ = base.review_sources(config)
    with pytest.raises(DataError) as changed:
        base.service.run(config, expected_sources=sources)
    assert changed.value.code == 'EXPERIMENT_INPUT_CHANGED'
    assert 'IMG 内容与配对清单不一致' in changed.value.payload.detail



@pytest.mark.parametrize('model', [
    dict(kind='rf', n_estimators=13),
    dict(kind='svm', kernel='linear', C=3.0),
])
def test_study_inherits_archived_classifier_when_no_model_is_requested(application, tmp_path, model):
    base = application.state.agent_tools.experiment_dialogue
    owner = AgentStore(base.database).create_session()['id']
    config = config_for(tmp_path)
    config['model'] = model
    archived = base.service.run(ExperimentConfig.model_validate(config))
    folder = base.service.folder(archived['experiment_id'])
    before = (folder/'config.json').read_bytes()
    spec = dict(archive_id=archived['experiment_id'], folds=2, profiles=['raw'], normalizations=['none'])
    reply, _ = base.study.prepare_structured(owner,str(uuid4()),spec,structured=True)
    with connect_database(base.database) as db:
        draft = base.study._active_preview(owner, db)
    assert draft['options']['model_kinds'] == [model['kind']]
    assert any(all(candidate.get(key)==value for key,value in model.items())
               for candidate in draft['options']['other_models'])
    assert 'PLS-DA 潜变量' not in reply
    explicit, _ = base.study.prepare_structured(owner,str(uuid4()),
        {**spec, 'components_min':1, 'components_max':1},structured=True)
    assert 'PLS-DA 潜变量 1 至 1' in explicit
    assert (folder/'config.json').read_bytes() == before



@pytest.mark.parametrize('roi_kind', ['json', 'npz'])
def test_local_nonoverlapping_tiles_and_draft_defaults(application, tmp_path, roi_kind):
    base = application.state.agent_tools.experiment_dialogue
    owner = AgentStore(base.database).create_session()['id']
    header = tmp_path/'local.hdr'
    waves = np.arange(1100,1145,5,dtype=float)
    envi_scene(header,waves)
    roi = tmp_path/f'local.{roi_kind}'
    if roi_kind == 'json':
        roi.write_text(json.dumps({'imageWidth':40,'imageHeight':64,'shapes':[
            {'label':'PE','shape_type':'rectangle','points':[[1,1],[3,3]]},
            {'label':'PP','shape_type':'rectangle','points':[[10,8],[15,13]]}]}),encoding='utf8')
    else:
        regions = np.zeros((64,40), dtype=np.int64)
        regions[1:4,1:4] = 1000000000
        regions[8:14,10:16] = 5000000000
        labels = (regions == 1000000000) + 2 * (regions == 5000000000)
        np.savez(roi,region_map=regions,label_map=labels)
    base.capture(owner, f'原图 "{header}" 标注 "{roi}"')
    patch = dict(expected_revision=0, train=dict(kind='roi_images', neighborhood=3,
        members=[dict(header_ref='S1',roi_ref='S2',sample_id='sample1')],
        wavelength_unit='nm',mapping_window_nm=5.,nearest_tolerance_nm=0.,
        quality=dict(min_mean=0.,min_std=0.,max_zero_fraction=1.,saturation=None)))
    view = base.update(owner,DraftUpdate.model_validate(patch))
    record = base._read(owner)
    draft = record['document']['train']
    assert draft['non_overlapping'] and draft['sampling_stride'] == 1
    assert '3×3（各标注区域内互不重叠，能取尽取）' in view['plan'] and '采样步长' not in view['plan']

    spec = ImageInput.model_validate({**{k:v for k,v in draft.items() if k!='members'},
        'members':[dict(header_path=str(header),roi_path=str(roi),sample_id='sample1')]})
    assert '互不重叠' in study.sampling_text(spec)
    with pytest.raises(DataError, match='同一图片'):
        load_input(spec,waves,{1:'PE',2:'PP'})
    members = []
    for i in (0,1):
        hdr = tmp_path/f'local{i}.hdr'
        envi_scene(hdr,waves)
        single = hdr.with_suffix('.'+roi_kind)
        if roi_kind == 'json':
            data = json.loads(roi.read_bytes())
            single.write_text(json.dumps(dict(data,shapes=[data['shapes'][i]])), encoding='utf8')
        else:
            np.savez(single, region_map=np.where(labels==i+1, regions, 0), label_map=np.where(labels==i+1, labels, 0))
        members.append(dict(header_path=str(hdr), roi_path=str(single), sample_id=hdr.stem))
    spec = ImageInput.model_validate({**spec.model_dump(), 'members':members})
    samples = load_input(spec,waves,{1:'PE',2:'PP'})
    centers = [(row['row'], row['col']) for row in samples.origins]
    assert centers == [(2,2),(9,11),(9,14),(12,11),(12,14)] and samples.y.tolist() == [1,2,2,2,2]
    covered = set()
    for r,c in centers:
        pixels = {(r+dr,c+dc) for dr in (-1,0,1) for dc in (-1,0,1)}
        assert not (covered & pixels)
        covered.update(pixels)

    from pydantic import ValidationError
    with pytest.raises(ValidationError, match='无重叠'):
        ImageInput.model_validate({**spec.model_dump(), 'sampling_stride':2})
    with pytest.raises(ValidationError, match='无重叠'):
        ImageInput.model_validate({**spec.model_dump(), 'members':[
            {**spec.members[0].model_dump(), 'centers_path':'preserved-centers.csv'}]})
    base.update(owner,DraftUpdate(expected_revision=record['revision'],train=dict(kind='roi_images',neighborhood=1)))
    current = base._read(owner)['document']['train']
    assert current['non_overlapping'] is False and current['sampling_stride'] == 1
    assert '单像元取谱' in base.view(owner)['plan']


def _study_process(root, stage):
    from backend.paths import AppPaths
    root = Path(root)
    app = create_app(AppPaths(root/'app'), EngineIdentity())
    assert app.state.agent_sessions.exclusive_startup
    receipt = root/'study.json'
    if stage == 'start':
        from spectrumagent.projects import Projects
        Projects(app.state.agent_tools.experiment_dialogue.database).create('重启测试')
        base, owner, *_ = grouped_draft(app, root)
        entered = Event()

        def suspend(*args, **kwargs):
            entered.set()
            Event().wait(60)
            raise AssertionError('test worker was not interrupted')

        SpectralPipeline.fit_transform = suspend
        chat(app, owner, '做一次两折比较', tool('experiments.study_prepare',
             dict(folds=2, profiles=['raw'], normalizations=['none'], components_min=1, components_max=1)))
        events = confirm_current(app, owner, 'study')
        identifier = next(v['result_summary']['study_id'] for k,v in events if k=='step')
        assert entered.wait(15) and base.study.status(owner, identifier)['status']=='running'
        receipt.write_text(json.dumps([owner, identifier, base._read(owner)['revision']]))
        os._exit(0)  # terminate this isolated test process with a real worker in flight
    owner, identifier, revision = json.loads(receipt.read_text())
    base = app.state.agent_tools.experiment_dialogue
    assert base.study.status(owner, identifier)['status']=='interrupted'
    assert base.study.latest(owner)['study_id']==identifier
    assert base._read(owner)['revision']==revision and not base.tasks.latest(owner)


def test_interrupted_study_on_exclusive_restart(tmp_path):
    import subprocess
    import sys
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, (root/'tests', root/'src-python', root/'backend', root))))
    for stage in ('start', 'reopen'):
        subprocess.run([sys.executable, '-c', 'import sys; from test_experiment_study import _study_process; '
                        '_study_process(*sys.argv[1:])', str(tmp_path), stage],
                       cwd=root, env=env, check=True, timeout=120)
