"""Structured Study previews preserve the training-only and confirmation boundaries."""
import json
from pathlib import Path

import pytest

from test_experiment_conversation import application, machine_for, patch_for, tool, workspace
from test_agent_router import RoutingModel

from backend.database import connect_database
from spectrumagent.agent.state import AgentStore
from spectrumagent.agent.tools.experiments import DraftUpdate
from spectrumagent.experiments import study


ROUTE = '{"intent":"study_tune","explain_result":false,"confidence":"high"}'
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
    model = RoutingModel(ROUTE, tool('experiments.study_prepare', MULTIMODEL))
    text = ('发起寻优，折数 3，预处理候选原谱、吸光度、MSC，模型候选 PLS-DA、SVM、RF，'
            'SVM 核函数用 linear，C 取 10 和 100，步长保持不变')
    first = preview(list(machine_for(application, owner, model).message(content=text)))
    initial = draft(dialogue.study, owner)
    assert initial['spec'] == MULTIMODEL and 'text' not in initial
    assert initial['turn'] == AgentStore(dialogue.database).rounds(owner)[-1]['turn_id']
    assert initial['options']['model_kinds'] == MULTIMODEL['model_kinds']
    assert initial['options']['other_models'][1]['C'] == 100
    assert any('吸光度 / MSC' == entry['name'] for entry in initial['options']['preparations'])
    assert 'test' not in initial['config']
    assert dialogue.confirmation(owner) == ('study', initial['revision'], first['study_preview_id'])
    assert not dialogue.study.has_active(owner) and dialogue.study.latest(owner) is None

    model = RoutingModel(ROUTE, tool('experiments.study_prepare', {'edit': True, 'folds': 4}))
    second = preview(list(machine_for(application, owner, model).message(content='折数改成四折，其他保持不变')))
    context = json.loads(model.requests[0][0][1]['content'])
    assert context['study_draft']['spec'] == MULTIMODEL and 'experiment_draft' in context
    assert second['study_preview_id'] != first['study_preview_id']
    assert draft(dialogue.study, owner)['spec'] == {**MULTIMODEL, 'folds': 4}

    prior = dialogue.confirmation(owner)
    invalid = RoutingModel(ROUTE, tool('experiments.study_prepare', {'edit': True, 'sg_windows': [4]}))
    events = list(machine_for(application, owner, invalid).message(content='调整寻优，把 SG 窗口改成 4'))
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
    model = RoutingModel(ROUTE, mixed)
    events = list(machine_for(application, owner, model).message(content='调整寻优，改为四折'))
    assert events[-1][0] == 'error' and events[-1][1]['code'] == 'EXPERIMENT_TOOL_PROTOCOL', events
    assert dialogue._read(owner) == before
    assert dialogue.confirmation(owner) == before_confirmation
    assert draft(dialogue.study, owner)['id'] == card['study_preview_id']

    model = RoutingModel(ROUTE, tool('experiments.study_prepare', {'edit': True, 'folds': 4}))
    events = list(machine_for(application, owner, model).message(content='调整寻优，步长保持不变，每类上限改成 30'))
    assert events[-1][0] == 'clarify' and '训练方案中修改' in events[-1][1]['question']
    assert len(model.requests) == 1 and not model.routing_requests
    assert dialogue.confirmation(owner) == before_confirmation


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
