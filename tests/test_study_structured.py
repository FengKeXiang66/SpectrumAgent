"""Structured Study previews preserve the training-only and confirmation boundaries."""
import json
from pathlib import Path

import pytest

from test_experiment_conversation import application, enable_kit, machine_for, patch_for, ScriptedModel, tool, workspace
from test_model_planning import run

from backend.database import connect_database
from spectrumagent.agent.state import AgentStore
from spectrumagent.agent.tools.experiments import DraftUpdate
from spectrumagent.experiments import study


MULTIMODEL = dict(folds=3, profiles=['raw', 'absorbance'], normalizations=['none', 'msc'],
                  model_kinds=['plsda', 'svm', 'rf'], svm_kernels=['linear'], svm_c=[10, 100])


def draft(manager, owner):
    with connect_database(manager.dialogue.database) as db:
        return manager._draft(owner, db)


@pytest.fixture
def ready(application, tmp_path):
    dialogue = application.state.agent_tools.experiment_dialogue
    owner = AgentStore(dialogue.database).create_session()['id']
    config, patch = patch_for(tmp_path)
    dialogue.capture(owner, '训练 '+config['train']['paths'][0]+' 测试 '+config['test']['paths'][0])
    dialogue.update(owner, DraftUpdate.model_validate(patch))
    return owner, dialogue, config


def test_effective_grid_and_family_validation(ready):
    from spectrumagent.agent.model_views import receipt
    from spectrumagent.data import DataError
    owner, dialogue, _ = ready
    prepare = dialogue.study.prepare_structured
    for key, value in [('svm_c', [1]), ('rf_n_estimators', [50]), ('cnn_epochs', [10])]:
        with pytest.raises(DataError, match='model_kinds') as invalid:
            prepare(owner, 'invalid', {key: value})
        from spectrumagent.data.validation import safe_error
        assert key in receipt('experiments.study_prepare', safe_error(invalid.value))['detail']
    _, first = prepare(owner, 'first', dict(model_kinds=['svm'], svm_kernels=['linear']), structured=True)
    grid = json.loads(receipt('experiments.study_prepare', first)['study_grid_json'])
    assert grid['profiles'] == ['raw', 'sg1', 'sg2']
    prepare(owner, 'edit', dict(edit=True, svm_c=[2], profiles=['sg1','sg2']))
    actual = dialogue.study.draft_summary(owner)['spec']
    assert actual['profiles'] == ['sg1','sg2'] and actual['svm_c'] == [2]
    for key in ('normalizations', 'sg_windows', 'model_kinds'):
        assert actual[key] == grid[key]


def preview(events):
    cards = [p['result_summary'] for kind, p in events if kind == 'step' and p['tool'] == 'experiments.study_preview']
    assert len(cards) == 1 and events[-1][0] == 'clarify', events
    return cards[0]


def test_online_multimodel_preview_edits_spec_without_reading_holdout(application, ready, monkeypatch):
    owner, dialogue, config = ready
    holdout = Path(config['test']['paths'][0])
    original_load = study.np.load

    def train_only(path, *args, **kwargs):
        if isinstance(path, (str, Path)):
            assert Path(path) != holdout, 'Study preview reached the holdout file'
        return original_load(path, *args, **kwargs)

    monkeypatch.setattr(study.np, 'load', train_only)
    model = ScriptedModel(enable_kit('experiment', 'study'), tool('experiments.study_prepare', MULTIMODEL))
    text = ('发起寻优，折数 3，预处理候选原谱、吸光度、MSC，模型候选 PLS-DA、SVM、RF，'
            'SVM 核函数用 linear，C 取 10 和 100，步长保持不变')
    application.state.agent_sessions.activate(owner)
    first = preview(run(application, owner, text, model))
    initial = draft(dialogue.study, owner)
    assert initial['spec'] == MULTIMODEL and 'text' not in initial
    assert initial['turn'] == AgentStore(dialogue.database).rounds(owner)[-1]['turn_id']
    assert initial['options']['model_kinds'] == MULTIMODEL['model_kinds']
    assert initial['options']['other_models'][1]['C'] == 100
    assert any('吸光度 / MSC' == entry['name'] for entry in initial['options']['preparations'])
    assert 'test' not in initial['config']
    assert dialogue.confirmation(owner) == ('study', initial['revision'], first['study_preview_id'])
    assert not dialogue.study.has_active(owner) and dialogue.study.latest(owner) is None

    model = ScriptedModel(tool('experiments.study_prepare', {'edit_study': True, 'folds': 4}))
    second = preview(run(application, owner, '折数改成四折，其他保持不变', model))
    fields = {t['function']['name']: t['function']['parameters']['properties'] for t in model.requests[0][1]}
    assert 'edit_study' in fields['experiments.study_prepare'] and 'edit' not in fields['experiments.study_prepare']
    assert 'edit_study' not in fields['experiments.draft_update']
    context = next(json.loads(m['content']) for m in model.requests[0][0]
                   if m['role'] == 'system' and m['content'].startswith('{"experiment_draft"'))
    assert context['study_draft']['spec'] == {**MULTIMODEL, 'sg_windows': []} and 'experiment_draft' in context
    assert second['study_preview_id'] != first['study_preview_id']
    assert draft(dialogue.study, owner)['spec'] == {**MULTIMODEL, 'folds': 4}

    prior = dialogue.confirmation(owner)
    invalid = ScriptedModel(tool('experiments.study_prepare', {'edit': True, 'sg_windows': [4]}))
    events = run(application, owner, '调整寻优，把 SG 窗口改成 4', invalid)
    assert events[-1][0] == 'clarify' and '奇数' in events[-1][1]['question']
    assert any(kind == 'step' and p['tool'] == 'experiments.study_preview_retained' for kind, p in events)
    assert dialogue.confirmation(owner) == prior and draft(dialogue.study, owner)['id'] == second['study_preview_id']


def test_study_protocol_rejects_mixed_writes_and_sampling_change(application, ready):
    owner, dialogue, _ = ready
    _, card = dialogue.study.prepare_structured(owner, 'initial', MULTIMODEL, structured=True)
    before = dialogue._read(owner)
    before_confirmation = dialogue.confirmation(owner)
    mixed = tool('experiments.study_prepare', {'edit': True, 'folds': 4})
    mixed.tool_calls = tool('experiments.draft_update', {'expected_revision': before['revision'], 'name': '不应修改'}).tool_calls + mixed.tool_calls
    model = ScriptedModel(mixed)
    events = list(machine_for(application, owner, model).message(content='调整寻优，改为四折'))
    # The unified dialogue asks for separate requests before either write is executed.
    assert events[-1][0] == 'clarify' and '本组未执行' in events[-1][1]['question'], events
    assert not any(e == 'step' and v.get('tool') in ('experiments.draft_update','experiments.study_prepare')
                   for e, v in events)
    assert dialogue._read(owner) == before
    assert dialogue.confirmation(owner) == before_confirmation
    assert draft(dialogue.study, owner)['id'] == card['study_preview_id']

    model = ScriptedModel(tool('experiments.study_prepare', {'edit': True, 'folds': 4}))
    events = list(machine_for(application, owner, model).message(content='调整寻优，步长保持不变，每类上限改成 30'))
    assert events[-1][0] == 'clarify' and '训练方案中修改' in events[-1][1]['question']
    assert len(model.requests) == 1
    assert dialogue._read(owner) == before
    assert dialogue.confirmation(owner) == before_confirmation
    assert draft(dialogue.study, owner)['id'] == card['study_preview_id']


def test_fallback_edit_upgrades_legacy_draft_and_failed_archive_change_keeps_confirmation(ready):
    owner, dialogue, config = ready
    manager = dialogue.study
    manager.prepare(owner, 'start', '发起寻优，折数 3，步长保持不变；模型候选：SVM；SVM C：10')
    existing = draft(manager, owner)
    existing.pop('spec')
    existing['text'] = '发起寻优，折数 3；模型候选：SVM；SVM C：10'
    with connect_database(dialogue.database) as db:
        db.execute('UPDATE study_draft SET document=? WHERE session_id=?', (json.dumps(existing), owner))
    manager.prepare(owner, 'next', '调整寻优，SVM 核函数：linear')
    spec = draft(manager, owner)['spec']
    assert spec == {'folds': 3, 'model_kinds': ['svm'], 'svm_c': [10], 'svm_kernels': ['linear']}

    from spectrumagent.experiments.schema import ExperimentConfig
    archived = dialogue.service.run(ExperimentConfig.model_validate(config))['experiment_id']
    previous_training = dialogue._read(owner)
    previous_draft = draft(manager, owner)
    previous_confirmation = dialogue.confirmation(owner)
    with pytest.raises(ValueError, match='潜变量范围'):
        manager.prepare_structured(owner, 'invalid', {'archive_id': archived, 'components_max': 64})
    assert dialogue._read(owner) == previous_training
    assert draft(manager, owner) == previous_draft
    assert dialogue.confirmation(owner) == previous_confirmation
