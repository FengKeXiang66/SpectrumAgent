from test_model_planning import application, workspace, owner, run, ScriptedModel, end
from test_data_intake import source
import pytest


@pytest.mark.parametrize('text', [
    '导入失败的原因是什么？', '这次接入出错是因为什么？', '重试导入？', '继续上次导入？',
    '不要继续导入，解释一下数据格式', '他说“只重试失败项”，会覆盖吗？',
    '取消导入？', '标签改成红色有什么影响', '“确认分组”代表什么？',
    '请解释配对预览', '不要采用波长建议，讲讲原理', '停止自动标注？',
])
def test_intake_discussion(application, owner, tmp_path, text):
    images, _ = source(tmp_path)
    intake = application.state.agent_tools.data_intake
    events = run(application, owner, f'导入 "{images}"', ScriptedModel())
    before = intake.read(owner)
    assert before and len(before['imported_ids']) == 2, events
    model = ScriptedModel(end())
    events = run(application, owner, text, model)
    assert before == intake.read(owner), events
    assert model.requests and model.requests[0][0][-1]['content'] == text, events
    assert not any(k == 'step' for k, _ in events)


def test_unbound_import_discussion_does_not_open_an_intake(application, owner):
    intake = application.state.agent_tools.data_intake
    for text in ('导入失败的原因是什么', '导入的图片有多少', '继续导入？'):
        model = ScriptedModel(end())
        events = run(application, owner, text, model)
        assert model.requests and not intake.read(owner), events


def test_intake_question_or_unrelated_path_cannot_accept_a_choice(application, owner, tmp_path):
    images, _ = source(tmp_path)
    intake = application.state.agent_tools.data_intake
    run(application, owner, '导入原图', ScriptedModel())
    run(application, owner, f'"{images}"', ScriptedModel())
    before = intake.read(owner)
    assert before['stage'] == 'choose_mode'
    for text in ('已有标注？', '未标注?', '确认导入？', '以后再说', '与原图同目录？',
                 f'查看光谱分布 "{images}"', f'查看已有标注的数据分布 "{images}"'):
        model = ScriptedModel(end())
        events = run(application, owner, text, model)
        assert model.requests and before == intake.read(owner), events
    run(application, owner, '未标注', ScriptedModel())
    assert intake.read(owner)['stage'] == 'imported'
    model = ScriptedModel(end())
    run(application, owner, '以后再说', model)
    assert model.requests


def test_rename_is_a_bound_preview(application, owner, tmp_path):
    from test_data_intake import seed_roi_labels
    from test_model_planning import tool, steps, enable_kit
    from backend.database import connect_database
    seed_roi_labels(application)
    images, _ = source(tmp_path)
    run(application, owner, f'导入 "{images}"', ScriptedModel())
    intake = application.state.agent_tools.data_intake
    model = ScriptedModel(enable_kit('annotation'), tool('labels.plan', dict(rename_from='pe', names=['聚乙烯'])))
    events = run(application, owner, '把标签“pe”改为“聚乙烯”', model)
    assert steps(events) == ['tools.enable_kit', 'labels.plan'], events
    preview = intake.read(owner)['rename_preview']
    with connect_database(intake.database) as db:
        assert db.execute('SELECT name FROM label WHERE id=?',(preview['id'],)).fetchone() == ('pe',)
    run(application, owner, '确认改名 #'+preview['ref'], ScriptedModel())
    with connect_database(intake.database) as db:
        assert db.execute('SELECT name FROM label WHERE id=?',(preview['id'],)).fetchone() == ('聚乙烯',)


def test_actions_are_batch_bound(application, owner, tmp_path):
    from test_model_planning import stream
    from uuid import uuid4
    images, _ = source(tmp_path)
    run(application, owner, f'导入 "{images}"', ScriptedModel())
    intake = application.state.agent_tools.data_intake
    before = intake.read(owner)
    def act(kind):
        model = ScriptedModel()
        body = dict(ui_action=dict(kind=kind, intake_id=before['id']))
        events = list(stream(application,owner,body,model,str(uuid4())))
        assert not model.requests
        return events[-1][1]['content']
    assert '没有需要重试' in act('intake_retry_failed')
    assert '已停止' in act('intake_cancel')
    assert intake.read(owner)['stage'] == 'cancelled'
    card = application.state.agent_sessions.detail(owner, include_live=True)['current_intake']
    assert card['stage'] == 'cancelled' and card['image_names'] and card['id'] == before['id']
    assert '已有 2' in act('intake_resume')
    current = intake.read(owner)
    assert current['imported_ids'] == before['imported_ids'] and current['id'] != before['id']
    assert '失效' in act('intake_retry_failed')
    assert current == intake.read(owner)
