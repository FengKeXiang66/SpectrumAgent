"""Catalog claims checked against numerical entry points and c15869d artifacts."""
import copy
import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import get_args

import joblib
import numpy as np
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from test_experiments import workspace, config_for
from test_experiment_conversation import application
from test_export_v2 import image, run_for
from test_spectral_tables import tables, imported, source
from backend.database import connect_database
from spectrumagent.data import DataError
from spectrumagent.operator_catalog import (ADAPTERS, CAPABILITIES, IMAGE_KERNELS, EXPERIMENT_KERNELS,
    catalog, describe, identity, parameter_model, editor_operators, ai_operators)
from spectrumagent.operator_conditions import InputFacts
from spectrumagent.preprocess import builtin_registry
from spectrumagent.preprocess.capabilities import capabilities
from spectrumagent.preprocess.registry import OperatorRegistry
from spectrumagent.preprocess.fitted import fit, transform
from spectrumagent.preprocess.export import ReportReplay
from spectrumagent.preprocess.recipes import pipeline_identity
from spectrumagent.exports import metadata
from spectrumagent.experiments.pipeline import SpectralPipeline
from spectrumagent.experiments import schema as experiment
from spectrumagent.api.spectral_tables import Transform

GOLDEN = json.loads((Path(__file__).parent/'fixtures/operator-identities-c15869d.json').read_text('utf-8'))


def facts(**patch):
    return dict(shape_kind='spectra_matrix', stage='reflectance', axis_kind='wavelength',
        axis_values=list(map(float, range(1000,1060,10))), feature_count=6, sample_count=12,
        finite_sample_count=12, has_nan=False, has_inf=False, fit_scope='training_fold', b01_applied=True, **patch)


def changed_facts(**patch):
    return {**facts(), **patch}


def test_registered_kernels_real_models_and_experiment_union_are_exhaustively_described():
    registry = builtin_registry()
    assert {k.op for k in IMAGE_KERNELS} == set(registry.entries)
    # Compare to the actual discriminated union, not a presumed operator count.
    models = get_args(get_args(experiment.Step)[0])
    actual = {get_args(model.model_fields['op'].annotation)[0] for model in models}
    assert actual == {k.op for k in EXPERIMENT_KERNELS}
    for row in catalog():
        adapter = row['adapter'].rsplit('.',1)[0]
        assert row['params_schema'] == parameter_model(adapter,row['op']).model_json_schema()
        assert set(row['capabilities']) == set(CAPABILITIES)
        assert row['identity'] == identity(row['op'],1,row['selector'],adapter=adapter)
        assert row['implementation_version'] == '1'
        if adapter == 'preprocess.image_run':
            entry = registry.resolve(row['op'],1)
            module,name = row['entrypoint'].rsplit('.',1)
            assert entry.impl is getattr(importlib.import_module(module),name)


@pytest.mark.parametrize('record', GOLDEN['identities'], ids=lambda v:v['op']+str(v['method']))
def test_legacy_identities_are_exactly_the_c15869d_values(record):
    assert metadata.operation(record['op'],1,record['method']) == record['identity']


@pytest.mark.parametrize('case', GOLDEN['cases'], ids=lambda c: str([s['op']+str(s['params'].get('method','')) for s in c['pipeline']['steps']]))
def test_baseline_reports_states_axes_fingerprints_and_replay_are_unchanged(case, workspace):
    report = copy.deepcopy(case['report'])
    before = copy.deepcopy(report)
    x = np.asarray(GOLDEN['input'])
    result = builtin_registry().run(x,case['pipeline'],wavelengths=list(range(1000,1060,10)))
    assert result.steps == report['steps']
    assert pipeline_identity(case['pipeline'])[1] == case['pipeline_sha256']
    instance=SimpleNamespace(folder=workspace.root/'exports',ref=lambda name:'exports/golden/'+name)
    processing,_=metadata.processing_report(instance, report)
    assert processing['transform_fingerprint'] == case['transform_fingerprint']
    assert [s['fitted_state_sha256'] for s in processing['steps']] == case['state_sha256']
    assert metadata.axis(result.spectra.shape[1],report['wavelengths'],report) == case['axis']
    np.testing.assert_array_equal(ReportReplay(report).apply(x),np.asarray(case['replay']))
    assert report == before


@pytest.mark.parametrize('version',[True,0,2,'1',1.0])
def test_unregistered_versions_are_never_resolved_to_latest(version):
    row=describe('preprocess.image_run','snv',version=version)
    assert row['implemented'] is False
    assert all(not c['available'] and c['applicable'] is False for c in row['capabilities'].values())
    with pytest.raises(DataError) as error:metadata.operation('snv',version)
    assert error.value.code=='EXPORT_CALIBRATION_MISMATCH'


def test_missing_selector_unknown_adapter_and_unknown_conditions_do_not_claim_success():
    row=describe('preprocess.image_run','standardize')
    assert row['identity'] is None and len(row['identities'])==4
    assert row['capabilities']['execute']['applicable'] is None
    assert 'params.method' in row['capabilities']['execute']['pending']
    for adapter,op in [('missing','snv'),('preprocess.image_run','band_select'),('experiments.pipeline','crop')]:
        row=describe(adapter,op)
        assert row['implemented'] is False
        assert '没有' in row['capabilities']['execute']['reasons'][0]


def test_custom_registry_implementation_cannot_inherit_builtin_identity_claims():
    registry=builtin_registry()
    original=registry.entries['snv'][1]
    registry.entries['snv']={}
    registry.register('snv',1,original.model,lambda x,p: x)
    row=next(r for r in capabilities(registry) if r['op']=='snv')
    assert row['implemented'] and not row['implementation_match'] and row['identity'] is None
    assert not row['capabilities']['execute']['available']


def test_snv_ddof_and_sg_delta_really_differ_by_adapter():
    x=np.asarray(GOLDEN['input'])
    image_result=builtin_registry().run(x,{'steps':[dict(op='snv',version=1,params={})]}).spectra
    ex=SpectralPipeline([experiment.SNV(op='snv')]).fit_transform(x)
    np.testing.assert_allclose(image_result,(x-x.mean(axis=1,keepdims=True))/x.std(axis=1,ddof=0,keepdims=True))
    np.testing.assert_allclose(ex,(x-x.mean(axis=1,keepdims=True))/x.std(axis=1,ddof=1,keepdims=True))
    assert not np.allclose(image_result,ex)
    assert 'ddof=0' in describe('preprocess.image_run','snv')['semantics']['mathematics']
    assert parameter_model('experiments.pipeline','snv').model_fields['ddof'].default==1
    params=dict(window=5,polyorder=2,order=1)
    img=builtin_registry().run(x,{'steps':[dict(op='sg_derivative',version=1,params=params)]}).spectra
    exp=SpectralPipeline([experiment.SG(op='savgol',window=5,polyorder=2,derivative=1,delta_nm=10.)]).fit_transform(x)
    np.testing.assert_allclose(img,exp*10,rtol=1e-12,atol=1e-12)
    assert '尺度差异' in describe('experiments.pipeline', 'snv')['semantics']['mathematics']
    meaning = describe('experiments.pipeline', 'savgol', dict(window=5, polyorder=2, derivative=1, delta_nm=10.))['semantics']['mathematics']
    assert '线性漂移变为常量' in meaning and '二阶导可消除理想线性基线' in meaning
    baseline = np.array([3.0 + 2.0 * np.arange(9)])
    for order, expected in ((1, .2), (2, 0.)):
        step = experiment.SG(op='savgol', window=5, polyorder=2, derivative=order, delta_nm=10.)
        np.testing.assert_allclose(SpectralPipeline([step]).fit_transform(baseline)[:, 2:-2], expected, atol=1e-12)
    assert identity('sg_derivative',1) != identity('savgol',1,{'derivative':1},adapter='experiments.pipeline')
    # Preserve the older image model's permissive derivative/polyorder relation.
    builtin_registry().run(x,{'steps':[dict(op='sg_derivative',version=1,params=dict(window=5,polyorder=1,order=2))]})
    with pytest.raises(ValidationError):experiment.SG(op='savgol',window=5,polyorder=1,derivative=2,delta_nm=10.)


@pytest.mark.parametrize('method',['standard','minmax','area','vector'])
def test_standardize_methods_match_declared_equations(method):
    x=np.asarray(GOLDEN['input'])
    result=builtin_registry().run(x,{'steps':[dict(op='standardize',version=1,params={'method':method})]}).spectra
    expected={'standard':lambda:(x-x.mean(axis=0))/x.std(axis=0,ddof=0),
              'minmax':lambda:(x-x.min(axis=0))/np.ptp(x,axis=0),
              'area':lambda:x/np.trapezoid(x,dx=1.,axis=1)[:,None],
              'vector':lambda:x/np.linalg.norm(x,axis=1)[:,None]}[method]()
    np.testing.assert_allclose(result,expected)
    assert describe('preprocess.image_run','standardize',{'method':method})['semantics']['fit_required']==(method in ('standard','minmax'))


def test_continuum_method_sets_and_nonfinite_policies_are_distinct():
    x=np.asarray([[1.,2.,1.,2.,1.,2.]])
    registry=builtin_registry()
    expected=registry.run(x,{'steps':[dict(op='continuum',version=1,params={'method':'linear'})]}).spectra
    actual=SpectralPipeline([experiment.Continuum(op='continuum',method='endpoints')]).fit_transform(x)
    np.testing.assert_array_equal(actual,expected)
    with pytest.raises(ValidationError):experiment.Continuum(op='continuum',method='linear')
    with pytest.raises(DataError):registry.run(x,{'steps':[dict(op='continuum',version=1,params={'method':'endpoints'})]})
    x[0,2]=np.nan
    assert np.isnan(registry.run(x,{'steps':[dict(op='continuum',version=1,params={'method':'linear'})]}).spectra).all()
    with pytest.raises(DataError):SpectralPipeline([experiment.Continuum(op='continuum')]).fit_transform(x)


@pytest.mark.parametrize('op,params,context',[
    ('sg_smooth',dict(window=7,polyorder=2),facts()),
    ('crop',dict(source=[1.,2.],range=[1.,2.]),facts()),
    ('pca',dict(n_components=7),facts()),
    ('mnf',dict(n_components=1),changed_facts(feature_count=1,axis_values=[1000.])),
    ('ica',dict(n_components=3),changed_facts(sample_count=2,finite_sample_count=2)),
])
def test_shape_capacity_failures_agree_with_real_kernel_errors(op,params,context):
    row=describe('preprocess.matrix',op,params,context=context)
    assert row['capabilities']['execute']['applicable'] is False
    x=np.asarray(GOLDEN['input'])[:context['sample_count'],:context['feature_count']]
    with pytest.raises(DataError):builtin_registry().run(x,{'steps':[dict(op=op,version=1,params=params)]})


def test_image_covariance_pca_capacity_is_not_sklearn_or_strict_regression_capacity():
    ctx=changed_facts(sample_count=2,finite_sample_count=2)
    params={'n_components':3}
    assert describe('preprocess.matrix','pca',params,context=ctx)['capabilities']['execute']['applicable'] is True
    output=builtin_registry().run(np.asarray(GOLDEN['input'])[:2],{'steps':[dict(op='pca',version=1,params=params)]}).spectra
    assert output.shape==(2,3)
    for adapter in ('experiments.pipeline','modeling.regression'):
        assert describe(adapter,'pca',params,context=ctx)['capabilities']['execute']['applicable'] is False
    with pytest.raises(DataError,match='训练样品数减一'):
        fit(np.asarray(GOLDEN['input'])[:2],{'steps':[dict(op='pca',version=1,params=params)]},sample_ids=['a','b'])


@pytest.mark.parametrize('op',['msc','emsc'])
def test_image_scatter_exists_but_export_replay_and_strict_regression_are_not_open(image,op):
    params=dict(reference=[.15,.6,.25,.7,.4,.1])
    if op=='emsc':params['polynomial_order']=1
    run=run_for(image,[dict(op=op,version=1,params=params)])
    app=image[0]
    runner=app.state.preprocess_runner
    saved=runner.get(run)
    assert saved['status']=='succeeded'
    entry=next(a for a in saved['artifacts'] if a['kind']=='report')
    report=json.loads((runner.paths.artifact_root/entry['relative_path']).read_text('utf-8'))
    row=describe('preprocess.image_run',op,params)
    assert row['implemented'] and row['capabilities']['execute']['available']
    assert not row['publication']['recipe_editor'] and not row['publication']['agent']
    assert not row['capabilities']['save_full_result']['available']
    assert not row['capabilities']['replay']['available']
    with pytest.raises(DataError) as error:ReportReplay(report)
    assert error.value.code=='EXPORT_OPERATOR_NOT_REPLAYABLE'
    assert not describe('modeling.regression',op,params)['capabilities']['modeling']['available']


@pytest.mark.parametrize('op,params',[('center',{}),('standard_scale',{}),('pca',{'n_components':2}),('msc',{}),('band_select',{'method':'spa','top_k':2})])
def test_table_standalone_closed_fitted_paths_are_real_server_rejections(tables,tmp_path,op,params):
    _,service,_,sid,_=tables
    path,*_=source(tmp_path)
    record=imported(service,sid,path)
    row=describe('spectral_tables.preprocess',op,params)
    assert row['implemented'] and not row['capabilities']['execute']['available']
    with pytest.raises(DataError,match='适配尚未交付'):
        service.preprocess(Transform(session_id=sid,table_id=record['id'],steps=[dict(op=op,**params)]))
    assert not describe('spectral_tables.modeling',op,params)['capabilities']['modeling']['available']


def test_stage_axis_finiteness_and_training_scope_conditions():
    record=dict(stage='raw_dn',n_bands=6,wavelengths_nm=list(range(1000,1060,10)))
    from spectrumagent.spectral_tables import SpectralTables
    with pytest.raises(DataError,match='反射率'):SpectralTables._steps(record,[experiment.Absorbance(op='absorbance')],False)
    row=describe('spectral_tables.preprocess','absorbance',context=changed_facts(stage='raw_dn'))
    assert row['capabilities']['execute']['applicable'] is False
    for patch in ({'has_nan':True},{'has_inf':True},{'fit_scope':'exploratory'}):
        row=describe('modeling.regression','standardize',{'method':'standard'},context=changed_facts(**patch))
        assert row['capabilities']['modeling']['applicable'] is False
    row=describe('experiments.pipeline','savgol',dict(window=5,polyorder=2,derivative=1,delta_nm=5.),context=facts())
    assert row['capabilities']['execute']['applicable'] is False
    row=describe('modeling.regression','crop',dict(source=[1.,2.,3.,4.,5.,6.],range=[2.,4.]),context=changed_facts(axis_kind='component'))
    assert row['capabilities']['execute']['applicable'] is False
    # Defining a plan remains possible while input execution is inapplicable.
    assert row['capabilities']['plan']['applicable'] is True


def test_crop_is_not_vip_or_spa_and_selection_needs_training_information():
    x=np.asarray(GOLDEN['input'])
    for method,patch in [('vip',{'class_count':1,'centered_rank':5}),('spa',{'centered_rank':1})]:
        params=dict(method=method,top_k=2)
        row=describe('experiments.pipeline','band_select',params,context=changed_facts(**patch))
        assert row['capabilities']['execute']['applicable'] is False
        selector=experiment.BandSelect(op='band_select',**params)
        matrix=np.ones_like(x) if method=='spa' else x
        with pytest.raises(DataError):SpectralPipeline([selector]).fit_transform(matrix,np.zeros(len(x)))
        assert identity('band_select',1,params,adapter='experiments.pipeline')['canonical_id'] != identity('crop',1)['canonical_id']
    assert not describe('preprocess.image_run','vip')['implemented']


def test_table_sg_keeps_its_existing_original_axis_validation_and_tolerance():
    from spectrumagent.spectral_tables import SpectralTables
    waves=list(map(float,range(1000,1060,10)))
    record=dict(stage='reflectance',n_bands=6,wavelengths_nm=waves)
    step=experiment.SG(op='savgol',window=3,polyorder=1,derivative=0,delta_nm=10.00001)
    # Table _steps checks the original table axis, even after PCA. This is a
    # documented limitation, not silently tightened to ExperimentConfig rules.
    pipeline=SpectralTables._steps(record,[experiment.PCA(op='pca',n_components=3),step],False)
    assert pipeline.fit_transform(np.asarray(GOLDEN['input'])).shape==(12,3)
    ctx=changed_facts(axis_kind='component',axis_values=None,feature_count=3,
                      table_axis_values=waves,table_feature_count=6)
    assert describe('spectral_tables.modeling','savgol',step.model_dump(),context=ctx)['capabilities']['execute']['applicable'] is False
    assert describe('experiments.pipeline','savgol',step.model_dump(),context=ctx)['capabilities']['execute']['applicable'] is False


@pytest.mark.parametrize('params',[
    dict(op='center'),dict(op='standard_scale'),dict(op='pca',n_components=2),dict(op='msc'),
    dict(op='band_select',method='vip',top_k=2,n_components=1),dict(op='band_select',method='spa',top_k=2),
])
def test_experiment_fitted_transforms_roundtrip_without_refit(params,tmp_path,monkeypatch):
    from pydantic import TypeAdapter
    step=TypeAdapter(experiment.Step).validate_python(params)
    x=np.asarray(GOLDEN['input'])
    model=SpectralPipeline([step])
    expected=model.fit_transform(x,np.arange(len(x))%2)
    path=tmp_path/'fitted.joblib';joblib.dump(model,path);restored=joblib.load(path)
    def forbidden(*a,**kw):raise AssertionError('replay attempted fit')
    from sklearn.decomposition import PCA
    from sklearn.preprocessing import StandardScaler
    from sklearn.cross_decomposition import PLSRegression
    monkeypatch.setattr(PCA,'fit',forbidden)
    monkeypatch.setattr(StandardScaler,'fit',forbidden)
    monkeypatch.setattr(PLSRegression,'fit',forbidden)
    monkeypatch.setattr(importlib.import_module('spectrumagent.experiments.band_selection'),'select_bands',forbidden)
    np.testing.assert_array_equal(restored.transform(x),expected)
    row=describe('experiments.pipeline',step.op,step.model_dump())
    assert row['semantics']['fit_required'] and row['capabilities']['replay']['available']
    assert not row['capabilities']['save_full_result']['available']


def test_b01_system_step_and_missing_values_have_explicit_non_global_capabilities():
    row=describe('preprocess.image_run','reflectance',{'hdr':{'data_type':5}})
    assert row['capabilities']['execute']['available'] and row['capabilities']['replay']['available']
    assert not row['capabilities']['plan']['available']
    assert 'B01' in row['capabilities']['plan']['reasons'][0]
    x=np.asarray([[np.nan,1.,2.,3.,4.,5.],[.1,.2,.3,.4,.5,.6]])
    # Image PCA can fit finite rows only, but needs two such rows.
    assert describe('preprocess.matrix','pca',{'n_components':1},context=changed_facts(finite_sample_count=1,has_nan=True))['capabilities']['execute']['applicable'] is False
    with pytest.raises(DataError):builtin_registry().run(x,{'steps':[dict(op='pca',version=1,params={'n_components':1})]})
    with pytest.raises(DataError):fit(x,{'steps':[]},sample_ids=['a','b'])


def test_replay_uses_frozen_state_and_does_not_reapply_training_capacity_or_label_requirements():
    x=np.asarray(GOLDEN['input'])
    pipeline={'steps':[dict(op='pca',version=1,params={'n_components':3})]}
    state=fit(x,pipeline,sample_ids=[str(i) for i in range(len(x))])
    ctx=changed_facts(sample_count=1,finite_sample_count=1,fit_scope='none',frozen_state='valid')
    row=describe('modeling.regression','pca',{'n_components':3},context=ctx)
    assert row['capabilities']['execute']['applicable'] is False
    assert row['capabilities']['replay']['applicable'] is True
    assert transform(state,pipeline,x[:1]).shape==(1,3)
    row=describe('modeling.regression','pca',{'n_components':3},context={**ctx,'frozen_state':'absent'})
    assert row['capabilities']['replay']['applicable'] is False
    selector=experiment.BandSelect(op='band_select',method='vip',top_k=2,n_components=1)
    model=SpectralPipeline([selector]);model.fit_transform(x,np.arange(len(x))%2)
    row=describe('experiments.pipeline','band_select',selector.model_dump(),context={**ctx,'class_count':0,'centered_rank':0})
    assert row['capabilities']['execute']['applicable'] is False
    assert row['capabilities']['replay']['applicable'] is True
    assert model.transform(x[:1]).shape==(1,2)


def test_http_agent_and_existing_form_discovery_use_one_catalog(application,monkeypatch):
    app=application
    client=TestClient(app,headers={'Authorization':'Bearer '+app.state.testing_identity.token})
    path='/api/v1/preprocess/operator-catalog'
    assert TestClient(app).get(path).status_code==401
    response=client.get(path)
    assert response.status_code==200 and response.json()['operators']==catalog()
    legacy=client.get('/api/v1/preprocess/operators').json()
    assert [r['op'] for r in legacy]==[r['op'] for r in capabilities(app.state.preprocess_runner.operators)]
    before=app.state.preprocess_runner.recipes.list()
    def forbidden(*a,**kw):raise AssertionError('discovery attempted execution')
    monkeypatch.setattr(OperatorRegistry,'run',forbidden)
    result=client.post(path+'/evaluate',json=dict(adapter='spectral_tables.preprocess',op='pca',params={'n_components':2})).json()
    assert result==describe('spectral_tables.preprocess','pca',{'n_components':2})
    summary=app.state.agent_tools.invoke('preprocess.operators',dict(adapter='spectral_tables.preprocess',op='pca',params={'n_components':2}))
    assert summary['operator_1_implemented'] and not summary['operator_1_execute']
    assert summary['operator_1_execute_assessment']=='inapplicable'
    assert app.state.agent_tools.invoke('preprocess.operators',{})['count']==len(legacy)
    assert app.state.preprocess_runner.recipes.list()==before
    session=app.state.agent_sessions.create()['id']
    for kind in ('classification','recipe'):
        result=client.get(f'/api/v1/agent/sessions/{session}/preprocessing-editor',params={'kind':kind})
        assert result.status_code==200
        assert result.json()['operators']==editor_operators(kind)
    assert client.get(path,params={'adapter':'absent'}).status_code==400
    # Existing project middleware rejects forged resource identity before any
    # catalog validation; the advisory endpoint does not bypass that boundary.
    denied=client.post(path+'/evaluate',json=dict(adapter='preprocess.image_run',op='snv',context={'project_id':'fake'}))
    assert denied.status_code==404 and denied.json()['error']=='RESOURCE_NOT_FOUND'


def test_publication_switch_preserves_legacy_whitelist_and_does_not_change_kernels(monkeypatch):
    monkeypatch.setenv('SPECTRUMAGENT_OPEN_ACCESS','0')
    assert set(ai_operators())=={'snv','sg_smooth','sg_derivative','standardize'}
    assert not describe('preprocess.image_run','pca')['publication']['agent']
    assert describe('preprocess.image_run','pca')['capabilities']['execute']['available']
    assert set(builtin_registry().entries)=={k.op for k in IMAGE_KERNELS}
