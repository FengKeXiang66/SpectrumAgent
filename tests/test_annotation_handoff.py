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
