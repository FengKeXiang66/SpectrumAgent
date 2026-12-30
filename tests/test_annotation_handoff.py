"""Finishing annotation opens the current batch's configuration, without running it."""
import json
from uuid import uuid4

import pytest

from test_experiment_conversation import application, workspace
from test_ui_actions import action, client, no_llm, step
from test_workspace_training import imported
from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.agent.step_plan import initialize
from spectrumagent.agent.tools.experiments import DraftUpdate
from spectrumagent.agent.ui_actions import AnnotationComplete
from pydantic import ValidationError


@pytest.mark.parametrize('source,preset', [('table', None), ('table', 'snv'), ('images', None), ('images', 'snv')])
def test_saved_intake_sampling_preserves_measurement_review_and_workspace_draft(application, client, tmp_path, source, preset):
    import time
    from test_experiment_conversation import ScriptedModel, tool
    from test_workspace_training import request
    from spectrumagent.extraction.sampling import Confirm

    from spectrumagent.api.project_paths import set_project_paths
    paths=application.state.experiments.paths
    with connect_database(paths.database) as db:
        project=projects.current(db)
    set_project_paths(paths,project,'',str(tmp_path/'outputs'))
    sid, base, _ = imported(application, tmp_path, 4, prepare_training=False)
    native = application.state.extraction.sampling
    caller = native.caller(sid)
    model = ScriptedModel(tool('experiments.sampling_draft', {'purpose':'classify','current_batch':True}))
    events = request(application, sid, model, content='想区分这批图片里不同品种，先帮我选合适的采样方案')
    assert 'experiments.sampling_draft' in {item['function']['name'] for item in model.requests[0][1]}
    review = native.current_card(caller)
    assert review and review['status']=='review', events
    assert review['images']==4 and review['spec']['method']=='region_mean'
    assert sorted(review['class_sources'].values())==[2,2]
    assert review['intake_origin']['count']==4
    assert base.tasks.latest(sid) is None and base.study.latest(sid) is None
    native.action(caller,Confirm(kind='sampling_confirm', review_token=review['review_token'],
                                 ordinary_without_complete_batches=True))
    for _ in range(600):
        result=native.current_card(caller)
        if result['status']!='running':
            break
        time.sleep(.05)
    assert result['status']=='succeeded', result.get('error')
    assert result['quality_check']['sources'] == 4
    assert result['shape']==[review['estimated_rows'],6]
    assert set(result['exports'])=={'csv'}
    # A successful extraction does not establish reflectance. The managed
    # table can now supply an exploratory draft without a unit conversion.
    assert result['measurement_pending']
    data=application.state.extraction.store.read(result['table_id'])
    assert data.metadata.rows.grouping_basis=='source' and len(set(data.metadata.rows.group_ids))==4
    options = {'preset':preset} if preset else {}
    if preset:
        import numpy as np
        from spectrumagent.extraction.sampling import SpectrumPreviewQuery
        from spectrumagent.data import DataError
        query = SpectrumPreviewQuery(session_id=sid, review_token=review['review_token'],
            table_id=result['table_id'], preset=preset, acknowledge_development=True)
        for change in [dict(review_token='obsolete'), dict(table_id=str(uuid4()))]:
            with pytest.raises(DataError, match='采样结果已变化'):
                native.preview_spectrum(caller, query.model_copy(update=change))
        assert not (base._read(sid) or {}).get('document')
        url='/api/v1/agent/extractions/current'
        assert client.post(url, json=query.model_dump(exclude={'acknowledge_development'})).status_code in (400,422)
        response=client.post(url, json=query.model_dump())
        assert response.status_code==200, response.text
        preview=response.json()
        with connect_database(paths.database) as db:
            uses=db.execute("SELECT scope_json FROM csv_preprocess_use WHERE operation LIKE 'development:%'").fetchall()
        assert len(uses)==1
        use=json.loads(uses[0][0])
        assert use['table']==result['table_id'] and len(use['images'])==1
        assert int(use['mask'],16).bit_count()==1
        values = data.X[0].astype(float)
        np.testing.assert_allclose(preview['original'], values)
        np.testing.assert_allclose(preview['processed'], (values-values.mean())/values.std(ddof=1))
        assert preview['bands']==[1,2,3,4,5,6]
        assert native.current_card(caller)==result
    if source == 'table':
        events=action(client,sid,'csv_start_training',table_id=result['table_id'],**options)
        assert step(events, 'experiments.draft_presentation')['draft_revision']>=1
        doc=base._read(sid)['document']
        assert doc['csv_selection']['table_id']==result['table_id']
        assert '探索性建模' in doc['notes'] and '不推定为反射率' in doc['notes']
        assert 'workspace_selection' not in doc
        card = step(events, 'experiments.draft_presentation')
        guide = card['csv_group_guide']
        before_split = action(client, sid, 'data_profile_run', source_kind='active_draft')
        assert '先确认测试集划分' in before_split[-1].get('question', '')
        assert not any(e.get('tool') == 'experiments.data_profile_presentation' for e in before_split)
        assert guide['kind'] == 'source' and guide['table_id'] == result['table_id']
        assert guide['exploratory']
        assert len(guide['items']) == 4 and all(set(g) == {'number', 'label', 'rows'} for g in guide['items'])
        assert '测试用途：独立测试' not in card['draft_summary']
        numbers = list({g['label']: g['number'] for g in guide['items']}.values())
        params = dict(table_id=guide['table_id'], revision=card['draft_revision'], test_numbers=numbers)
        if not preset:
            for change in [dict(revision=params['revision']+1), dict(table_id=str(uuid4())),
                           dict(test_numbers=numbers[:1]), dict(test_numbers=numbers+[55])]:
                action(client, sid, 'csv_group_split', **{**params, **change})
                assert base._read(sid)['document'] == doc
            from spectrumagent.experiments import csv_usage
            from spectrumagent.data import DataError
            meta = csv_usage.metadata(application.state.extraction.store, guide['table_id'])
            size = meta[-1]['files']['metadata.json']['bytes']
            with pytest.raises(DataError, match='表格行数或来源记录过大'):
                csv_usage.metadata(application.state.extraction.store, guide['table_id'], remaining=size-1)
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(csv_usage, 'MAX_TABLE_BYTES', size-1)
                blocked = action(client, sid, 'csv_group_split', **params)
                assert '划分未保存。表格行数或来源记录过大' in blocked[-1].get('question', ''), str(blocked)[-650:]
                assert base._read(sid)['document'] == doc
        events = action(client, sid, 'csv_group_split', **params)
        assert any(e.get('tool') == 'experiments.draft_presentation' for e in events), str(events)[-1400:]
        updated = step(events, 'experiments.draft_presentation')
        assert 'csv_group_guide' not in updated and not updated['needs_test']
        assert updated['draft_revision'] == params['revision'] + 1
        doc = base._read(sid)['document']
        assert doc['test_usage'] == 'development_regression'
        assert doc['csv_selection']['split_counts']['test'] == sum(
            item['rows'] for item in guide['items'] if item['number'] in numbers)
        assert doc['csv_selection']['split_group_counts']['train'] == 2
        pid = step(events, 'experiments.data_profile_presentation')['profile_id']
        assert updated['analysis_profile_id'] == pid
        profile = base.data_profiles.summary(sid, pid)
        assert profile['total_count'] == doc['csv_selection']['split_counts']['train']
        assert profile['analysis']['group_count'] == 2
        assert profile['analysis']['status'] == 'review'
        assert base.data_profiles.matches_report(profile, base._read(sid))
        assert base.data_profiles.summary(sid, pid).get('ai_advice') is None
        receipt = step(events, 'experiments.data_profile_presentation')
        assert receipt['analysis_folds'] == 0 and receipt['analysis_revision'] == updated['draft_revision']
        refused = action(client, sid, 'study_profile_preview', revision=updated['draft_revision'], profile_id=pid)
        assert '复核项' in refused[-1].get('question', ''), str(refused)[-480:]
        assert not base.study.draft_summary(sid)
        blocked_search = action(client, sid, 'study_model_preview', revision=updated['draft_revision'], profile_id=pid)
        assert '复核项' in blocked_search[-1].get('question', '')
        assert not base.study.draft_summary(sid)
        if not preset:
            from spectrumagent.agent import profile_advice
            from spectrumagent.agent.llm import ChatResult, OpenAICompatibleClient
            calls = []

            def answer(self, messages, tools, *args, **kwargs):
                assert not tools
                calls.append(messages)
                return ChatResult(content='每类的独立来源不足，先补充分组再进行验证。', finish_reason='stop')

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(OpenAICompatibleClient, 'chat', answer)
                advise = lambda rev: action(client, sid, 'data_profile_advice', profile_id=pid, revision=rev)
                assert '不一致' in advise(params['revision'])[-1]['content']
                patch.setattr(profile_advice, 'offline_reason', lambda _: 'egress_disabled')
                assert '未启用外发' in advise(updated['draft_revision'])[-1]['content']
                patch.setattr(profile_advice, 'offline_reason', lambda _: None)
                assert not calls
                for _ in range(2):
                    response = advise(updated['draft_revision'])
                    reply = step(response, 'experiments.data_profile_presentation')
                    assert reply['advice_only'] and reply['profile_id'] == pid
                    assert '先补充' in response[-1].get('content',''), str(response)[-420:]
                assert len(calls) == 1
                outgoing = json.dumps(calls, ensure_ascii=False)
                assert pid not in outgoing and guide['table_id'] not in outgoing and 'profile_id' not in outgoing
                assert '先补充' in base.data_profiles.summary(sid, pid)['ai_advice']
                assert '先补充' in base.data_profiles.export_report(sid, pid).decode('utf-8')
        action(client, sid, 'csv_group_split', **params)
        assert base._read(sid)['document'] == doc
    else:
        cubes=result['spec']['cube_ids']
        events=action(client,sid,'annotation_complete',cube_ids=cubes,**options)
        assert step(events, 'experiments.draft_presentation')['draft_revision']>=1
        doc=base._read(sid)['document']
        assert [r['cube_id'] for r in doc['workspace_selection']]==cubes
    assert doc['preprocessing']==([dict(op='snv',ddof=1)] if preset else [])
    assert base.tasks.latest(sid) is None and base.study.latest(sid) is None


def test_offline_open_training_card_is_a_draft_request_only():
    from spectrumagent.agent.training_handoff import intent
    assert intent('打开训练草稿卡开始配置') == 'prepare'
    assert intent('请打开训练草稿卡开始配置。') == 'prepare'
    for text in ('如何打开训练草稿卡开始配置？', '不要打开训练草稿卡开始配置',
                 '打开训练草稿卡开始配置，直接训练', '打开训练草稿卡开始配置并执行'):
        assert intent(text) is None


def test_finish_opens_exact_scope_and_replays_without_running(application, client, tmp_path, monkeypatch):
    sid, base, _ = imported(application, tmp_path, 3, prepare_training=False)
    no_llm(monkeypatch)
    cubes = application.state.agent_tools.data_intake.read(sid)['ready_ids'][:2]
    # A previous conversation plan must not narrow the explicit annotation scope.
    with connect_database(base.database) as db:
        initialize(db)
        db.execute('INSERT INTO agent_step_plan(session_id,document_json) VALUES (?,?)',
                   (sid, json.dumps({'preamble':'已导入 oldbatch 数据', 'steps':['配置'], 'no_defaults':False})))
    request_id = str(uuid4())
    events = action(client, sid, 'annotation_complete', request_id, cube_ids=cubes)
    assert step(events, 'experiments.draft_presentation')['draft_revision'] >= 1
    assert '训练草稿第' in events[-1]['content'] and '未执行训练' in events[-1]['content']
    record = base._read(sid)
    assert [r['cube_id'] for r in record['document']['workspace_selection']] == cubes
    assert action(client, sid, 'annotation_complete', request_id, cube_ids=cubes)[-1] == events[-1]
    assert base._read(sid)['revision'] == record['revision']
    assert base.tasks.latest(sid) is None and base.study.latest(sid) is None
    history = client.get(f'/api/v1/agent/sessions/{sid}/history').json()['events']
    assert [e['payload'] for e in history if e['kind'] == 'user' and e['request_id'] == request_id] == [
        {'content':'标注完成，配置预处理与训练'}]


@pytest.mark.parametrize('protected', [None, 'split', 'source'])
def test_repeat_finish_preserves_edited_configuration(application, client, tmp_path, monkeypatch, protected):
    sid, base, _ = imported(application, tmp_path, 4 if protected == 'split' else 2, prepare_training=False)
    no_llm(monkeypatch)
    cubes = application.state.agent_tools.data_intake.read(sid)['ready_ids']
    action(client, sid, 'annotation_complete', cube_ids=cubes)
    base.update(sid, DraftUpdate(expected_revision=base._read(sid)['revision'],
                                preprocessing=[{'op':'l2'}], model={'n_components':2}))
    before = base._read(sid)
    events = action(client, sid, 'annotation_complete', cube_ids=list(reversed(cubes)))
    assert '已保留原设置' in events[-1]['content'] and 'l2' in events[-1]['content']
    after = base._read(sid)
    assert after['revision'] == before['revision'] and after['document'] == before['document']
    assert base.tasks.latest(sid) is None and base.study.latest(sid) is None
    if protected == 'split':
        from spectrumagent.experiments.workspace_training import split
        split(base, sid, [1])
        after = base._read(sid)
    # A later saved pixel edit requires fresh immutable training masks.
    sessions = application.state.annotation_sessions
    saved = sessions.drafts.get(cubes[0])
    document = saved['document']
    document['regions'][0]['geometry']['rows'].append([3,3,1])
    document['regions'][0]['geometry']['rows'].sort()
    sessions.drafts.replace(cubes[0], document, saved['revision'])
    sessions.save(cubes[0])
    if protected == 'source':
        from pathlib import Path
        member = after['document']['train']['members'][0]
        path = Path(after['sources'][member['header_ref']])
        path.write_bytes(path.read_bytes()+b'\n')
    refreshed = action(client, sid, 'annotation_complete', cube_ids=cubes)
    if protected:
        assert not any(e.get('tool') == 'experiments.draft_presentation' for e in refreshed)
        current = base._read(sid)
        assert current['revision'] == after['revision'] and current['document'] == after['document']
        assert base.tasks.latest(sid) is None
        return
    assert '训练草稿第' in refreshed[-1]['content'] and '未执行训练' in refreshed[-1]['content']
    fresh = base._read(sid)
    assert fresh['revision'] > after['revision']
    for key in ('preprocessing', 'model'):
        assert fresh['document'][key] == after['document'][key]
    assert base.tasks.latest(sid) is None
    old_pixels = sum(sum(row['counts'].values()) for row in after['document']['workspace_selection'])
    new_pixels = sum(sum(row['counts'].values()) for row in fresh['document']['workspace_selection'])
    assert new_pixels == old_pixels + 1


@pytest.mark.parametrize('dirty', [False, True])
def test_finish_requires_every_image_saved(application, client, tmp_path, monkeypatch, dirty):
    sid, base, _ = imported(application, tmp_path, 2, prepare_training=False)
    no_llm(monkeypatch)
    cubes = application.state.agent_tools.data_intake.read(sid)['ready_ids']
    with connect_database(base.database) as db:
        if dirty:
            db.execute('UPDATE annotation_draft SET revision=revision+1 WHERE cube_id=?', (cubes[-1],))
        else:
            db.execute('DELETE FROM annotation_confirmation_state WHERE cube_id=?', (cubes[-1],))
    events = action(client, sid, 'annotation_complete', cube_ids=cubes)
    assert '1 张未保存或标注已修改' in events[-1]['content']
    assert base._read(sid) is None
    assert not any(e.get('tool') == 'experiments.draft_presentation' for e in events)


def test_finish_rejects_another_projects_images(application, client, tmp_path, monkeypatch):
    sid, base, _ = imported(application, tmp_path, 2, prepare_training=False)
    no_llm(monkeypatch)
    cubes = application.state.agent_tools.data_intake.read(sid)['ready_ids']
    other = projects.Projects(base.database).create('其他项目')['id']
    other_sid = client.post('/api/v1/agent/sessions', json={'project_id':other}).json()['id']
    response = client.post(f'/api/v1/agent/sessions/{other_sid}/messages', json={
        'ui_action':{'kind':'annotation_complete','cube_ids':cubes}})
    assert response.status_code == 404 and response.json()['error'] == 'RESOURCE_NOT_FOUND'
    assert base._read(other_sid) is None


def test_finish_explains_insufficient_classes(application, client, tmp_path, monkeypatch):
    sid, base, _ = imported(application, tmp_path, 2, prepare_training=False)
    no_llm(monkeypatch)
    cubes = application.state.agent_tools.data_intake.read(sid)['ready_ids']
    # Select one image with two foreground ROIs of the same class.
    cubes=cubes[:1]
    events = action(client, sid, 'annotation_complete', cube_ids=cubes)
    assert '有效前景类别 1 个' in events[-1]['content'] and '至少需要两个不同' in events[-1]['content']
    assert base._read(sid) is None


@pytest.mark.parametrize('fields', [
    {'cube_ids':[]}, {'cube_ids':['invalid']}, {'cube_ids':[str(uuid4())] * 2},
    {'cube_ids':[str(uuid4())], 'extra':True}, {'cube_ids':[str(uuid4())] * 1001},
])
def test_completion_contract_is_closed_and_bounded(fields):
    with pytest.raises(ValidationError):
        AnnotationComplete(kind='annotation_complete', **fields)


@pytest.mark.parametrize('numbers', [[], [1, 1], [0], [True], [2**53], ['2'], list(range(1, 1002))],
                         ids=['empty','duplicate','zero','bool','unsafe','string','oversized'])
def test_group_split_requires_bounded_distinct_numbers(numbers):
    from spectrumagent.agent.ui_actions import CsvGroupSplit
    with pytest.raises(ValidationError):
        CsvGroupSplit(kind='csv_group_split', table_id=str(uuid4()), revision=1, test_numbers=numbers)


def test_group_guide_requires_complete_nonoverlapping_classes():
    from copy import deepcopy
    from spectrumagent.experiments.csv_training import group_guide, matches_group_split

    table = str(uuid4())
    groups = [dict(number=i, name='private', counts={label: 5}) for i, label in enumerate('ABBA', 1)]
    csv = dict(table_id=table, group_kind='confirmed_sample', split_group_counts={'train': 4},
               groups=groups, total_rows=20, class_counts={'A': 10, 'B': 10})
    doc = dict(csv_selection=csv, train={'kind': 'managed_v1'}, test_usage='independent_test')
    before = deepcopy(doc)
    record = dict(revision=3, active=True, document=doc)
    action = dict(revision=3, table_id=table, test_numbers=[1, 3])
    assert matches_group_split(record, action)
    assert 'private' not in str(group_guide(doc))
    assert doc == before
    for change in [dict(test_numbers=[1, 4]), dict(test_numbers=[1, 2, 4]), dict(test_numbers=[1, 3, 5]),
                   dict(revision=2), dict(table_id=str(uuid4()))]:
        assert not matches_group_split(record, {**action, **change})
    assert not matches_group_split(dict(record, active=False), action)
    for change in [dict(test={'kind': 'reserved'}), dict(task_type='regression'), dict(test_usage='none')]:
        assert group_guide({**doc, **change}) is None
    for change in [dict(group_kind='row'), dict(group_kind='external'), dict(total_rows=19),
                   dict(split_group_counts={'train': 3}), dict(test_table_id=str(uuid4())),
                   dict(groups=[dict(groups[0], counts={'A': 3, 'B': 2}), *groups[1:]])]:
        assert group_guide(dict(doc, csv_selection={**csv, **change})) is None


def test_table_split_failure_has_a_safe_explanation():
    from spectrumagent.data import DataError
    from spectrumagent.data.validation import safe_error
    for code in ['CSV_PREVIEW_SCOPE','CSV_SPLIT_OVERLAP','CSV_SNAPSHOT_CHANGED','MANAGED_HOLDOUT']:
        public = safe_error(DataError(code, 'private-file.csv'))
        assert public['detail'] and 'private-file' not in public['detail']
        assert public['retryable'] is False

@pytest.mark.parametrize('variant,groups,task', [(None,4,'classification'), ('SNV',3,'classification'),
                                                ('MSC',2,'regression')])
def test_profile_comparison_preserves_pipeline_and_bounds_folds(variant, groups, task):
    from types import SimpleNamespace
    from spectrumagent.agent.profile_advice import comparison_preview
    from spectrumagent.experiments.data_profile import DataProfiles, encode, content_sha256
    from spectrumagent.experiments.study import structured_options
    from spectrumagent.data import DataError

    current = [{'op':variant.lower()}] if variant else []
    document = dict(preprocessing=current,train=dict(binding='hash',csv_group_kind='source'))
    rec = dict(revision=7, active=True, run_status='idle', document=document)
    stamp = content_sha256(encode([7,document,['hash'],20000]).encode()).hexdigest()
    report = dict(purpose='training_profile', revision=7, training_binding=stamp, cap_per_class=20000,
                  feature_count=23, preprocessing_comparison=dict(pipeline_label=variant,available=True) if variant else None,
                  analysis=dict(status='explore',kind=task,revision=7,group_count=groups,group_counts={'a':groups}))
    snap = SimpleNamespace(initial_training=dict(record=rec,study=None,claimed=False), verify_sources=object())
    service = SimpleNamespace(report_scope=lambda sid:snap,summary=lambda sid,pid:report,
                              matches_report=DataProfiles.matches_report)
    base = SimpleNamespace(data_profiles=service)
    args = dict(profile_id='id', revision=7)
    spec, guide, verify = comparison_preview(base, 'owner', args)
    assert verify is snap.verify_sources and spec['folds']==min(groups,3)
    assert guide['analysis_variant']==('当前预处理' if variant=='MSC' else 'SNV')
    options = structured_options(spec, list(range(23)), current)
    assert options['model_kinds']==(['plsr'] if task=='regression' else ['plsda'])
    assert [p['steps'] for p in options['preparations']]==[[],current or [{'op':'snv'}]]
    assert options['components']==[1,2,3]
    model_args = dict(args, kind='study_model_preview')
    grid, search, verify = comparison_preview(base, 'owner', model_args)
    assert verify is snap.verify_sources
    assert search['analysis_search'] and search['analysis_groups']==groups
    expanded = structured_options(grid, list(range(23)), current)
    assert expanded['preparations']==options['preparations']
    assert expanded['components']==[1,2,3,4,5,6]
    assert expanded['folds']==options['folds'] and expanded['seed']==42
    assert expanded['model_kinds']==(['plsr','rfr'] if task=='regression' else ['plsda','lda','rf'])
    assert expanded['other_models'][-1]['max_depth']==8
    assert expanded['other_models'][-1]['n_estimators']==80
    snap.initial_training['study'] = {'id':'another'}
    with pytest.raises(ValueError,match='待确认'):
        comparison_preview(base,'owner',args)
    document['train']['binding']='changed'
    with pytest.raises(DataError,match='不一致'):
        comparison_preview(base,'owner',args)


def test_study_status_read_cannot_straddle_publication(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from threading import Event, RLock, Thread
    from types import SimpleNamespace
    from spectrumagent.experiments import study
    from spectrumagent.data import DataError

    lock, start, ready, done = RLock(), Event(), Event(), Event()
    service = SimpleNamespace(lock=lock, dialogue=SimpleNamespace(database='db'), folder=lambda _:tmp_path)
    state = dict(session_id='s', status='running', started_at=1, revision=1)
    db_status = ['running']
    monkeypatch.setattr(study, 'read_json', lambda _:dict(state))

    def publish():
        start.wait(3)
        ready.set()
        with lock:
            state['status'] = db_status[0] = 'succeeded'
        done.set()

    @contextmanager
    def connection(_):
        start.set()
        assert ready.wait(3)
        # A reader that drops the lock after reading the file can now see a newer SQLite row.
        done.wait(.1)
        yield SimpleNamespace(execute=lambda *a:SimpleNamespace(fetchone=lambda:(db_status[0],False)))

    monkeypatch.setattr(study,'connect_database',connection)
    worker=Thread(target=publish)
    worker.start()
    assert study.StudyService.status(service,'s','id')['status']=='running'
    worker.join(3)
    assert done.is_set()
    assert study.StudyService.status(service,'s','id')['status']=='succeeded'
    db_status[0]='interrupted'
    with pytest.raises(DataError,match='记录不一致'):
        study.StudyService.status(service,'s','id')
