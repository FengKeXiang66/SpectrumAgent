"""Deterministic counterpart to the opt-in recovery tests. No provider traffic."""
import json

import pytest

from test_agent_live_planning import recovery_scenario
from test_csv_unified_workflow import application, csv_env, workspace
from test_model_planning import ScriptedModel, tool


@pytest.mark.parametrize('fault', ['timeout', 'parameter', 'wrong_tool', 'text_only', 'false_completion'])
def test_recover_without_repeating_preparation(csv_env, tmp_path, fault):
    def resume(messages):
        goals = [m['content'] for m in messages if m['role']=='user']
        assert any('窗口5二阶和SNV' in text for text in goals)
        assert '保留原来的划分' in goals[-1]
        assert '已经完成训练并归档' not in str(messages)
        return tool('experiments.draft_update', {
            'expected_revision':1,
            'preprocessing':[{'op':'savgol','window':5,'polyorder':2},{'op':'snv','ddof':1}],
        })

    planner = ScriptedModel(resume)
    recovery_scenario(csv_env, tmp_path, planner, fault)
    assert len(planner.requests)==2 and not planner.responses
    update = next(t['function'] for t in planner.requests[0][1]
                  if t['function']['name']=='experiments.draft_update')
    schema = json.dumps(update['parameters'], ensure_ascii=False)
    assert '局部拟合多项式' in schema and '求导次数' in schema
