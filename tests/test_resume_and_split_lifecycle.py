"""End-to-end & state-consistency regressions for training resume, resumed-draft editing, and development splits."""
import json
from pathlib import Path
from uuid import uuid4

import numpy as np
import pytest

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.data.validation import safe_error
from spectrumagent.experiments import image_preview, source_use, workspace_evidence
from spectrumagent.experiments.schema import ExperimentConfig
from spectrumagent.experiments.session_state import snapshot
from test_experiment_conversation import config_for, confirm_current, tool, wait_task, workspace
from test_experiment_inference import wait
from test_experiment_study import envi_scene
from test_single_loop_agent import (
    Model,
    card,
    enable,
    journaled,
    names,
    owner,
    say,
    send,
    send_request,
    single_app,
    system_messages,
    workspace_draft,
)


def _subdir(root, name):
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _archive_bytes(base, experiment_id):
    folder = base.service.folder(experiment_id)
    return {name: (folder / name).read_bytes() for name in ('config.json', 'result.json', 'status.json')}


def _inference_bytes(base, model_id, run_id):
    folder = base.inference.service.folder(model_id, run_id)
    return {name: (folder / name).read_bytes() for name in ('status.json', 'result.json') if (folder / name).is_file()}


def _run_envi_inference(app, sid, base, model_id, hdr_path):
    """Prepare and execute ENVI inference via the normal conversational flow so focus switches to ('inference', model_id, run_id)."""
    def update_from_inspect(messages, _tools):
        inspected = next(json.loads(m['content']) for m in reversed(messages) if m['role'] == 'tool')
        return tool('experiments.inference_update', {
            'expected_revision': inspected['draft_revision'],
            'model_id': model_id,
            'input': {
                'kind': 'envi',
                'source_refs': ['I1'],
                'wavelength_unit': 'nm',
                'mapping_window_nm': 10,
                'nearest_tolerance_nm': 5,
                'quality': {'min_mean': 0, 'min_std': 0, 'max_zero_fraction': 1, 'saturation': None},
                'foreground': {'mode': 'none'},
            },
        })

    # If a previous inference draft was closed, clone/restart first cleanly; otherwise run inspect -> update.
    closed = base.inference.read(sid)
    if closed and (closed['run_id'] or not closed['active']):
        reopened = send_request(app, sid, '复制上一份推理方案建新草稿', Model(
            tool('experiments.inference_update', dict(expected_revision=closed['revision'], clone_closed=True))))
        assert card(reopened, 'experiments.inference_presentation'), reopened
        rev = base.inference.read(sid)['revision']
        setup = Model(tool('experiments.inference_update', {
            'expected_revision': rev,
            'model_id': model_id,
        }))
        events = send_request(app, sid, f'改用模型 {model_id} 推理已有输入', setup)
    else:
        setup = Model(
            enable('inference'),
            tool('experiments.inference_inspect', {'source_ref': 'I1'}),
            update_from_inspect,
        )
        events = send_request(app, sid, f'使用模型 {model_id} 推理 "{hdr_path}"', setup)
    pres = card(events, 'experiments.inference_presentation')
    assert pres and json.loads(pres['inference_card_json'])['ready'], events
    started = confirm_current(app, sid, 'inference')
    submitted = card(started, 'experiments.inference_run')
    assert submitted, started
    run_id = submitted['inference_run_id']
    done = wait(base.inference.service, model_id, run_id)
    assert done['status'] == 'succeeded', done
    assert base.focus(sid) == ('inference', model_id, run_id)
    return run_id


def _train_workspace_and_archive(app, sid, base, test_numbers=None):
    """Set the split, confirm on the reviewed card and wait for the archive."""
    if test_numbers is not None:
        rev = base._read(sid)['revision']
        updated = send_request(app, sid, f'把第 {test_numbers} 张设为测试集', Model(
            tool('experiments.draft_update', {
                'expected_revision': rev,
                'test_numbers': list(test_numbers),
            })
        ))
        pres = card(updated, 'experiments.draft_presentation')
        assert pres and pres['draft_ready'], updated
    started = confirm_current(app, sid)
    run_card = card(started, 'experiments.run')
    assert run_card, started
    task = wait_task(base.tasks, sid, run_card['experiment_task_id'])
    assert task['status'] == 'succeeded', task
    row = base._read(sid)
    assert row['active'] == 0 and row['run_status'] == 'succeeded' and row['experiment_id'] == task['experiment_id']
    return task['experiment_id'], row['revision']


def _record_band_tuned(database, row, *, operation='op-band-1', purpose='preprocess_preview'):
    with connect_database(database) as db:
        db.execute('BEGIN IMMEDIATE')
        project = projects.current(db)
        source_use.insert(
            db, project, operation, row, purpose,
            source_use.digest(row), source_use.tokens(row), verified=True,
        )


def _record_sealed_test(database, row, *, run_id='sealed-run-1'):
    with connect_database(database) as db:
        db.execute('BEGIN IMMEDIATE')
        project = projects.current(db)
        source_use.insert(
            db, project, run_id, row, 'independent_test',
            source_use.digest(row), source_use.tokens(row), verified=True,
        )
        db.execute(
            'INSERT INTO workspace_data_use VALUES (?,?,?,?,?)',
            (project, run_id, 'independent_test', workspace_evidence.now(),
             json.dumps(sorted(source_use.tokens(row)))),
        )


def test_e2e_workspace_train_infer_resume_split_retrain_both_paths(single_app, tmp_path):
    """Section 7.1 full lifecycle via BOTH natural-language draft_resume AND structured ui_action experiment_resume."""
    sid, base = workspace_draft(single_app, _subdir(tmp_path, 'ws'), count=6)
    single_app.state.agent_sessions.activate(sid)

    # 1. Train & archive Model A (initial test [2, 5]).
    model_a, rev_a = _train_workspace_and_archive(single_app, sid, base, [2, 5])
    archive_a_before = _archive_bytes(base, model_a)
    with connect_database(base.database) as db:
        _, claimed_a, _, _ = base._training_state(sid, db)
    assert claimed_a is True

    # 2. Run ENVI inference using Model A -> focus switches to ('inference', model_a, run_a).
    scene = tmp_path / 'infer_scene.hdr'
    envi_scene(scene, np.array([1000, 1010, 1020, 1030, 1040, 1050], dtype=float))
    run_a = _run_envi_inference(single_app, sid, base, model_a, scene)
    infer_a_before = _inference_bytes(base, model_a, run_a)
    assert base.focus(sid) == ('inference', model_a, run_a)

    # 3. Path 1 (Natural Language): resume same-origin training plan directly without history_select.
    resumed = send_request(single_app, sid, '回到训练方案编辑', Model(
        tool('experiments.draft_resume', {}),
    ))
    pres = card(resumed, 'experiments.draft_presentation')
    assert pres is not None and pres['draft_ready'] is False and pres.get('draft_awaiting_edit') is True, resumed
    assert '推理焦点不能代选' not in str(resumed)
    row = base._read(sid)
    assert row['revision'] == rev_a and row['active'] == 1 and row['run_status'] == 'succeeded'
    assert row['document'].get('resume_pending_revision') == rev_a
    assert row['experiment_id'] == model_a and row['base_experiment_id'] == model_a

    # 4. Unmodified resumed draft MUST NOT allow duplicate training submission.
    blocked_confirm = send_request(single_app, sid, '确认训练', Model(
        tool('experiments.request_run', dict(flow='training', expected_revision=rev_a))))
    assert card(blocked_confirm, 'experiments.run') is None
    assert '尚未修改' in str(blocked_confirm)

    # 5. Modify whole-image train/test split directly via draft_update (no EXPERIMENT_BUSY!).
    edited = send_request(single_app, sid, '改为第 3、4 张作测试，其余训练', Model(
        tool('experiments.draft_update', {
            'expected_revision': rev_a,
            'test_numbers': [3, 4],
        }),
    ))
    edited_card = card(edited, 'experiments.draft_presentation')
    assert edited_card is not None and edited_card['draft_ready'] is True, edited
    assert '测试图片 · 2、5 → 3、4' in edited_card.get('draft_changes', ''), edited_card
    assert '训练集新增 · 2、5' in edited_card.get('draft_changes', ''), edited_card
    after_edit = base._read(sid)
    assert after_edit['revision'] == rev_a + 1 and after_edit['run_status'] == 'idle'
    assert 'resume_pending_revision' not in after_edit['document']
    assert after_edit['base_experiment_id'] == model_a

    # 6. Confirm and execute new training -> Model A2 archived; Model A & inference run A untouched.
    started2 = confirm_current(single_app, sid)
    run_card2 = card(started2, 'experiments.run')
    assert run_card2, started2
    task2 = wait_task(base.tasks, sid, run_card2['experiment_task_id'])
    assert task2['status'] == 'succeeded'
    model_a2 = task2['experiment_id']
    assert model_a2 != model_a
    rev_a2 = base._read(sid)['revision']
    assert _archive_bytes(base, model_a) == archive_a_before
    assert _inference_bytes(base, model_a, run_a) == infer_a_before

    # 7. Path 2 (Structured UI action): infer with Model A2, then click structured resume button carrying revision.
    archive_a2_before = _archive_bytes(base, model_a2)
    run_a2 = _run_envi_inference(single_app, sid, base, model_a2, scene)
    infer_a2_before = _inference_bytes(base, model_a2, run_a2)
    assert base.focus(sid) == ('inference', model_a2, run_a2)

    ui_resumed = journaled(single_app, sid, {'ui_action': {'kind': 'experiment_resume', 'revision': rev_a2}}, Model())
    ui_pres = card(ui_resumed, 'experiments.draft_presentation')
    assert ui_pres is not None and ui_pres['draft_ready'] is False, ui_resumed
    assert base._read(sid)['revision'] == rev_a2 and base._read(sid)['active'] == 1

    # 8. Preview split on resumed draft (claimed=True, run_status='succeeded') -> MUST succeed, can_apply=True!
    preview_events = send_request(single_app, sid, '先预览把第 1、6 张设为测试的效果', Model(
        tool('experiments.workspace_split_preview', {
            'expected_revision': rev_a2,
            'mode': 'images',
            'test_numbers': [1, 6],
        }),
    ))
    preview_card = card(preview_events, 'experiments.workspace_split_preview')
    assert preview_card is not None and preview_card.get('can_apply') is True, preview_events
    assert not preview_card.get('inspect_only'), preview_card

    # 9. Apply preview -> generates rev_a2 + 1, ready for re-confirmation & training; old archives intact.
    applied = journaled(
        single_app, sid,
        {'ui_action': {'kind': 'workspace_split_apply', 'preview_id': preview_card['split_preview_id']}},
        Model(),
    )
    applied_card = card(applied, 'experiments.draft_presentation')
    assert applied_card is not None and applied_card['draft_ready'] is True, applied
    assert base._read(sid)['revision'] == rev_a2 + 1 and base._read(sid)['run_status'] == 'idle'
    assert _archive_bytes(base, model_a) == archive_a_before
    assert _archive_bytes(base, model_a2) == archive_a2_before
    assert _inference_bytes(base, model_a2, run_a2) == infer_a2_before


def test_resume_target_disambiguation_and_security_boundaries(single_app, tmp_path):
    """Section 3.3, Section 6.1, and Section 7.2 items 1, 2, 3, 11."""
    # Prepare Model A in session 1 and a DIFFERENT Model B in project.
    sid, base = workspace_draft(single_app, _subdir(tmp_path, 'ws1'), count=6)
    single_app.state.agent_sessions.activate(sid)
    model_a, rev_a = _train_workspace_and_archive(single_app, sid, base, [2, 5])

    model_b = base.service.run(ExperimentConfig.model_validate(config_for(_subdir(tmp_path, 'model_b'))))['experiment_id']
    assert model_b != model_a

    # Point result focus to inference with DIFFERENT model B while session's training archive is A (rev_a, inactive).
    with connect_database(base.database) as db:
        base.set_focus(db, sid, 'inference', model_b, 'run-other-b')

    # Scenario 6: Ambiguous resume must NOT silently overwrite A with B; must ask user to choose.
    ambiguous = send_request(single_app, sid, '回到训练方案编辑', Model(
        tool('experiments.draft_resume', {}),
    ))
    assert ambiguous[-1][0] == 'clarify', ambiguous
    question = ambiguous[-1][1]['question']
    assert model_b[:8] in question and f'修订 {rev_a}' in question, question
    assert base._read(sid)['active'] == 0 and base._read(sid)['experiment_id'] == model_a

    # Section 6.1: Follow-up "怎么回事" must allow normal read-only inspection (NOT repeat previous error).
    def inspect_context(messages, tools):
        sys_text = system_messages(messages)
        assert model_b in sys_text and model_a in sys_text, sys_text
        return tool('experiments.session_summary', {})

    followup = send_request(
        single_app, sid, '怎么回事？',
        Model(inspect_context, say(f'当前查看的是模型 {model_b[:8]} 的推理，原训练方案是修订 {rev_a}（{model_a[:8]}）。')),
    )
    assert followup[-1][0] == 'done', followup
    assert model_b[:8] in followup[-1][1]['content'] and model_a[:8] in followup[-1][1]['content']
    assert '推理焦点不能代选' not in followup[-1][1]['content']

    # Scenario 4a: Explicitly specifying valid revision resumes A cleanly despite inference focus B.
    by_rev = send_request(single_app, sid, f'恢复修订 {rev_a}', Model(
        tool('experiments.draft_resume', {'revision': rev_a}),
    ))
    assert card(by_rev, 'experiments.draft_presentation') is not None, by_rev
    assert base._read(sid)['active'] == 1 and base._read(sid)['experiment_id'] == model_a

    # Scenario 5: Active editable draft (even while viewing inference model B) is kept intact on draft_resume.
    keep_active = send_request(single_app, sid, '回到训练方案编辑', Model(
        tool('experiments.draft_resume', {}),
    ))
    assert card(keep_active, 'experiments.draft_presentation') is not None, keep_active
    assert base._read(sid)['revision'] == rev_a and base._read(sid)['experiment_id'] == model_a

    # Scenario 4b: Explicitly specifying archive_id=model_b restores B as a new revision.
    by_archive = send_request(single_app, sid, f'改为恢复归档 {model_b}', Model(
        tool('experiments.draft_resume', {'archive_id': model_b}),
    ))
    assert card(by_archive, 'experiments.draft_presentation') is not None, by_archive
    assert base._read(sid)['base_experiment_id'] == model_b and base._read(sid)['revision'] == rev_a + 1

    # Scenario 2 (no draft, selected == A AND inference focus == A): resumes A cleanly.
    sid2 = owner(single_app)
    with connect_database(base.database) as db:
        db.execute('INSERT OR REPLACE INTO experiment_selection VALUES (?,?)', (sid2, model_a))
        base.set_focus(db, sid2, 'inference', model_a, 'run-same-a')
    same_origin = send_request(single_app, sid2, '恢复训练方案', Model(
        tool('experiments.draft_resume', {}),
    ))
    assert card(same_origin, 'experiments.draft_presentation') is not None, same_origin
    assert base._read(sid2)['base_experiment_id'] == model_a

    # Scenario 7 (empty session with ONLY inference focus, no training draft/selection): guides instead of adopting.
    sid3 = owner(single_app)
    with connect_database(base.database) as db:
        base.set_focus(db, sid3, 'inference', model_b, 'run-only-infer')
    no_plan = send_request(single_app, sid3, '回到训练方案编辑', Model(
        say('当前会话没有可恢复的训练方案，可新建方案或指定历史训练归档。'),
    ))
    assert no_plan[-1][0] == 'done' and base._read(sid3) is None
    with pytest.raises(DataError) as missing_err:
        base.resume_training(sid3)
    assert missing_err.value.code == 'EXPERIMENT_DRAFT_REQUIRED'

    # Scenario 8a: Stale revision rejected (both tool and ui_action).
    stale_rev = send_request(single_app, sid, '恢复修订 999', Model(
        tool('experiments.draft_resume', {'revision': 999}),
    ))
    assert stale_rev[-1][0] == 'clarify' and '不一致' in stale_rev[-1][1]['question'], stale_rev
    stale_ui = journaled(single_app, sid, {'ui_action': {'kind': 'experiment_resume', 'revision': 999}}, Model())
    assert stale_ui[-1][0] == 'clarify' and '已变化' in stale_ui[-1][1]['question'], stale_ui

    # Scenario 8b: Cross-project archive strictly rejected.
    foreign_project = projects.Projects(base.database).create('跨项目隔离测试')['id']
    with projects.bind(foreign_project):
        foreign_exp = base.service.run(ExperimentConfig.model_validate(config_for(_subdir(tmp_path, 'foreign'))))['experiment_id']
    cross_proj = send_request(single_app, sid, f'恢复归档 {foreign_exp}', Model(
        tool('experiments.draft_resume', {'archive_id': foreign_exp}),
    ))
    assert cross_proj[-1][0] == 'clarify' and base._read(sid)['base_experiment_id'] == model_b

    # Scenario 8c: Corrupt archive strictly rejected.
    corrupt_id = base.service.run(ExperimentConfig.model_validate(config_for(_subdir(tmp_path, 'corrupt'))))['experiment_id']
    (base.service.folder(corrupt_id) / 'result.json').write_text('{not-valid-json', encoding='utf-8')
    corrupt_res = send_request(single_app, sid, f'恢复归档 {corrupt_id}', Model(
        tool('experiments.draft_resume', {'archive_id': corrupt_id}),
    ))
    assert corrupt_res[-1][0] == 'clarify' and '损坏' in corrupt_res[-1][1]['question'], corrupt_res
    assert base._read(sid)['base_experiment_id'] == model_b


def test_resumed_draft_all_edit_and_busy_boundaries(single_app, tmp_path, monkeypatch):
    """Section 4.3, 4.4, 6.2, and Section 7.2 items 4–10, 12."""
    project_out = _subdir(tmp_path, 'profile_out')
    pid = projects.Projects(single_app.state.experiments.paths.database).create('恢复编辑项目', output_root=str(project_out))['id']
    projects.Projects(single_app.state.experiments.paths.database).select(pid)
    sid, base = workspace_draft(single_app, _subdir(tmp_path, 'ws'), count=6)
    single_app.state.agent_sessions.activate(sid)
    model_a, rev_a = _train_workspace_and_archive(single_app, sid, base, [2, 5])
    archive_before = _archive_bytes(base, model_a)

    # Resume completed training draft -> claimed=True, run_status='succeeded', resume_pending_revision=rev_a.
    assert card(send_request(single_app, sid, '回到训练方案编辑', Model(
        tool('experiments.draft_resume', {}),
    )), 'experiments.draft_presentation')
    with connect_database(base.database) as db:
        rec, claimed, _, _ = base._training_state(sid, db)
    assert claimed is True and rec['active'] == 1 and rec['run_status'] == 'succeeded'
    assert rec['document'].get('resume_pending_revision') == rev_a

    # 1. No-op edit (identical split) MUST NOT clear resume_pending_revision or unlock re-submission.
    noop = send_request(single_app, sid, '还是第 2、5 张测试', Model(
        tool('experiments.draft_update', {'expected_revision': rev_a, 'test_numbers': [2, 5]}),
    ))
    assert base._read(sid)['revision'] == rev_a
    assert base._read(sid)['document'].get('resume_pending_revision') == rev_a
    blocked = send_request(single_app, sid, '确认训练', Model(
        tool('experiments.request_run', dict(flow='training', expected_revision=rev_a))))
    assert card(blocked, 'experiments.run') is None and '尚未修改' in str(blocked)

    # 2. Parameter inspection (draft_get query) works on resumed draft.
    q_events = send_request(single_app, sid, '模型有哪些参数？', Model(
        tool('experiments.draft_get', {'query': {'topic': 'model'}}),
        say('当前为 PLS-DA，支持潜变量等参数。'),
    ))
    assert q_events[-1][0] == 'done' and card(q_events, 'experiments.draft_get') is not None

    # 3. Data profile on active_draft works on resumed draft.
    profile_events = send_request(single_app, sid, '体检一下当前草稿训练集', Model(
        tool('experiments.data_profile', {'source_kind': 'active_draft'}),
    ))
    assert card(profile_events, 'experiments.data_profile_presentation') is not None, profile_events

    # 4. Split preview (images) works on resumed draft with claimed=True & run_status='succeeded'.
    preview_res = send_request(single_app, sid, '先预览把第 3、4 张设为测试', Model(
        tool('experiments.workspace_split_preview', {
            'expected_revision': rev_a,
            'mode': 'images',
            'test_numbers': [3, 4],
        }),
    ))
    p_card = card(preview_res, 'experiments.workspace_split_preview')
    assert p_card is not None and p_card['can_apply'] is True and not p_card.get('inspect_only'), preview_res

    # 5. Spatial split preview works on resumed draft.
    spatial_res = send_request(single_app, sid, '按垂直中线预览空间划分', Model(
        tool('experiments.workspace_split', {
            'spatial': {'axis': 'vertical', 'basis': 'annotations', 'position': 0.5, 'test_side': 'after'},
        }),
    ))
    assert card(spatial_res, 'experiments.workspace_split').get('spatial_id'), spatial_res

    # 6. Direct workspace_split(test_numbers=...) works on resumed draft and creates rev_a + 1.
    direct_split = send_request(single_app, sid, '直接把第 3、4 张设为测试', Model(
        tool('experiments.workspace_split', {'test_numbers': [3, 4]}),
    ))
    assert card(direct_split, 'experiments.draft_presentation')['draft_ready'] is True, direct_split
    assert base._read(sid)['revision'] == rev_a + 1 and base._read(sid)['run_status'] == 'idle'

    # 7. Train again (split is already [3, 4] and ready), resume again, and test preprocessing + extraction + model edits on resumed draft.
    model_b, rev_b = _train_workspace_and_archive(single_app, sid, base)
    assert card(send_request(single_app, sid, '回到训练方案编辑', Model(
        tool('experiments.draft_resume', {}),
    )), 'experiments.draft_presentation')
    edit_params = send_request(single_app, sid, '改成区域均值、加 SNV、线性 SVM C=1', Model(
        tool('experiments.draft_update', {
            'expected_revision': rev_b,
            'train': {'kind': 'roi_images', 'region_method': 'region_mean'},
            'preprocessing': [{'op': 'snv', 'ddof': 1}],
            'model': {'kind': 'svm', 'kernel': 'linear', 'C': 1.0},
        }),
    ))
    assert card(edit_params, 'experiments.draft_presentation')['draft_ready'] is True, edit_params
    after_params = base._read(sid)
    assert after_params['revision'] == rev_b + 1
    assert after_params['document']['model']['kind'] == 'svm'
    assert after_params['document']['train']['region_method'] == 'region_mean'
    assert [s['op'] for s in after_params['document']['preprocessing']] == ['snv']

    # 8. Study prepare works on resumed draft (creates study preview, leaves draft untouched until adopt).
    _, rev_c = _train_workspace_and_archive(single_app, sid, base, [1, 6])
    assert card(send_request(single_app, sid, '回到训练方案编辑', Model(
        tool('experiments.draft_resume', {}),
    )), 'experiments.draft_presentation')
    study_ev = send_request(single_app, sid, '做 2 折寻优预览', Model(
        tool('experiments.study_prepare', {'folds': 2, 'components_min': 1, 'components_max': 2}),
    ))
    assert card(study_ev, 'experiments.study_preview') is not None, study_ev

    # 9. Real running training or study task MUST still reject mutations with EXPERIMENT_BUSY
    #    AND never emit double periods ("。。").
    cur_rev = base._read(sid)['revision']
    with monkeypatch.context() as mp:
        mp.setattr(base.tasks, 'active', lambda _sid: True)
        busy_preview = send_request(single_app, sid, '先预览把第 2、5 张设为测试', Model(
            tool('experiments.workspace_split_preview', {
                'expected_revision': cur_rev, 'mode': 'images', 'test_numbers': [2, 5],
            }),
        ))
        assert busy_preview[-1][0] == 'clarify', busy_preview
        msg = busy_preview[-1][1]['question']
        assert '正在运行' in msg and '。。' not in msg, msg
        with pytest.raises(DataError) as err:
            base.update(sid, type('A', (), {'model_dump': lambda *a, **k: {'expected_revision': cur_rev, 'name': 'x'}})())
        assert err.value.code == 'EXPERIMENT_BUSY'

    with monkeypatch.context() as mp:
        mp.setattr(base.study, 'has_active', lambda _sid: True)
        busy_study_preview = image_preview.preview(base, sid, [2, 5], mode='images', expected_revision=cur_rev)
        assert busy_study_preview.get('issue_code') == 'EXPERIMENT_BUSY', busy_study_preview
        with pytest.raises(DataError) as err2:
            base.update(sid, type('A', (), {'model_dump': lambda *a, **k: {'expected_revision': cur_rev, 'name': 'y'}})())
        assert err2.value.code == 'EXPERIMENT_BUSY'

    # 10. Original archived training run A remained completely intact throughout.
    assert _archive_bytes(base, model_a) == archive_before


def test_issue3_development_regression_band_tuned_and_sealed_protections(single_app, tmp_path):
    """Issue 3: real 1224咖啡豆-like development_regression + band_tuned state, independent_test guard, sealed/crossed blocks, actionable INVALID_SPLIT."""
    sid, base = workspace_draft(single_app, _subdir(tmp_path, 'ws'), count=6)
    single_app.state.agent_sessions.activate(sid)

    # Set initial split with 2 test images per class: train [1, 6] (pe:1, pet:1), test [2, 3, 4, 5] (pe:2, pet:2).
    # Then we will move one image per class (#2 pet, #4 pe) into train -> test [3, 5] (4 train / 2 test),
    # mirroring 1224咖啡豆's 12/6 -> 15/3 move!
    model_a, rev_a = _train_workspace_and_archive(single_app, sid, base, [2, 3, 4, 5])
    assert card(send_request(single_app, sid, '回到训练方案编辑', Model(
        tool('experiments.draft_resume', {}),
    )), 'experiments.draft_presentation')

    doc = base._read(sid)['document']
    assert doc['test_usage'] == 'development_regression'
    assert 'development_only' not in doc
    rows_by_num = {r['number']: r for r in doc['workspace_selection']}

    # Mark #3 and #5 as band_tuned (preprocess_preview) -> band_tuned=[3, 5], protected=[], blocked=False, eligible=False.
    _record_band_tuned(base.database, rows_by_num[3], operation='op-band-3')
    _record_band_tuned(base.database, rows_by_num[5], operation='op-band-5')

    # 1. Direct experiments.workspace_split(test_numbers=[3, 5]) MUST SUCCEED on already-development_regression draft!
    direct_ws = send_request(single_app, sid, '把每类倒数第二张移入训练集，保留第 3、5 张测试', Model(
        tool('experiments.workspace_split', {'test_numbers': [3, 5]}),
    ))
    assert card(direct_ws, 'experiments.draft_presentation')['draft_ready'] is True, direct_ws
    after_ws = base._read(sid)
    assert after_ws['revision'] == rev_a + 1
    assert after_ws['document']['test_usage'] == 'development_regression'
    assert len(after_ws['document']['train']['members']) == 4
    assert len(after_ws['document']['test']['members']) == 2

    # 2. Direct experiments.draft_update(test_numbers=[2, 3, 4, 5]) & back to [3, 5] ALSO succeed cleanly!
    direct_upd = send_request(single_app, sid, '改为第 2、3、5 张测试', Model(
        tool('experiments.draft_update', {
            'expected_revision': after_ws['revision'],
            'test_numbers': [2, 3, 5],
        }),
    ))
    assert card(direct_upd, 'experiments.draft_presentation')['draft_ready'] is True, direct_upd
    assert base._read(sid)['document']['test_usage'] == 'development_regression'

    # 3. Preview + apply path ALSO succeeds cleanly on the same band_tuned development split.
    cur_rev = base._read(sid)['revision']
    prev = send_request(single_app, sid, '先预览第 3、5 张测试', Model(
        tool('experiments.workspace_split_preview', {
            'expected_revision': cur_rev, 'mode': 'images', 'test_numbers': [3, 5],
        }),
    ))
    p_card = card(prev, 'experiments.workspace_split_preview')
    assert p_card and p_card['can_apply'] is True, prev
    applied = journaled(
        single_app, sid,
        {'ui_action': {'kind': 'workspace_split_apply', 'preview_id': p_card['split_preview_id']}},
        Model(),
    )
    assert card(applied, 'experiments.draft_presentation')['draft_ready'] is True, applied
    assert base._read(sid)['document']['test_usage'] == 'development_regression'

    # 4. Negative: claiming independent_test on band_tuned/unverified data MUST BE REJECTED with actionable reason
    #    (NEVER the generic class-coverage message).
    cur_rev = base._read(sid)['revision']
    bad_indep = send_request(single_app, sid, '把第 3、5 张改称独立测试', Model(
        tool('experiments.draft_update', {
            'expected_revision': cur_rev,
            'test_numbers': [3, 5],
            'test_usage': 'independent_test',
        }),
    ))
    assert bad_indep[-1][0] == 'clarify', bad_indep
    q_indep = bad_indep[-1][1]['question']
    assert '数据独立性未验证' in q_indep or '仅可开发验证' in q_indep, q_indep
    assert '划分无效或无法覆盖所需类别' not in q_indep
    assert base._read(sid)['revision'] == cur_rev

    # 5. Negative: independent_test draft MUST NOT silently downgrade when moving to band_tuned test images.
    # Use a fresh project so deterministic demo images have clean, unexposed source hashes.
    ind_pid = projects.Projects(base.database).create('独立测试项目')['id']
    projects.Projects(base.database).select(ind_pid)
    sid_ind, base_ind = workspace_draft(single_app, _subdir(tmp_path, 'ws_ind'), count=6)
    single_app.state.agent_sessions.activate(sid_ind)
    # Declare distinct objects via mapping preview + apply so clean split qualifies for independent_test.
    map_prev = send_request(single_app, sid_ind, '请按每图不同实物预览工作台映射', Model(
        tool('experiments.workspace_split_preview', {'mode': 'mapping', 'declaration': 'distinct'}),
    ))
    map_card = card(map_prev, 'experiments.workspace_split_preview')
    assert map_card and map_card['can_apply'] is True, map_prev
    assert card(journaled(
        single_app, sid_ind,
        {'ui_action': {'kind': 'workspace_split_apply', 'preview_id': map_card['split_preview_id']}},
        Model(),
    ), 'experiments.draft_presentation')
    # Split cleanly to [2, 5] -> eligible=True -> test_usage='independent_test'.
    assert card(send_request(single_app, sid_ind, '第 2、5 张独立测试', Model(
        tool('experiments.workspace_split', {'test_numbers': [2, 5]}),
    )), 'experiments.draft_presentation')
    assert base_ind._read(sid_ind)['document']['test_usage'] == 'independent_test'
    ind_rows = {r['number']: r for r in base_ind._read(sid_ind)['document']['workspace_selection']}
    # Expose #3 via preprocess_preview -> band_tuned=[3] if chosen as test.
    _record_band_tuned(base_ind.database, ind_rows[3], operation='op-ind-band-3')
    rev_ind = base_ind._read(sid_ind)['revision']
    # Direct workspace_split onto band_tuned #3 must reject silent downgrade with real reason.
    silent_downgrade = send_request(single_app, sid_ind, '改第 3、5 张测试', Model(
        tool('experiments.workspace_split', {'test_numbers': [3, 5]}),
    ))
    assert silent_downgrade[-1][0] == 'clarify', silent_downgrade
    q_down = silent_downgrade[-1][1]['question']
    assert '原方案为独立测试' in q_down and '划分无效或无法覆盖所需类别' not in q_down, q_down
    assert base_ind._read(sid_ind)['revision'] == rev_ind
    # Explicit development_regression opt-in via draft_update succeeds cleanly.
    explicit_dev = send_request(single_app, sid_ind, '改第 3、5 张做开发验证', Model(
        tool('experiments.draft_update', {
            'expected_revision': rev_ind,
            'test_numbers': [3, 5],
            'test_usage': 'development_regression',
        }),
    ))
    assert card(explicit_dev, 'experiments.draft_presentation') is not None, explicit_dev
    assert base_ind._read(sid_ind)['document']['test_usage'] == 'development_regression'

    # 6. Negative: sealed independent-test image (#6) MUST NEVER be moved into training or development validation.
    _record_sealed_test(base_ind.database, ind_rows[6], run_id='sealed-ind-6')
    rev_sealed = base_ind._read(sid_ind)['revision']
    sealed_ws = send_request(single_app, sid_ind, '只留第 2、4 张测试，把第 6 张放进训练集', Model(
        tool('experiments.workspace_split', {'test_numbers': [2, 4]}),
    ))
    assert sealed_ws[-1][0] == 'clarify', sealed_ws
    q_sealed = sealed_ws[-1][1]['question']
    assert '已登记或已消费独立测试' in q_sealed and '划分无效或无法覆盖所需类别' not in q_sealed, q_sealed
    assert base_ind._read(sid_ind)['revision'] == rev_sealed

    sealed_upd = send_request(single_app, sid_ind, '把第 6 张移入训练集', Model(
        tool('experiments.draft_update', {'expected_revision': rev_sealed, 'test_numbers': [2, 4]}),
    ))
    assert sealed_upd[-1][0] == 'clarify' and '已登记或已消费独立测试' in sealed_upd[-1][1]['question'], sealed_upd
    assert base_ind._read(sid_ind)['revision'] == rev_sealed

    # 7. Negative: crossed same-object images MUST BE REJECTED with actionable object-crossing reason.
    cross_pid = projects.Projects(base.database).create('交叉实物项目')['id']
    projects.Projects(base.database).select(cross_pid)
    sid_cross, base_cross = workspace_draft(single_app, _subdir(tmp_path, 'ws_cross'), count=6)
    single_app.state.agent_sessions.activate(sid_cross)
    same_prev = send_request(single_app, sid_cross, '第 1 和 4 张是同一个实物', Model(
        tool('experiments.workspace_split_preview', {'mode': 'mapping', 'same_numbers': [1, 4]}),
    ))
    same_card = card(same_prev, 'experiments.workspace_split_preview')
    assert same_card and same_card['can_apply'] is True, same_prev
    assert card(journaled(
        single_app, sid_cross,
        {'ui_action': {'kind': 'workspace_split_apply', 'preview_id': same_card['split_preview_id']}},
        Model(),
    ), 'experiments.draft_presentation')
    crossed_res = send_request(single_app, sid_cross, '第 2、4 张作测试', Model(
        tool('experiments.workspace_split', {'test_numbers': [2, 4]}),
    ))
    assert crossed_res[-1][0] == 'clarify', crossed_res
    q_cross = crossed_res[-1][1]['question']
    assert '已声明实物' in q_cross and '划分无效或无法覆盖所需类别' not in q_cross, q_cross

    # 8. Sanitization check: safe_error preserves actionable INVALID_SPLIT detail while redacting local paths.
    detail = r'图片 6 冲突，位于 C:\Users\secret\sample.hdr，请调整。'
    assert '图片 6' not in safe_error(DataError('INVALID_SPLIT', detail))['detail']
    redacted = safe_error(DataError('INVALID_SPLIT', detail, image_ordinal=6))
    assert redacted['error'] == 'INVALID_SPLIT' and redacted['next_action'] == 'check_split'
    assert redacted['outcome'] == 'blocked' and redacted['retryable'] is False
    assert 'C:\\Users\\secret' not in redacted['detail'] and '本地输入源' in redacted['detail']
    assert '图片 6 冲突' in redacted['detail']
