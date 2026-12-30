"""27C fast, offline contract probes. Never persist requests or reasoning."""
from copy import deepcopy
from hashlib import sha256
import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from spectrumagent.agent import conversation as memory, llm, model_views as v, model_facts
from spectrumagent.agent.execution import RequestControl
from spectrumagent.agent.experiment_context import ExperimentContext
from spectrumagent.agent.state import StateMachine
from spectrumagent.agent.tool_policy import V2_POLICIES, HIDDEN_NAMES
from spectrumagent.agent.workflow_messages import RequestMessages
from backend.database import connect_database


def polluted(**safe):
    return dict(safe, unknown='unlisted_synthetic', file='synthetic_sample.csv',
                raw_spectrum=[i / 23 for i in range(48)], review_token='mock_ticket')


def verify_clean(value):
    text = json.dumps(value, ensure_ascii=False)
    assert not any(token in text for token in ('unlisted_synthetic', 'synthetic_sample', 'mock_ticket',
                                                'raw_spectrum', 'review_token'))


def test_registered_names_and_closed_defaults():
    assert v.LOCAL == HIDDEN_NAMES
    assert set(v.VIEWS) == V2_POLICIES.keys() - HIDDEN_NAMES
    for name in [*V2_POLICIES, *v.EVENTS, 'settings.llm_set', 'projects.paths_set',
                 'datasets.delete', 'draft.propose', 'unknown.tool', 'versions.create']:
        raw = polluted(revision=7, status='succeeded', detail='unlisted_synthetic')
        alias = 'sa_' + name.replace('.', '__')
        view = v.receipt(name, raw)
        assert view == v.receipt(alias, raw)
        verify_clean([view, memory._historical_result(name, raw), memory._workbench_summary(alias, raw),
                      memory.model_arguments(dict(name=name, arguments=raw))])
        if name not in v.VIEWS and name not in v.EVENTS:
            assert view == {'status': 'unavailable'}
        for key in v.VIEWS.get(name, {}):
            verify_clean(v.receipt(name, {key: polluted()}))


def test_registration_is_real(assemble):
    registry = assemble(Mock())
    names = {item['function']['name'] for item in registry.snapshot()}
    assert names == v.VIEWS.keys()
    assert set(registry._tools) == names | v.LOCAL


from test_a02_tool_policy import assemble  # fixture builds the real registry with mock services


def test_draft_public_configuration_and_issues():
    from spectrumagent.agent.experiment_context import _validation_issues
    from spectrumagent.agent.experiment_receipts import saved_configuration
    from spectrumagent.agent.query_plan import ReadPlan
    from spectrumagent.experiments.conversation import merge
    quality = dict(min_mean=0.1, min_std=0., max_zero_fraction=1., saturation=5)
    after = merge(dict(quality=quality), dict(quality=dict.fromkeys(quality)))
    assert after['quality'] == dict(quality, saturation=None)
    train = dict(kind='roi_images', region_method='region_mean', evaluation_unit='region',
                 neighborhood=1, wavelength_unit='nm', mapping_window_nm=2., nearest_tolerance_nm=2.,
                 members=[polluted()], quality=quality)
    doc = dict(train=train, axis=polluted(kind='grid', step_nm=2),
               excluded_ranges_nm=[polluted(start_nm=1430., stop_nm=1475.)])
    summary = saved_configuration(dict(document=doc), {})
    for name in ('experiments.draft_update', 'experiments.draft_get'):
        live = v.receipt(name, summary)
        assert json.loads(live['extraction'])['region_method'] == 'region_mean'
        assert json.loads(live['axis']) == dict(kind='grid', step_nm=2)
        assert 'excluded_ranges_nm' in json.loads(live['changed_fields'])
        assert json.loads(live['excluded_ranges_nm'])[0]['stop_nm'] == 1475
        verify_clean(live)
    args = v.arguments(dict(name='experiments.draft_update', arguments=dict(doc, test_numbers=[2],
        inference_numbers=[4], preprocessing_edits=[dict(action='update',index=1,step=polluted(window=11))])))
    assert args['test_numbers'] == [2] and args['inference_numbers'] == [4]
    assert args['preprocessing_edits'][0]['step'] == dict(window=11)
    verify_clean(args)
    doc['axis'].update(start_nm=1400., stop_nm=1500.)
    assert _validation_issues(doc) == []
    sg = dict(op='savgol', window=15, derivative=1, polyorder=2, delta_nm=2.)
    assert _validation_issues(dict(doc, preprocessing=[sg])) == ['preprocessing[1]']
    assert _validation_issues(dict(doc, preprocessing=[dict(sg, window=9)])) == []
    assert _validation_issues(dict(doc, preprocessing=[dict(sg, window=9, delta_nm=1.)])) == ['preprocessing[1]']
    assert _validation_issues(dict(doc, excluded_ranges_nm=[dict(start_nm=1, stop_nm=5)])) == ['excluded_ranges_nm']
    assert _validation_issues(dict(doc, axis=None)) == ['axis']
    doc['test'] = dict(train, quality={k:v for k,v in quality.items() if k!='min_std'})
    del quality['min_mean']
    assert _validation_issues(doc) == ['train.quality.min_mean','test.quality.min_std']
    read = v.receipt('experiments.draft_get', dict(topic='extraction', **train))
    assert read['neighborhood'] == 1 and read['region_method'] == 'region_mean'
    verify_clean(read)
    source = polluted(model_id='11111111-1111-1111-1111-111111111111',
                      run_id='22222222-2222-2222-2222-222222222222',
                      train=train, model=polluted(kind='plsda', n_components=2),
                      preprocessing=[polluted(op='standard_scale')])
    raw = dict(topic='inference', answer='synthetic_sample.csv', origin_json=json.dumps(source))
    live = v.receipt('experiments.explain_result', raw)
    assert '标准化' in live['answer'] and '潜变量 2' in live['answer']
    assert 'answer' not in v.historical('experiments.explain_result', raw)
    verify_clean(live)
    plan = ReadPlan(None)
    plan.answers['ok'] = ('已核实', 'observed')
    plan.issues['bad'] = '未完成'
    assert plan.final() == ('已核实\n未完成', 'needs_input', 'needs_input')


def test_spatial_and_tool_configuration_projection():
    spatial = polluted(axis='vertical', position=.7, basis='annotations', test_side='after',
                       overrides={'synthetic_sample.csv': .4}, has_overrides=True, override_count=1)
    images = dict(spatial_split=spatial, train_numbers=list(range(1, 90)), test_numbers=[91])
    for key, root, field in [('experiment.facts', 'experiment_draft', 'image_split'),
                             ('workspace.facts', 'workspace_split', 'current')]:
        data = {field: images, 'spatial_preview': spatial, 'uniform_within_segments': True}
        view = model_facts.fact(key, {root: data})[root]
        assert len(view[field]['train_numbers']) == 64 and view[field]['test_numbers'] == [91]
        assert view[field]['spatial_split']['position'] == .7 and view['uniform_within_segments']
        assert view['spatial_preview']['override_count'] == 1
        verify_clean(view)
    uid = str(uuid4())
    spec = polluted(region=polluted(mode='box', row_start=0, row_end=5, col_start=1, col_end=8),
                    foreground=polluted(mode='brightness_edges', wavelengths_nm=[980., 1140.]),
                    wavelengths_nm=list(range(70)), spectral_columns=['synthetic_sample.csv'])
    args = polluted(input=spec, model_id=uid, reset=True)
    infer = v.arguments(dict(name='experiments.inference_update', arguments=args))
    assert infer['model_id'] == uid and infer['reset']
    assert infer['input'] == model_facts.fact('inference.facts', {'inference_draft': args})['inference_draft']['input']
    assert len(infer['input']['wavelengths_nm']) == 64 and infer['input']['region']['col_end'] == 8
    assert infer['input']['foreground']['wavelengths_nm'] == [980., 1140.]
    split = v.arguments(dict(name='experiments.workspace_split', arguments=dict(spatial=spatial)))
    assert split['spatial']['axis'] == 'vertical'
    spec = polluted(kind='npz', labels_key='y', groups_key='synthetic_sample.csv', quality=polluted(min_mean=.1))
    update = v.arguments(dict(name='experiments.draft_update', arguments=dict(train=spec, test=spec,
        sample_evaluation=dict(mode='MAPPED', mapping=[polluted()]), additional_metrics=['kappa'])))
    assert update['test'] == update['train'] == dict(kind='npz', labels_key='y', quality=dict(min_mean=.1))
    assert update['sample_evaluation'] == dict(mode='MAPPED') and update['additional_metrics'] == ['kappa']
    study = dict(edit=True, reuse_study_id=uid, rf_max_depths=[None, 5], cnn_epochs=[4], cnn_learning_rates=[.01],
                 svr_epsilon=.1, svr_max_iter=500, sample_minimum_valid=10)
    assert v.arguments(dict(name='experiments.study_prepare', arguments=polluted(**study))) == study
    verify_clean([update, infer, split])
    for code in ('EXPERIMENT_AXIS_INVALID', 'CSV_TRAINING_INPUT_FIXED', 'MANAGED_HOLDOUT'):
        assert v.receipt('experiments.draft_update', polluted(error=code))['error'] == code


def test_nested_contracts_and_errors():
    row = polluted(id=2, cv_f1=.75, rank=1, name='synthetic_sample.csv')
    result = v.receipt('experiments.study_result', polluted(status='succeeded', best=2, recommended=2,
        scoring='fold_mean_macro_f1', candidates_json=json.dumps(json.dumps([row] * 80))))
    verify_clean(result)
    candidates = json.loads(result['candidates_json'])
    assert len(candidates) == 32 and candidates[0]['cv_f1'] == .75
    assert result['best'] == result['recommended'] == 2 and 'cv_f1_sd' not in candidates[0]
    failed = v.receipt('experiments.study_result', polluted(status='succeeded', best=2, recommended=2,
        candidates_json=json.dumps([dict(row, error='unlisted_synthetic', cv_f1_sd=.07)])))
    verify_clean(failed)
    bad, = json.loads(failed['candidates_json'])
    assert bad['score_status'] == 'failed' and not {'rank','cv_f1','cv_f1_sd'} & bad.keys()
    assert not {'best','recommended'} & failed.keys()
    data = polluted(operation='write', revision=4, committed=True, submitted=False, run_status='idle',
                    model=json.dumps(polluted(kind='rf', n_estimators=80)), changed_fields='["model","unknown"]',
                    split_counts='{"train": 12,"test": 3}', preprocessing=json.dumps([polluted(op='snv', ddof=1)]))
    live = json.loads(memory.model_tool_content('experiments.draft_update', json.dumps(data)))
    assert json.loads(live['model']) == {'kind': 'rf', 'n_estimators': 80}
    assert json.loads(live['preprocessing']) == [dict(op='snv', ddof=1)]
    assert json.loads(live['changed_fields']) == ['model']
    history = memory._historical_result('experiments.draft_update', data)
    assert history['historical'] and history['committed'] and not history['submitted']
    assert history['run_status'] == 'idle' and history['revision'] == 4
    failure = polluted(error='TOOL_ARGS_INVALID', write_status='unknown', field_1_location='model.n_estimators',
                       field_1_rule='greater_than', field_1_actual=42, field_1_message='unlisted_synthetic')
    error = v.receipt('experiments.draft_update', failure)
    assert error['next_action'] == 'check_request' and error['retryable'] is False
    assert 'field_1_actual' not in error and error['field_1_location'] == 'model.n_estimators'
    verify_clean([live, history, error, memory._message('error', failure)])
    for invalid in ['unlisted_synthetic', '[]', '[' * 1500, 'x' * 256001, '{"kind":"rf","kind":"lda"}']:
        result = v.receipt('experiments.draft_update', dict(model=invalid, revision=True, submitted=1))
        assert set(result) == {'status'}
    assert not v.arguments(dict(name='datasets.list', arguments=polluted(spectra=[.1, .2])))
    assert model_facts.fact('unknown', polluted()) == {}


def test_inspection_aliases_bound_and_rechecked():
    ctx = object.__new__(ExperimentContext)
    ctx.sources = {'inference': {'I1': 'local'}, 'experiment': {}}
    ctx.field_aliases = {}
    ctx.sample_alias = None
    data = polluted(source_ref='I1', csv_columns_json=json.dumps(['unlisted_synthetic', 'other']))
    name = 'experiments.inference_inspect'
    ctx.remember_fields(name, data)
    wire = v.receipt(name, data)
    verify_clean(wire)
    args = dict(input=dict(path_refs=['I1'], spectral_columns=json.loads(wire['csv_columns_json'])))
    original = deepcopy(args)
    assert ctx.resolve_fields('experiments.inference_update', args)
    assert args['input']['spectral_columns'] == json.loads(data['csv_columns_json'])
    ctx.sources['inference']['I1'] = 'replaced'
    from spectrumagent.data import DataError
    with pytest.raises(DataError):
        ctx.resolve_fields('experiments.inference_update', original)


def test_complete_pairs_rejections_and_compression():
    tool = 'experiments.draft_update'
    raw = polluted(operation='write', committed=True, revision=2, submitted=False, run_status='idle')
    original = json.dumps(raw)
    steps = [dict(tool=tool, status='ok', tool_call_id='c', result_summary=original),
             dict(tool=tool, status='rejected', tool_call_id='r',
                  result_summary=json.dumps(polluted(error='TOOL_ARGS_INVALID', latest_revision=2)))]
    store = Mock()
    store.steps.return_value = steps
    store.effective_calls.return_value = ([dict(id='c', name=tool, arguments=polluted(expected_revision=1))],
                                         dict(skipped=[], rolled_back_from=None))
    machine = StateMachine(store, 'session', None, Mock())
    messages = machine._round_messages({'id': 'x'}, historical=True)
    verify_clean(messages)
    assert steps[0]['result_summary'] == original
    assert json.loads(messages[1]['content'])['historical']
    assert json.loads(messages[-1]['content'])['rejected'][0]['latest_revision'] == 2
    messages[1]['content'] = json.dumps(polluted(revision=2, submitted=False))
    compact = memory._older_exchange(messages)
    verify_clean(compact)
    assert json.loads(compact[-1]['content'])['historical_steps'][0]['revision'] == 2


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    path = tmp_path / 'mock.sqlite3'
    with connect_database(path) as db:
        db.execute('CREATE TABLE llm_call(id,session_id,model,prompt_sha256,tool_names,prompt_tokens,'
                   'completion_tokens,total_tokens,latency_ms,status,error,created_at,http_status,error_stage)')
    monkeypatch.setattr(llm, '_credentials', llm._Credentials())
    settings = llm.LLMSettings(base_url='https://mock.invalid', model='offline')
    monkeypatch.setattr(llm, 'read_settings', lambda _: settings)
    return path, settings


def transmit(client, messages, mode, **kw):
    if mode == 'async':
        return client.chat_cancellable(messages, [], RequestControl(str(uuid4())), **kw)
    return client.chat(messages, [], stream=mode == 'stream', **kw)


@pytest.mark.parametrize('mode', ['sync', 'async', 'stream'])
def test_project_then_block_exact_bytes(gateway, monkeypatch, mode):
    path, _ = gateway
    sent = []
    name = 'experiments.tables_list'
    table_id = str(uuid4())
    result = polluted(tables_json=json.dumps([polluted(table_id=table_id, spectrum_rows=52, n_bands=48)]))
    request = RequestMessages(SimpleNamespace(names=set()))
    request.fact('experiment.facts', polluted(experiment_draft=polluted(revision=3, run_status='idle',
                                              model=polluted(kind='lda'))))
    request.extend([memory._message('step', dict(tool=name, status='ok', result_summary=result)),
                    memory._message('error', polluted(code='TOOL_ARGS_INVALID', latest_revision=3))], 'history')
    formula = r'继续核实，保留 \frac{x}{\sigma}'
    request.extend([dict(role='user', content=formula),
                    StateMachine._assistant_tool_message([dict(id='first', name=name, arguments=polluted())]),
                    dict(role='tool', tool_call_id='first', content=memory.model_tool_content(name, json.dumps(result)))],
                   'feedback')

    def respond(req):
        body = json.loads(req.content)
        assert not any(token in req.content for token in (b'unlisted_synthetic', b'synthetic_sample', b'mock_ticket'))
        verify_clean(body)
        messages = body['messages']
        assert messages[-3]['content'] == formula
        assert json.loads(messages[0]['content'])['experiment_draft']['model'] == {'kind': 'lda'}
        assert json.loads(messages[1]['content'])['recorded_tool_result']['summary']['historical']
        assert json.loads(messages[2]['content'])['summary']['latest_revision'] == 3
        assert json.loads(json.loads(messages[-1]['content'])['tables_json'])[0]['spectrum_rows'] == 52
        sent.append(sha256(req.content).hexdigest())
        message = dict(content='继续核对')
        choice = dict(index=0, finish_reason='stop')
        if body['stream']:
            return httpx.Response(200, text='data: ' + json.dumps(dict(choices=[dict(choice, delta=message)])) +
                                  '\n\ndata: [DONE]\n\n')
        return httpx.Response(200, json=dict(choices=[dict(choice, message=message)]))

    client = llm.OpenAICompatibleClient(path, transport=httpx.MockTransport(respond))
    assert transmit(client, request.messages, mode).content == '继续核对'
    original = llm._workflow_wire
    for private in [dict(raw_spectrum=[.1, .2]), dict(values=[.1] * 128), dict(image_base64='synthetic'),
                    dict(coordinates=[dict(x=1, y=3)]), dict(sample_records=[dict(label=2)]),
                    dict(review_token='mock_ticket'), dict(study_preview_id='mock_ticket'),
                    dict(split_preview_id='mock_ticket'), dict(reasoning_content='unlisted_synthetic'), dict(token='mock_ticket'), dict(path='D:/local/sample'),
                    dict(other='synthetic_sample.png'), dict(other='synthetic_sample.csv'),
                    dict(other=json.dumps(dict(partial_confirmation_token='mock_ticket')))]:
        def inject(*args):
            messages, tools, names = original(*args)
            return [*messages, dict(role='system', content=json.dumps(private))], tools, names
        monkeypatch.setattr(llm, '_workflow_wire', inject)
        with pytest.raises(llm.LLMError) as caught:
            transmit(client, request.messages, mode)
        assert caught.value.code == 'EGRESS_BLOCKED' and len(sent) == 1


def test_protocol_provenance(gateway):
    path, settings = gateway
    sent = []
    scope = object()

    def respond(req):
        sent.append(1)
        msg = dict(reasoning_content=r'\frac{x}{\sigma}', tool_calls=[dict(
            id='c', function=dict(name='datasets.list', arguments='{}'))])
        return httpx.Response(200, json=dict(choices=[dict(message=msg, finish_reason='tool_calls')]))

    client = llm.OpenAICompatibleClient(path, transport=httpx.MockTransport(respond))
    result = client.chat([], [], replay_scope=scope)
    calls = [dict(name='datasets.list', id='c', arguments={})]
    messages = [StateMachine._assistant_tool_message(calls, result.reasoning_content),
                dict(role='tool', tool_call_id='c', content='{}')]
    client.chat(messages, [], replay_scope=scope)
    for setting, value, current in [('model', 'offline', object()), ('model', 'other', scope),
                                    ('base_url', 'https://other.invalid', scope)]:
        old = getattr(settings, setting)
        setattr(settings, setting, value)
        with pytest.raises(llm.LLMError) as err:
            client.chat(messages, [], replay_scope=current)
        assert err.value.code == 'EGRESS_BLOCKED' and len(sent) == 2
        setattr(settings, setting, old)
    with connect_database(path) as db:
        assert 'frac' not in str(db.execute('SELECT * FROM llm_call').fetchall())


def test_advertised_schemas(assemble, gateway):
    from spectrumagent.agent.tool_catalog import ToolOffer
    from spectrumagent.agent.tool_policy import KIT_NAMES, EXPERIMENT_GROUPS, PLANNING

    registry = assemble(Mock())
    for kit in KIT_NAMES:
        for groups in ([(g,) for g in EXPERIMENT_GROUPS] if kit == 'experiment' else [()]):
            offer = ToolOffer(registry.snapshot(), {kit}, groups, planning=PLANNING)
            messages, tools, _ = llm._workflow_wire([], offer.snapshot())
            assert not llm._egress_blocked(dict(messages=messages, tools=tools)), (kit, groups)


def test_resource_scope_rechecked(tmp_path, monkeypatch):
    from spectrumagent.agent import model_scope
    from spectrumagent.agent.scope import ScopedToolRegistry

    path = tmp_path / 'scope.sqlite3'
    tools = Mock(spec=ScopedToolRegistry, work=False, training_target=None)
    machine = SimpleNamespace(store=SimpleNamespace(database=path), session_id='s', tools=tools)
    monkeypatch.setattr(model_scope.projects, 'current', lambda db: 'current')
    ok, foreign = str(uuid4()), str(uuid4())
    with connect_database(path) as db:
        db.execute('CREATE TABLE spectral_table(project_id, id)')
        db.executemany('INSERT INTO spectral_table VALUES (?, ?)', [('current', ok), ('other', foreign)])
        db.commit()
    raw = dict(tables_json=json.dumps([dict(table_id=ok, n_bands=80), dict(table_id=foreign, n_bands=91)]))
    original = [dict(role='tool', content=json.dumps(raw)),
                dict(role='system', content=json.dumps(dict(experiment_draft=dict(table_ids=[foreign, ok]))))]
    scoped = model_scope.scoped_messages(machine, original)
    assert foreign not in str(scoped) and foreign in str(original)
    assert json.loads(json.loads(scoped[0]['content'])['tables_json']) == [dict(table_id=ok, n_bands=80)]
    assert json.loads(scoped[1]['content'])['experiment_draft']['table_ids'] == [ok]


def test_step_preview_and_legacy_envelope():
    text = '把测试集留到最后，先核对参数'
    assert json.loads(memory.step_preview(2, text)) == dict(step=2, text=text)
    assert json.loads(memory.step_preview(2, json.dumps(polluted()))) == dict(step=2)
    table = dict(n_bands=80, input_check='exact_bands', region_count=4)
    raw = polluted(tables_json=json.dumps([polluted(**table)]))
    envelope = dict(recorded_tool_result=dict(tool='experiments.tables_list', status='ok', summary=raw))
    messages = [dict(role='system', content=json.dumps(obj)) for obj in (polluted(), envelope)]
    compact = memory._older_exchange(messages)
    verify_clean(compact)
    assert len(compact) == 1
    assert json.loads(compact[0]['content'])['recorded_tool_result']['summary']['historical']
    live = v.receipt('experiments.tables_list', raw)
    assert json.loads(live['tables_json']) == [table]
    query = v.receipt('experiments.draft_get', polluted(topic='model', field='model.kernel',
                      choices='linear、rbf', current='rbf'))
    assert query['choices'] == 'linear、rbf' and query['current'] == 'rbf'
    assert 'choices' not in v.receipt('experiments.draft_get', dict(choices='linear、unlisted_synthetic'))


def test_unbound_and_modified_protocol_are_blocked(gateway, monkeypatch):
    path, _ = gateway
    sent = []

    def reply(req):
        sent.append(sha256(req.content).hexdigest())
        msg = dict(reasoning_content='合成内容', tool_calls=[dict(
            id='test', function=dict(name='datasets.list', arguments='{}'))])
        return httpx.Response(200, json=dict(choices=[dict(message=msg, finish_reason='tool_calls')]))

    client = llm.OpenAICompatibleClient(path, transport=httpx.MockTransport(reply))
    result = client.chat([], [])
    calls = [dict(name='datasets.list', id='test', arguments={})]
    with pytest.raises(llm.LLMError) as caught:
        client.chat([StateMachine._assistant_tool_message(calls, result.reasoning_content)], [])
    assert caught.value.code == 'EGRESS_BLOCKED'
    original = llm._workflow_wire

    def tamper(messages, *args):
        messages[0]['reasoning_content'] = '合成内容'
        return original(messages, *args)

    monkeypatch.setattr(llm, '_workflow_wire', tamper)
    with pytest.raises(llm.LLMError) as caught:
        client.chat([dict(role='assistant', content='普通正文')], [])
    assert caught.value.code == 'EGRESS_BLOCKED' and len(sent) == 1



def test_result_projection_rebuilds_split_summary_and_accepts_only_count_matrices():
    matrix = polluted(labels=[1, 2], rows=[polluted(true_label=1, counts=[2, 1]),
                                           polluted(true_label=2, counts=[0, 3])])
    checks = polluted(status='completed', conflict_count=1, test_spectra=6, duplicate_test_spectra=0,
                      conflicts=['synthetic_sample.csv'])
    facts = polluted(metrics=dict(test=dict(n=6, confusion=matrix)), split_checks=checks,
                     split_check_text='unlisted_synthetic')

    def project():
        view = v.receipt('experiments.explain_result', dict(topic='result', facts_json=json.dumps(facts)))
        verify_clean(view)
        assert not llm._egress_blocked(view)
        return json.loads(view['facts_json'])

    result = project()
    assert '1 项冲突' in result['split_check_text']
    assert result['metrics']['test']['confusion']['rows'][0] == dict(true_label=1, counts=[2, 1])
    matrix['rows'][0]['counts'] = [1.2, 3.4]
    assert 'confusion' not in project()['metrics']['test']
    matrix['rows'][0]['counts'] = [2, 1]
    matrix['labels'][0] = 'unlisted_synthetic'
    assert 'confusion' not in project()['metrics']['test']


def test_catalog_and_live_correction_do_not_trust_replayed_text_or_ids():
    from spectrumagent.agent.single_loop import SingleLoop
    from spectrumagent.data import DataError

    catalog = dict(savgol=polluted(parameters=['window', 'unlisted_synthetic'],
                                  variants=[polluted(derivative=1, method='unlisted_synthetic')]))
    view = v.receipt('preprocess.operators', polluted(operators_json=json.dumps(catalog),
                     operator_1_adapter='unlisted_synthetic.snv', operator_1_default_ddof='unlisted_synthetic'))
    verify_clean(view)
    assert json.loads(view['operators_json'])['savgol'] == dict(parameters=['window'], variants=[dict(derivative=1)])
    verify_clean(v.receipt('preprocess.runs', polluted(query_scope='unlisted_synthetic')))
    foreign = str(uuid4())
    error = DataError('TOOL_ARGS_INVALID', 'unlisted_synthetic', reason_code='task_not_experiment',
                      verified_experiment_id=foreign, experiment_id=foreign)
    correction = SingleLoop.correction_hint(error)
    assert foreign not in correction
    verify_clean(correction)


def test_result_view_keeps_counts_and_rejects_private_or_inconsistent_details():
    from spectrumagent.agent.model_views import result_facts
    matrix = dict(labels=[7, 2], rows=[dict(true_label=7, counts=[3, 1], note="private"),
                                      dict(true_label=2, counts=[0, 2])])
    raw = dict(split_check_text="private", classes={"7":"private"}, task_type="classification",
               metrics=dict(test=dict(n=6, correct=5, confusion=matrix)),
               split_checks=dict(status='completed', conflict_count=0, test_spectra=6, duplicate_test_spectra=0,
                                 physical_sample_independence='unknown', conflicts=['private']))
    result = result_facts(raw)
    assert 'private' not in str(result)
    assert "实物独立性未知" in result['split_check_text'] and '0 条光谱与训练侧精确相同' in result['split_check_text']
    assert result['metrics']['test']['confusion']['rows'][0] == dict(true_label=7, counts=[3,1])
    assert result_facts(result) == result
    from spectrumagent.agent.llm import _egress_blocked
    assert not _egress_blocked(result)
    for mismatch in [dict(test_spectra=7), dict(duplicate_test_spectra=7)]:
        changed = result_facts(dict(raw, split_checks={**raw['split_checks'], **mismatch}))
        assert 'duplicate_count' not in changed['split_checks']
        assert '精确相同' not in changed['split_check_text']
    for unsafe in ([1], [2, 4], [2, 2], [True, 3], [4, -1], ['private', 4]):
        matrix['rows'][0]['counts'] = unsafe
        assert 'confusion' not in result_facts(raw)['metrics']['test']
