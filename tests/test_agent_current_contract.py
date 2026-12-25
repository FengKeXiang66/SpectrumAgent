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
