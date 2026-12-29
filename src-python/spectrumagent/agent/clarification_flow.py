"""Common conversation adapter: model output is an unverified, revision-bound proposal.

Only an already-created, trusted registered draft routes here. No production test
provider, execution tool or handler imported from a user/model string exists.
"""
import json
import re

from pydantic import ValidationError

from spectrumagent.clarification.engine import fail
from spectrumagent.clarification.schema import Change, Proposal, Scope
from spectrumagent.data import DataError
from spectrumagent.projects import session_project
from .workflow_rules import receipt_outcome, task_phase


_NAME = r'[a-zA-Z0-9_.:-]+'
_BOUND = re.compile(
    rf'(?:(?P<action>确认草稿更新|取消草稿)|(?:采用建议 (?P<suggestion>{_NAME}) )?草稿) '
    rf'(?P<identifier>{_NAME}) 修订 (?P<revision>[1-9]\d*)(?:[：:]\s*(?P<answer>.+))?', re.S)
_QUERY = re.compile(r'(?:请)?(?:(?P<retry>再试一次|重试)|(?:查询|查看)(?:原)?任务(?:状态)?)[。！!？?\s]*')
_BATCH_FIELD = 'ordinary_without_complete_batches'
_ORDINARY = re.compile(
    r'(?:(?:是的?|可以|好的?|同意|确认|批次未知|没有批次信息)[，, ]*)?(?:请)?(?:就)?(?:暂时?|先)?'
    r'(?:按(?:照)?普通数据保存|保存为普通数据)(?:[，, ]*并?保留(?:未知|空)批次)?吧?[。！! ]*')
_CHANNELS = {'csv.primary_intake': 'native-csv', 'csv.preprocessing': 'native-csv-preprocessing',
             'csv.modeling': 'native-csv-modeling', 'model.prediction': 'native-prediction'}


def bound_reply(content):
    return _BOUND.fullmatch(content.strip())


def retry_receipt(content):
    # A bare retry can recover an existing native task, never authorize a second run.
    query = _QUERY.fullmatch(content.strip())
    return bool(query and query['retry'])


def active(machine, *, for_query=False):
    service = getattr(machine.tools, 'clarification_drafts', None)
    if service is None:
        return None, None
    project = session_project(machine.store.database, machine.session_id)
    draft = service.active(project, machine.session_id)
    if for_query and draft is None:
        # A provider unavailable for editing may still have a persisted task.
        # Only the active pointer can identify it, never the latest session task.
        with service.connection() as db:
            row = db.execute('SELECT draft_id FROM configuration_draft_active WHERE project_id=? AND session_id=?',
                             (project, machine.session_id)).fetchone()
        if row:
            draft = service.load(Scope(project_id=project, session_id=machine.session_id, draft_id=row[0]))
    return service, draft


def _check_binding(machine, service, draft, reply):
    if len(reply['identifier']) > 128:
        fail('DRAFT_SCOPE_MISMATCH', '当前作用域没有此草稿。')
    scope = Scope(project_id=session_project(machine.store.database, machine.session_id),
                  session_id=machine.session_id, draft_id=reply['identifier'])
    original = service.load(scope)
    if str(original.revision) != reply['revision']:
        fail('DRAFT_REVISION_STALE', '回答绑定的修订已变化，请重新读取原草稿。')
    if draft is None or draft.scope != scope:
        fail('DRAFT_NOT_ACTIVE', '原草稿已取消或已被替代，本次回复未修改任何草稿。')
    if draft.revision != original.revision:
        fail('DRAFT_REVISION_STALE', '草稿修订已变化，请重新读取原草稿。')
    command = reply['action'] or reply['suggestion']
    answer = (reply['answer'] or '').strip()
    if not (command or answer) or (command and answer) or bound_reply(answer):
        fail('DRAFT_REPLY_BINDING_REQUIRED', '请按原问题中的格式回复，一次只处理一份草稿。')


def _operation(service, draft, channel, *, explicit):
    """Resolve the source and original task together, without dispatch or reconciliation."""
    from spectrumagent.tasks import ledger
    scope = draft.scope
    with service.connection() as db:
        db.execute('BEGIN')
        rows = db.execute('''SELECT u.reference, u.source_id, u.authorized_sha256, s.input_sha256,
                json_extract(s.document_json,'$.standalone'), i.operation_id, d.revision
            FROM configuration_draft_active a
            JOIN configuration_draft d ON d.id=a.draft_id AND d.project_id=a.project_id AND d.session_id=a.session_id
            JOIN csv_user_operation u ON u.draft_id=d.id AND u.project_id=d.project_id AND u.session_id=d.session_id
            JOIN csv_intake_source s ON s.id=u.source_id AND s.project_id=u.project_id AND s.session_id=u.session_id
            LEFT JOIN business_operation_intent i ON i.execution_ref=u.reference
                AND i.project_id=u.project_id AND i.session_id=u.session_id
            WHERE a.project_id=? AND a.session_id=? AND a.draft_id=? LIMIT 2''',
            (scope.project_id, scope.session_id, scope.draft_id)).fetchall()
        if len(rows) != 1:
            fail('DRAFT_SCOPE_MISMATCH', '无法唯一确定当前草稿的原操作，请在原卡片中核对。')
        reference, source, authorized, fingerprint, standalone, identifier, revision = rows[0]
        if standalone and not explicit:
            return True, None
        if revision != draft.revision:
            fail('DRAFT_REVISION_STALE', '草稿修订已变化，请重新读取原草稿。')
        if (reference != 'csv-ui:' + source or len(draft.inputs) != 1 or draft.inputs[0].reference_id != source
                or draft.inputs[0].content_sha256 != fingerprint):
            fail('DRAFT_SCOPE_MISMATCH', '草稿与原输入不符，请核对原卡片。')
        if not identifier:
            if authorized:
                fail('DRAFT_SCOPE_MISMATCH', '原操作已授权，暂时无法确认任务状态。请核对原任务，不会重复提交。')
            return False, None
        record = ledger.row(db, identifier)
        if not record or record['owner_session_id'] != scope.session_id or record['intent_sha256'] != authorized:
            fail('DRAFT_SCOPE_MISMATCH', '任务与原操作不符，请核对原卡片。')
        try:
            intent = json.loads(record['document_json'])['intent']
            caller, binding = intent['caller'], intent['draft']
        except (ValueError, KeyError, TypeError):
            fail('DRAFT_RECORD_INVALID', '原任务绑定记录不完整，请在原卡片核对。')
        if (caller != dict(project_id=scope.project_id, session_id=scope.session_id,
                           principal='authenticated-desktop-user', channel=channel)
                or binding != dict(draft_id=scope.draft_id, revision=draft.revision,
                                   provider_id=draft.provider_id, field_version=draft.field_version)):
            fail('DRAFT_SCOPE_MISMATCH', '原任务不属于当前草稿修订或调用来源，请核对原卡片。')
        return False, dict(task_id=identifier, operation_ref=reference, status=record['status'])


def _receipt(task, extraction):
    label = '原提取任务' if extraction else '原CSV任务'
    card = '提取卡片' if extraction else '原任务卡片'
    status = task_phase(task['status'])
    note = '结果尚待核对。' if status == 'needs_reconciliation' else ''
    note += f'请在{card}查看原任务。本次不会' + ('重新提取。' if extraction else '重新计算或训练。')
    yield 'done', dict(content=f"{label}状态：{status}。{note}\n任务 ID：{task['task_id']}",
                       task=task, task_result=receipt_outcome(status), step_count=0,
                       request_status='finished', reply_status='replied')


def _batch_answer(draft, text):
    if not _ORDINARY.fullmatch(text) or draft.status not in ('needs_input', 'pending_review', 'invalid'):
        return False
    if draft.proposal and any(c.field == _BATCH_FIELD for c in draft.proposal.changes):
        return False
    return any(i.field == _BATCH_FIELD and i.category == 'missing' for i in draft.issues)


def route(machine, content):
    text = content.strip()
    reply = bound_reply(text)
    query = _QUERY.fullmatch(reply['answer'].strip() if reply and reply['answer'] else text)
    if query and not reply and not query['retry']:
        from .annotation_planner import enabled
        if enabled(getattr(machine, 'llm', None)):
            return None
    service, draft = active(machine, for_query=bool(query))
    try:
        if reply:
            if service is None:
                fail('DRAFT_NOT_ACTIVE', '当前会话无法读取原草稿，本次回复未应用。')
            _check_binding(machine, service, draft, reply)
            if reply['answer']:
                text = reply['answer'].strip()
        if draft is None:
            return None
        extraction = draft.provider_id.startswith('spectral.extraction.')
        channel = 'native-extraction' if extraction else _CHANNELS.get(draft.provider_id)
        batch_answer = extraction and _batch_answer(draft, text)
        if channel:
            if not reply and re.match(r'(?:草稿 |确认草稿更新(?: |$)|采用建议 .+ 草稿 |取消草稿 )', text):
                fail('DRAFT_REPLY_BINDING_REQUIRED', '请携带问题中的完整草稿身份与修订号。')
            if not (reply or query or batch_answer):
                return None
            dialogue = getattr(machine.tools, 'experiment_dialogue', None)
            chat_import = getattr(dialogue, 'csv_import', None)
            if (draft.provider_id == 'csv.primary_intake' and chat_import
                    and chat_import.owns_draft(machine.session_id, draft.scope.draft_id)):
                if reply:
                    fail('DRAFT_SCOPE_MISMATCH', '请在原聊天导入卡片中核对并更新配置。')
                return None
            independent, task = _operation(service, draft, channel, explicit=reply is not None)
            if independent:
                return None
            if task:
                return _receipt(task, extraction)
            if not (reply or batch_answer):
                return None
            if query:
                fail('TASK_NOT_FOUND', '此草稿尚无原任务记录，请核对原卡片，未提交新任务。')
        if query and not reply:
            return None
        return _reply(machine, content, service, draft, text, reply, batch_answer)
    except DataError as error:
        return iter([_error(error)])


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


def _reply(machine, content, service, draft, text, reply, batch_answer):
    extraction=draft.provider_id.startswith('spectral.extraction.')
    csv_processing=draft.provider_id=='csv.preprocessing'
    csv_modeling=draft.provider_id=='csv.modeling'
    prediction=draft.provider_id=='model.prediction'
    def present(document):
        if prediction:
            from spectrumagent.prediction.service import present as project
            return project(document,service.registry)
        if extraction:
            from spectrumagent.extraction.presentation import present as project
            return project(document,service.registry)
        if csv_processing:
            from spectrumagent.csv_preprocessing.presentation import present as project
            return project(document,service.registry)
        if csv_modeling:
            from spectrumagent.csv_modeling.presentation import present as project
            return project(document,service.registry)
        return service.present(document)
    def generate():
        document = draft
        try:
            control = getattr(machine, 'control', None)
            if control:
                control.check()
            if reply and reply['action'] == '取消草稿':
                document = service.update(draft.scope, draft.revision, cancel=True)
            elif reply and reply['action'] == '确认草稿更新':
                document = service.update(draft.scope, draft.revision, accept_proposal=True)
            elif reply and reply['suggestion']:
                document = service.update(draft.scope, draft.revision, accept_defaults=(reply['suggestion'],))
            elif batch_answer:
                # The explicit choice is only a proposal. Acceptance is a separate revision-bound action.
                change = Change(field=_BATCH_FIELD, action='set', value=True)
                document = service.update(draft.scope, draft.revision,
                                          propose=Proposal(changes=[change], utterance=content))
            elif text in ('取消', '取消草稿', '取消当前草稿'):
                yield 'clarify', {'question':'请核对要取消的草稿，回复“取消草稿 '+draft.scope.draft_id+' 修订 '+str(draft.revision)+'”。',
                    'draft':present(draft), 'task_result':'needs_input', 'request_status':'finished','reply_status':'needs_input'}
                return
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
                if csv_modeling:
                    fields=tuple(f for f in fields if f.name!='frozen_split')
                # Do not export input paths, identities, prior history or trusted provenance.
                messages = [
                    {'role':'system', 'content':'将本轮自然语言转为局部字段提议；不猜科学参数。未知含义先询问。只能使用 draft.propose；所有提议待用户逐字段核对，不能声称已验证、授权或执行。'},
                    {'role':'system', 'content':'面向用户只说明已理解的选择、真正还缺的信息和下一步按钮。parameters 中已有的有效取值无需再次追问，尤其是已生成的输出名称。不要向用户复述内部字段、工具限制或要求逐字段输入技术名称。用户可在卡片中点击“接受以上回答与建议”，配置完整后点击执行按钮；不能将本轮只整理参数的能力范围误说成整个应用无法训练。用户询问含义时解释即可，不额外提出与当前配置无关的问题。'},
                    {'role':'system', 'content':json.dumps({'revision':draft.revision,
                        'fields':[{ 'name':f.name, 'question':f.question, 'explanation':f.explanation} for f in fields],
                        'parameters':_model_values(draft)}, ensure_ascii=False)},
                    {'role':'user', 'content':text}]
                tools = [_tool(provider, fields)]
                if prediction:
                    from spectrumagent.prediction.service import model_requirements
                    from .llm import _egress_blocked
                    facts=model_requirements(service.database,draft)
                    # Keep the existing egress filter; a local feature name can
                    # itself contain a path. No raw rows or geometry are sent.
                    facts={k:v if not _egress_blocked(v) else '[local value withheld]' for k,v in facts.items()}
                    messages.insert(1,{'role':'system','content':json.dumps({'known_model_requirements':facts},ensure_ascii=False)})
                    messages.insert(1,{'role':'system','content':'当前为已保存模型的新数据预测。任务、类别、冻结处理链由可信模型固定，无需再次询问，不允许fit、寻优或划分。input_kind为服务端绑定事实，不得修改。只补mapping（CSV有序特征列、axis、values、input_level和transform_fingerprint）或头文件缺失的wavelength_unit。未知身份保持空，不要求y、样品或批次。mapping必须来自用户声明或展示的模型定义，不能假定新数据已处理。只形成待接受参数；接受不是执行授权。'})
                if extraction:
                    messages.insert(1,{'role':'system','content':'当前为光谱提取阶段。method 是本轮请求的方法；若原话希望更换方法，必须提议修改 method，不能忽略矛盾。source_ids 为程序绑定，不能猜或更换。坐标必须属于绑定来源。批次未知时必须询问是否按普通数据保存，不可替用户确认。保留标注分类标签对应 target_kind=classification；无明确物件分组对应 grouping_basis=unknown。固定协议常量不用追问。'})
                if csv_processing:
                    messages.insert(1,{'role':'system','content':'当前为指定CSV的无拟合预处理。order 保存有序算子；第i步参数名为 s{i}_{op}_{name}，从0计。只按用户原话补缺参数或提建议，不执行。crop.range 与 resample.target 单位均为nm，实际 source 轴由服务端读取，不向用户索要。SG delta_nm 须匹配当前实际波长间隔。requires_reprocess_confirmation 是服务端事实，不能修改；再次处理或未知历史须由用户明确确认，不能替用户确认。不支持的拟合步骤明确说明。'})
                if csv_modeling:
                    chain=('training_order 为仅训练侧拟合的有序 center/standard_scale/pca/msc，可为空；第i步参数 t{i}_{op}_{name} 从0计。PCA 分量数是 t{i}_pca_n_components，模型 PLS 潜变量是 n_components，不能混用。MSC epsilon 默认由既有模型提供，不逐项追问固定默认。仅拟合训练行，测试只 transform；不接受全表/测试 fit、缺状态补 fit 或 train_fold/CV。' if draft.field_version==2 else '无附加预处理。')
                    if draft.field_version==3:
                        chain='当前为CSV自动寻优：search_models 选择pls/svm/rf，search_components/search_C/search_trees 为相应参数候选列表，search_folds 为训练集内折数，search_preprocessing 是候选链列表，每链由 {op,params} 步骤组成，[] 表示不添加处理。无拟合候选仅支持snv/l2/savgol/absorbance/continuum/crop/resample，SG需要实际物理间距与窗口等参数。training_order 的center/standard_scale/pca/msc在每个训练折独立拟合，第i步拟合参数名 t{i}_{op}_{name} 从0计。选优不查看测试集，之后在完整训练集拟合最佳组合并做一次留出评价。不把拟合结果导出为全表CSV。'
                    messages.insert(1,{'role':'system','content':'当前为指定CSV的监督建模。仅支持明确分类/回归与pls/svm/rf。'+chain+('不支持预测。' if draft.field_version==3 else '不支持寻优或预测。')+'询问缺失的任务/模型/分组/划分及必要参数；不能猜实物或批次独立性。独立逐行声明须用户明确作出，不能绕过已知依赖；冻结 row_id 划分由服务端生成，不能提议或修改 frozen_split。只形成待接受更新，不授权、不训练。'})
                if control:
                    control.check_goal()
                if control and hasattr(machine.llm, 'chat_cancellable'):
                    result = machine.llm.chat_cancellable(messages, tools, control)
                else:
                    result = machine.llm.chat(messages, tools)
                if control:
                    control.check_goal()
                from .llm import check_reply
                check_reply(result)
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
                    if csv_modeling and any(c.field=='frozen_split' for c in changes):
                        fail('DRAFT_FIELD_READONLY','实际冻结划分只由可信服务形成，模型不能提交。')
                    document = service.update(draft.scope, draft.revision,
                        propose=Proposal(changes=changes, utterance=content))
                else:
                    # Model prose is explanation only, not a semantic verdict or a state transition.
                    yield 'clarify', {'question':result.content or present(document)['question'],
                        'draft':present(document), 'task_result':'needs_input',
                        'request_status':'finished', 'reply_status':'needs_input'}
                    return
            projection = present(document)
            clarify = document.status not in ('ready', 'cancelled')
            yield 'clarify' if clarify else 'done', {
                'question' if clarify else 'content':projection['question'], 'draft':projection,
                'pending_clarify':projection['pending_clarify'],
                'task_result':'cancelled' if document.status == 'cancelled' else 'needs_review' if document.status == 'ready' else 'needs_input',
                'request_status':'finished', 'reply_status':'needs_input' if clarify else 'replied'}
        except (ValidationError, ValueError, TypeError):
            yield 'error', {'code':'DRAFT_PROPOSAL_INVALID', 'detail':'字段提议不符合受控结构；原草稿保留，请说明要修改的字段。', 'category':'invalid'}
        except DataError as error:
            yield _error(error)
    return generate()


def _error(error):
    return 'error', {'code': error.code, 'detail': error.payload.detail,
                     'original_error': error.as_dict(),
                     'category': ('resource' if error.code == 'DRAFT_STORAGE_UNAVAILABLE' else
                                  'input_changed' if error.code in {'DRAFT_REVISION_STALE', 'DRAFT_NOT_ACTIVE',
                                                                    'DRAFT_SCOPE_MISMATCH', 'DRAFT_PROVIDER_UNKNOWN'}
                                  else 'invalid' if error.code.startswith('DRAFT_') else 'unclassified')}


def _model_values(draft):
    from .llm import _egress_blocked
    return {k: v.value if not _egress_blocked(v.value) else '[local value withheld]'
            for k,v in draft.parameters.items() if not (draft.provider_id=='csv.modeling' and k=='frozen_split')}
