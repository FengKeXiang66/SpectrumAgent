"""Deterministic local commands and tool-based archive access."""
from types import SimpleNamespace

import pytest

from test_experiment_conversation import application, enable_kit, machine_for, ScriptedModel, tool, workspace
from spectrumagent.agent import workflow
from spectrumagent.agent.llm import ChatResult, _DENY_TEXT
from spectrumagent.agent.state import AgentStore


@pytest.mark.parametrize('prior', [[], [{'role':'assistant','content':'你也可以先去设置页登记数据源。'}]])
def test_general_dialogue_prompt_distinguishes_local_experiment_from_canvas(prior):
    machine = SimpleNamespace(_history_messages=lambda version, **kwargs: prior)
    version = {'system_prompt':'已保存的系统提示', 'examples_json':'[]'}
    messages = workflow._messages(machine, version, {'current_datasets': []},
                                  '我有本地高光谱数据，想训练塑料分类模型。', None, active_kits={'annotation'})
    prompt = next(row['content'] for row in messages if row['role']=='system' and '路线 A' in row['content'])
    assert _DENY_TEXT.search(prompt) is None
    intro, a = prompt.split('2. 通用导入', 1)
    a, b = a.split('3. 路线 B', 1)
    b, consistency = b.split('4. ', 1)
    assert all(text in intro for text in ('source_hdr', '只读配对', '分组划分', '波长对齐', 'Study', '批量推理', '再问用户'))
    assert all(text in a for text in ('外部 ROI 标注 JSON', '训练和测试 NPZ', '无需到设置页登记数据源',
                                      '无需调用 sources.scan 或 datasets.import', '粘贴本地文件或目录路径',
                                      '「选择目录」', '「选择文件」', '脱敏为内部引用'))
    assert all(text in a for text in ('数据接入卡片', '尚未标注或已有标注', '不要求用户重做超像素', '不要在导入或查看数据时强制要求'))
    assert all(text in b for text in ('未标注原图', '不能要求路径导入用户先去设置页', 'sources.scan 和 datasets.import', '超像素画布标注'))
    assert '不能据此要求路线 A 先登记' in consistency
    assert messages[0]['content']==version['system_prompt']
    assert all(row in messages for row in prior)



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
    model = ScriptedModel(tool('experiments.history_list', {}), tool('experiments.history_select', {'experiment_id': latest}),
                          enable_kit('results'), tool('experiments.history_compare', {'first_id': latest, 'second_id': earlier}))
    machine = machine_for(application, owner, model)

    events = list(machine.message(content='打开最近一次实验报告'))
    assert events[-1][1]['task_result'] == 'succeeded'
    assert any(kind=='step' and data['tool']=='experiments.history_select'
               and data['result_summary']['archived_experiment_id']==latest for kind,data in events)
    assert len(model.requests) == 2

    events = list(machine.message(content='对比上次和上上次实验'))
    assert any(kind=='step' and data['tool']=='experiments.history_compare' and data['status']=='ok' for kind,data in events)
    assert events[-1][1]['task_result']=='succeeded' and '测试准确率' in events[-1][1]['content']
    assert len(model.requests) == 4


@pytest.mark.parametrize(('command', 'text'), [
    ('确认训练', '核对完整实验方案'), ('确认推理', '待确认'), ('确认寻优', '寻优'),
])
def test_explicit_shortcuts_never_call_model(application, command, text):
    owner = application.state.agent_sessions.create()['id']
    model = ScriptedModel()
    events = list(machine_for(application, owner, model).message(content=command))
    assert not model.requests
    assert text in (events[-1][1].get('question') or events[-1][1].get('content') or events[-1][1].get('detail', '')), events
