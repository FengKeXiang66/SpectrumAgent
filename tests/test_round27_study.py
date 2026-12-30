"""Offline Study receipts. No task submission, estimator, prediction service or user storage."""
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
import numpy as np
import pytest

from spectrumagent.agent import conversation, llm, model_views, study_lineage
from spectrumagent.agent.state import StateMachine
from spectrumagent.agent.tool_context import owner_session
from spectrumagent.agent.tools.experiments import study_candidate_summary
from spectrumagent.agent.workflow_messages import RequestMessages
from spectrumagent.data import DataError
from spectrumagent.experiments import study
from spectrumagent.experiments.study_confusion import observation_confusion, sample_confusion
from test_a02_tool_policy import assemble
from test_round27_views import gateway, polluted, verify_clean

NAME = 'experiments.study_result'
V2 = 'pooled_oof_sample_macro_f1_fixed_cohort_v2'


def sample(version=2):
    # Nonconsecutive private labels. Four classified objects and one tied vote.
    metrics = polluted(confusion_labels=[61001, 61017], confusion=[[1, 2], [1, 0]],
                       per_class=[dict(name='private_class')], n=4, macro_precision=0.0)
    report = polluted(metrics=metrics, included=4, excluded=2, total=6,
                      exclusion_counts=dict(tie=1, insufficient=1),
                      rows=[dict(sample_id='private_object', prediction=61017)], defined=True)
    if version == 2:
        metrics.update(n=5, confusion_unclassified=[0, 1], unclassified=1)
        report.update(included=5, excluded=1, exclusion_counts=dict(insufficient=1),
                      tie_policy='count_as_error', failure_counts=dict(tie=1))
    return polluted(evaluation_target='sample', protocol=f'study_sample_oof_v{version}',
                    scoring=V2 if version == 2 else 'pooled_oof_sample_macro_f1',
                    recommendation_rule='best_pooled_oof', folds=3, evaluation_unit='center_pixel',
                    best=8, recommended=8, ranking_status='ready',
                    candidates=[polluted(id=8, sample_rank=1, model_kind='svm', cv_f1=.25, cv_f1_sd=.91,
                                         fold_f1_mean=.4, fold_f1_sd=0, cv_accuracy=.2, sample_oof=report,
                                         name='private_class', model_label='private_object'),
                                polluted(id=2, error_code='sample_metric_undefined', error='private_exception',
                                         cv_f1=.9, sample_oof=dict(metrics=None, included=0, excluded=6)),
                                polluted(id=3, error_code='private_code', error='D:/private_exception'),
                                dict(id=4, error_code='svm_not_converged', error='private_exception')])


@pytest.fixture
def query(assemble, monkeypatch):
    registry = assemble(Mock())
    dialogue = registry.experiment_dialogue
    dialogue._read.return_value = None
    dialogue.redact.side_effect = lambda owner, text, **kwargs: text
    owner, identifier = str(uuid4()), str(uuid4())
    lineage = Mock(return_value=dict(adopted_candidates_json='[8]', lineage_json='[]', archive_check_partial=False))
    monkeypatch.setattr(study_lineage, 'study_lineage', lineage)

    def call(result, limit=10, **state):
        manager = dialogue.study
        manager.status.return_value = dict(study_id=identifier, **(state or dict(status='succeeded')))
        manager.result.return_value = result
        before = deepcopy(result)
        binding = owner_session.set(owner)
        try:
            # Real registered handler, argument validation and scalar-result check.
            response = registry._invoke(registry.resolve(NAME), dict(study_id=identifier, limit=limit, show_card=True))
        finally:
            owner_session.reset(binding)
        manager.status.assert_called_with(owner, identifier)
        if not state:
            manager.result.assert_called_with(owner, identifier)
            lineage.assert_called_with(dialogue, owner, identifier, result)
        else:
            manager.result.assert_not_called()
        assert result == before
        manager.submit.assert_not_called()
        manager.adopt.assert_not_called()
        return response
    return call


def rows(receipt):
    return json.loads(receipt['candidates_json'])


def test_observation_counts_and_metrics(query):
    labels = np.array([42, 98, 210])
    truth = np.array([42, 42, 98, 98, 210, 210, 210, 210])
    pred = np.array([98, 210, 42, 210, 42, 98, 98, 210])
    compact = observation_confusion(truth, pred, labels)
    assert compact == dict(status='available', truncated=True, class_count=3,
                           pairs=[dict(truth=i, predicted=j, count=n)
                                  for i, j, n in [(3,2,2), (1,2,1), (1,3,1), (2,1,1), (2,3,1)]])
    assert observation_confusion(truth, truth, labels)['pairs'] == []
    raw = query(dict(evaluation_target='pixel', evaluation_unit='region', protocol='study_pixel_fold_v1',
                     scoring='fold_mean_macro_f1', recommendation_rule='best_cv_f1', folds=4,
                     best=2, recommended=2, candidates=[dict(id=2, rank=1, cv_f1=0., cv_f1_sd=0.,
                        fold_f1_sd=.9, pixel_oof_f1=.9, cv_accuracy=.2, cv_precision=0, cv_recall=.4,
                        oof_confusion=compact, n_components=3)]))
    out = model_views.receipt(NAME, raw)
    assert (out['validation_scope'], out['scoring_unit'], out['aggregation'], out['evaluation_unit']) == (
        'training_internal', 'observation', 'fold_mean', 'region')
    assert out['metadata_status'] == 'recorded' and out['folds'] == 4
    row, = rows(out)
    assert row['score_status'] == 'available' and row['cv_f1'] == row['cv_f1_sd'] == row['cv_precision'] == 0
    assert row['oof_confusion'] == compact and row['n_components'] == 3 and row['rank'] == 1
    assert 'fold_f1_sd' not in row and 'pixel_oof_f1' not in row
    assert row['metrics'] == '观测级 CV 折均值 Macro-F1 0.00%，准确率 20.00%'


@pytest.mark.parametrize('version', [1, 2])
def test_physical_protocols_and_final_bytes(query, gateway, version):
    result = sample(version)
    raw = query(result)
    assert rows(raw)[0]['name'] == 'private_class' and raw['show_card']
    # Attack nested historical JSON even after local summarization.
    local = rows(raw)
    local[0].update(metrics='private_exception', sample_oof=result['candidates'][0]['sample_oof'],
                    cv_f1_sd=.91, test_accuracy=.9, review_token='mock_ticket')
    local[0]['oof_confusion']['pairs'][0]['name'] = 'private_class'
    raw.update(candidates_json=json.dumps(json.dumps(local)), detail='private_exception')
    before = deepcopy(raw)
    live = conversation.model_tool_content(NAME, json.dumps(raw))
    past = conversation._message('step', dict(tool=NAME, status='ok', result_summary=raw))
    request = RequestMessages(SimpleNamespace(names=set()))
    request.fact('experiment.facts', polluted(latest_study=raw))
    request.extend([past], 'history')
    request.extend([dict(role='user', content='核对寻优结果'),
                    StateMachine._assistant_tool_message([dict(id='query', name=NAME, arguments=polluted())]),
                    dict(role='tool', tool_call_id='query', content=live)], 'feedback')
    assert raw == before
    checked = []

    def respond(req):
        body = json.loads(req.content)
        verify_clean(body)
        assert not any(x in req.content for x in (b'private_', b'61001', b'61017', b'"confusion"',
                                                  b'sample_oof"', b'cv_f1_sd', b'test_accuracy', b'per_class'))
        msgs = body['messages']
        current = json.loads(msgs[-1]['content'])
        assert json.loads(msgs[0]['content'])['latest_study'] == current
        assert json.loads(msgs[1]['content'])['recorded_tool_result']['summary'] == dict(current, historical=True)
        assert current['adopted_candidates_json'] == '[8]' and current['lineage_json'] == '[]'
        assert current['protocol'] == result['protocol'] and current['scoring'] == result['scoring']
        assert current['evaluation_target'] == current['scoring_unit'] == 'sample'
        assert current['aggregation'] == 'pooled_oof' and current['folds'] == 3
        assert current['tie_policy'] == ('exclude' if version == 1 else 'count_as_error')
        row, undefined, unknown, svm = rows(current)
        assert row['cv_f1'] == .25 and row['fold_f1_mean'] == .4 and row['fold_f1_sd'] == 0
        assert row['metrics'].startswith('实物 pooled OOF Macro-F1 25.00%')
        matrix = row['oof_confusion']
        assert matrix['pairs'] == [dict(truth=1, predicted=2, count=2), dict(truth=2, predicted=1, count=1)]
        assert matrix['truncated'] is False
        if version == 1:
            assert matrix['included'] == 4 and matrix['excluded'] == 2 and matrix['excluded_ties'] == 1
            assert 'unclassified' not in matrix
        else:
            assert matrix['included'] == 5 and matrix['excluded'] == matrix['unclassified'] == 1
            assert 'excluded_ties' not in matrix
        assert undefined['score_status'] == 'undefined' and 'cv_f1' not in undefined
        assert undefined['error_code'] == 'sample_metric_undefined'
        assert undefined['oof_confusion'] == dict(status='unavailable', included=0, excluded=6)
        assert unknown['error_code'] == 'unknown' and unknown['score_status'] == 'failed'
        assert svm['error_code'] == 'svm_not_converged'
        checked.append(True)
        return httpx.Response(200, json=dict(choices=[dict(message=dict(content='ok'), finish_reason='stop')]))

    client = llm.OpenAICompatibleClient(gateway[0], transport=httpx.MockTransport(respond))
    assert client.chat(request.messages, []).content == 'ok'
    assert checked == [True]


def test_regression_best_and_rule_recommendation(query):
    raw = query(dict(task_type='regression', evaluation_target='pixel', protocol='regression_cv_v1',
                     folds=4, scoring='fold_mean_rmse', best=4, recommended=2, recommendation_rule='one_se',
                     one_se_threshold=.3, candidates=[
                         dict(id=4, rank=1, cv_rmse=.2, cv_rmse_sd=.2, cv_r2=-.3, cv_mae=0., cv_rpd=None,
                              cv_f1=.99, cv_f1_sd=.9, fold_f1_sd=.4, cv_r2_sd=.3),
                         dict(id=2, rank=2, cv_rmse=.28, cv_rmse_sd=0, cv_r2=None),
                         dict(id=3, error_code='svr_not_converged', error='private_exception')]))
    out = model_views.historical(NAME, raw)
    assert (out['best'], out['recommended'], out['recommendation_rule'], out['one_se_threshold']) == (4,2,'one_se',.3)
    assert out['aggregation'] == 'fold_mean' and out['task_type'] == 'regression'
    best, recommended, failed = rows(out)
    assert best['cv_rmse'] == best['cv_rmse_sd'] == .2 and best['cv_r2'] == -.3 and best['cv_mae'] == 0
    assert best['cv_r2_sd'] == .3 and best['metric_issues']['cv_rpd'] == 'unavailable'
    assert recommended['cv_rmse_sd'] == 0 and 'cv_r2' not in recommended
    assert failed['error_code'] == 'svr_not_converged'
    assert not any(key in str(out) for key in ('cv_f1', 'fold_f1', 'oof_confusion', 'private_exception'))


def test_partial_malformed_and_incomparable(query):
    raw = query(dict(evaluation_target='pixel', groups=['private_object'], samples=12,
                     candidates=[dict(id=1, cv_f1=0), dict(id=2, cv_f1=None), dict(id=3),
                                 dict(id=4, cv_f1=float('nan'), cv_f1_sd=float('inf')),
                                 dict(id=5, cv_f1=True, cv_f1_sd=-1),
                                 dict(id=6, evaluation_target='sample', cv_f1=1),
                                 dict(id=7, error='潜变量超出至少一折的训练特征秩')]))
    out = model_views.receipt(NAME, raw)
    assert out['metadata_status'] == 'partial' and out['scoring_unit'] == 'observation'
    assert '不直接判优' in out['comparison_note'] and 'protocol' not in out and 'folds' not in out
    assert not any(k in out for k in ('recommended', 'best', 'groups', 'samples'))
    data = rows(out)
    assert [r['score_status'] for r in data] == ['available','unavailable','missing','non_finite','invalid',
                                                'inconsistent','failed']
    assert data[0]['metric_issues']['cv_f1_sd'] == 'missing' and 'cv_f1_sd' not in data[0]
    assert data[0]['oof_confusion']['status'] == 'unavailable'
    assert data[3]['metric_issues']['cv_f1_sd'] == 'non_finite'
    assert 'cv_f1' not in data[5] and data[6]['error_code'] == 'rank_exceeded'
    assert 'Infinity' not in str(raw) and 'NaN' not in str(raw)
    bad = model_views.receipt(NAME, dict(raw, protocol='study_sample_oof_v1'))
    assert bad['metadata_status'] == 'inconsistent' and 'cv_f1' not in rows(bad)[0]


@pytest.mark.parametrize('target', ['sample', 'pixel', 'regression'])
def test_checked_legacy_archive_is_read_only(tmp_path, query, target):
    doc = dict(best=1, recommended=1, candidates=[dict(id=1, cv_f1=.6)])
    if target == 'sample':
        doc.update(evaluation_target='sample')
        doc['candidates'][0]['sample_oof'] = dict(metrics=dict(macro_precision=.3))
    if target == 'regression':
        doc.update(task_type='regression', candidates=[dict(id=1, cv_rmse=0)])
    path = tmp_path / 'result.json'
    original = json.dumps(doc).encode()
    path.write_bytes(original)
    service = object.__new__(study.StudyService)
    service.status = Mock(return_value=dict(status='succeeded', result_sha256=study.sha256(path)))
    service.folder = Mock(return_value=tmp_path)
    result = service.result('owner', 'id')
    out = model_views.receipt(NAME, query(result))
    row, = rows(out)
    assert path.read_bytes() == original
    assert 'recommendation_rule' not in out and 'folds' not in out
    if target == 'sample':
        assert 'protocol' not in out and 'scoring' not in out and 'tie_policy' not in out
        assert row['cv_precision'] == .3 and 'fold_f1_sd' not in row
    elif target == 'regression':
        assert row['cv_rmse'] == 0 and 'cv_rmse_sd' not in row and 'scoring' not in out
    else:
        assert out['metadata_status'] == 'legacy' and 'cv_f1_sd' not in row
        assert result['scoring'] == 'fold_mean_macro_f1'
    if target != 'regression':
        assert row['oof_confusion']['status'] == 'unavailable'
    path.write_bytes(original + b' ')
    with pytest.raises(DataError) as changed:
        service.result('owner', 'id')
    assert changed.value.code == 'STUDY_RESULT_CHANGED'


def test_budget_and_truncation(query):
    result = sample()
    result['candidates'] = [dict(result['candidates'][0], id=i+1) for i in range(50)]
    raw = query(result, limit=20)
    out = model_views.receipt(NAME, raw)
    assert out['candidate_count'] == 50 and out['candidates_shown'] == len(rows(out)) == 20
    assert out['candidates_truncated']
    long = rows(raw)[0]
    large = 10**15
    long.update(id=large, rank=large, sample_rank=large, n_components=large, cv_accuracy=.1234567890123456,
                cv_precision=.1234567890123456, cv_recall=.1234567890123456, cv_f1=1.1234567890123456e-100,
                fold_f1_mean=1.1234567890123456e-100, fold_f1_sd=1.1234567890123456e-100)
    long['oof_confusion'].update(class_count=large, included=large, excluded=large,
                                excluded_ties=large, unclassified=large//10,
                                pairs=[dict(truth=large, predicted=large-i, count=large//10) for i in range(1,6)])
    raw.update(candidates_json=json.dumps([long]*40))
    bounded = model_views.historical(NAME, raw)
    assert 0 < bounded['candidates_shown'] == len(rows(bounded)) < 32
    assert bounded['candidates_truncated'] and len(bounded['candidates_json']) <= 32768
    assert len(json.dumps([rows(bounded)[0]]*32, ensure_ascii=False, separators=(',', ':'))) > 32768
    malformed = model_views.receipt(NAME, dict(raw, candidates_json='['*256001))
    assert malformed['candidates_status'] == 'unavailable' and malformed['candidates_truncated']


def test_no_scores_for_failed_task(query):
    out = model_views.receipt(NAME, query(None, status='failed', error_code='private_code', error='private_text'))
    assert out['status'] == 'failed' and out['error_code'] == 'unknown'
    assert 'private' not in str(out) and 'candidates_json' not in out


def test_reproject_legacy_regression_without_finite_rmse(query):
    raw = query(dict(evaluation_target='pixel', candidates=[
        dict(id=1, cv_rmse=None, cv_r2=-.2), dict(id=2, cv_rmse=float('inf'), cv_rmse_sd=0)]))
    live = model_views.receipt(NAME, raw)
    again = model_views.historical(NAME, live)
    assert rows(live) == rows(again)
    null, invalid = rows(again)
    assert null['score_status'] == 'unavailable' and null['cv_r2'] == -.2
    assert invalid['score_status'] == 'non_finite' and invalid['cv_rmse_sd'] == 0
    assert all('cv_f1' not in row and 'oof_confusion' not in row for row in rows(again))


def test_failure_codes_and_malicious_fields(query):
    codes = ['preprocessing_failed', 'rank_exceeded', 'fit_or_predict_failed', 'svm_not_converged',
             'svr_not_converged', 'CNN1D_RUNTIME_UNAVAILABLE', 'EXPERIMENT_DEGENERATE', 'EXPERIMENT_INPUT_INVALID']
    saved = dict(evaluation_target='pixel', candidates=[
        polluted(id=i+1, error_code=code, error='private_exception', cv_f1=.9) for i, code in enumerate(codes)])
    out = model_views.receipt(NAME, query(saved))
    assert [r['error_code'] for r in rows(out)] == codes
    assert all(r['score_status'] == 'failed' and 'error' not in r and 'cv_f1' not in r for r in rows(out))
    assert 'private_exception' not in str(out)
    # A nested pair must be a positive integer count and two distinct ordinals.
    for invalid in (dict(truth=1, predicted=2, count=True), dict(truth=1, predicted=3, count=1),
                    dict(truth=1, predicted=1, count=1), dict(truth='private_class', predicted=2, count=2)):
        row = dict(id=1, cv_f1=.4, oof_confusion=dict(status='available', class_count=2,
                                                    truncated=False, pairs=[invalid]))
        value = model_views.receipt(NAME, dict(evaluation_target='pixel', candidates_json=json.dumps([row])))
        assert rows(value)[0]['oof_confusion'] == dict(status='unavailable')


def test_corrupt_confusion_and_undefined_ranking(query):
    report = sample()['candidates'][0]['sample_oof']
    for change in (dict(unclassified=2), dict(n=2), dict(confusion=[[1, 2], [1]]),
                   dict(confusion=[[True, 2], [1, 0]]), dict(confusion_unclassified=[-1, 2])):
        assert sample_confusion(dict(report, metrics=dict(report['metrics'], **change)))['status'] == 'unavailable'
    result = sample()
    result.update(best=None, recommended=None, ranking_status='sample_metric_undefined',
                  candidates=result['candidates'][1:2])
    out = model_views.receipt(NAME, query(result))
    assert out['ranking_status'] == 'sample_metric_undefined' and not {'best','recommended'} & out.keys()
    assert rows(out)[0]['score_status'] == 'undefined'
    assert study_candidate_summary(dict(id=1, cv_rmse=.32), 'pixel')['metrics'] == '交叉验证 RMSE 0.32'


@pytest.mark.parametrize('change', [dict(recommendation_rule='best_pooled_oof'), dict(aggregation='pooled_oof'),
                                    dict(tie_policy='exclude'), dict(task_type='regression'), dict(scoring=V2)])
def test_conflicting_protocol(query, change):
    result = dict(evaluation_target='pixel', protocol='study_pixel_fold_v1', scoring='fold_mean_macro_f1',
                  folds=4, recommendation_rule='best_cv_f1', best=1, recommended=1,
                  candidates=[dict(id=1, rank=1, cv_f1=.6)])
    result.update(change)
    raw = query(result)
    for view in (raw, model_views.historical(NAME, raw)):
        assert view['metadata_status'] == 'inconsistent'
        assert not {'best', 'recommended'} & view.keys()
        assert not {'rank', 'cv_f1'} & rows(view)[0].keys()


def test_replayed_failure_and_pending_states():
    from spectrumagent.agent.model_facts import fact
    row = dict(id=1, error_code='fit_or_predict_failed', error='private', cv_f1=.91, rank=1,
               sample_rank=1, cv_accuracy=.94, cv_f1_sd=.07)
    data = dict(status='succeeded', best=1, recommended=2, candidate_count=2, candidates_json=json.dumps([row]))
    for view in (model_views.historical(NAME, data), fact('experiment.facts', dict(latest_study=data))['latest_study']):
        assert 'best' not in view and view['recommended'] == 2
        assert rows(view)[0]['score_status'] == 'failed'
        assert not {'rank','sample_rank','cv_accuracy','cv_f1','cv_f1_sd'} & rows(view)[0].keys()
        assert rows(model_views.study_view(view)) == rows(view)
    for state in ('running','queued','cancelled','failed','interrupted','unknown'):
        out = model_views.historical(NAME, dict(data, status=state, candidates_json='[{"id":1,"cv_f1":0.6}]'))
        assert not {'best','recommended','candidates_json'} & out.keys()
    legacy = model_views.study_view(dict(candidates_json='[{"id":1,"cv_f1":0,"rank":1}]', best=1))
    assert rows(legacy)[0]['cv_f1'] == 0 and legacy['best'] == 1


def test_study_exact_processing_and_verified_read_fallback(query):
    from spectrumagent.agent.study_receipt import verified_recommendation
    raw = query(dict(evaluation_target='pixel', evaluation_unit='spectrum', protocol='study_pixel_fold_v1',
                     scoring='fold_mean_macro_f1', recommendation_rule='best_cv_f1', folds=3,
                     grouping='npz_group', group_count=12, validation_group_counts=[4, 3, 5],
                     validation_group_basis='source', ranking_status='ready',
                     best=1, recommended=1, candidates=[
                         dict(id=1, rank=1, model_kind='lda', cv_f1=.62, cv_f1_sd=.18, cv_accuracy=.70, cv_accuracy_sd=.14,
                              preprocessing=[dict(op='snv', file='private')]),
                         dict(id=2, rank=2, model_kind='rf', cv_f1=.53, preprocessing=[]),
                         dict(id=3, rank=3, model_kind='lda', cv_f1=.52, preprocessing=[dict(op='private')])]))
    view = model_views.study_view(raw)
    assert view['group_count'] == 12 and view['grouping'] == 'npz_group'
    assert view['validation_group_basis'] == 'source'
    assert 'validation_group_basis' not in model_views.study_view(dict(raw, validation_group_basis='private'))
    assert json.loads(raw['validation_group_counts_json']) == view['validation_group_counts'] == [4, 3, 5]
    assert model_views.study_view(view)['validation_group_counts'] == [4, 3, 5]
    assert rows(view)[0]['cv_accuracy_sd'] == .14
    for invalid in (None, [4, 8], [4, 4, 3], [0, 5, 7], [True, 4, 7], ['private', 4, 4]):
        assert 'validation_group_counts' not in model_views.study_view(dict(raw, validation_group_counts_json=json.dumps(invalid)))
    assert rows(view)[0]['preprocessing_ops'] == ['snv'] and rows(view)[1]['preprocessing_ops'] == []
    assert 'preprocessing_ops' not in rows(view)[2] and 'private' not in str(view)
    assert rows(model_views.study_view(view)) == rows(view)
    answer = verified_recommendation(view)
    assert '收缩 LDA · SNV' in answer and '62.00%' in answer and '0.180' in answer
    assert not verified_recommendation(dict(view,status='failed'))
    assert not verified_recommendation(dict(view,ranking_status='sample_metric_undefined'))
