"""Pending answer presentation must not change authoritative draft validation."""
from copy import deepcopy
import pytest
from spectrumagent.clarification import Draft, Field, InputRef, Provider, Registry, Scope, evaluate, transition
from spectrumagent.clarification.schema import Change, Proposal
from spectrumagent.contracts.schema_v2 import OperationIdentity
from spectrumagent.extraction.presentation import present as extraction
from spectrumagent.csv_preprocessing.presentation import present as preprocessing
from spectrumagent.csv_modeling.presentation import present as modeling


@pytest.mark.parametrize('present',[extraction,preprocessing,modeling])
@pytest.mark.parametrize('action,value',[('set','my spectra'),('suggest','suggested spectra')])
def test_answered_fields_wait_for_acceptance_without_being_asked_again(present,action,value):
    registry=Registry()
    registry.register(Provider('test.guidance',1,(Field('name',str,'请填写名称。'),Field('seed',int,'请填写随机种子。'))))
    draft=evaluate(Draft(scope=Scope(project_id='project',session_id='session',draft_id='draft'),
        provider_id='test.guidance',field_version=1,
        operation=OperationIdentity(canonical_id='test.guidance',adapter='tests.no_execution',implementation_version='1'),
        inputs=[InputRef(reference_id='input',kind='test',content_sha256='a'*64)]),registry)
    pending=transition(draft,registry,scope=draft.scope,expected_revision=draft.revision,
        propose=Proposal(changes=[Change(field='name',action=action,value=value)],utterance='use this name'))
    before=deepcopy(pending.model_dump())
    projection=present(pending,registry)
    assert '接受以上回答与建议' in projection['question']
    assert '请填写名称' not in projection['question']
    assert '请填写随机种子' in projection['question']
    assert any(i['field']=='name' and i['category']=='missing' for i in projection['issues'])
    assert projection['status']=='pending_review' and projection['can_execute'] is False
    assert pending.model_dump()==before

    invalid=transition(pending,registry,scope=pending.scope,expected_revision=pending.revision,
        propose=Proposal(changes=[Change(field='name',action='set',value=7)],utterance='invalid number'))
    assert '请填写名称' in present(invalid,registry)['question']
    cleared=transition(pending,registry,scope=pending.scope,expected_revision=pending.revision,
        propose=Proposal(changes=[Change(field='name',action='clear')],utterance='remove name'))
    assert '请填写名称' in present(cleared,registry)['question']


def test_stale_input_issue_remains_visible_even_with_pending_answers():
    from spectrumagent.extraction.presentation import unanswered
    class Pending:
        proposal=Proposal(changes=[Change(field='name',action='set',value='x')],utterance='name x')
    issues=[dict(field='$inputs',category='stale',label='输入',message='输入已变化'),
            dict(field='name',category='missing',label='名称',message='请填写名称')]
    assert unanswered(Pending(),issues)==issues[:1]
