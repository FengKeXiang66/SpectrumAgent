"""Deterministic local commands and tool-based archive access."""

import pytest

from test_experiment_conversation import application, enable_kit, machine_for, ScriptedModel, tool, workspace
from spectrumagent.agent.experiment_authorization import history_for_model
from spectrumagent.agent.tool_catalog import ToolOffer
from spectrumagent.agent.workflow_messages import RequestMessages, instructions, readable
from spectrumagent.agent.llm import ChatResult, _DENY_TEXT
from spectrumagent.agent.state import AgentStore


@pytest.mark.parametrize('prior', [[], [{'role':'assistant','content':'你也可以先去设置页登记数据源。'}]])
def test_general_dialogue_prompt_distinguishes_local_experiment_from_canvas(application, prior):
    version = {'system_prompt': '已保存的系统提示', 'examples_json': '[]'}
    offer = ToolOffer(application.state.agent_tools.snapshot(), {'annotation', 'admin'})
    request = RequestMessages(offer)
    instructions(request, version, {}, has_paths=True)
    request.extend(history_for_model(prior), 'history')
    prompt = '\n'.join(row['content'] for row in request.messages if row['role'] == 'system')
    assert _DENY_TEXT.search(prompt) is None
    assert {'core', 'local_input', 'intake', 'annotation.boundary', 'skill.custom'} <= request.blocks.keys()
    assert all(text in prompt for text in ('仅用本机引用', '不强制登记', 'ENVI 与 ROI JSON', 'NPZ/MAT',
                                            '已有标注无需重做', '明确人工操作才进画布', '批量标注先预览',
                                            '统一训练方案', '不代用户确认'))
    assert '按配方预处理并训练' not in prompt
    assert {'role': 'system', 'content': version['system_prompt']} in request.messages
    assert all(row in request.messages for row in prior)


def test_workbench_history_keeps_references_local_and_formats_only_status_fields():
    import json
    from spectrumagent.agent.conversation import _message, _workbench_summary

    def replay(tool, data):
        message = _message('step', {'tool': tool, 'status': 'ok', 'result_summary': data})
        return json.loads(message['content'])['recorded_tool_result']['summary']

    saved = {'sample_1_status': 'ready', 'sample_1_run_id': 'previous', 'recipe_1_name': '旧模板',
             'sample_2_status': 'need_preprocess', 'sample_2_run_id': '', 'recipe_count': 1}
    assert replay('workspace.current', saved) == {'historical': True, 'refresh': 'workspace.current'}
    assert _workbench_summary('workspace.current', saved) == {
        'sample_1_status': '已标注，有当前有效配方结果',
        'sample_2_status': '已标注，可配置训练'}
    assert saved['sample_2_status'] == 'need_preprocess'
    assert replay('preprocess.recipes', {'recipe_1_is_default': True, 'ai_operators': 'snv',
                                         'recipe_1_version_id': 'version'}) == {'recipe_1_source': '系统内置'}
    assert readable('字段 need_preprocess、need_preprocess.hdr', {}) == '字段 need_preprocess、need_preprocess.hdr'


def test_legacy_workbench_instructions_only_follow_their_own_kits(application):
    from spectrumagent.agent.skill import WORKFLOW_PROMPT

    snapshot = application.state.agent_tools.snapshot()
    version = {'system_prompt': WORKFLOW_PROMPT, 'examples_json': '[]'}
    for kit in ('annotation', 'experiment', 'preprocess_recipe', 'regression'):
        request = RequestMessages(ToolOffer(snapshot, {kit}))
        instructions(request, version, {})
        messages = request.messages
        prompt = '\n'.join(row['content'] for row in messages if row['role'] == 'system')
        assert ('workspace.recipe_edit' in prompt) == (kit == 'preprocess_recipe')
        assert ('modeling.regression_plan_get' in prompt) == (kit == 'regression')


def test_crop_text_reaches_normal_npz_edit(application):
    base = application.state.agent_tools.experiment_dialogue
    owner = AgentStore(base.database).create_session()['id']
    from spectrumagent.agent.tools.experiments import DraftUpdate
    base.capture(owner,'训练数据和测试数据')
    base.update(owner,DraftUpdate.model_validate({'expected_revision':base._read(owner)['revision'],'name':'NPZ 草稿',
                                                 'train':{'kind':'npz'}}))
    model=ScriptedModel(ChatResult(content='请先确认是否重新映射 NPZ 的波长轴',finish_reason='stop'))
    events=list(machine_for(application,owner,model).message(content='把目标波长改为 1105–1115 nm'))
    assert model.requests and '已过期' not in str(events)


def test_history_selection_and_comparison_use_results_kit(application, tmp_path):
    from test_experiments import config_for
    from spectrumagent.experiments.schema import ExperimentConfig

    service = application.state.experiments
    owner = AgentStore(service.paths.database).create_session()['id']
    config = config_for(tmp_path)
    earlier = service.run(ExperimentConfig.model_validate(config))['experiment_id']
    config['name'] = '最近实验'
    latest = service.run(ExperimentConfig.model_validate(config))['experiment_id']
    model = ScriptedModel(enable_kit('results'), tool('experiments.history_list', {}), tool('experiments.history_select', {'experiment_id': latest}),
                          enable_kit('results'), tool('experiments.history_compare', {'first_id': latest, 'second_id': earlier}))
    machine = machine_for(application, owner, model)

    events = list(machine.message(content='打开最近一次实验报告'))
    assert events[-1][1]['task_result'] == 'observed'
    assert any(kind=='step' and data['tool']=='experiments.history_select'
               and data['result_summary']['archived_experiment_id']==latest for kind,data in events)
    assert len(model.requests) == 3

    events = list(machine.message(content='对比上次和上上次实验'))
    assert any(kind=='step' and data['tool']=='experiments.history_compare' and data['status']=='ok' for kind,data in events)
    assert events[-1][1]['task_result']=='observed' and '测试准确率' in events[-1][1]['content']
    assert len(model.requests) == 5


@pytest.mark.parametrize(('command', 'text'), [
    ('确认训练', '核对完整实验方案'), ('确认推理', '待确认'), ('确认寻优', '寻优'),
])
def test_explicit_shortcuts_never_call_model(application, command, text):
    owner = application.state.agent_sessions.create()['id']
    model = ScriptedModel()
    events = list(machine_for(application, owner, model).message(content=command))
    assert not model.requests
    assert text in (events[-1][1].get('question') or events[-1][1].get('content') or events[-1][1].get('detail', '')), events
