"""Explicit inference requests offer the inference kit on the first model call."""
import numpy as np

from spectrumagent.agent.llm import ChatResult
from spectrumagent.agent.state import AgentStore
from test_experiment_conversation import application, machine_for, ScriptedModel, tool, workspace  # noqa: F401
from test_experiment_inference import train
from test_experiment_study import envi_scene


def test_explicit_inference_request_offers_inference_tools(application, tmp_path):
    model_id, dialogue = train(application, tmp_path)
    owner = AgentStore(dialogue.database).create_session()['id']
    folder = tmp_path / '9-17'
    (folder / '卡蒂姆').mkdir(parents=True)
    envi_scene(folder / '卡蒂姆' / 'a.hdr', np.arange(1100, 1145, 5))
    settings = dict(kind='envi', source_refs=['I1'], wavelength_unit='nm', mapping_window_nm=5.,
                    nearest_tolerance_nm=2., quality=dict(min_mean=0., min_std=0., max_zero_fraction=1., saturation=None),
                    foreground=dict(mode='none'))
    scripted = ScriptedModel(tool('experiments.inference_update', {
        'expected_revision': 1, 'model_id': model_id, 'input': settings}),
        ChatResult(content='已生成推理方案，请核对。', finish_reason='stop'))
    events = list(machine_for(application, owner, scripted).message(
        content=f'使用模型 {model_id} 进行推理，数据目录为 "{folder}"'))
    offered = {item['function']['name'] for item in scripted.requests[0][1]}
    assert {'experiments.inference_update', 'experiments.inference_inspect'} <= offered
    system = '\n'.join(m['content'] for m in scripted.requests[0][0] if m['role'] == 'system')
    assert '放在 input 对象内' in system
    assert events[-1][0] == 'clarify' and 'ENVI原图' in events[-1][1]['question']
    draft = dialogue.read(owner)
    assert draft['document']['model_id'] == model_id and draft['document']['input']['kind'] == 'envi'


def test_result_card_with_directory_and_explicit_off_reviews_without_probe_or_run(application, tmp_path):
    import json
    model_id, dialogue = train(application, tmp_path, image=True)
    owner = AgentStore(dialogue.database).create_session()['id']
    folder = tmp_path / '9-17'
    (folder / '红波旁').mkdir(parents=True)
    envi_scene(folder / '红波旁' / 'a.hdr', np.arange(1100, 1145, 5))
    scripted = ScriptedModel(tool('experiments.inference_update', {
        'expected_revision': 1, 'model_id': model_id,
        'input': dict(kind='envi', source_refs=['I1'], wavelength_unit='nm', mapping_window_nm=5.,
                      nearest_tolerance_nm=2., quality=dict(min_mean=0., min_std=0., max_zero_fraction=1.,
                                                          saturation=None), foreground=dict(mode='none'))}),
        ChatResult(content='已生成推理方案，请核对。', finish_reason='stop'))
    events = list(machine_for(application, owner, scripted).message(
        content=f'使用模型 {model_id} 对所附数据建立推理方案，仅建稿，等待我确认。不启用前景筛选。 "{folder}"'))
    system = '\n'.join(m['content'] for m in scripted.requests[0][0] if m['role'] == 'system')
    assert 'input.foreground={"mode":"none"}' in system and '不追问导出模式' in system
    assert '关闭前景筛选省略 foreground' not in system
    receipts = [step for kind, step in events if kind == 'step']
    assert not any(s['tool'] in {'experiments.foreground_probe','experiments.inference_run'} for s in receipts)
    cards = [json.loads(s['result_summary']['inference_card_json']) for s in receipts
             if s['tool'] == 'experiments.inference_presentation']
    assert len(cards) == 1 and cards[0]['ready'] and cards[0]['review_token']
    assert not cards[0]['foreground_enabled'] and cards[0]['checked_files'] == 1
    assert dialogue.read(owner)['run_id'] is None


def test_inference_parameter_reply_is_not_routed_to_band_trial(application, tmp_path):
    model_id, dialogue = train(application, tmp_path)
    owner = AgentStore(dialogue.database).create_session()['id']
    folder = tmp_path / '9-17'
    (folder / '卡蒂姆').mkdir(parents=True)
    envi_scene(folder / '卡蒂姆' / 'a.hdr', np.arange(1100, 1145, 5))
    partial = ScriptedModel(tool('experiments.inference_update', {
        'expected_revision': 1, 'model_id': model_id,
        'input': dict(kind='envi', source_refs=['I1'], wavelength_unit='nm')}),
        ChatResult(content='请补充映射窗口、容差和质量筛选。', finish_reason='stop'))
    list(machine_for(application, owner, partial).message(
        content=f'使用模型 {model_id} 进行推理，数据目录为 "{folder}"'))
    revision = dialogue.read(owner)['revision']
    assert revision == 2
    settings = dict(kind='envi', source_refs=['I1'], wavelength_unit='nm', mapping_window_nm=5.,
                    nearest_tolerance_nm=2., quality=dict(min_mean=0., min_std=0., max_zero_fraction=1., saturation=None),
                    foreground=dict(mode='none'))
    scripted = ScriptedModel(tool('experiments.inference_update', {
        'expected_revision': revision, 'model_id': model_id, 'input': settings}),
        ChatResult(content='推理方案已补全，请核对。', finish_reason='stop'))
    events = list(machine_for(application, owner, scripted).message(
        content='映射窗口 5 nm，最近通道容差 2 nm；质量筛选：最低均值 0、最低标准差 0、零值比例上限 1、不设饱和上限；前景筛选先关闭。'))
    assert scripted.requests, 'inference parameter reply was hijacked before the model ran'
    offered = {item['function']['name'] for item in scripted.requests[0][1]}
    assert 'experiments.inference_update' in offered
    assert not any(kind == 'error' for kind, _ in events), events
    updated = dialogue.read(owner)['document']['input']
    assert updated['mapping_window_nm'] == 5. and updated['nearest_tolerance_nm'] == 2.
    assert updated['quality']['saturation'] is None


def test_inference_update_top_level_fields_explain_nesting(application):
    import json
    import pytest
    from spectrumagent.data import DataError
    from spectrumagent.data.validation import safe_error
    with pytest.raises(DataError) as failure:
        application.state.agent_tools.validate('experiments.inference_update', json.dumps({
            'expected_revision': 2, 'mapping_window_nm': 5, 'nearest_tolerance_nm': 2,
            'quality': {'min_mean': 0, 'min_std': 0, 'max_zero_fraction': 1, 'saturation': None}}))
    summary = safe_error(failure.value)
    assert summary['field_1_location'] == 'mapping_window_nm'
    assert 'input' in summary['field_1_message']


def test_spectrum_model_envi_inference_reports_stage_mismatch_without_probe(application, tmp_path):
    from spectrumagent.agent.tools.inference import InferenceUpdate
    model_id, inference = train(application, tmp_path)
    owner = AgentStore(inference.database).create_session()['id']
    folder = tmp_path / '9-17'
    header = folder / '卡蒂姆' / 'a.hdr'
    header.parent.mkdir(parents=True)
    envi_scene(header, np.arange(1100, 1145, 5))
    inference.capture(owner, f'用模型 {model_id} 推理 "{folder}"')
    row = inference.read(owner)
    settings = dict(kind='envi', source_refs=['I1'], wavelength_unit='nm', mapping_window_nm=5.,
                    nearest_tolerance_nm=2., quality=dict(min_mean=0., min_std=0., max_zero_fraction=1., saturation=None))
    inference.update(owner, InferenceUpdate(expected_revision=row['revision'], model_id=model_id, input=settings))
    view = inference.presented(owner, 'review-turn')
    assert view['can_run'] is False
    assert '不能直接冒充整图像元分类模型' in view['question']
    fields = {item['label']: item['value'] for group in view['presentation']['groups'] for item in group['fields']}
    assert fields.get('前景规则') != '待选择'
