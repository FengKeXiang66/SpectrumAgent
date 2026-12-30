"""Checks for guided inference. No live model or private data required."""
import json
from types import SimpleNamespace as Item

from spectrumagent.agent import observations as obs
from spectrumagent.agent.inference_flow import input_options, wants_inputs, prediction_question
from spectrumagent.agent.query_plan import ReadPlan
from spectrumagent.experiments.csv_inference import matching_truth, source_overlap
from spectrumagent.experiments.inference_presentation import prediction_summary


def test_read_requests_do_not_capture_instructions_or_analytical_questions():
    assert wants_inputs('预测新数据')
    assert wants_inputs('我想用刚训练好的咖啡豆模型做预测，下一步怎么做？先告诉我能用哪些数据，不要启动。')
    assert not wants_inputs('确认预测')
    assert not wants_inputs('停止推理')
    assert prediction_question('刚才无标签的预测结束了吗？查看本次预测结果，分别有多少条，能看准确率吗？')
    for mixed in ['为什么预测结果偏差很大？', '查看预测结果并导出', '重新预测，告诉我各类有多少条',
                  '预测结果对比', '开始预测新数据，查看结果']:
        assert not prediction_question(mixed)


def test_picker_disambiguates_same_size_and_blocks_held_out_rows():
    item = dict(name='标注光谱', spectrum_rows=25, prediction_scope='candidate')
    tables = [dict(item, table_id='a1111111', shared_images=1), dict(item, table_id='b2222222'),
              dict(item, table_id='c3333333', prediction_scope='reserved')]
    card, _ = input_options(dict(tables_json=json.dumps(tables), model_name='LDA',
                                 model_bands=200, checked_model_id='model'))
    a, b = card['choices']
    assert a['label'] != b['label'] and '仅供复核' in a['note'] and not b['note']
    assert len(card['rejected']) == 1 and '留出' in card['rejected'][0]


def test_v3_truth_maps_codes_by_name_and_rejects_ambiguous_or_missing_values():
    target = Item(kind='classification', missing_count=0, classes={'L001':'乙','L002':'甲'})
    data = Item(metadata=Item(targets=target), table=Item(y=['L002','L001']))
    model = dict(task_type='classification', classes={'1':'甲','2':'乙'})
    assert matching_truth(data, model).tolist() == [1, 2]
    for invalid in [{'L001':'乙','L002':'乙'}, {'L001':'乙'}, {'L001':'乙','L002':'丙'}]:
        target.classes = invalid
        assert matching_truth(data, model) is None
    target.kind = 'none'
    assert matching_truth(data, model) is None


def test_overlap_uses_content_and_falls_back_to_source_ids(monkeypatch):
    from spectrumagent.experiments import csv_usage
    def document(key, digest):
        return Item(rows=Item(source_ids=[key]), sources=[
            Item(source_id=key,source_parts={'source/data':digest})] if digest else [])
    calls = []
    def lookup(store, table):
        calls.append(table)
        return None, document('raw', 'abc'), None, None
    monkeypatch.setattr(csv_usage, 'metadata', lookup)
    cache = {}
    model = dict(csv_partition={'train_source_table_id':'original'})
    assert source_overlap(None, model, 'copy', document('renamed', 'abc'), cache=cache) == {'shared_images':1}
    assert source_overlap(None, model, 'csv', document('raw', None), cache=cache) == {'shared_source_ids':1}
    assert calls == ['original']


def test_verified_prediction_receipt_survives_follow_up_draft_read_in_same_batch():
    result = dict(kind='csv', classes={'1':'甲','2':'乙'}, files=[
        dict(classified=4, excluded=0, counts={'1':3,'2':1}), dict(classified=2, excluded=0, counts={'2':2})])
    text = prediction_summary(result)
    assert all(word in text for word in ['6 条光谱','甲 3','乙 3','无法评价'])
    assert '准确率' not in text
    scored = prediction_summary(dict(result,metrics=dict(n=4,correct=3)))
    assert '75.00%' in scored and '仅供复核' in scored
    q = Item(tool=True,topic='task',target='run',params={},detail='status')
    status = dict(query_domain='inference',topic='task',conclusion='succeeded',local_answer=text)
    plan = ReadPlan(None)
    plan.record(obs.TASKS, dict(status,result_verified=False), q)
    assert plan.prediction_read is None
    plan.record(obs.TASKS, dict(status,result_verified=True), q)
    plan.record(obs.INFERENCE, dict(status,conclusion='observed',local_answer='草稿'), q)
    assert plan.prediction_read == (text,'succeeded','succeeded')
