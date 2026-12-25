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
        assert edits in {item['function']['name'] for item in tools}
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
