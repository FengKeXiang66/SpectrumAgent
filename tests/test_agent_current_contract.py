"""Check persistent outcomes independently of the legacy prompt/kit snapshots."""
from test_single_loop_agent import (Model, card, enable, imported, owner, roi_config, say, send, single_app,
                                    tool, workspace)


def test_reopen_saved_evaluation_after_interruption(single_app, tmp_path):
    base = single_app.state.agent_tools.experiment_dialogue
    identifier = base.service.run(roi_config(tmp_path))['experiment_id']
    sid = owner(single_app)
    get = 'experiments.sample_evaluation_get'
    update = 'experiments.sample_evaluation_update'
    original = send(single_app, sid, '打开实物级评价表单 '+identifier,
                    Model(enable('results'),tool(get,dict(experiment_id=identifier))))
    form = card(original, get)
    assert form['applicable'] and form['revision']==0
    changes = dict(experiment_id=identifier, expected_revision=form['revision'], mode='IMAGE', minimum_valid=100)
    updated = send(single_app, sid, '一图一物，有效观测阈值100', Model(tool(update,changes)))
    saved = card(updated,update)
    assert saved and saved['mode']=='IMAGE' and saved['revision']==1, updated[-1]
    assert all(term in updated[-1][1]['content'] for term in ('已保存为修订 1', 'N=100', identifier[:8]))
    other = owner(single_app)
    reopened = send(single_app, other, '查看实验的实物级评价 '+identifier,
                    Model(enable('results'),tool(get,dict(experiment_id=identifier))))
    verified = card(reopened,get)
    assert verified['mode']=='IMAGE' and verified['revision']==1 and verified['minimum_valid']==100
    assert not base.tasks.latest(sid)
    detour = Model(enable('experiment','draft'), tool('experiments.draft_get',{}), say('当前没有训练草稿。'))
    observed = send(single_app, other, '顺便看一下当前训练草稿。', detour)
    assert card(observed, 'experiments.draft_get')['state']=='absent', observed[-1]
    assert observed[-1][0]=='done' and not detour.replies


def test_workspace_prepare_readback_and_configure(single_app, tmp_path):
    sid, base, _ = imported(single_app, tmp_path, prepare_training=False)
    single_app.state.agent_sessions.activate(sid)
    prepare = 'experiments.workspace_training_prepare'
    edits = 'experiments.draft_update'
    def configure(messages, tools):
        record = base._read(sid)
        assert record['revision']==1 and record['document']['workspace_selection']
        assert record['document']['test_usage']=='none'
        schema = next(t['function']['parameters'] for t in tools if t['function']['name']==edits)
        fields = schema['properties']
        assert 'preprocessing_edits' in fields
        for side in ('train', 'test'):
            options = fields[side]['properties']
            assert options['kind']['const']=='roi_images' and 'members' not in options
            assert {'quality','neighborhood','region_method'} <= options.keys()
            for key in ('max_per_class','sampling_seed'):
                assert (key in options) == (side=='train')
        return tool(edits,dict(expected_revision=1, preprocessing=[dict(op='snv',ddof=1)]))
    model = Model(enable('experiment','inputs'),tool(prepare,dict(continue_planning=True,test_usage='none')),
                  tool('experiments.draft_get',{}),configure)
    events = send(single_app,sid,'用工作台已标注的图片建立训练草稿，再加SNV。明确不设测试集，只准备拟合方案，先别训练。',model)
    assert card(events,prepare) and card(events,edits) and card(events,'experiments.draft_presentation'),events[-1]
    record = base._read(sid)
    assert record['revision']==2 and record['review_turn']
    assert record['document']['preprocessing'][0]['op']=='snv'
    assert record['document']['test_usage']=='none' and not record['document'].get('test')
    assert base.tasks.latest(sid) is None and base.study.latest(sid) is None


def test_workspace_combined_edit_applies_directly_without_training(single_app, tmp_path):
    sid, base, _ = imported(single_app, tmp_path, prepare_training=False)
    single_app.state.agent_sessions.activate(sid)
    model = Model(enable('experiment','inputs'),
                  tool('experiments.workspace_training_prepare', {'continue_planning':True}),
                  tool('experiments.draft_update', dict(expected_revision=1, test_usage='none',
                                                       preprocessing=[dict(op='snv',ddof=1)])))
    events = send(single_app,sid,'用工作台已标注的图片建立训练草稿，再加SNV。先不训练。',model)
    assert card(events,'experiments.draft_presentation'),events[-1]
    record = base._read(sid)
    assert record['revision']==2 and record['review_turn']
    assert record['document']['test_usage']=='none' and not record['document'].get('test')
    assert record['document']['preprocessing'][0]['op']=='snv'
    assert base.tasks.latest(sid) is None and base.study.latest(sid) is None


def test_annotation_history_cannot_reinstate_old_save_status():
    import json
    from spectrumagent.agent.conversation import _message, model_tool_content
    def historical(tool, summary):
        entry = _message('step', {'tool':tool, 'status':'ok', 'result_summary':summary})
        return json.loads(entry['content'])['recorded_tool_result']['summary']
    stale = {'sample_1_status':'need_annotation','annotated_count':0,'training_entry':'unknown'}
    assert historical('workspace.current', stale)=={'historical':True,'refresh':'workspace.current'}
    assert 'dataset_1_workflow_status' not in historical('datasets.list', {'dataset_1_workflow_status':'ready'})
    raw = dict(topic='results', total=12, ready=12, saved=11, dirty=1, review=False,
               unverified='private', query_binding='secret', local_answer='private', job_ref='secret')
    current = json.loads(model_tool_content('annotations.observe', json.dumps(raw)))
    assert current['saved']==11 and current['dirty']==1 and current['ready']==12
    assert not {'review','unverified','job_ref','query_binding','local_answer'} & current.keys()
    prior = historical('annotations.observe', raw)
    assert prior['historical'] and not {'dirty','saved','saved_basis'} & prior.keys()


def test_cost_breakdown_and_older_goals_have_separate_privacy_boundaries():
    import json
    from types import SimpleNamespace
    from spectrumagent.agent.conversation import _older_exchange
    from spectrumagent.agent.workflow_messages import RequestMessages
    from spectrumagent.agent.request_cost import inputs

    history = [
        dict(role='user', content='窗口 7 改为 5，先 SG 后 SNV，不训练。'),
        dict(role='assistant', tool_calls=[dict(id='1', function=dict(name='experiments.draft_get',
             arguments='{}'))]),
        dict(role='tool', tool_call_id='1', content=json.dumps(dict(revision=4, details='hidden'*100))),
    ]
    compact = _older_exchange(history)
    assert compact[0]==history[0] and 'hidden' not in str(compact)
    assert json.loads(compact[1]['content'])['historical_steps']==[dict(tool='experiments.draft_get', revision=4)]
    request = RequestMessages(SimpleNamespace(names=set()))
    request.add('core','不训练','core')
    request.add('draft.edit','保留零值')
    request.fact('project',dict(experiment_draft={'revision':4},inference_draft={'revision':3}))
    request.extend(history,'history')
    seen=set()
    first, second = [inputs(request,[],previous=seen) for _ in range(2)]
    assert first['repeated_across_rounds']==0 < second['repeated_across_rounds']
    assert sum(first['parts'].values()) == first['input_estimate']
    assert first['rules_by_block']['draft.edit'] > 0
    assert {'training','inference','historical_calls','historical_results'} <= first['parts'].keys()
    assert all(term not in str(second) for term in ('窗口','hidden','不训练','保留零值'))


def test_paired_training_then_edit(single_app, tmp_path):
    from test_single_loop_agent import pairing_inputs
    fields = pairing_inputs(tmp_path)
    sid = owner(single_app)
    base = single_app.state.agent_tools.experiment_dialogue
    text = '检查外部 ENVI ROI 配对，' + '，'.join(f'{k} "{v[0]}"' for k,v in fields.items())
    preview = send(single_app,sid,text,Model(tool('experiments.pairing_preview', {
        'train_images':['S1'],'train_annotations':['S2'],'test_images':['S3'],'test_annotations':['S4']})))
    assert card(preview,'experiments.pairing_preview')['paired_training_available']
    def edit(messages,tools):
        record = base._read(sid)
        assert record['document']['split_id']
        return tool('experiments.draft_update',dict(expected_revision=record['revision'],
                                                    additional_metrics=['weighted_f1']))
    model = Model(tool('experiments.paired_training_prepare',dict(continue_planning=True)),edit)
    events = send(single_app,sid,'用核对过的配对建稿，加加权F1，别训练。',model)
    result = card(events,'experiments.paired_training_prepare')
    assert result and card(events,'experiments.draft_update'),events[-1]
    record = base._read(sid)
    assert record['revision']==result['revision']+1
    assert record['document']['additional_metrics']==['weighted_f1']
    assert not base.tasks.latest(sid)


ROI_REQUEST = ('用原图 ROI 建稿：18 张标注图，按文件夹分类，区域均值 region_mean，'
               'plsda(n_components=3)，波长裁剪 1100–1600 nm，不设每类上限，直接打开新草稿，不要再确认。')


def roi_workspace(app, tmp_path, monkeypatch):
    import json
    import numpy as np
    from spectral.io import envi
    import test_workspace_training

    def source(root, count):
        images, annotations = root/'images', root/'regions'
        annotations.mkdir()
        for i in range(count):
            name = ('pe','pet')[i % 2]
            folder = images/name
            folder.mkdir(parents=True, exist_ok=True)
            header = folder/f'plastic{i}.hdr'
            cube = np.random.default_rng(i).uniform(.1, .8, (8, 8, 15)).astype(np.float32)
            envi.save_image(str(header), cube, ext='.dat',
                            metadata={'wavelength':list(range(1000,1701,50)), 'wavelength units':'nm'})
            doc = dict(source_hdr=str(header), imagePath=header.with_suffix('.png').name,
                       imageHeight=8, imageWidth=8, shapes=[
                           dict(label=name, shape_type='rectangle', points=[[0,0],[2,7]]),
                           dict(label=name, shape_type='rectangle', points=[[4,0],[7,7]])])
            (annotations/f'plastic{i}.json').write_text(json.dumps(doc), encoding='utf8')
        return images, annotations

    monkeypatch.setattr(test_workspace_training, 'source', source)
    sid, base, _ = imported(app, tmp_path, 18, prepare_training=False)
    app.state.agent_sessions.activate(sid)
    return sid, base


PREPARE_ROI = 'experiments.workspace_training_prepare'


def roi_options(count=18):
    return dict(saved_images=True, expected_count=count, class_source='folder',
                extraction=dict(region_method='region_mean', max_per_class=None),
                model=dict(kind='plsda', n_components=3), axis=dict(kind='crop', start_nm=1100, stop_nm=1600))


def check_roi_plan(base, sid, events):
    assert card(events,'experiments.draft_presentation'), [(k,v.get('code'),(v.get('question') or v.get('content') or '')[:180]) for k,v in events]
    record = base._read(sid)
    assert record and record['revision'] == 1 and record['active']
    doc = record['document']
    assert len(doc['workspace_selection']) == len(doc['train']['members']) == 18
    assert {c['name'] for c in doc['classes']} == {'pe','pet'}
    assert doc['train']['region_method'] == 'region_mean'
    assert doc['train']['evaluation_unit'] == 'region' and not doc['train'].get('max_per_class')
    assert doc['model'].get('kind','plsda') == 'plsda' and doc['model']['n_components'] == 3
    assert list(base.native_wavelengths(doc)) == list(range(1100,1601,50))
    assert not base.tasks.latest(sid) and not base.study.latest(sid)
    displayed = card(events, 'experiments.draft_presentation')
    assert '1100–1600 nm' in displayed['draft_summary']
    assert '按文件夹分类' in displayed['draft_workspace_notes']
    assert '确认修改训练草稿' not in str(events)
    return record


def test_configure_saved_roi_in_one_revision_and_edit_in_place(single_app, tmp_path, monkeypatch):
    sid, base = roi_workspace(single_app, tmp_path, monkeypatch)

    def submit(messages, tools):
        fn = next(t['function'] for t in tools if t['function']['name'] == PREPARE_ROI)
        assert set(roi_options()) <= fn['parameters']['properties'].keys()
        # An explicit classifier takes precedence over the data-only switch.
        return tool(PREPARE_ROI, dict(roi_options(), no_defaults=True))

    model = Model(submit)
    original = check_roi_plan(base, sid, send(single_app, sid, ROI_REQUEST, model))
    assert len(model.requests) == 2 and 'draft_images' not in str(model.requests[-1][0])
    assert list(base._config(original, training_only=True).wavelengths_nm) == list(range(1100,1601,50))
    assert original['document'].get('test_usage') != 'none'
    edit = 'experiments.draft_update'
    def update(**patch):
        return Model(tool(edit, dict(expected_revision=base._read(sid)['revision'], **patch)))
    changed = send(single_app, sid, '把潜变量改成 4，其他都不动。', update(model={'n_components':4}))
    second = base._read(sid)
    assert second['revision'] == 2 and card(changed, 'experiments.draft_presentation')
    doc = original['document']
    assert second['document'] == dict(doc, model=dict(doc['model'], n_components=4))
    send(single_app, sid, '仍用4个潜变量。', update(model={'n_components':4}))
    assert base._read(sid) == second
    send(single_app, sid, '撤销上一步', update(undo=True))
    assert base._read(sid)['document'] == doc
    modified = send(single_app, sid, '潜变量改为4，范围改回1050到1650，不留测试集。',
                    update(model={'n_components':4}, axis=dict(kind='crop',start_nm=1050,stop_nm=1650),test_usage='none'))
    current = base._read(sid)
    assert card(modified,'experiments.draft_presentation') and current['revision']==4
    assert current['document']['model']['n_components']==4
    assert current['document']['workspace_selection']==original['document']['workspace_selection']
    assert current['document']['train']['region_method']=='region_mean'
    assert list(base.native_wavelengths(current['document']))==list(range(1050,1651,50))
    # The explicit fit-only choice makes the actual run configuration available.
    config = base._config(current)
    assert list(config.wavelengths_nm) == list(range(1050,1651,50))
    assert config.train.region_method == 'region_mean' and config.model.n_components == 4
    assert len(config.train.members) == 18 and config.train.max_per_class is None
    assert current['review_turn'] and current['review_turn']!=original['review_turn']
    assert not base.tasks.latest(sid)


def test_roi_native_fit_archive_predict_and_export(single_app, tmp_path, monkeypatch):
    from io import BytesIO
    import json
    from zipfile import ZipFile
    from test_single_loop_agent import journaled
    from test_csv_unified_workflow import wait_task, wait

    sid, base = roi_workspace(single_app, tmp_path, monkeypatch)
    def action(**values):
        return journaled(single_app, sid, {'ui_action': values}, Model())

    plan = check_roi_plan(base, sid, send(single_app, sid, ROI_REQUEST, Model(tool(PREPARE_ROI, roi_options()))))
    modified = send(single_app, sid, '预留最后两张仅推理，其余只训练，不设测试。', Model(tool(
        'experiments.draft_update', dict(expected_revision=plan['revision'], inference_numbers=[17,18], test_usage='none'))))
    assert card(modified, 'experiments.draft_presentation')['draft_ready']
    ready = base._read(sid)
    confirm = dict(kind='experiment_confirm', revision=ready['revision'], review_token=ready['review_turn'])
    job = card(action(**confirm), 'experiments.run')
    trained = wait_task(base.tasks, sid, job['experiment_task_id'])
    assert trained['status'] == 'succeeded', trained
    model = trained['experiment_id']
    archived = base.service.get(model)['config']
    assert archived['wavelengths_nm'] == list(range(1100,1601,50))
    assert archived['model']['n_components'] == 3 and archived['train']['region_method'] == 'region_mean'
    assert len(archived['train']['members']) == 16 and archived['test'] is None
    assert base.service.artifact(model, 'model.joblib').stat().st_size
    replay = card(action(**confirm), 'experiments.run')
    assert replay['experiment_task_id'] == job['experiment_task_id'] and replay['status'] == 'succeeded'
    assert base.tasks.latest(sid) == job['experiment_task_id']
    result = action(kind='inference_from_reserve', experiment_id=model)
    review = json.loads(card(result, 'experiments.inference_presentation')['inference_card_json'])
    if not review['ready']:
        result = action(kind='inference_probe', action='disable', revision=review['revision'], probe_id=review['probe_id'])
        review = json.loads(card(result, 'experiments.inference_presentation')['inference_card_json'])
    assert review['ready'] and base.inference.read(sid)['document']['model_id'] == model
    submitted = action(kind='inference_confirm', revision=review['revision'], review_token=review['review_token'])
    run_id = card(submitted, 'experiments.inference_run')['inference_run_id']
    service = base.inference.service
    assert wait(service, model, run_id)['status'] == 'succeeded'
    output = BytesIO()
    service.export(model, run_id, output=output)
    with ZipFile(output) as archive:
        assert json.loads(archive.read('result.json'))['run_id'] == run_id
        assert len([p for p in archive.namelist() if p.endswith('.npz')]) == 2


def test_initial_roi_config_never_persists_a_partial_or_wrong_scope(single_app, tmp_path):
    sid, base, _ = imported(single_app, tmp_path, prepare_training=False)
    single_app.state.agent_sessions.activate(sid)
    before = base._read(sid)
    for change in (dict(expected_count=18), dict(class_source='folder'), dict(model={'n_components':0}),
                   dict(axis=dict(kind='crop',start_nm=1200,stop_nm=1250)), dict(preprocessing=[dict(op='savgol',window=4,polyorder=2)])):
        args = {**roi_options(6), 'class_source':'annotation', 'axis':dict(kind='crop',start_nm=1000,stop_nm=1040), **change}
        events = send(single_app,sid,'用标注图建方案。',Model(tool(PREPARE_ROI,args)))
        assert not card(events, 'experiments.draft_presentation') and not base.tasks.latest(sid)
        assert base._read(sid) == before


def test_updated_plan_invalidates_former_training_ticket(single_app,tmp_path):
    from test_single_loop_agent import journaled, seeded
    sid, base, _, _ = seeded(single_app,tmp_path)
    single_app.state.agent_sessions.activate(sid)
    from uuid import uuid4
    old = base.presented(sid, str(uuid4()))
    assert old['can_run'] and old['review_token']
    change = tool('experiments.draft_update',dict(expected_revision=old['revision'], name='新方案'))
    events = send(single_app,sid,'把训练方案名称改成新方案。',Model(change))
    new = base._read(sid)
    assert card(events, 'experiments.draft_presentation') and new['revision']==old['revision']+1
    assert new['review_turn'] and new['review_turn']!=old['review_token']
    for rev in (old['revision'],new['revision']):
        action = dict(kind='experiment_confirm',revision=rev,review_token=old['review_token'])
        refused = journaled(single_app,sid,dict(ui_action=action),Model())
        assert not card(refused,'experiments.run') and not base.tasks.latest(sid)
        assert base._read(sid)==new


def test_describe_ambiguous_and_incomplete_sampling_drafts():
    from spectrumagent.agent.workflow_display import describe
    from spectrumagent.agent.workflow_rules import Decision, Target

    ambiguous = Decision('confirm', None, 'choose', 'TARGET_AMBIGUOUS')
    assert describe(ambiguous) == '请明确选择要处理的对象。'
    sampling = Target('project', 'session', 'sampling', 'draft', 'draft')
    incomplete = Decision('review', sampling, 'needs_input', 'DRAFT_INCOMPLETE', missing=('draft_inputs',))
    assert describe(incomplete) == '请按采样卡提示在对话中补充取谱参数。'


def test_reopen_parallel_drafts_rejects_old_cards_and_preserves_other_reviews(single_app, tmp_path):
    from uuid import uuid4
    from backend.identity import EngineIdentity
    from spectrumagent import projects
    from spectrumagent.app import create_app
    from spectrumagent.experiments.schema import ExperimentConfig
    from spectrumagent.experiments.session_state import snapshot
    from test_experiment_inference import input_file, prepare
    from test_single_loop_agent import journaled, seeded

    sid, base, config, _ = seeded(single_app, tmp_path)
    project = projects.session_project(base.database, sid)
    model = base.service.run(ExperimentConfig.model_validate(config))['experiment_id']
    training = base.presented(sid, str(uuid4()))
    assert training['can_run']
    prepare(base.inference, sid, model, input_file(tmp_path)[0])
    inference = base.confirmation(sid, 'inference')
    assert inference
    base.study.prepare_structured(sid, str(uuid4()), dict(folds=2, profiles=['raw'],
                                  normalizations=['none'], components_min=1, components_max=1))
    old = base.study.draft_summary(sid)
    base.study.prepare_structured(sid, str(uuid4()), dict(edit=True, seed=71))
    current = base.study.draft_summary(sid)
    assert current['study_preview_id'] != old['study_preview_id']

    app = create_app(base.service.paths, EngineIdentity())
    app.state.agent_sessions.activate(sid)
    restored = app.state.agent_tools.experiment_dialogue

    def action(kind, **args):
        return journaled(app, sid, {'ui_action': dict(kind=kind, **args)}, Model())

    def check_pending():
        state = snapshot(restored.database, sid, project_id=project)
        assert state['study']['preview_pending'] and state['study']['study_id'] == current['study_preview_id']
        assert state['inference']['review_token'] == inference[2]
        assert state['training_draft']['active'] and state['training_draft']['review_token'] is None
        assert restored.study.draft_summary(sid) == current
        assert not restored.study.latest(sid) and not restored.tasks.latest(sid)
        assert not restored.inference.read(sid)['run_id']

    check_pending()
    query = Model(tool('experiments.session_summary', {}), say('还有方案在等待核对。'))
    events = send(app, sid, '有哪些方案还留在这里？', query)
    assert card(events, 'experiments.session_summary')['pending_count'] == 3
    check_pending()
    action('experiment_confirm', revision=training['revision'], review_token=training['review_token'])
    for kind in ('study_cancel', 'study_confirm'):
        action(kind, study_preview_id=old['study_preview_id'])
        check_pending()
    closed = action('study_cancel', study_preview_id=current['study_preview_id'])
    assert card(closed, 'experiments.study_preview_cancelled') == {}
    assert restored.study.draft_summary(sid) is None
    fresh = restored.confirmation(sid, 'experiment')
    assert fresh and fresh[1] == training['revision'] and fresh[2] != training['review_token']
    action('experiment_confirm', revision=training['revision'], review_token=training['review_token'])
    assert restored.confirmation(sid, 'experiment') == fresh and not restored.tasks.latest(sid)
    assert restored.confirmation(sid, 'inference') == inference and not restored.inference.read(sid)['run_id']


def test_saved_images_alone_do_not_force_an_extra_planning_call(single_app, tmp_path):
    sid, base, _ = imported(single_app, tmp_path, prepare_training=False)
    single_app.state.agent_sessions.activate(sid)
    before = base._read(sid)
    for query, first, answer in (
        ('当前有没有草稿？', tool('experiments.draft_get',{}), '没有训练草稿。'),
        ('可以使用哪些输入？', enable('experiment','inputs'), '可使用已标注图片。'),
    ):
        model = Model(first, say(answer), say('多余的规划。'))
        events = send(single_app, sid, query, model)
        assert len(model.requests)==2 and answer in events[-1][1]['content'], events[-1]
        tools = {t['function']['name']: t['function']['parameters']['properties'] for t in model.requests[0][1]}
        assert {'extraction','axis','model','preprocessing'} <= tools[PREPARE_ROI].keys()
        assert 'preprocessing_edits' not in tools['experiments.draft_update']
        assert base._read(sid)==before

    # An identical cached read must not trigger a further request after the model answers.
    model = Model(enable('experiment','draft'), tool('experiments.draft_get',{}),
                  tool('experiments.draft_get',{}), say('没有训练草稿。'), say('多余的规划。'))
    events = send(single_app, sid, '再核对一次草稿状态。', model)
    assert len(model.requests)==4 and '没有训练草稿。' in events[-1][1]['content'], events[-1]
    assert base._read(sid)==before


def test_absent_plan_read_can_continue_to_save_without_another_user_message(single_app,tmp_path):
    sid, base, _ = imported(single_app,tmp_path,prepare_training=False)
    single_app.state.agent_sessions.activate(sid)
    args = dict(roi_options(6), class_source='annotation', axis=dict(kind='crop', start_nm=1000, stop_nm=1040))
    model = Model(enable('experiment','draft'), tool('experiments.draft_get',{}), say('请点击卡片新建。'), tool(PREPARE_ROI,args))
    events = send(single_app,sid,'把这些标注图设置为区域均值，取前五个波段，潜变量3。',model)
    assert card(events,'experiments.draft_get')['state']=='absent'
    assert card(events,'experiments.draft_presentation') and '请点击卡片新建' not in str(events)
    assert base._read(sid)['revision']==1 and not base.tasks.latest(sid)
