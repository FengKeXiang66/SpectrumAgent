"""Journaled turns against published spectra and fitted, project-owned archives."""
import csv
import io
import json
from uuid import uuid4

import numpy as np
import pytest

from backend.database import connect_database
from spectrumagent.agent.tools.experiments import DraftUpdate
from spectrumagent.experiments.csv_training import prepare_from_csv
from test_agent_csv_chain import step, verify_inference_review, wait_task
from test_csv_primary_store import application, commit, csv_env, external, mapping, workspace
from test_goal_orchestration import Model, astragalus, latest_card, say, stream, tool
from test_model_planning import run, steps
from test_single_loop_agent import edit_action

GOAL = '用黄芪产地的训练表建立分类方案，独立测试用项目里另外那张黄芪产地测试表，不要重新划分训练表。比较 SNV 和原始光谱，模型用收缩 LDA 和 SVM，先配置好并检查能不能运行。'
LOOKUP = '看看我之前做的黄芪产地分类模型效果怎么样，再看看项目里有没有适合它预测的新数据。'
PREDICT = '就用刚才那个分类模型预测那张无标签的表，先让我看看预测方案。'
TRUTH = '这个数据没有真实标签，为什么还能预测？能不能知道准确率？'


def project(env, tmp_path):
    app, worker, caller = env
    base = app.state.agent_tools.experiment_dialogue

    def publish(name, seed, n, kind='classification', quantity='reflectance'):
        rng = np.random.default_rng(seed)
        axis = np.arange(1100., 1500., 5.)
        columns = [f'b{i}' for i in range(len(axis))]
        target = {'classification': '产地', 'regression': '成分含量', 'none': None}[kind]
        config = mapping(target=kind)
        config.update(feature_columns=columns, target_column=target, sample_column='sample', source_column='origin')
        config['values'].update(stage=quantity, quantity=quantity)
        config['axis'].update(axis_kind='wavelength', feature_count=len(axis), wavelength_unit='nm', wavelengths=axis.tolist())
        out = io.StringIO(newline='')
        writer = csv.writer(out, lineterminator='\n')
        writer.writerow([*columns, 'sample', 'origin'] + ([target] if target else []))
        for i in range(n):
            group = i // 2
            value = ['甲区', '乙区', '丙区'][group % 3] if kind == 'classification' else group
            x = .42 + .04*np.sin(axis/50 + group % 3) + group*.001 + rng.normal(0, .008, len(axis))
            # Each sample in a split archive needs an independent origin. Keep
            # several distinct sample IDs per site in the unlabeled prediction.
            site = i//6 if kind == 'none' else group
            writer.writerow([*x, f'specimen-{seed}-{group}', f'site-{seed}-{site}'] + ([value] if target else []))
        body = external(env, tmp_path, raw=out.getvalue().encode(), config=config)
        return commit(env, body.model_copy(update={'name': name}))['dataset']['id']

    tables = dict(reg=publish('黄芪成分含量回归', 22, 48, 'regression'),
                  test=publish('黄芪产地独立测试', 24, 24),
                  other=publish('塑料光谱', 25, 30, 'none', 'absorbance'),
                  train=publish('黄芪产地分类训练', 23, 72),
                  new=publish('黄芪无标签预测', 26, 18, 'none'))
    # A frozen holdout protects the original table across sessions. Use a
    # distinct collection for the editable draft and for the archived model.
    tables['archive'] = publish('黄芪产地历史批次', 27, 72)
    models = {}
    for key in ('train', 'reg'):
        sid = app.state.agent_sessions.create(project_id=caller.project_id)['id']
        app.state.agent_sessions.activate(sid)
        prepare_from_csv(base, worker.paths, sid, tables["archive" if key=="train" else key], test_fraction=1/3)
        if key == 'train':
            base.update(sid, DraftUpdate(expected_revision=1, preprocessing=['snv'], model={'kind':'lda'}))
        token = str(uuid4())
        assert base.presented(sid, token)['can_run']
        task = base.tasks.submit_action(sid, str(uuid4()), revision=base._read(sid)['revision'], review_token=token)
        result = wait_task(base.tasks, sid, task['task_id'])
        assert result['status'] == 'succeeded', result
        models[key] = result['experiment_id']
    app.state.agent_sessions.activate(caller.session_id)
    return app, caller.session_id, base, tables, models


def idle(base, sid):
    assert not base.tasks.latest(sid) and not base.study.latest(sid)
    with connect_database(base.database) as db:
        assert not db.execute('SELECT 1 FROM experiment_inference_task WHERE session_id=?', (sid,)).fetchone()


def test_schema_snapshots_do_not_share_tool_edits(csv_env):
    registry = csv_env[0].state.agent_tools

    def parameters():
        return next(item['function']['parameters'] for item in registry.snapshot()
                    if item['function']['name'] == 'experiments.tables_list')

    first = parameters()
    assert 'model_id' in first['properties']
    first['properties'].clear()
    assert 'model_id' in parameters()['properties']


def test_multiple_tables_and_continuity(csv_env, tmp_path):
    app, sid, base, tables, models = project(csv_env, tmp_path)
    store = base.data_profiles.csv_store
    train, test = (store.read(tables[k], cache=False).metadata.rows for k in ('train','test'))
    assert not set(train.sample_ids).intersection(test.sample_ids)
    assert not set(train.source_ids).intersection(test.source_ids)
    grid = dict(preprocessing=['sg1', 'snv'], models=['lda', 'svm'])
    create = Model(tool('experiments.tables_list', {}), tool('experiments.csv_training_prepare',
                   dict(table_id=tables['train'], test_table_id=tables['test'], comparison=grid)), say('已预检。'))
    events = run(app, sid, '用黄芪分类训练表和独立测试表建一个方案，模型用 LDA 和 SVM，预处理用 SG 一阶导和 SNV。', create)
    before = base._read(sid)
    assert latest_card(events, before)['draft_ready'], {k:v for k,v in latest_card(events,before).items()
        if k in ('draft_todo','draft_summary','draft_notice','draft_unapplied')}
    doc = before['document']
    assert doc['csv_selection']['test_table_id'] == tables['test']
    assert doc['csv_selection']['table_id'] == tables['train']
    assert doc['comparison']['models'] == grid['models']
    receipt = json.loads(create.requests[-1][0][-1]['content'])
    assert receipt['external_test'] and receipt['group_kind'] == 'confirmed_sample'
    assert (receipt['train_rows'], receipt['test_rows'], receipt['train_groups'], receipt['test_groups']) == (72,24,36,12)
    assert receipt['can_run'] and not receipt['submitted']
    assert 'specimen-' not in str(create.requests) and 'site-' not in str(create.requests)

    def query(text, *calls):
        previous = base._read(sid)
        model = Model(*calls, say('已核对。'))
        response = run(app, sid, text, model)
        assert base._read(sid) == previous and response[-1][0] == 'done', response[-1]
        assert all(tables['test'] in str(messages) for messages, _ in model.requests)
        if text == TRUTH:
            assert '"tables_with_matching_truth":0' in str(model.requests[0][0]).replace(' ', '')
        return response

    def edit(text, ops, revision):
        previous = base._read(sid)
        comparison = dict(preprocessing=ops, models=['lda'])
        model = Model(tool('experiments.draft_update', {'comparison':comparison}), say('已核对。'))
        result = run(app, sid, text, model)
        row = base._read(sid)
        assert row['revision'] == row['reviewed_revision'] == revision, result[-1]
        assert row['document']['comparison']['models'] == ['lda']
        assert row['document']['comparison']['preprocessing'] == ops
        for key in ('csv_selection', 'csv_snapshot'):
            assert row['document'][key] == doc[key]
        if previous['revision'] == revision:
            assert previous == row and step(result, 'experiments.draft_update')['draft_changed'] is False
        else:
            assert latest_card(result, row)['draft_ready']

    query('SG 一阶导和 SNV 分别有什么作用？')
    edit('先把 SVM 去掉，其他保持不变。', ['sg1', 'snv'], 2)
    query('刚才那个测试集有多少个样本？', tool('experiments.draft_get', {}))
    edit('那再把原始光谱也加进去比较。', ['sg1', 'snv', 'raw'], 3)
    query('我还有哪些历史分类模型？', tool('experiments.history_list', {}))
    edit('先不管那些历史模型，回到刚才的方案，把 SG 去掉。', ['snv', 'raw'], 4)
    edit('保持原配置。', ['snv', 'raw'], 4)
    history = query(LOOKUP, tool('experiments.history_list', {}),
                    tool('experiments.explain_result', dict(topic='result', experiment_id=models['train'])),
                    tool('experiments.tables_list', dict(model_id=models['train'])))
    archived = json.loads(step(history, 'experiments.explain_result')['facts_json'])
    assert archived['metrics']['test']['accuracy'] == base.service.get(models['train'])['metrics']['test']['accuracy']
    inventory = {r['table_id']:r for r in json.loads(step(history, 'experiments.tables_list')['tables_json'])}
    assert inventory[tables['train']]['target_field'] == '产地'
    assert inventory[tables['reg']]['target_kind'] == 'regression'
    assert inventory[tables['new']]['input_check'] == 'exact_bands'
    assert set(inventory[tables['archive']]['archived_roles']) == {'train', 'independent_test'}
    assert inventory[tables['archive']]['prediction_scope'] == 'reserved'
    assert inventory[tables['new']]['prediction_scope'] == 'candidate'
    assert inventory[tables['train']]['archived_roles'] == []
    assert inventory[tables['test']]['archived_roles'] == []
    assert '物理量' in inventory[tables['other']]['input_check']
    assert not base.inference.read(sid)
    # A non-selecting list alone must support the next turn, even with no focused result.
    page = query('再列出刚才提到的归档和项目表。', tool('experiments.history_list', {}),
                 tool('experiments.tables_list', {}))
    catalogue = step(page, 'experiments.history_list')
    assert page[-1][1]['task_result'] == 'observed'
    index = next(i for i in (1, 2) if catalogue[f'item_{i}_model_id'] == models['train'])
    assert catalogue[f'item_{index}_train_source_table_id'] == tables['archive']
    assert catalogue[f'item_{index}_independent_test_source_table_id'] == tables['archive']
    assert catalogue[f'item_{index}_external_test'] is False
    assert catalogue[f'item_{index}_train_quantity'] == 'reflectance'
    assert not base.focus(sid)
    prepare = tool('experiments.inference_update', dict(model_id=models['train'],
                   input=dict(kind='csv', table_ids=[tables['new']])))
    prepare.content = '正在检查新数据。'
    predict = Model(prepare, say('请核对。'))
    review = run(app, sid, PREDICT, predict)
    assert 'experiments.inference_update' in {t['function']['name'] for t in predict.requests[0][1]}
    assert models['train'] in str(predict.requests[0][0]) and tables['new'] in str(predict.requests[0][0])
    card = verify_inference_review(review, sid, base, models['train'], tables['new'])
    assert card['notes'] == prepare.content and prepare.content not in review[-1][1]['question']
    assert '无匹配真值' in str(card)
    pending = base.inference.read(sid)
    query(TRUTH)
    edit('先放着预测，继续修改原来的训练方案，只保留原始光谱。', ['raw'], 5)
    assert base.inference.read(sid) == pending
    assert base.confirmation(sid, 'inference')[2] == card['review_token']
    idle(base, sid)


def test_pair_card_binds_snapshot_and_never_calls_model(csv_env, tmp_path):
    from test_experiment_pairing import inputs
    from spectrumagent.experiments.pairing import TRAIN_COMMAND
    app, _, caller = csv_env
    sid = caller.session_id
    app.state.agent_sessions.activate(sid)
    base = app.state.agent_tools.experiment_dialogue
    fields = inputs(tmp_path)
    msg = '配对预览，' + '，'.join(f'{k} "{v[0]}"' for k, v in fields.items())
    model = Model(tool('experiments.pairing_preview', dict(
        train_images=['S1'], train_annotations=['S2'], test_images=['S3'], test_annotations=['S4'])))
    preview = step(run(app, sid, msg, model), 'experiments.pairing_preview')
    assert len(model.requests) == 1 and preview['paired_training_available']
    assert TRAIN_COMMAND not in preview['answer']
    text = Model(say('请核对配对结果。'))
    run(app, sid, TRAIN_COMMAND, text)
    assert len(text.requests) == 1 and not base._read(sid)['document']
    local = Model()
    def click(identifier):
        return list(stream(app, sid, dict(ui_action=dict(kind='pairing_action', action='train',
                           preview_id=identifier)), local, str(uuid4())))
    click(str(uuid4()))
    assert not base._read(sid)['document']
    result = click(preview['pairing_preview_id'])
    saved = base._read(sid)
    assert saved['document'].get('split_id'), result[-1]
    click(preview['pairing_preview_id'])
    assert base._read(sid) == saved and not local.requests
    idle(base, sid)


@pytest.mark.parametrize('disconnect', [False, True])
def test_active_reset(csv_env, tmp_path, disconnect):
    app, sid, base, table = astragalus(csv_env, tmp_path)
    prepare_from_csv(base, base.service.paths, sid, table, test_fraction=1/3)
    initial = base._read(sid)

    def offer():
        return edit_action(run(app, sid, '重置当前训练方案', Model(tool('experiments.draft_update', dict(reset=True)))))

    local = Model()
    action = offer()
    assert initial == base._read(sid)
    run(app, sid, '取消重置。', Model(say('已保留。')))
    assert 'experiments.draft_update' not in steps(list(stream(app, sid, dict(ui_action=action), local, str(uuid4()))))
    assert initial == base._read(sid)
    action = offer()
    base.update(sid, DraftUpdate(expected_revision=1, name='新修订'))
    assert 'experiments.draft_update' not in steps(list(stream(app, sid, dict(ui_action=action), local, str(uuid4()))))
    assert base._read(sid)['revision'] == 2
    action = offer()
    other = app.state.agent_sessions.create(project_id=csv_env[2].project_id)['id']
    app.state.agent_sessions.activate(other)
    assert 'experiments.draft_update' not in steps(list(stream(app, other, dict(ui_action=action), local, str(uuid4()))))
    app.state.agent_sessions.activate(sid)
    # Switching active sessions can also invalidate the original UI binding.
    action = offer()
    rid = str(uuid4())
    events = stream(app, sid, dict(ui_action=action), local, rid)
    assert next(v for k,v in events if k=='step')['tool'] == 'experiments.draft_update'
    if disconnect:
        events.close()
    else:
        remaining = list(events)
    saved = base._read(sid)
    if not disconnect:
        card = latest_card(remaining, saved)
        assert card['draft_active'] and not card['draft_ready'] and not card.get('draft_review_token')
    assert saved['revision'] == 3 and saved['document'] == {}
    from spectrumagent.agent.session_summary import workflow_facts
    from spectrumagent.experiments.session_state import project_workflow
    state = project_workflow(workflow_facts(base, sid))
    assert state.training_reset_revision == saved['revision']
    assert state.training_draft is None and state.active_confirmation is None
    assert not state.stage.startswith('training_')
    duplicate = list(stream(app, sid, dict(ui_action=action), local, rid))
    assert duplicate[-1][0] in ('done', 'clarify'), duplicate[-1]
    if disconnect:
        assert '第 3 版' in duplicate[-1][1]['content']
        assert not steps(duplicate)
    assert 'experiments.draft_update' not in steps(list(stream(app, sid, dict(ui_action=action), local, str(uuid4()))))
    assert base._read(sid) == saved and not local.requests
    assert base.data_profiles.csv_store.read(table, cache=False).X.shape == (72, 80)
    idle(base, sid)
    from spectrumagent.data import DataError
    from test_csv_unified_workflow import publish
    with pytest.raises(DataError) as held:
        prepare_from_csv(base, base.service.paths, sid, table)
    assert held.value.code == 'MANAGED_HOLDOUT' and base._read(sid) == saved
    fresh_table = publish(csv_env, tmp_path)
    prepare_from_csv(base, base.service.paths, sid, fresh_table)
    rebuilt = project_workflow(workflow_facts(base, sid))
    assert rebuilt.training_reset_revision is None and rebuilt.training_draft.revision == 4
    assert rebuilt.active_confirmation is None and not base._read(sid)['document'].get('test')


QUESTIONS = (
    '帮我看看之前做的黄芪产地分类模型，当时用的训练数据和测试数据分别是什么？效果怎么样？',
    '那它当时用的是我现在这张独立测试表吗？',
    '现在这个还没训练的方案和以前那个模型，数据划分有什么区别？',
    '看看项目中有没有适合以前那个分类模型直接预测的新数据。',
    '这张没有标签的数据到底有多少条光谱？有多少个样品？',
    '就用以前那个模型预测这张表，先把预测方案准备好，别正式运行。',
    '以前的准确率能不能代表这批数据的准确率？',
    '先放着预测方案，回到刚才正在修改的训练方案，把预处理改为只用 SNV，其他参数全部保持不变。',
)


def comparison_project(env, tmp_path):
    from spectrumagent.experiments.schema import Comparison
    app, sid, base, tables, models = project(env, tmp_path)
    prepare_from_csv(base, base.service.paths, sid, tables['train'], test_table_id=tables['test'],
                     comparison=Comparison(preprocessing=['raw', 'snv'], models=['lda', 'svm']))
    assert base.presented(sid, str(uuid4()))['can_run']
    return app, sid, base, tables, models


def test_archive_draft_and_unlabelled_table(csv_env, tmp_path):
    app, sid, base, tables, models = comparison_project(csv_env, tmp_path)
    before = base._read(sid)
    model_id = models['train']
    archive = base.service.get(model_id)
    partition = archive['csv_partition']
    assert partition['train_source_table_id'] == partition['independent_test_source_table_id'] == tables['archive']
    assert partition['external_test'] is False and partition['split_method'] == 'same_table'
    assert (partition['train_groups'], partition['test_groups']) == (24, 12)
    assert (archive['metrics']['train']['n'], archive['metrics']['test']['n']) == (48, 24)
    assert before['document']['csv_selection']['test_table_id'] == tables['test']
    explain = tool('experiments.explain_result', dict(topic='result', experiment_id=model_id))
    inventory = tool('experiments.tables_list', dict(model_id=model_id))
    calls = [
        [tool('experiments.history_list', {}), explain], [], [tool('experiments.draft_get', {})],
        [inventory], [], [tool('experiments.inference_update', dict(model_id=model_id,
                          input=dict(kind='csv', table_ids=[tables['new']])))], [],
        [tool('experiments.draft_update', dict(comparison=dict(preprocessing=['snv'], models=['lda', 'svm'])))],
    ]
    for turn, (question, actions) in enumerate(zip(QUESTIONS, calls, strict=True), 1):
        model = Model(*actions, say('已核对。'))
        events = run(app, sid, question, model)
        assert events[-1][0] in ('done', 'clarify')
        if turn < 8:
            assert base._read(sid) == before
        if turn == 1:
            facts = json.loads(step(events, 'experiments.explain_result')['facts_json'])
            assert facts['archived_partition'] == partition and facts['model_id'] == model_id
            assert facts['metrics']['test']['accuracy'] == archive['metrics']['test']['accuracy']
        if turn == 3:
            draft = step(events, 'experiments.draft_get')
            assert not draft['submitted'] and draft['ready'] and 'metrics' not in draft
            assert json.loads(draft['partition'])['external_test']
        if turn == 4:
            assert any(k == 'progress' and v.get('activity') == 'compatibility' for k, v in events)
            items = json.loads(step(events, 'experiments.tables_list')['tables_json'])
            new = next(item for item in items if item['table_id'] == tables['new'])
            assert (new['spectrum_rows'], new['distinct_sample_ids'], new['source_count']) == (18, 9, 3)
            assert new['input_check'] == 'exact_bands' and new['target_kind'] == 'none'
        if turn == 5:
            assert 'distinct_sample_ids' in str(model.requests[0][0])
        if turn == 6:
            verify_inference_review(events, sid, base, model_id, tables['new'])
            pending = base.inference.read(sid)
            review = json.loads(pending['review'])['csv_inputs'][0]
            assert '3 个来源编号' in str(events) and '独立实物数量未知' in str(events)
            assert not review['has_truth'] and review['row_counts']['matched_truth_rows'] == 0
            assert review['row_counts']['distinct_sample_ids'] == 9 and 'metrics' not in review
        if turn == 7:
            context = str(model.requests[0][0])
            assert 'archived_preprocessing' in context and 'snv' in context and 'matched_truth_rows' in context
        idle(base, sid)
    after = base._read(sid)
    assert after['revision'] == after['reviewed_revision'] == before['revision'] + 1
    assert base.inference.read(sid) == pending
    card = step(events, 'experiments.draft_presentation')
    assert '项目训练表 · 72 行 · 36 组' in card['draft_summary']
    assert '项目外测表 · 另一张表 · 24 行 · 12 组' in card['draft_summary']
    assert '比较候选' in card['draft_summary'] and 'SNV' in card['draft_plan']
    assert card['draft_revision'] == after['reviewed_revision']
    assert 'draft_plan' not in str(model.requests)
    doc = after['document']
    assert doc['comparison'] == {**before['document']['comparison'], 'preprocessing': ['snv']}
    for key in ('csv_selection', 'csv_snapshot', 'train', 'test', 'axis', 'test_usage', 'model'):
        assert doc[key] == before['document'][key]


def test_absent_identifiers_and_incomplete_archive():
    from types import SimpleNamespace
    from spectrumagent.experiments.csv_training import row_counts
    from spectrumagent.experiments.sources import csv_partition
    rows = SimpleNamespace(sample_mapping_status='unknown', sample_ids=[None, None], source_ids=['a', 'a'],
                           batch_ids=[None, None], region_ids=['one', 'two'])
    assert row_counts(rows) == {'source_count': 1, 'region_count': 2}
    assert csv_partition(None, [], 'independent_test') == {'evaluation_scope': '测试表来源无法核实'}


def test_replay_actions_bind_run_and_revision(csv_env, tmp_path):
    from test_center_replay import make_release
    app, _, caller = csv_env
    sid = caller.session_id
    app.state.agent_sessions.activate(sid)
    base = app.state.agent_tools.experiment_dialogue
    release = tmp_path/'release'
    release.mkdir()
    report = make_release(release)
    preview = str(uuid4())
    report.update(manifest_path=str(release/'来源与标注清单.csv'), preview_id=preview, draft_revision=0)
    with connect_database(base.database) as db:
        db.execute('INSERT INTO experiment_pairing(session_id,report_json) VALUES (?,?)', (sid, json.dumps(report)))
    local = Model()

    def click(action, request=None, **fields):
        body = dict(ui_action=dict(kind='center_action', action=action, preview_id=preview, **fields))
        return list(stream(app, sid, body, local, request or str(uuid4())))

    model = Model(tool('experiments.pairing_preview', dict(verify_preview_id=preview)), say('已核验。'))
    verified = run(app, sid, '按冻结中心重新取谱，和原始结果逐值对一下。', model)
    assert preview in str(model.requests[0][0])
    assert any(k == 'progress' and v.get('activity') == 'center_replay' for k, v in verified)
    previous = step(verified, 'experiments.pairing_preview')
    replay = step(click('verify'), 'experiments.center_replay')
    assert previous['replay_id'] != replay['replay_id']
    assert replay['center_action'] == 'prepare_training'
    click('train', replay_id=previous['replay_id'])
    assert not (base._read(sid) or {}).get('document')
    request = str(uuid4())
    events = click('train', request, replay_id=replay['replay_id'])
    saved = base._read(sid)
    assert saved and saved['revision'] == 1 and saved['document']['test_usage'] == 'development_regression', events[-1]
    click('train', request, replay_id=replay['replay_id'])
    click('train', replay_id=replay['replay_id'])
    assert base._read(sid) == saved and not local.requests
    idle(base, sid)
