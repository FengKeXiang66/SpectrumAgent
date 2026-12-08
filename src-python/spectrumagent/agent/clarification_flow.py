"""Common conversation adapter: model output is an unverified, revision-bound proposal.

Only an already-created, trusted registered draft routes here. No production test
provider, execution tool or handler imported from a user/model string exists.
"""
import json
import re

from pydantic import ValidationError

from spectrumagent.clarification.engine import fail
from spectrumagent.clarification.schema import Change, Proposal
from spectrumagent.data import DataError
from spectrumagent.projects import session_project


def active(machine):
    service = getattr(machine.tools, 'clarification_drafts', None)
    if service is None:
        return None, None
    project = session_project(machine.store.database, machine.session_id)
    return service, service.active(project, machine.session_id)


def _tool(provider, fields):
    from .tools import _parameters
    options = []
    for f in fields:
        schema = _parameters(f.adapter)
        options.extend([{'type':'object', 'additionalProperties':False,
            'properties':{'field':{'const':f.name, 'type':'string'}, 'action':{'enum':['set','suggest'], 'type':'string'},
                          'value':schema}, 'required':['field','action','value']},
            {'type':'object', 'additionalProperties':False,
             'properties':{'field':{'const':f.name, 'type':'string'}, 'action':{'const':'clear', 'type':'string'}},
             'required':['field','action']}])
    return {'type':'function', 'function':{'name':'draft.propose',
        'description':'只记录待核验字段更新；不改变有效参数、不授权、不执行。',
        'parameters':{'type':'object', 'additionalProperties':False,
                      'properties':{'changes':{'type':'array', 'minItems':1, 'maxItems':64,
                                               'items':{'oneOf':options}}}, 'required':['changes']}}}


def route(machine, content, service, draft):
    def generate():
        document = draft
        text = content.strip()
        try:
            control = getattr(machine, 'control', None)
            if control:
                control.check()
            def identity(identifier):
                if identifier != draft.scope.draft_id:
                    fail('DRAFT_SCOPE_MISMATCH', '回复属于另一草稿；请读取当前问题，不能合并旧草稿回答。')
            bound = re.fullmatch(r'草稿 ([a-zA-Z0-9_.:-]+) 修订 ([1-9]\d*)[：:]\s*(.+)', text, re.S)
            if bound:
                identity(bound[1])
                if int(bound[2]) != draft.revision:
                    fail('DRAFT_REVISION_STALE', '回答绑定的修订已变化，请重新读取原草稿。')
                text = bound[3].strip()
            if match := re.fullmatch(r'取消草稿 ([a-zA-Z0-9_.:-]+) 修订 ([1-9]\d*)', text):
                identity(match[1])
                document = service.update(draft.scope, int(match[2]), cancel=True)
            elif text in ('取消', '取消草稿', '取消当前草稿'):
                yield 'clarify', {'question':'请核对要取消的草稿，回复“取消草稿 '+draft.scope.draft_id+' 修订 '+str(draft.revision)+'”。',
                    'draft':service.present(draft), 'task_result':'needs_input', 'request_status':'finished','reply_status':'needs_input'}
                return
            elif match := re.fullmatch(r'确认草稿更新 ([a-zA-Z0-9_.:-]+) 修订 ([1-9]\d*)', text):
                identity(match[1])
                document = service.update(draft.scope, int(match[2]), accept_proposal=True)
            elif match := re.fullmatch(r'采用建议 ([a-zA-Z0-9_.:-]+) 草稿 ([a-zA-Z0-9_.:-]+) 修订 ([1-9]\d*)', text):
                identity(match[2])
                document = service.update(draft.scope, int(match[3]), accept_defaults=(match[1],))
            elif text.startswith(('确认草稿更新', '采用建议', '取消草稿 ')):
                fail('DRAFT_REPLY_BINDING_REQUIRED', '更新、采用建议和取消须携带问题中的完整草稿身份与修订号。')
            elif text in ('查看草稿', '确认执行', '开始执行', '批准执行', '执行', '保存', '好', '是的'):
                pass  # Never consume an old execution confirmation or interpret vague consent as data.
            elif match := re.fullmatch(r'解释 ([a-zA-Z0-9_.:-]+)', text):
                _, fields = service.registry.get(draft.provider_id, draft.field_version)
                spec = next((f for f in fields if f.name == match[1]), None)
                if spec is None:
                    fail('DRAFT_FIELD_UNKNOWN', '未知字段。')
                answer = spec.explanation or spec.question
                if spec.has_suggestion:
                    answer += '\n可选建议（未接受）：'+json.dumps(spec.suggestion, ensure_ascii=False)
                yield 'clarify', {'question':answer, 'draft':service.present(document),
                                  'task_result':'needs_input', 'request_status':'finished', 'reply_status':'needs_input'}
                return
            else:
                provider, fields = service.registry.get(draft.provider_id, draft.field_version)
                # Do not export input paths, identities, prior history or trusted provenance.
                messages = [
                    {'role':'system', 'content':'将本轮自然语言转为局部字段提议；不猜科学参数。未知含义先询问。只能使用 draft.propose；所有提议待用户逐字段核对，不能声称已验证、授权或执行。'},
                    {'role':'system', 'content':json.dumps({'revision':draft.revision,
                        'fields':[{ 'name':f.name, 'question':f.question, 'explanation':f.explanation} for f in fields],
                        'parameters':_model_values(draft)}, ensure_ascii=False)},
                    {'role':'user', 'content':text}]
                tools = [_tool(provider, fields)]
                if control and hasattr(machine.llm, 'chat_cancellable'):
                    result = machine.llm.chat_cancellable(messages, tools, control)
                else:
                    result = machine.llm.chat(messages, tools)
                if control:
                    control.check()
                if result.tool_calls:
                    if len(result.tool_calls) != 1 or result.tool_calls[0].name != 'draft.propose':
                        fail('DRAFT_PROPOSAL_INVALID', '只允许单次字段提议；不接受执行或其他工具调用。')
                    def pairs(items):
                        value = {}
                        for key, item in items:
                            if key in value:
                                raise ValueError('duplicate key')
                            value[key] = item
                        return value
                    raw = json.loads(result.tool_calls[0].arguments_json, object_pairs_hook=pairs,
                                     parse_constant=lambda _: (_ for _ in ()).throw(ValueError('nonfinite')))
                    if type(raw) is not dict or set(raw) != {'changes'} or type(raw['changes']) is not list:
                        raise ValueError('closed proposal required')
                    changes = [Change.model_validate(c) for c in raw['changes']]
                    document = service.update(draft.scope, draft.revision,
                        propose=Proposal(changes=changes, utterance=content))
                else:
                    # Model prose is explanation only, not a semantic verdict or a state transition.
                    yield 'clarify', {'question':result.content or service.present(document)['question'],
                        'draft':service.present(document), 'task_result':'needs_input',
                        'request_status':'finished', 'reply_status':'needs_input'}
                    return
            projection = service.present(document)
            clarify = document.status not in ('ready', 'cancelled')
            yield 'clarify' if clarify else 'done', {
                'question' if clarify else 'content':projection['question'], 'draft':projection,
                'pending_clarify':projection['pending_clarify'],
                'task_result':'cancelled' if document.status == 'cancelled' else 'needs_review' if document.status == 'ready' else 'needs_input',
                'request_status':'finished', 'reply_status':'needs_input' if clarify else 'replied'}
        except (ValidationError, ValueError, TypeError):
            yield 'error', {'code':'DRAFT_PROPOSAL_INVALID', 'detail':'字段提议不符合受控结构；原草稿保留，请说明要修改的字段。', 'category':'invalid'}
        except DataError as error:
            yield 'error', {'code':error.code, 'detail':error.payload.detail,
                            'original_error':error.as_dict(),
                            'category': ('resource' if error.code == 'DRAFT_STORAGE_UNAVAILABLE' else
                                'input_changed' if error.code in {'DRAFT_REVISION_STALE','DRAFT_NOT_ACTIVE','DRAFT_SCOPE_MISMATCH','DRAFT_PROVIDER_UNKNOWN'}
                                else 'invalid' if error.code.startswith('DRAFT_') else 'unclassified')}
    return generate()


def _model_values(draft):
    from .llm import _egress_blocked
    return {k: v.value if not _egress_blocked(v.value) else '[local value withheld]'
            for k,v in draft.parameters.items()}
