"""Chat CSV ingress, user-only publication and complete model egress checks."""
import json
from types import SimpleNamespace
from uuid import uuid4

import numpy as np
import pytest
from fastapi.testclient import TestClient

from spectrumagent.agent.single_loop import SingleLoop
from spectrumagent.agent.tools.experiments import DraftUpdate
from spectrumagent.agent.tool_policy import CORE_TOOLS

from test_csv_primary_store import application, commit, csv_env, external, workspace
from test_experiment_conversation import ChatResult, ScriptedModel, enable_kit, machine_for, patch_for, tool, wait_task
from test_workspace_training import imported as import_workspace_images


PROBE = 'experiments.csv_probe'
DRAFT = 'experiments.csv_import_draft'
CARD = 'experiments.csv_import_presentation'
VALUES = {'wavelength_unit':'nm', 'values_stage':'reflectance', 'batch_col_ref':'C2'}
URL = '/api/v1/agent'


def fixture_csv(tmp_path, *, labels=True, filename='PrivateSourceLabel.csv'):
    names = ['sample_id','batch'] + [str(374.14 + i * 5) for i in range(13)]
    if labels:
        names += ['人工判定','设备判定']
    rows = [
        [f'PrivateSample{i}',f'PrivateBatch{i//2}'] + [f'{i}{j:02}.873912' for j in range(13)]
        + (['PrivateClassA' if i%2 else 'PrivateClassB','PrivateDevice'] if labels else [])
        for i in range(8)
    ]
    path = tmp_path/filename
    path.write_text('\n'.join(','.join(row) for row in [names,*rows])+'\n',encoding='utf-8')
    return path, names, rows


def stream(response):
    assert response.status_code == 200, response.text
    return [(part.splitlines()[0][7:],json.loads(part.splitlines()[1][6:]))
            for part in response.text.strip().split('\n\n') if part.strip()]


def step(events, tool_name):
    return next(p['result_summary'] for kind,p in events if kind=='step' and p['tool']==tool_name)


def send(client, caller, **body):
    return stream(client.post(f'{URL}/sessions/{caller.session_id}/messages',
                              json={'request_id':str(uuid4()), **body}))


def action(card):
    return dict(kind='csv_import_confirm',operation_ref=card['operation_ref'],review_token=card['review_token'])


@pytest.mark.parametrize('message', [
    '"{path}"',
    '"{path}" 能否帮我导入做列映射',
    '"{path}" 最后一列是人工标注，导入后按样品分组划分',
    '导入 "{path}" 并做列映射',
    '"{path}" 做回归，先按 5 nm 重采样，用 SNV 和 PLSR',
])
def test_cold_quoted_csv_is_bound_before_first_model_call(csv_env,tmp_path,message):
    app,_,caller=csv_env
    path,_,rows=fixture_csv(tmp_path,filename='spectra and reference parameters.csv')
    probe=tool(PROBE,{'source_ref':'S1'})
    model=ScriptedModel(probe,tool(DRAFT,{'source_ref':'S1'}))
    events=list(machine_for(app,caller.session_id,model).message(content=message.format(path=path)))
    messages,tools=model.requests[0]
    assert any('不得跳过导入直接调用 experiments.draft_update' in m['content']
               and '待用户确认导入后' in m['content'] for m in messages if m['role']=='system')
    assert next(m['content'] for m in messages if m['role']=='user')==message.format(path=path).replace(f'"{path}"','S1')
    assert {PROBE,DRAFT} <= {item['function']['name'] for item in tools}
    contexts=[json.loads(m['content']) for m in messages if m['role']=='system' and m['content'].startswith('{')]
    assert any(ctx.get('input_sources')=={'S1':'csv'} for ctx in contexts)
    assert step(events,CARD)['source_ref']=='S1'
    outbound=json.dumps(model.requests,ensure_ascii=False)
    for secret in (str(path),path.name,rows[0][0],rows[0][1],rows[0][2],rows[-1][14],rows[0][15],rows[0][16]):
        assert json.dumps(secret,ensure_ascii=False)[1:-1] not in outbound,secret


def test_negative_csv_request_keeps_cold_tool_set(csv_env,tmp_path):
    app,_,caller=csv_env
    path,_,_=fixture_csv(tmp_path)
    model=ScriptedModel(ChatResult(content='已了解。',finish_reason='stop'))
    events=list(machine_for(app,caller.session_id,model).message(content=f'不要导入 "{path}"'))
    assert events[-1][0]=='done'
    assert {item['function']['name'] for item in model.requests[0][1]}==CORE_TOOLS
    assert app.state.agent_tools.experiment_dialogue._read(caller.session_id) is None


def test_redact_masks_long_csv_filename_before_its_suffix():
    # Force the unsafe iteration order so this regression is independent of hash seeds.
    loop=SimpleNamespace(sources={},csv_names=('data.csv','client_data.csv'))
    assert SingleLoop.redact(loop,'client_data.csv 和 data.csv')=='本地 CSV 文件 和 本地 CSV 文件'


def test_csv_review_question_lists_specific_safe_blockers(csv_env,tmp_path):
    app,_,caller=csv_env
    path,names,rows=fixture_csv(tmp_path)
    batch_column=names.index('batch')
    for row in [names,*rows]:
        del row[batch_column]
    path.write_text('\n'.join(','.join(row) for row in [names,*rows])+'\n',encoding='utf-8')
    model=ScriptedModel(tool(PROBE,{'source_ref':'S1'}),tool(DRAFT,{'source_ref':'S1'}))
    events=list(machine_for(app,caller.session_id,model).message(content=f'"{path}"'))
    review=step(events,CARD)
    kind,reply=events[-1]
    assert kind=='clarify' and not review['ready']
    question=reply['question']
    assert all(text in question for text in (
        'C15 人工判定','C16 设备判定','波长单位','光谱值的物理含义','按普通数据保存'))
    for secret in (str(path),path.name,rows[0][0],rows[0][1],rows[0][-1],review['expected_sha256'],
                   'expected_sha256','operation_ref','review_token'):
        assert secret not in question,secret
    print(question)


@pytest.mark.parametrize('variant', ['lower-drive', 'forward-slashes'])
def test_cold_csv_windows_path_spelling_binds_s1(csv_env,tmp_path,variant):
    app,_,caller=csv_env
    path,_,_=fixture_csv(tmp_path,filename='spectra with spaces.csv')
    spelling=str(path)
    if variant=='lower-drive':
        spelling=spelling[0].lower()+spelling[1:]
    else:
        spelling=path.as_posix()
    model=ScriptedModel(tool(PROBE,{'source_ref':'S1'}),tool(DRAFT,{'source_ref':'S1'}))
    events=list(machine_for(app,caller.session_id,model).message(content=f'"{spelling}"'))
    assert next(m['content'] for m in model.requests[0][0] if m['role']=='user')=='S1'
    assert step(events,PROBE)['layout_kind']=='wide_spectral'
    assert step(events,CARD)['source_ref']=='S1'
    outbound=json.dumps(model.requests,ensure_ascii=False)
    assert json.dumps(spelling,ensure_ascii=False)[1:-1] not in outbound
    assert path.name not in outbound


def test_existing_windows_refs_match_separator_and_case_variants():
    loop=SingleLoop.__new__(SingleLoop)
    loop.sources={'experiment':{'S1':r'D:\example\spectra with spaces.csv'},
                  'inference':{'I1':'d:/example/spectra with spaces.csv'}}
    loop.csv_names={'spectra with spaces.csv'}
    loop.system=lambda kits: []
    raw='"d:/EXAMPLE/spectra with spaces.csv"'
    messages=loop.messages([{'role':'user','content':raw}],raw,{'experiment','inference'})
    assert messages[0]['content']=='同一输入源（推理引用 I1；实验引用 S1）'
    assert loop.redact(raw)=='S1'
    assert loop.redact('"D:/EXAMPLE/spectra with spaces.csv"')=='S1'


def test_non_csv_message_keeps_five_cold_tools(csv_env):
    app,_,caller=csv_env
    model=ScriptedModel(ChatResult(content='收到。',finish_reason='stop'))
    events=list(machine_for(app,caller.session_id,model).message(content='你好。'))
    assert events[-1][0]=='done'
    assert {item['function']['name'] for item in model.requests[0][1]}==CORE_TOOLS
    assert len(model.requests[0][1])==5


@pytest.mark.parametrize('message', ['请检查 "{path}" 的推理输入', '请用已有归档模型预测这批数据 "{path}"'])
def test_cold_csv_inference_preserves_i1_binding(csv_env,tmp_path,message):
    app,_,caller=csv_env
    path,_,_=fixture_csv(tmp_path,labels=False)
    name='experiments.inference_inspect'
    model=ScriptedModel(enable_kit('inference'),tool(name,{'source_ref':'I1'}),
                        ChatResult(content='已核对推理输入。',finish_reason='stop'))
    events=list(machine_for(app,caller.session_id,model).message(content=message.format(path=path)))
    assert {item['function']['name'] for item in model.requests[0][1]}==CORE_TOOLS
    messages,tools=model.requests[1]
    assert any(m['role']=='user' and 'I1' in m['content'] for m in messages)
    assert PROBE not in {item['function']['name'] for item in tools}
    assert step(events,name)['csv_files']==1
    assert app.state.agent_tools.experiment_dialogue._read(caller.session_id) is None


def test_work_session_does_not_auto_enable_experiment_for_csv(csv_env,tmp_path,monkeypatch):
    app,_,caller=csv_env
    path,_,_=fixture_csv(tmp_path)
    model=ScriptedModel(tool(PROBE,{'source_ref':'S1'}),tool(DRAFT,{'source_ref':'S1'}))
    review=list(machine_for(app,caller.session_id,model).message(content=f'"{path}"'))
    assert step(review,CARD)['stage']=='review'

    model=ScriptedModel(ChatResult(content='请使用全局会话。',finish_reason='stop'))
    machine=machine_for(app,caller.session_id,model)
    monkeypatch.setattr(machine.tools,'work',True)
    events=list(machine.message(content='继续核对列映射'))
    assert events[-1][0]=='done'
    assert not {PROBE,DRAFT} & {item['function']['name'] for item in model.requests[0][1]}


def test_new_csv_in_session_with_archived_experiment(csv_env,tmp_path):
    app,_,caller=csv_env
    owner=caller.session_id
    base=app.state.agent_tools.experiment_dialogue
    config,patch=patch_for(tmp_path)
    base.capture(owner,f'训练 "{config["train"]["paths"][0]}" 测试 "{config["test"]["paths"][0]}"')
    base.update(owner,DraftUpdate.model_validate(patch))
    base.presented(owner,'draft-review')
    events=list(machine_for(app,owner,ScriptedModel()).message(content='确认训练'))
    task=base.tasks.latest(owner)
    assert task,events
    assert wait_task(base.tasks,owner,task)['status']=='succeeded'
    old=base._read(owner)
    archive=base.service.folder(old['experiment_id'])
    artifacts={name:(archive/name).read_bytes() for name in ('config.json','result.json','status.json')}

    path,_,_=fixture_csv(tmp_path)
    model=ScriptedModel(tool(PROBE,{'source_ref':'S3'}),tool(DRAFT,{'source_ref':'S3'}))
    events=list(machine_for(app,owner,model).message(content=f'"{path}"'))
    assert next(m['content'] for m in reversed(model.requests[0][0]) if m['role']=='user')=='S3'
    assert step(events,CARD)['source_ref']=='S3'
    new=base._read(owner)
    assert new['sources']=={**old['sources'],'S3':str(path)}
    assert new['experiment_id']==old['experiment_id'] and new['document']==old['document']
    assert {name:(archive/name).read_bytes() for name in artifacts}==artifacts


def test_chat_csv_two_turn_mapping_commit_privacy_and_training(csv_env,tmp_path):
    from spectrumagent.agent.session_summary import session_summary
    app,worker,caller = csv_env
    def summary():
        return session_summary(app.state.agent_tools.experiment_dialogue, caller.session_id)
    path,names,rows = fixture_csv(tmp_path)
    model = ScriptedModel(tool(PROBE,{'source_ref':'S1'}),
                          tool(DRAFT,{'source_ref':'S1','next_intent':'training'}),
                          tool(DRAFT,{'source_ref':'S1','target_col_ref':'C16',**VALUES}),
                          ChatResult(content='已阅读安全摘要。',finish_reason='stop',tool_calls=[]),
                          ChatResult(content='已核对方案。',finish_reason='stop',tool_calls=[]))
    app.state.agent_llm_factory = lambda _:model
    with TestClient(app,headers={'Authorization':'Bearer '+app.state.testing_identity.token}) as client:
        def state():
            return client.get(f'{URL}/sessions/{caller.session_id}').json()['workflow_state']
        assert state()['stage'] == 'empty'
        first = step(send(client,caller,content=f'导入 "{path}"，文件叫 {path.name}'),CARD)
        assert state()['stage'] == 'csv_review' and not state()['csv_import']['ready']
        assert json.loads(summary()['pending_json']) == ['CSV 导入 · 待补充']
        assert path.name not in str(state()) and str(rows[0][0]) not in str(state())
        assert not first['ready'] and 'review_token' not in first
        assert {'target_column','wavelength_unit'} <= set(json.loads(first['needs_confirmation_json']))
        assert first['feature_col_start']=='C3' and first['sample_col_ref']=='C1'
        assert app.state.agent_tools.experiment_dialogue.csv_import.has_pending(caller.session_id)
        continuation = len(model.requests)
        second = step(send(client,caller,content='人工判定是标签，单位 nm，数值是反射率，batch 是采集批次。'),CARD)
        assert DRAFT in {item['function']['name'] for item in model.requests[continuation][1]}
        assert second['ready'], second
        assert state()['csv_import']['review_token'] == second['review_token']
        assert json.loads(summary()['pending_json']) == ['CSV 导入 · 待确认']
        assert all(value not in str(summary()) for value in (second['review_token'], second['operation_ref'], path.name))
        assert second['target_col_name']=='人工判定' and second['next_intent']=='training'
        assert second['sample_col_ref']=='C1' and second['feature_count']==13
        preview = client.post(f'{URL}/spectral-tables/probe-preview',json={
            'session_id':caller.session_id,'source_ref':'S1','expected_sha256':second['expected_sha256']})
        assert preview.status_code == 200,preview.text
        assert preview.json()['columns']==names and preview.json()['preview']==rows[:5]
        other = app.state.agent_sessions.create(project_id=caller.project_id)['id']
        foreign = client.post(f'{URL}/spectral-tables/probe-preview',json={'session_id':other,'source_ref':'S1'})
        assert foreign.status_code >= 400
        imported = step(send(client,caller,ui_action=action(second)),CARD)
        assert not app.state.agent_tools.experiment_dialogue.csv_import.has_pending(caller.session_id)
        assert state()['stage'] == 'csv_imported' and state()['csv_import']['table_id'] == imported['table_id']
        assert summary()['pending_count'] == 0
        assert state()['csv_import']['review_token'] is None
        assert imported['stage']=='imported' and imported['has_target'] and imported['next_intent']=='training'
        assert imported==step(send(client,caller,ui_action=action(second)),CARD)
        data = worker.store.read(imported['table_id'])
        np.testing.assert_array_equal(data.table.X, np.array([r[2:15] for r in rows],dtype=float))
        assert list(data.table.y) == [r[15] for r in rows]
        assert data.metadata.axis.wavelengths == [float(name) for name in names[2:15]]
        assert data.metadata.rows.sample_ids == [r[0] for r in rows]
        assert data.metadata.rows.batch_ids == [r[1] for r in rows]
        assert data.metadata.rows.grouping_basis == 'unknown'
        send(client,caller,content='你好。')
        from spectrumagent.agent.observations import READS
        from spectrumagent.agent.tool_catalog import ORCHESTRATION
        offered = {item['function']['name'] for item in model.requests[-1][1]}
        assert offered == CORE_TOOLS | READS | (ORCHESTRATION - {'experiments.workspace_training_prepare', 'preprocess.preview'})
        assert not offered.intersection({PROBE, DRAFT, 'experiments.draft_cancel'})
        train = send(client,caller,ui_action={'kind':'csv_start_training','table_id':imported['table_id']})
        assert step(train,'experiments.draft_presentation')['csv_selection']
        assert rows[0][15] in str(train)
        assert not any(kind=='step' and e['tool']=='experiments.run' for kind,e in train)
        send(client,caller,content='核对当前方案。')
        assert 'experiment_draft' in str(model.requests[-1][0])
    outbound = json.dumps(model.requests,ensure_ascii=False)
    for secret in (path.name,str(path),rows[0][0],rows[0][1],rows[0][2],rows[-1][14],
                   rows[0][15],rows[0][16],second['expected_sha256'],second['operation_ref'],second['review_token']):
        assert secret not in outbound, secret
    assert 'S1' in outbound


def test_csv_no_label_requires_declaration_and_then_offers_inference(csv_env,tmp_path):
    app,worker,caller=csv_env
    path,_,_=fixture_csv(tmp_path,labels=False)
    model=ScriptedModel(tool(PROBE,{'source_ref':'S1'}),
                        tool(DRAFT,{'source_ref':'S1',**VALUES}),
                        tool(DRAFT,{'source_ref':'S1','unlabeled_confirmed':True,'next_intent':'inference'}))
    app.state.agent_llm_factory=lambda _:model
    with TestClient(app,headers={'Authorization':'Bearer '+app.state.testing_identity.token}) as client:
        first=step(send(client,caller,content=f'导入 "{path}"，nm、反射率，batch 列为采集批次'),CARD)
        assert not first['ready'] and 'target_column' in json.loads(first['needs_confirmation_json'])
        continuation=len(model.requests)
        second=step(send(client,caller,content='这是无标签表，用于推理。'),CARD)
        assert DRAFT in {item['function']['name'] for item in model.requests[continuation][1]}
        assert second['ready'],second
        imported=step(send(client,caller,ui_action=action(second)),CARD)
        assert imported['has_target'] is False and imported['next_intent']=='inference'
        assert worker.store.read(imported['table_id']).metadata.targets.kind=='none'
        events=send(client,caller,ui_action={'kind':'inference_from_csv','table_id':imported['table_id']})
        assert any(kind=='clarify' and ('模型' in p['question'] or '方案' in p['question']) for kind,p in events),events


def test_csv_changed_bytes_reject_preview_and_confirm(csv_env,tmp_path):
    app,worker,caller=csv_env
    path,_,_=fixture_csv(tmp_path)
    model=ScriptedModel(tool(PROBE,{'source_ref':'S1'}),
                        tool(DRAFT,{'source_ref':'S1','target_col_ref':'C16',**VALUES}),
                        tool(PROBE,{'source_ref':'S1'}),tool(DRAFT,{'source_ref':'S1'}))
    app.state.agent_llm_factory=lambda _:model
    with TestClient(app,headers={'Authorization':'Bearer '+app.state.testing_identity.token}) as client:
        first=step(send(client,caller,content=f'"{path}"，人工判定是标签，单位 nm，反射率，batch 是批次'),CARD)
        assert first['ready'],first
        path.write_bytes(path.read_bytes().replace(b'.873912',b'.991321'))
        response=client.post(f'{URL}/spectral-tables/probe-preview',json={
            'session_id':caller.session_id,'source_ref':'S1','expected_sha256':first['expected_sha256']})
        assert response.status_code==409,response.text
        failed=send(client,caller,ui_action=action(first))
        assert any(kind=='error' and '重新探查' in data['detail'] for kind,data in failed),failed
        assert client.get(f"{URL}/spectral-tables").json()["tables"] == []
        continuation=len(model.requests)
        replacement=step(send(client,caller,content='重新探查这张表'),CARD)
        following = model.requests[continuation:]
        assert len(following) == 2
        assert all({PROBE, DRAFT} <= {item['function']['name'] for item in tools} for _, tools in following)
        assert not replacement['ready'] and 'source_changed' in json.loads(replacement['needs_confirmation_json'])
        assert client.get(f"{URL}/spectral-tables").json()["tables"] == []


def test_successful_probe_without_card_does_not_enable_csv_next_turn(csv_env, tmp_path):
    app, _, caller = csv_env
    path, _, _ = fixture_csv(tmp_path)
    reply = ChatResult(content='已核对。', finish_reason='stop')
    model = ScriptedModel(tool(PROBE, {'source_ref':'S1'}), reply, reply)
    first = list(machine_for(app, caller.session_id, model).message(content=f'"{path}"'))
    assert step(first, PROBE) and first[-1][0] == 'done'
    second = list(machine_for(app, caller.session_id, model).message(content='查看当前会话状态'))
    assert second[-1][0] == 'done'
    _, after_probe, next_turn = [{t['function']['name'] for t in tools} for _, tools in model.requests]
    assert {PROBE, DRAFT} <= after_probe
    assert not {PROBE, DRAFT} & next_turn


def test_csv_review_state_isolates_annotation_authorization(csv_env,tmp_path):
    app,_,caller=csv_env
    path,_,_=fixture_csv(tmp_path)
    owner=caller.session_id
    reply=ChatResult(content='已核对声明。',finish_reason='stop')
    model=ScriptedModel(tool(PROBE,{'source_ref':'S1'}),tool(DRAFT,{'source_ref':'S1'}),reply,reply,reply)
    machine=machine_for(app,owner,model)
    initial=list(machine.message(content=f'"{path}"'))
    assert step(initial,CARD)['stage']=='review'
    for message in ('保存为普通数据','按普通表保存，第 5 列当标签','存成普通数据'):
        events=list(machine.message(content=message))
        assert events[-1][0]=='done',events
        state=machine.store.context(owner)
        assert not state.get('operation_authorization') and not state.get('annotation_pending_target')

    image_fixture=tmp_path/'images-for-authorization'
    image_fixture.mkdir()
    import_workspace_images(app,image_fixture,count=2,prepare_training=False)
    cube=app.state.dataset_registry.catalog()['datasets'][0]['id']
    for message,operation in (('用 SAM 标注画布','sam'),('生成超像素','prepare')):
        state={}
        machine.tools.capture_intent(f'对当前这张图{message}',{'cube_id':cube},state)
        assert operation in state['operation_authorization']['operations']


def test_csv_card_update_is_incremental_and_does_not_call_model_or_import(csv_env,tmp_path):
    app,worker,caller=csv_env
    path,_,_=fixture_csv(tmp_path,labels=False)
    model=ScriptedModel(tool(PROBE,{'source_ref':'S1'}),tool(DRAFT,{'source_ref':'S1','batch_col_ref':'C2'}))
    app.state.agent_llm_factory=lambda _:model
    with TestClient(app,headers={'Authorization':'Bearer '+app.state.testing_identity.token}) as client:
        first=step(send(client,caller,content=f'"{path}"'),CARD)
        update=dict(kind='csv_import_update',source_ref='S1',expected_sha256=first['expected_sha256'])
        messages=f'{URL}/sessions/{caller.session_id}/messages'
        for invalid in (update,{**update,'target_col_ref':'C3','unlabeled_confirmed':True}):
            assert client.post(messages,json={'ui_action':invalid,'request_id':str(uuid4())}).status_code==400
        previous=len(model.requests)
        partial=send(client,caller,ui_action={**update,'wavelength_unit':'nm'})
        assert partial[-1][0]=='clarify' and '光谱值的物理含义' in partial[-1][1]['question']
        assert step(partial,CARD)['wavelength_unit']=='nm'
        ready=step(send(client,caller,ui_action={**update,'unlabeled_confirmed':True,'values_stage':'reflectance'}),CARD)
        assert ready['ready'] and ready['wavelength_unit']=='nm' and ready['batch_col_ref']=='C2'
        assert client.get(f'{URL}/spectral-tables').json()['tables']==[]
        imported=step(send(client,caller,ui_action=action(ready)),CARD)
        assert imported['stage']=='imported' and imported['has_target'] is False
        assert worker.store.read(imported['table_id']).metadata.targets.kind=='none'
        rejected=send(client,caller,ui_action={**update,'values_stage':'absorbance'})
        assert any(kind=='error' and data['code']=='CSV_REVIEW_STALE' for kind,data in rejected)
        assert len(model.requests)==previous


def test_csv_card_update_rejects_changed_file_without_mutating_review(csv_env,tmp_path):
    app,_,caller=csv_env
    path,_,_=fixture_csv(tmp_path)
    model=ScriptedModel(tool(PROBE,{'source_ref':'S1'}),tool(DRAFT,{'source_ref':'S1'}))
    app.state.agent_llm_factory=lambda _:model
    service=app.state.agent_tools.experiment_dialogue.csv_import
    with TestClient(app,headers={'Authorization':'Bearer '+app.state.testing_identity.token}) as client:
        first=step(send(client,caller,content=f'"{path}"'),CARD)
        before=service.read(caller.session_id,'S1')
        path.write_bytes(path.read_bytes().replace(b'.873912',b'.991321'))
        events=send(client,caller,ui_action={
            'kind':'csv_import_update','source_ref':'S1','expected_sha256':first['expected_sha256'],'wavelength_unit':'nm'})
        assert any(kind=='error' and data['code']=='CSV_REVIEW_STALE' and '重新探查' in data['detail']
                   for kind,data in events),events
        assert service.read(caller.session_id,'S1')==before
        assert len(model.requests)==2


def test_auxiliary_path_is_probed_but_cannot_publish(csv_env,tmp_path,monkeypatch):
    app,worker,caller=csv_env
    path=tmp_path/'groups.csv'
    path.write_text('sample_id,group,split\nA,GA,train\nB,GB,test\n',encoding='utf-8')
    model=ScriptedModel(tool(PROBE,{'source_ref':'S1'}),tool(DRAFT,{'source_ref':'S1'}))
    machine=machine_for(app,caller.session_id,model)
    events=list(machine.message(content=f'"{path}"'))
    assert step(events,PROBE)['layout_kind']=='auxiliary_table'
    assert not step(events,CARD)['ready']
    from spectrumagent.agent import router
    original=router.experiment
    seen=[]
    def watch(*args,**kwargs):
        seen.append(kwargs)
        return original(*args,**kwargs)
    monkeypatch.setattr(router,'experiment',watch)
    requests_before=len(model.requests)
    list(machine.message(content=f'提供分组表 "{path}"'))
    assert seen==[{'group_split':True}]
    assert len(model.requests)==requests_before


def test_chat_csv_accepts_verified_native_package(csv_env,tmp_path):
    app,worker,caller=csv_env
    identifier=commit(csv_env,external(csv_env,tmp_path))['dataset']['id']
    package=tmp_path/'package'
    package.mkdir()
    for name in ('data.csv','metadata.json','evidence.json'):
        (package/name).write_bytes(worker.store.download(identifier,name))
    model=ScriptedModel(enable_kit('experiment'),tool(PROBE,{'source_ref':'S1'}),
        tool(DRAFT,{'source_ref':'S1','ordinary_without_complete_batches':True,'next_intent':'inference'}))
    app.state.agent_llm_factory=lambda _:model
    with TestClient(app,headers={'Authorization':'Bearer '+app.state.testing_identity.token}) as client:
        review=step(send(client,caller,content=f'导入 "{package / "data.csv"}"，按普通数据保存，用于推理。'),CARD)
        assert review['layout_kind']=='canonical_sa_csv_3' and review['ready'],review
        imported=step(send(client,caller,ui_action=action(review)),CARD)
        assert imported['has_target'] is False
        np.testing.assert_array_equal(worker.store.read(imported['table_id']).table.X,[[1,2],[3,4]])
