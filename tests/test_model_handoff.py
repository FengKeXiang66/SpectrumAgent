"""End-of-flow reports join only the reviewed run and its own model."""
from types import SimpleNamespace as Item
import pytest

from spectrumagent.data import DataError
from spectrumagent.experiments.model_report import overview, prediction_report


def setup_records():
    selected = dict(study_id='study', candidate_id=2, scoring='fold_mean_macro_f1')
    train = dict(spectrum={'sampling':dict(method='patch_mean', patch_size=13)})
    config = dict(model=dict(kind='lda'), preprocessing=[dict(op='snv')], train=train, study_selection=selected)
    result = dict(config=config, experiment_id='model', model_sha256='frozen', task_type='classification',
                  metrics={'train':dict(n=80,accuracy=.875,macro_f1=.84),
                           'test':dict(n=20,accuracy=.75,macro_f1=.72,purpose='development_regression')})
    cv = dict(study_id='study',folds=3,scoring=selected['scoring'],candidates=[
        dict(id=2,model_kind='lda',preprocessing=[{'op':'snv'}],cv_accuracy=.65,cv_f1=.64,model_label='LDA'),
        dict(id=1,model_kind='svm',model_label='<b>unsafe</b>',cv_accuracy=.6,cv_f1=.61)])
    def check(owner, study):
        assert owner == 'session' and study == 'study'
        return cv
    dialogue = Item(study=Item(result=check))
    pred = dict(kind='csv', run_id='current', model_id='model', model_sha256='frozen',
                classes={'1':'<script>alert(1)</script>', '2':'乙'},
                files=[dict(classified=3,excluded=0,counts={'1':1,'2':2},input_note='<em>重复来源</em>')])
    return dialogue, result, cv, pred


def test_comparison_training_and_predictions_are_separate_and_safe():
    dialogue, result, _, pred = setup_records()
    archive = Item(dialogue=dialogue, record=lambda owner, experiment_id:result)
    body = prediction_report(archive, 'session', pred).decode()
    assert all(t in body for t in ('B 训练模型报告','13×13','SNV','候选 2','0.6400','65.00%',
                                    '87.50%','75.00%','开发复核','乙 2','无法评价精度','重复来源'))
    assert '<script>' not in body and '<b>unsafe' not in body and '<em>' not in body
    assert '本次预测' not in overview(dialogue, 'session', result)


@pytest.mark.parametrize('field',['model_id','model_sha256'])
def test_model_identity_is_mandatory(field):
    dialogue, result, _, pred = setup_records()
    pred[field] = 'other'
    with pytest.raises(DataError, match='不匹配'):
        overview(dialogue,'session',result,pred)


def test_unrelated_study_is_not_presented_as_selected_and_train_only_is_explicit():
    dialogue, result, cv, _ = setup_records()
    del result['metrics']['test']
    cv['study_id'] = 'a different search'
    report = overview(dialogue,'session',result)
    assert '0.6400' not in report and '无法核验' in report and '未设置测试集' in report


def test_labeled_prediction_identifies_missed_class_not_just_class_share():
    dialogue, result, cv, pred = setup_records()
    cv['candidates'][0]['cv_accuracy_sd'] = .125
    pred['metrics'] = dict(n=3, correct=2, per_class=[
        dict(name='甲', support=2, recall=.5), dict(name='乙', support=1, recall=1)])
    body = overview(dialogue, 'session', result, pred)
    assert '12.50 个百分点' in body and '召回率 50.00%' in body and '识别出 1 条' in body
    assert '已知标签数' in body
    pred['metrics']['n'] = 2
    body = overview(dialogue, 'session', result, pred)
    assert '建议先核对' not in body and '已知标签数' not in body
