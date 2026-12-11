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


def routes_to_draft(machine, content, service, draft):
    """Explicitly bound replies remain usable for the old local operation APIs."""
    dialogue = getattr(machine.tools, 'experiment_dialogue', None)
    chat_import = getattr(dialogue, 'csv_import', None)
    if draft.provider_id == 'csv.primary_intake' and chat_import and chat_import.owns_draft(machine.session_id, draft.scope.draft_id):
        return False
    if re.match(r'\s*(?:草稿 |确认草稿更新(?: |$)|采用建议 .+ 草稿 |取消草稿 )', content):
        return True
    extraction = draft.provider_id.startswith('spectral.extraction.')
    if not extraction and draft.provider_id not in ('csv.primary_intake','csv.preprocessing','csv.modeling','model.prediction'):
        return True
    if dialogue:
        record = dialogue._read(machine.session_id) or {}
        inference = dialogue.inference.read(machine.session_id) or {}
        if ((record.get('document') or {}).get('csv_selection') or
                (inference.get('document') or {}).get('input', {}).get('kind') == 'csv'):
            return False
    from backend.database import connect_database
    with connect_database(service.database) as db:
        bound = db.execute('''SELECT json_extract(s.document_json,'$.standalone'), o.status
            FROM csv_user_operation u JOIN csv_intake_source s ON s.id=u.source_id
            LEFT JOIN business_operation_intent i ON i.execution_ref=u.reference
            LEFT JOIN business_operation o ON o.operation_id=i.operation_id
            WHERE u.draft_id=? AND u.project_id=? AND u.session_id=?''',
            (draft.scope.draft_id,draft.scope.project_id,draft.scope.session_id)).fetchone()
    if not bound:
        return True
    if bound[0]:
        return False
    if bound[1] in ('succeeded','failed'):
        # Keep explicit legacy status/retry queries read-only; an old terminal
        # receipt must not capture the next unrelated conversation.
        return bool(re.fullmatch(r'(?:请)?(?:再试一次|重试|(?:查询|查看)(?:原)?任务(?:状态)?)[。！!\s]*', content))
    return True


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
        text = content.strip()
        try:
            if extraction or csv_processing or csv_modeling or prediction:
                from backend.database import connect_database
                with connect_database(service.database) as db:
                    task=db.execute('''SELECT o.operation_id,o.status FROM csv_user_operation u
                        JOIN business_operation_intent i ON i.execution_ref=u.reference JOIN business_operation o ON o.operation_id=i.operation_id
                        WHERE u.draft_id=? AND i.project_id=? AND i.session_id=?''',
                        (draft.scope.draft_id,draft.scope.project_id,draft.scope.session_id)).fetchone()
                if task:
                    yield 'done',dict(content=('原提取任务状态：'+task[1]+'。请在提取卡片查询或核对原任务；本条消息不会重新提取。') if extraction else
                        ('原CSV任务状态：'+task[1]+'。请查询或核对原任务；本条消息不会重新计算或训练。'),step_count=0)
                    return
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
                    'draft':present(draft), 'task_result':'needs_input', 'request_status':'finished','reply_status':'needs_input'}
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
            yield 'error', {'code':error.code, 'detail':error.payload.detail,
                            'original_error':error.as_dict(),
                            'category': ('resource' if error.code == 'DRAFT_STORAGE_UNAVAILABLE' else
                                'input_changed' if error.code in {'DRAFT_REVISION_STALE','DRAFT_NOT_ACTIVE','DRAFT_SCOPE_MISMATCH','DRAFT_PROVIDER_UNKNOWN'}
                                else 'invalid' if error.code.startswith('DRAFT_') else 'unclassified')}
    return generate()


def _model_values(draft):
    from .llm import _egress_blocked
    return {k: v.value if not _egress_blocked(v.value) else '[local value withheld]'
            for k,v in draft.parameters.items() if not (draft.provider_id=='csv.modeling' and k=='frozen_split')}
