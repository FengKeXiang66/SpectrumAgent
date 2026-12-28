"""Independent test-only providers; no numerical handler or external model service."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
import json
from typing import Annotated, Literal

from pydantic import Field as Constraint, ValidationError
import pytest

from spectrumagent.clarification import Draft, DraftService, Field, InputRef, Patch, Problem, Provider, Registry, Scope, evaluate, transition, view
from spectrumagent.clarification.schema import Change, Issue, Parameter, Proposal
from spectrumagent.contracts.schema_v2 import OperationIdentity
from spectrumagent.data import DataError


@contextmanager
def error_code(code):
    with pytest.raises(DataError) as caught:
        yield
    assert caught.value.code == code


OP = OperationIdentity(canonical_id='test-only.configuration', adapter='tests.no_execution', implementation_version='1')
SCOPE = Scope(project_id='project-a', session_id='session-a', draft_id='draft-a')
INPUT = InputRef(reference_id='fixed-source-a', kind='test-only', content_sha256='a'*64)


def provider(version=1):
    return Provider('test-only.configuration', version, (
        Field('method', Literal['one', 'two'], '请选择 one 或 two。', priority=1),
        Field('count', Annotated[int, Constraint(gt=0)], '请输入正整数 count。',
              dependencies=('method',), active=lambda v:v['method']=='two',
              invalidate_on=frozenset({'dependencies'}), priority=2),
        Field('label', str | None, '请明确 label，可显式为空。', explanation='null 表示用户明确声明无标签。', priority=3),
        Field('derived', int, '请重新核验 derived。', required=False,
              invalidate_on=frozenset({'inputs', 'operation', 'definition'})),
        Field('scale', bool, '请明确 scale。', required=False, suggestion=False, has_suggestion=True),
    ), conflicts=lambda v:[Issue(field='label', category='conflict', message='two 不允许 label=forbidden。')]
            if v.get('method')=='two' and v.get('label')=='forbidden' else [])


@pytest.fixture
def registry():
    r = Registry()
    r.register(provider())
    r.register(provider(2))
    return r


def draft(registry):
    return evaluate(Draft(scope=SCOPE, provider_id='test-only.configuration', field_version=1,
                          operation=OP, inputs=[INPUT]), registry)


def patch(d, changes):
    return Patch(scope=d.scope, expected_revision=d.revision, changes=[Change.model_validate(c) for c in changes])


def update(d, registry, **values):
    return transition(d, registry, scope=d.scope, expected_revision=d.revision,
        changes=patch(d, [dict(field=k, action='set', value=v) for k,v in values.items()]),
        evidence='explicit test user answer')


def test_rounds_modify_clear_cancel_preserve(registry):
    d = draft(registry)
    assert [(i.field,i.category) for i in d.issues] == [('method','missing'),('label','missing')]
    assert view(d,registry)['missing_count'] == 2
    d = update(d,registry,method='two')
    assert [i.field for i in d.issues] == ['count','label']
    d = update(d,registry,count=3)
    d = update(d,registry,label=None)
    assert d.status == 'ready' and d.parameters['count'].value == 3
    assert d.parameters['label'].value is None and d.revision == 4
    d = update(d,registry,count=5)
    assert d.parameters['label'].value is None and d.parameters['method'].value == 'two'
    d = transition(d,registry,scope=d.scope,expected_revision=d.revision,
                   changes=patch(d,[dict(field='label',action='clear')]),evidence='explicit clear')
    assert 'label' not in d.parameters and [i.field for i in d.issues] == ['label']
    d = transition(d,registry,scope=d.scope,expected_revision=d.revision,cancel=True)
    assert d.status == 'cancelled' and d.parameters['count'].value == 5
    with error_code('DRAFT_CANCELLED'):
        update(d,registry,label='late')


@pytest.mark.parametrize('bad', [True,0,-1,1.0,'3',[],{},None])
def test_invalid_types_and_ranges_are_not_missing(registry,bad):
    d = update(draft(registry),registry,method='two',count=bad,label='keep')
    assert d.status == 'invalid'
    assert [(i.field,i.category) for i in d.issues] == [('count','invalid')]
    assert view(d,registry)['missing_count'] == 0
    assert d.parameters['label'].value == 'keep'


def test_conflicts_and_revalidation(registry):
    d = update(draft(registry),registry,method='two',count=2,label='forbidden')
    assert d.status=='invalid' and d.issues[0].category=='conflict'
    d=update(d,registry,label='allowed')
    assert d.status=='ready'
    d=update(d,registry,method='one')
    assert d.parameters['count'].verification=='stale' and d.status=='ready' # inactive field retained
    d=update(d,registry,method='two')
    assert d.status=='stale' and d.issues[0].field=='count'
    d=update(d,registry,count=2)
    assert d.status=='ready'


@pytest.mark.parametrize('source,verification', [('user','accepted'),('trusted_metadata','verified_metadata'),('deterministic','derived')])
def test_provenance_only_trusted_service_sets_sources(registry,source,verification):
    d=draft(registry)
    d=transition(d,registry,scope=d.scope,expected_revision=d.revision,
        changes=patch(d,[dict(field='label',action='set',value='explicit')]),source=source,evidence='test evidence reference')
    assert d.parameters['label'].source==source and d.parameters['label'].verification==verification


@pytest.mark.parametrize('source,verification', [('model_suggestion','accepted'),('model_suggestion','verified_metadata'),('user','verified_metadata'),('trusted_metadata','accepted')])
def test_provenance_escalation_rejected(source,verification):
    with pytest.raises(ValidationError):
        Parameter(value=2,source=source,verification=verification,evidence='model said so')


def test_suggestion_requires_explicit_acceptance(registry):
    d=update(draft(registry),registry,method='one')
    d=transition(d,registry,scope=d.scope,expected_revision=d.revision,
        changes=patch(d,[dict(field='label',action='suggest',value=None)]),evidence='model suggestion')
    assert d.parameters['label'].verification=='proposed' and d.status=='pending_review'
    assert view(d,registry)['missing_count']==0
    d=transition(d,registry,scope=d.scope,expected_revision=d.revision,accept_defaults=('label',))
    assert d.status=='ready' and d.parameters['label'].source=='user_accepted_default'
    assert view(d,registry)['can_execute'] is False and d.data_verification=='not_performed'


@pytest.mark.parametrize('change', ['inputs','operation','definition'])
def test_local_invalidation(registry,change):
    d=update(draft(registry),registry,method='one',label='retained',derived=17)
    kwargs={'inputs':[InputRef(reference_id='fixed-source-b',kind='test-only',content_sha256='b'*64)]} if change=='inputs' else (
        {'operation':OperationIdentity(canonical_id='test-only.other',adapter='tests.no_execution',implementation_version='2')} if change=='operation' else {'field_version':2})
    d=transition(d,registry,scope=d.scope,expected_revision=d.revision,**kwargs)
    assert d.status=='stale' and d.parameters['derived'].value==17
    assert d.parameters['derived'].verification=='stale'
    assert d.parameters['label'].verification=='accepted' and d.parameters['method'].verification=='accepted'
    d=update(d,registry,derived=18)
    assert d.status=='ready'


def test_stale_fixed_input_never_replaced(registry):
    d=update(draft(registry),registry,method='one',label=None)
    stale=INPUT.model_copy(update={'validity':'stale'})
    d=transition(d,registry,scope=d.scope,expected_revision=d.revision,inputs=[stale])
    assert d.status=='stale' and d.inputs[0].content_sha256=='a'*64
    assert '最新' in view(d,registry)['question']


def test_definition_new_types_and_removed_fields(registry):
    registry.register(Provider('test-only.configuration',3,(Field('label',int,'必须为整数。'),)))
    d=update(draft(registry),registry,method='one',label='string')
    d=transition(d,registry,scope=d.scope,expected_revision=d.revision,field_version=3)
    assert d.status=='invalid'
    assert {(i.field,i.category) for i in d.issues}=={('label','invalid'),('method','invalid')}
    assert d.parameters['method'].value=='one'


@pytest.mark.parametrize('part,value', [('project_id','foreign-project'),('session_id','foreign-session'),('draft_id','older-draft')])
def test_scope_rejects_cross_reference(registry,part,value):
    d=draft(registry)
    with error_code('DRAFT_SCOPE_MISMATCH'):
        transition(d,registry,scope=d.scope.model_copy(update={part:value}),expected_revision=1,cancel=True)


@pytest.mark.parametrize('revision',[0,2,True,1.0,'1'])
def test_stale_or_noninteger_revision_rejected(registry,revision):
    d=draft(registry)
    with error_code('DRAFT_REVISION_STALE'):
        transition(d,registry,scope=d.scope,expected_revision=revision,cancel=True)


def test_unverified_proposal_roundtrip_clear_and_change_invalidates(registry):
    d=update(draft(registry),registry,method='one',label='keep')
    proposal=Proposal(changes=[Change(field='label',action='clear')],utterance='清除标签')
    p=transition(d,registry,scope=d.scope,expected_revision=d.revision,propose=proposal)
    p=Draft.model_validate_json(p.model_dump_json())
    assert p.parameters==d.parameters and p.proposal.utterance=='清除标签' and p.status=='pending_review'
    accepted=transition(p,registry,scope=p.scope,expected_revision=p.revision,accept_proposal=True)
    assert 'label' not in accepted.parameters and accepted.status=='needs_input'
    changed=update(p,registry,label='other')
    assert changed.proposal is None
    with error_code('DRAFT_REVISION_STALE'):
        transition(changed,registry,scope=p.scope,expected_revision=p.revision,accept_proposal=True)


@pytest.mark.parametrize('category', ['missing','ambiguous','invalid','conflict','input_changed','resource','execution_failed','uncertain'])
def test_problem_categories_preserve_error_and_task(registry,category):
    d=update(draft(registry),registry,method='one',label=None)
    task='original-task' if category in ('execution_failed','uncertain') else None
    problem=Problem(category=category,code='ORIGINAL_CODE',detail='original failure',fields=['label'],
                    task_ref=task,original_error={'reason':'original detail','attempt':1})
    d=transition(d,registry,scope=d.scope,expected_revision=d.revision,problem=problem)
    assert d.problem==problem
    assert d.problem.original_error=={'reason':'original detail','attempt':1}
    assert d.problem.task_ref==task and d.status!='ready'
    if category in ('resource','execution_failed','uncertain'):
        assert d.issues==[] and view(d,registry)['missing_count']==0
        assert d.status=={'resource':'resource_error','execution_failed':'execution_failed','uncertain':'uncertain'}[category]
    if category=='uncertain':
        assert d.problem.recovery=='query_original_task'
    d=transition(d,registry,scope=d.scope,expected_revision=d.revision,clear_problem=True)
    assert d.status=='ready'


@pytest.mark.parametrize('category',['execution_failed','uncertain'])
def test_original_task_required(category):
    with pytest.raises(ValidationError):
        Problem(category=category,code='CODE',detail='original error')


def test_registry_closed_unknown_duplicate_cycle(registry):
    with error_code('DRAFT_PROVIDER_UNKNOWN'):
        registry.get('os.system',1)
    with error_code('DRAFT_PROVIDER_UNKNOWN'):
        registry.get('test-only.configuration',True)
    with pytest.raises(ValueError):
        registry.register(provider())
    for dependencies in [('unknown',),('cycle',)]:
        with pytest.raises(ValueError):
            registry.register(Provider('cycle',1,(Field('cycle',str,'question',dependencies=dependencies),)))


@pytest.mark.parametrize('body', [dict(field='label',action='set'), dict(field='label',action='clear',value=1),
                               dict(field='label',action='set',value=None,source='trusted_metadata')])
def test_closed_patch_distinguishes_missing_null_and_clear(body):
    with pytest.raises(ValidationError):
        Change.model_validate(body)


def test_draft_cannot_contain_nonfinite_or_extra_fields(registry):
    d=draft(registry).model_dump()
    with pytest.raises(ValidationError):
        Draft.model_validate({**d,'schema_version':3})
    with pytest.raises(ValidationError):
        Draft.model_validate(
            {**d,'parameters':{'label':dict(value=float('inf'),source='user',evidence='test',verification='accepted')}})


def test_no_mutation_of_caller_objects(registry):
    d=draft(registry); original=deepcopy(d.model_dump())
    new=update(d,registry,label=None)
    assert d.model_dump()==original and new.revision==2


# Real app/guarded database fixtures, always inside a new pytest project.
from test_experiment_conversation import application, workspace, machine_for, ScriptedModel, tool
from spectrumagent.agent.state import AgentStore
from spectrumagent.projects import current, bind
from backend.database import connect_database


@pytest.fixture
def durable(application):
    service=application.state.agent_tools.clarification_drafts
    service.registry.register(provider())
    session=AgentStore(service.database).create_session()['id']
    with connect_database(service.database) as db:
        project=current(db)
    d=service.create(project,session,provider_id='test-only.configuration',field_version=1,operation=OP,inputs=[INPUT])
    return application,service,d


def durable_patch(service,d,**values):
    return service.update(d.scope,d.revision,changes=patch(d,[dict(field=k,action='set',value=v) for k,v in values.items()]),evidence='explicit answer')


def test_restart_exact_state_and_revision(durable):
    app,s,d=durable
    d=durable_patch(s,d,method='two',label=None)
    d=s.update(d.scope,d.revision,propose=Proposal(changes=[Change(field='count',action='set',value=3)],utterance='数量改成三'))
    reopened=DraftService(s.database,s.registry)
    assert reopened.load(d.scope).model_dump()==d.model_dump()
    assert reopened.active(d.scope.project_id,d.scope.session_id)==d
    detail=app.state.agent_sessions.detail(d.scope.session_id)
    assert detail['configuration_draft']['revision']==d.revision
    assert detail['configuration_draft']['status']=='pending_review'


def test_durable_concurrent_cas_and_late_old_draft(durable):
    app,s,d=durable
    def attempt(value):
        with bind(d.scope.project_id):
            try:
                return durable_patch(s,d,label=value).revision
            except DataError as error:
                return error.code
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(attempt,['one','two']))
    assert results.count(2)==1 and results.count('DRAFT_REVISION_STALE')==1
    d=s.load(d.scope)
    s.update(d.scope,d.revision,cancel=True)
    new=s.create(d.scope.project_id,d.scope.session_id,provider_id=d.provider_id,field_version=1,operation=OP,inputs=[INPUT])
    with error_code('DRAFT_NOT_ACTIVE'):
        durable_patch(s,d,label='late')
    assert s.load(new.scope).revision==1
    assert s.load(d.scope).status=='cancelled'


def test_durable_cross_session_and_project(durable):
    app,s,d=durable
    other=AgentStore(s.database).create_session()['id']
    with error_code('DRAFT_SCOPE_MISMATCH'):
        s.load(d.scope.model_copy(update={'session_id':other}))
    with bind('foreign-project'):
        with pytest.raises(DataError):
            durable_patch(s,d,label='foreign')
    assert s.load(d.scope).revision==1


def test_save_failure_keeps_original_no_fallback(durable,monkeypatch):
    app,s,d=durable
    import spectrumagent.clarification.store as module
    original=module.connect_database
    def unavailable(*args,**kwargs):
        raise OSError('test-only unavailable project volume')
    monkeypatch.setattr(module,'connect_database',unavailable)
    with error_code('DRAFT_STORAGE_UNAVAILABLE'):
        durable_patch(s,d,label='not saved')
    monkeypatch.setattr(module,'connect_database',original)
    assert s.load(d.scope).model_dump()==d.model_dump()


def test_scripted_natural_language_is_proposed_then_user_reviews(durable):
    app,s,d=durable
    model=ScriptedModel(tool('draft.propose',{'changes':[{'field':'method','action':'set','value':'two'},
                                                       {'field':'label','action':'set','value':None}]}),
                        tool('draft.propose',{'changes':[{'field':'count','action':'set','value':4}]}))
    machine=machine_for(app,d.scope.session_id,model)
    events=list(machine.message(content='方法选 two，标签明确为空'))
    assert events[-1][0]=='clarify'
    p=s.load(d.scope)
    assert p.parameters=={} and p.proposal.verification=='pending_user_review'
    assert p.proposal.utterance=='方法选 two，标签明确为空'
    events=list(machine.message(content='确认草稿更新 '+p.scope.draft_id+' 修订 '+str(p.revision)))
    d=s.load(d.scope)
    assert d.parameters['label'].value is None and [i.field for i in d.issues]==['count']
    list(machine.message(content='数量四个'))
    p=s.load(d.scope)
    assert 'count' not in p.parameters and p.parameters['method'].value=='two'
    result=list(machine.message(content='确认草稿更新 '+p.scope.draft_id+' 修订 '+str(p.revision)))
    assert result[-1][0]=='done' and result[-1][1]['task_result']=='needs_review'
    assert result[-1][1]['draft']['can_execute'] is False
    assert s.load(d.scope).status=='ready' and len(model.requests)==2
    with connect_database(s.database) as db:
        assert db.execute('SELECT COUNT(*) FROM experiment_task').fetchone()[0]==0
    assert app.state.agent_tools.experiment_dialogue.confirmation(d.scope.session_id) is None


@pytest.mark.parametrize('changes', [[{'field':'label','action':'set','value':'bad','source':'trusted_metadata'}],
                                   [{'field':'unknown','action':'set','value':1}],
                                   [{'field':'label','action':'set','value':'one'},{'field':'label','action':'set','value':'two'}]])
def test_model_cannot_escalate_or_overwrite_unknown(durable,changes):
    app,s,d=durable
    model=ScriptedModel(tool('draft.propose',{'changes':changes}))
    result=list(machine_for(app,d.scope.session_id,model).message(content='测试非法提议'))
    assert result[-1][0]=='error' and s.load(d.scope).revision==1


@pytest.mark.parametrize('status',['needs_input','ready'])
def test_draft_does_not_consume_legacy_confirmation_or_submit(durable,status):
    app,s,d=durable
    if status=='ready':
        d=durable_patch(s,d,method='one',label=None)
    dialogue=app.state.agent_tools.experiment_dialogue
    with connect_database(s.database) as db:
        dialogue.set_confirmation(db,d.scope.session_id,'experiment',9,'old-plan')
    confirmation=dialogue.confirmation(d.scope.session_id)
    machine=machine_for(app,d.scope.session_id,ScriptedModel())
    result=list(machine.message(content='确认执行'))
    assert result[-1][1]['draft']['can_execute'] is False
    assert dialogue.confirmation(d.scope.session_id)==confirmation
    assert s.load(d.scope).revision==d.revision
    assert app.state.agent_tools.experiment_dialogue.tasks.active(d.scope.session_id) is None


def test_explanation_and_no_production_provider(durable):
    app,s,d=durable
    result=list(machine_for(app,d.scope.session_id,ScriptedModel()).message(content='解释 scale'))
    assert 'false' in result[-1][1]['question'] and s.load(d.scope).parameters=={}
    other=DraftService(s.database)
    with error_code('DRAFT_PROVIDER_UNKNOWN'):
        other.create(d.scope.project_id,d.scope.session_id,provider_id='test-only.configuration',field_version=1,operation=OP,inputs=[INPUT])
    assert 'draft.propose' not in [t['function']['name'] for t in app.state.agent_tools.snapshot()]


def test_pending_rounds_merge_modify_clear_without_losing_valid_values(registry):
    d=update(draft(registry),registry,label='retain')
    d=transition(d,registry,scope=d.scope,expected_revision=d.revision,
        propose=Proposal(changes=[Change(field='method',action='set',value='two')],utterance='方法 two'))
    d=transition(d,registry,scope=d.scope,expected_revision=d.revision,
        propose=Proposal(changes=[Change(field='count',action='set',value=3)],utterance='数量三'))
    assert [(c.field,c.value) for c in d.proposal.changes]==[('method','two'),('count',3)]
    assert d.parameters['label'].value=='retain' and 'method' not in d.parameters
    d=transition(d,registry,scope=d.scope,expected_revision=d.revision,
        propose=Proposal(changes=[Change(field='count',action='clear')],utterance='数量先清掉'))
    assert [(c.field,c.action) for c in d.proposal.changes]==[('method','set'),('count','clear')]
    d=transition(d,registry,scope=d.scope,expected_revision=d.revision,accept_proposal=True)
    assert d.parameters['label'].value=='retain' and d.parameters['method'].value=='two'
    assert [i.field for i in d.issues]==['count']


def test_incomplete_cannot_materialize_and_inactive_values_excluded(registry):
    from spectrumagent.clarification import configuration_values
    with error_code('DRAFT_NOT_READY'):
        configuration_values(draft(registry),registry)
    d=update(draft(registry),registry,method='two',label=None,count=3)
    d=update(d,registry,method='one')
    assert d.parameters['count'].verification=='stale'
    assert configuration_values(d,registry)=={'method':'one','label':None}


def test_n01_parameter_model_registration_and_nested_tool_schema():
    from spectrumagent.contracts.schema_v3 import ErodedParams
    from spectrumagent.agent.clarification_flow import _tool
    from spectrumagent.agent.tools import validate_schema
    r=Registry()
    r.register(Provider('test-only.n01-parameters',1,(Field('erosion',ErodedParams,'请明确腐蚀参数。'),)))
    p,fields=r.get('test-only.n01-parameters',1)
    schema=_tool(p,fields)['function']['parameters']
    validate_schema(schema)
    assert '$ref' not in json.dumps(schema) and '$defs' not in json.dumps(schema)
    # Real N01 shared contract values, no erosion/extraction kernel runs.
    fixture=json.loads((__import__('pathlib').Path(__file__).parent/'fixtures/csv-v3/eroded.meta.json').read_text('utf-8'))
    value=fixture['extraction']['params']
    d=evaluate(Draft(scope=SCOPE,provider_id=p.provider_id,field_version=1,operation=OP,inputs=[INPUT]),r)
    d=update(d,r,erosion=value)
    assert d.status=='ready'
    from spectrumagent.clarification import configuration_values
    assert configuration_values(d,r)['erosion'].model_dump(mode='json')==value
    d=update(d,r,erosion={**value,'radius':0})
    assert d.status=='invalid' and d.issues[0].category=='invalid'


@pytest.mark.parametrize('category',['resource','execution_failed','uncertain','invalid'])
def test_error_adapter_preserves_codes_and_context(registry,category):
    from spectrumagent.clarification.schema import problem_from_error
    error=DataError('ORIGINAL_BUSINESS_ERROR','reader or task failure',original_path='local-only',run_id='old-run')
    p=problem_from_error(error,category=category,task_ref='original-task' if category in ('execution_failed','uncertain') else None)
    assert p.category==category and p.original_error==error.as_dict()
    d=transition(draft(registry),registry,scope=SCOPE,expected_revision=1,problem=p)
    assert d.problem.code=='ORIGINAL_BUSINESS_ERROR'
    assert d.problem.category!='missing'


def test_source_change_discards_pending_interpretation_and_keeps_identity(registry):
    d=draft(registry)
    d=transition(d,registry,scope=SCOPE,expected_revision=d.revision,
        propose=Proposal(changes=[Change(field='label',action='set',value='A')],utterance='旧输入标签 A'))
    d=transition(d,registry,scope=SCOPE,expected_revision=d.revision,
        inputs=[INPUT.model_copy(update={'content_sha256':'b'*64})])
    assert d.proposal is None and d.inputs[0].reference_id=='fixed-source-a'
    assert d.inputs[0].content_sha256=='b'*64


def test_http_journal_replay_and_restart_preserve_pending(durable):
    from fastapi.testclient import TestClient
    from uuid import uuid4
    from spectrumagent.agent.session_history import SessionHistory
    app,s,d=durable
    model=ScriptedModel(tool('draft.propose',{'changes':[dict(field='label',action='clear')]}))
    app.state.agent_llm_factory=lambda sid:model
    base='/api/v1/agent/sessions/'+d.scope.session_id
    request=str(uuid4())
    with TestClient(app) as client:
        client.headers['Authorization']='Bearer '+app.state.testing_identity.token
        client.headers['X-SpectrumAgent-Reply']='delta-v1'
        payload={'content':f'草稿 {d.scope.draft_id} 修订 {d.revision}：清除标签','request_id':request}
        response=client.post(base+'/messages?progress=true',json=payload)
        assert 'event: reply_delta' not in response.text and 'event: round_state' not in response.text
        assert response.status_code==200 and 'event: error' not in response.text,response.text
        saved=s.load(d.scope)
        assert saved.revision==2 and saved.proposal.changes[0].action=='clear'
        repeated=client.post(base+'/messages?progress=true',json=payload)
        assert repeated.status_code==200 and len(model.requests)==1
        assert s.load(d.scope).revision==2
        detail=client.get(base).json()
        assert detail['configuration_draft']['revision']==2
        history=client.get(base+'/history').json()
        assert any(e['kind']=='clarify' and e['payload']['draft']['revision']==2 for e in history['events'])
    reopened=DraftService(s.database,s.registry)
    assert reopened.load(d.scope)==saved
    journal=SessionHistory(app.state.agent_sessions)
    assert journal.request_state(d.scope.session_id,request)['status']=='completed'


def test_pending_human_check_cannot_be_consumed_by_draft_text(durable):
    app,s,d=durable
    store=AgentStore(s.database)
    row=store.new_round(d.scope.session_id,'legacy confirmation',[],status='plan_check')
    result=list(machine_for(app,d.scope.session_id,ScriptedModel()).message(content='批准执行'))
    assert result[-1][1]['draft']['status']=='needs_input'
    assert store.pending(d.scope.session_id)[0]['id']==row['id']


def test_model_late_response_after_concurrent_update_is_rejected(durable):
    app,s,d=durable
    def concurrent(messages):
        durable_patch(s,d,label='other valid answer')
        return tool('draft.propose',{'changes':[dict(field='method',action='set',value='one')]})
    result=list(machine_for(app,d.scope.session_id,ScriptedModel(concurrent)).message(content='方法一'))
    assert result[-1][0]=='error' and result[-1][1]['code']=='DRAFT_REVISION_STALE'
    assert result[-1][1]['category']=='input_changed'
    assert s.load(d.scope).parameters['label'].value=='other valid answer' and s.load(d.scope).proposal is None


def test_optional_dependency_cannot_silently_satisfy_required_child():
    r=Registry()
    r.register(Provider('conditional',1,(
        Field('choice',bool,'请先明确是否启用。',required=False,priority=1),
        Field('size',int,'请明确大小。',dependencies=('choice',),active=lambda v:v['choice']),)))
    d=evaluate(Draft(scope=SCOPE,provider_id='conditional',field_version=1,operation=OP,inputs=[INPUT]),r)
    assert d.status=='needs_input' and [i.field for i in d.issues]==['choice']
    d=update(d,r,choice=False)
    assert d.status=='ready'
    d=update(d,r,choice=True)
    assert d.status=='needs_input' and [i.field for i in d.issues]==['size']


def test_candidate_invalid_and_conflict_feedback_without_acceptance(registry):
    d=update(draft(registry),registry,method='two',label='allowed',count=2)
    d=transition(d,registry,scope=SCOPE,expected_revision=d.revision,
        propose=Proposal(changes=[Change(field='count',action='set',value=-1),
                                  Change(field='label',action='set',value='forbidden')],utterance='非法与冲突提议'))
    assert d.parameters['count'].value==2 and d.parameters['label'].value=='allowed'
    assert d.status=='invalid'
    assert {i.category for i in d.issues}>={'invalid','conflict','unconfirmed'}
    assert any(i.field=='count' and i.category=='invalid' for i in d.issues)


def test_pure_models_and_transitions_do_not_perform_io(registry,monkeypatch):
    import builtins,socket,sqlite3,time
    from pathlib import Path
    d=draft(registry)
    def forbidden(*args,**kwargs):
        pytest.fail('pure draft model/engine accessed external IO or clock')
    with monkeypatch.context() as patcher:
        for obj,name in [(builtins,'open'),(Path,'open'),(socket,'create_connection'),(sqlite3,'connect'),(time,'time')]:
            patcher.setattr(obj,name,forbidden)
        d=update(d,registry,method='one',label=None)
        assert d.status=='ready' and view(d,registry)['can_execute'] is False


def test_conflicting_update_modes_rejected(registry):
    d=draft(registry)
    with error_code('DRAFT_UPDATE_CONFLICT'):
        transition(d,registry,scope=SCOPE,expected_revision=1,cancel=True,inputs=[])


def test_gateway_mock_uses_portable_name_and_inline_n01_schema(durable,monkeypatch):
    import httpx
    from spectrumagent.agent import llm
    from spectrumagent.contracts.schema_v3 import ErodedParams
    from spectrumagent.agent.clarification_flow import _tool
    from spectrumagent.agent.tools import validate_schema
    app,s,d=durable
    llm.write_settings(s.database,llm.LLMSettings(base_url='https://model.example/v1',model='mock'))
    monkeypatch.setattr(llm._credentials,'key','')
    p=Provider('test-only.nested',1,(Field('erosion',ErodedParams,'请明确腐蚀参数。'),))
    schema=_tool(p,p.fields)
    validate_schema(schema['function']['parameters'])
    assert not llm._egress_blocked(schema)
    messages,wired,reverse=llm._workflow_wire([], [schema])
    assert wired[0]['function']['name']=='sa_draft__propose' and reverse['sa_draft__propose']=='draft.propose'
    requests=[]
    def mock(request):
        body=json.loads(request.content);requests.append(body)
        assert body['stream'] is False
        assert body['tools'][0]['function']['name']=='sa_draft__propose'
        assert '$ref' not in request.content.decode()
        return httpx.Response(200,json={'choices':[{'message':{'content':None,'tool_calls':[{
            'id':'mock-only','type':'function','function':{'name':'sa_draft__propose','arguments':json.dumps({'changes':[dict(field='label',action='set',value=None)]})}}]},'finish_reason':'tool_calls'}]})
    model=llm.OpenAICompatibleClient(s.database,transport=httpx.MockTransport(mock),session_id=d.scope.session_id)
    events=list(machine_for(app,d.scope.session_id,model).message(content=f'草稿 {d.scope.draft_id} 修订 {d.revision}：标签明确为空'))
    assert events[-1][0]=='clarify' and len(requests)==1
    assert s.load(d.scope).parameters=={} and s.load(d.scope).proposal.changes[0].value is None


def test_real_child_process_recovers_identical_draft(durable):
    import os,subprocess,sys
    from pathlib import Path
    app,s,d=durable
    d=durable_patch(s,d,method='two',label=None)
    root=Path(__file__).resolve().parents[1]
    script='''
import json,sys
from pathlib import Path
from backend.paths import AppPaths
from backend.identity import EngineIdentity
from spectrumagent.app import create_app
from spectrumagent.clarification import Scope
from spectrumagent.projects import bind
from test_clarification_drafts import provider
import spectrumagent.clarification.engine as engine
app=create_app(AppPaths(Path(sys.argv[1])),EngineIdentity())
service=app.state.agent_tools.clarification_drafts
service.registry.register(provider())
scope=Scope.model_validate_json(sys.argv[2])
with bind(scope.project_id):
    print(json.dumps(dict(document=service.load(scope).model_dump(mode='json'),source=engine.__file__),ensure_ascii=False))
'''
    env={**os.environ,'PYTHONUTF8':'1','PYTHONIOENCODING':'utf-8',
         'PYTHONPATH':str(root/'src-python')+';'+str(root)+';'+str(root/'tests')}
    result=subprocess.run([sys.executable,'-c',script,str(app.state.experiments.paths.root),d.scope.model_dump_json()],
        env=env,cwd=root,text=True,encoding='utf-8',capture_output=True,timeout=45)
    assert result.returncode==0,result.stdout+result.stderr
    recovered=json.loads(result.stdout.splitlines()[-1])
    assert recovered['document']==d.model_dump(mode='json')
    assert Path(recovered['source']).resolve()==(root/'src-python/spectrumagent/clarification/engine.py').resolve()


def test_midtransaction_save_failure_rolls_back(durable,monkeypatch):
    app,s,d=durable
    def unavailable(document):
        raise OSError('test-only volume failure during serialization')
    monkeypatch.setattr(s,'_raw',unavailable)
    with error_code('DRAFT_STORAGE_UNAVAILABLE'):
        durable_patch(s,d,label='not committed')
    assert s.load(d.scope)==d


def test_failure_after_database_commit_requires_reload_not_reapply(durable,monkeypatch):
    from contextlib import contextmanager
    import spectrumagent.clarification.store as module
    app,s,d=durable
    original=module.connect_database
    @contextmanager
    def fail_after_commit(*args,**kwargs):
        with original(*args,**kwargs) as db:
            yield db
        raise OSError('test-only failure after successful database commit')
    with monkeypatch.context() as patcher:
        patcher.setattr(module,'connect_database',fail_after_commit)
        with error_code('DRAFT_STORAGE_UNAVAILABLE'):
            durable_patch(s,d,label='committed but response failed')
    recovered=s.load(d.scope)
    assert recovered.revision==2 and recovered.parameters['label'].value=='committed but response failed'
    with error_code('DRAFT_REVISION_STALE'):
        durable_patch(s,d,label='do not blindly reapply')
    assert s.load(d.scope)==recovered


def test_suggestion_text_shows_value_and_revision_command(registry):
    d=draft(registry)
    d=transition(d,registry,scope=SCOPE,expected_revision=1,
        changes=patch(d,[dict(field='scale',action='suggest',value=False)]),evidence='suggestion')
    text=view(d,registry)['question']
    assert 'false' in text and '采用建议 scale 草稿 draft-a 修订 2' in text


@pytest.mark.parametrize('command', ['confirm','default','cancel','natural'])
def test_old_conversation_reply_cannot_modify_new_draft_with_same_revision(durable,command):
    app,s,old=durable
    old=s.update(old.scope,old.revision,propose=Proposal(changes=[Change(field='label',action='set',value='old')],utterance='old answer'))
    s.update(old.scope,old.revision,cancel=True)
    new=s.create(old.scope.project_id,old.scope.session_id,provider_id=old.provider_id,field_version=1,operation=OP,inputs=[INPUT])
    new=s.update(new.scope,new.revision,propose=Proposal(changes=[Change(field='label',action='set',value='new')],utterance='new answer'))
    assert old.revision==new.revision==2
    text={'confirm':f'确认草稿更新 {old.scope.draft_id} 修订 2',
          'default':f'采用建议 label 草稿 {old.scope.draft_id} 修订 2',
          'cancel':f'取消草稿 {old.scope.draft_id} 修订 2',
          'natural':f'草稿 {old.scope.draft_id} 修订 2：标签改成旧回答'}[command]
    result=list(machine_for(app,new.scope.session_id,ScriptedModel()).message(content=text))
    assert result[-1][0]=='error' and result[-1][1]['code']=='DRAFT_SCOPE_MISMATCH'
    assert s.load(new.scope)==new


@pytest.mark.parametrize('text',['确认草稿更新 2','采用建议 label 修订 2'])
def test_revision_only_reply_is_rejected_without_model_or_mutation(durable,text):
    app,s,d=durable
    result=list(machine_for(app,d.scope.session_id,ScriptedModel()).message(content=text))
    assert result[-1][0]=='error' and result[-1][1]['code']=='DRAFT_REPLY_BINDING_REQUIRED'
    assert s.load(d.scope)==d


def test_scoped_natural_answer_checks_revision_before_model(durable):
    app,s,d=durable
    d=durable_patch(s,d,label='retained')
    machine=machine_for(app,d.scope.session_id,ScriptedModel())
    result=list(machine.message(content=f'草稿 {d.scope.draft_id} 修订 1：方法 one'))
    assert result[-1][0]=='error' and result[-1][1]['code']=='DRAFT_REVISION_STALE'
    assert s.load(d.scope)==d
    model=ScriptedModel(tool('draft.propose',{'changes':[dict(field='method',action='set',value='one')]}))
    text=f'草稿 {d.scope.draft_id} 修订 {d.revision}：方法 one'
    list(machine_for(app,d.scope.session_id,model).message(content=text))
    current=s.load(d.scope)
    assert current.proposal.utterance==text and current.parameters['label'].value=='retained'
    assert model.requests[0][0][-1]['content']=='方法 one'


def test_conversation_cancel_requires_explicit_draft_binding(durable):
    app,s,d=durable
    machine=machine_for(app,d.scope.session_id,ScriptedModel())
    result=list(machine.message(content='取消当前草稿'))
    assert result[-1][0]=='clarify' and s.load(d.scope)==d
    assert d.scope.draft_id in result[-1][1]['question']
    result=list(machine.message(content=f'取消草稿 {d.scope.draft_id} 修订 {d.revision}'))
    assert result[-1][0]=='done' and result[-1][1]['task_result']=='cancelled'
    assert s.load(d.scope).status=='cancelled' and s.active(d.scope.project_id,d.scope.session_id) is None
