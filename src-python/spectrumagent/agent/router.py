"""Handle explicit local commands before the model sees the turn."""
import re
from spectrumagent.experiments import group_split, pairing, pairing_intake, study, wavelength_proposal
from spectrumagent.experiments.conversation import PATHS, CONFIRM
from spectrumagent.experiments.confirmation import TextConfirmation
from spectrumagent.experiments import inference_dialogue as infer
from .experiment_flow import generate as experiment
from .inference_flow import generate as inference
from . import step_plan
from .session_facts import machine_facts


def confirmation_command(content):
    return any(pattern.fullmatch(content.strip()) for pattern in (CONFIRM, infer.CONFIRM, study.CONFIRM))


def _confirm(machine, dialogue, content, flow, target, *, implicit=False):
    # Capture before returning a lazy stream. An empty selection can only
    # look up a receipt which already existed when the user asked.
    receipt = dialogue.tasks.reviewed_task(machine.session_id) if flow == 'experiment' and target is None else None
    selection = TextConfirmation(target, machine.store.pending_candidates if implicit else None, receipt)
    return _confirmed_stream(machine, dialogue, content, flow, selection)


def _confirmed_stream(machine, dialogue, content, flow, selection):
    # The stream can start much later than direct(). Never resolve the text
    # against a replacement preview. Each domain also checks its token at claim.
    owner = machine.session_id
    if (dialogue.confirmation(owner, flow) != selection.target or
            selection.pending_candidates and (selection.pending_candidates(owner)
                                              or dialogue.confirmations(owner) != [selection.target])):
        from .state import _choose_card
        yield from _choose_card()
        return
    if flow == 'inference':
        yield from inference(machine, content, confirmation=selection)
    else:
        yield from experiment(machine, content, study=flow == 'study', confirmation=selection)


def _answer(machine, content, note, *, clarify=True):
    store = machine.store
    row = store.new_round(machine.session_id, content, [], 'running')
    store.save_answer(row['id'], note)
    store.round_status(row['id'], 'done')
    yield 'clarify' if clarify else 'done', {
        'question' if clarify else 'content': note, 'step_count': 0, 'request_status': 'finished',
        'reply_status': 'needs_input' if clarify else 'replied',
        'task_result': 'needs_input' if clarify else 'succeeded'}


def next_question(content):
    return re.fullmatch(r'(?:请问|请告诉我)?(?:现在|当前|我)?(?:下一步(?:我)?(?:应该|可以|能|该|要)?(?:做什么|干什么|怎么做|如何操作|怎么走|怎么办|是什么)?|有什么待办|还有哪些待办|我能做什么)[。？?！!]*',
                        content.strip())


def inquiry(content, machine=None):
    """Negative permission boundary and offline hint. Never issue an online call here."""
    from .authorization import clauses, annotation_intent
    from .observations import Inquiry, LIMIT
    text = (content or '').removeprefix('切换到普通对话：').strip()
    if not text or PATHS.search(text) or step_plan.MARKER.search(text):
        return None
    from .task_intent import hint
    if task := hint(text, machine):
        return task
    parts = [p.strip() for p in clauses(text.replace('并且', '，').replace('并', '，').replace('然后', '，'))
             if p.strip()]
    if len(parts) > 1:
        from .automatic_dialogue import STOP, SHORT, TASK_CONTROL, TASK
        from .annotation_dialogue import DECISION
        for index, part in enumerate(parts):
            if (part in SHORT or part in TASK and (TASK[part].startswith('retry_') or TASK[part] == 'resume')
                    or STOP.fullmatch(part) or TASK_CONTROL.fullmatch(part) or DECISION.fullmatch(part)
                    or part.startswith(('打开', '登记', '关闭', '重试', '重新核验', '使用参考轮次', '提交', '应用'))
                    or any(word in part for word in ('设为', '改为', '保存标注'))
                    or annotation_intent(part)[0]):
                if any(_read_hint(p, None) for n, p in enumerate(parts) if n != index):
                    return Inquiry('natural', 'task', blocked=LIMIT)
    return _read_hint(text, machine)


def _read_hint(text, machine):
    from .authorization import QUESTION
    from .observations import DOMAINS, Inquiry
    if next_question(text):
        return Inquiry('next_answer', 'session')
    if infer.QUERY.fullmatch(text.rstrip('？?')):
        if text.removeprefix('请').startswith('打开') and infer.QUERY.fullmatch(text):
            return None
        origin = 'inference_view_latest' if infer.QUERY.fullmatch(text) else 'natural'
        return Inquiry(origin, 'current' if '本次' in text else 'latest')
    # Reuse question and domain signals for short follow-ups. Leave interpretation
    # and tool selection to the main loop, including requests outside this guard.
    question = re.search(QUESTION, text) or '哪些' in text
    if question and ('待办' in text or '任务' in text and '确认' in text):
        return Inquiry('natural', 'session')
    if '进度' in text and sum(label in text for label in DOMAINS.values()) > 1:
        return Inquiry('task', 'task', generic=True)
    if question and infer.INTENT.search(text) and not infer.UUID.search(text) and (
            '进度' in text or '那次' in text or text.rstrip('。？！?!').endswith('了吗')):
        return Inquiry('natural', 'current' if '本次' in text or '这次' in text else 'latest')
    return _annotation_query(text, machine)


def _annotation_query(text, machine):
    """Restrict reads using the existing question/control vocabulary and the last receipt."""
    from .authorization import QUERY, QUESTION
    from .automatic_dialogue import TASK
    from .observations import AUTOMATIC, DOMAINS, PAGED, Inquiry, recent, CHANGED, PAGE_CHOICE

    plain = text.strip(' 。？！!?')
    if plain.startswith(('打开', '请打开', '关闭', '更换', '登记', '使用', '重新', '重试', '确认', '停止', '继续未尝试')):
        return None
    domains = [key for key, label in DOMAINS.items() if label in plain]
    domain = domains[0] if len(domains) == 1 else ''
    legacy = TASK.get(plain)
    question = bool(legacy in AUTOMATIC or re.search(QUESTION + '|' + QUERY, text)
                    or '哪些' in text or '进度' in text or '几张' in text)
    page = {'下一页': 1, '上一页': -1}.get(plain.removeprefix('查询'), 0)
    pick = bool(domain and plain in (DOMAINS[domain], DOMAINS[domain]+'那个', DOMAINS[domain]+'任务'))
    if not (question or pick or page):
        return None
    if pick and plain == DOMAINS[domain] and not machine:
        return None
    previous = recent(machine) if machine else {}
    if page:
        topic = previous.get('topic')
        if topic not in PAGED:
            if previous.get('expired') or '查询' in plain:
                return Inquiry('followup', 'task', blocked=CHANGED)
            return None
        state = machine.tools.service.annotation_dialogue.get(machine.session_id)
        if state and state.view and plain in ('下一页', '上一页'):
            return Inquiry('followup', topic, blocked=PAGE_CHOICE)
        params = dict(previous['arguments'])
        params.pop('topic', None)
        params['page'] = previous['page'] + page
        if params['page'] < 1 or params['page'] > previous['pages']:
            return Inquiry('followup', topic, blocked=f"该查询共 {previous['pages']} 页，请核对页码。")
        return Inquiry('followup', topic, params=params, previous=previous)
    if pick:
        if not previous and plain == DOMAINS[domain]:
            return None
        if not previous and '那个' in plain:
            return Inquiry('followup', 'task', blocked=CHANGED)
        return Inquiry('followup', 'task', domain, previous=previous, generic=True)
    if domain in ('training', 'study', 'inference'):
        if '进度' in plain or '处理到' in plain:
            return Inquiry('explicit', 'task', domain, generic=True)
        return None

    params = {}
    if match := re.search(r'第\s*(\d{1,6})\s*页', plain):
        params['page'] = int(match[1])
    if '轮次' in plain:
        return Inquiry('references.catalog', 'rounds', params=params)
    if ('参考' in plain or '实物编号' in plain and '缺' in plain or '独立测试区域' in plain
            or '未授权样本' in plain or previous.get('topic') == 'references' and '授权' in plain):
        if '方案' in plain or '设置' in plain:
            return None
        if '实物编号' in plain and '缺' in plain:
            params['show'] = 'missing'
        elif '授权' in plain:
            params['show'] = 'unauthorized' if '未' in plain or '没有' in plain else 'authorized'
        elif '独立测试' in plain:
            params['show'] = 'test'
        elif '排除' in plain:
            params['show'] = 'excluded'
        elif '提纯' in plain or '可用' in plain:
            params['show'] = 'eligible'
        if '批次' in plain:
            params['grouping'] = 'batch'
        if previous.get('topic') == 'references' and '参考' not in plain:
            for key in ('category', 'grouping'):
                if key in previous['arguments']:
                    params.setdefault(key, previous['arguments'][key])
            return Inquiry('followup', 'references', params=params, previous=previous)
        return Inquiry('references.catalog', 'references', params=params)
    if '失败' in plain and (legacy == 'errors' or domain or '图片' in plain or '哪些' in plain
                           or previous.get('query_domain') == 'annotation'):
        topic = 'errors'
    elif '检出' in plain or '检测到目标' in plain:
        topic = 'empty'
    elif '结果' in plain and (domain or previous.get('query_domain') == 'annotation'):
        topic = 'results'
    elif (legacy in AUTOMATIC or '进度' in plain or '处理到' in plain
          or '剩' in plain and ('张' in plain or '任务' in plain)
          or ('多少张' in plain or '几张' in plain) and '处理' in plain or domain and '完成' in plain):
        topic = 'progress'
    else:
        return None
    if domain:
        return Inquiry('automatic.task', topic, domain, params)
    if '任务' not in plain and (previous.get('query_domain') or previous.get('expired')):
        if previous.get('query_domain') != 'annotation':
            return Inquiry('followup', 'task', previous.get('query_domain', ''), previous=previous, generic=True)
        if topic == previous.get('topic') == 'errors' and '为什么' in plain:
            params.setdefault('page', previous['page'])
        return Inquiry('followup', topic, params=params, previous=previous)
    if topic == 'progress':
        return Inquiry('task', 'task', generic=True)
    if topic == 'errors' and '图片' not in plain:
        return Inquiry('task', topic, params=params, generic=True)
    return Inquiry('automatic.task', topic, params=params)


def confirmation_route(machine, dialogue, content, flow=None, *, action=None):
    """Resolve once before streaming. Explicit requests retain the original receipt path."""
    from .foreground_intent import pending_review
    if flow in (None,'inference') and pending_review(machine.tools):
        return _answer(machine,content,'前景采用尚未处理，未启动旧方案。请先取消采用或重新审阅推理方案。')
    from .workflow_rules import Evidence, decide, subjects
    from .workflow_display import choice_note, describe
    facts = machine_facts(machine)
    domain = 'training' if flow == 'experiment' else flow
    original = None
    if action:
        original = next((n.target for n in subjects(facts)
                         if n.target.kind == 'draft' and n.target.domain == domain
                         and (n.target.reference == action.get('study_preview_id') if flow == 'study' else
                              n.target.revision == action.get('revision') and
                              n.target.binding == (action.get('review_token'),))), None)
    decision = decide(facts, 'confirm', original, domain=domain)
    implicit = flow is None
    if not action and decision.phase == 'choose':
        return _answer(machine, content, choice_note(decision))
    t = original if action else decision.target
    if implicit:
        if not t or t.kind != 'draft' or t.domain not in ('training', 'inference', 'study'):
            return _answer(machine, content, describe(decision) if t else '请在原卡上选择方案并单独确认。')
        flow = 'experiment' if t.domain == 'training' else t.domain
    target = None
    if t and t.kind == 'draft':
        token = t.reference if flow == 'study' else t.binding[0]
        if token:
            target = (flow, t.revision, token)
    if action and flow != 'study':
        explicit = (flow, action.get('revision'), action.get('review_token'))
        if target != explicit:
            # A consumed card may still read its original receipt. The handler
            # compares both original fields. None forbids a new claim even
            # if the live review changes before the lazy stream starts.
            return (inference if flow == 'inference' else experiment)(
                machine, content, ui_action=action, confirmation=None)
    if action and flow == 'study' and (not target or action['study_preview_id'] != target[2]):
        return _answer(machine, content, '原寻优预览已失效，请重新查看当前方案。')
    if target:
        match = study.CONFIRM.fullmatch(content.strip())
        evidence = Evidence(t, independent_confirmation=True,
                            exploratory_confirmation=bool(action or match and match['exploratory']))
        request = step_plan.current_request(machine.session_id)
        gate = decide(facts, 'submit', t, evidence=evidence,
                      expected_plan=request.record if request else step_plan.UNBOUND)
        if gate.phase != 'eligible_for_claim':
            return _answer(machine, content, describe(gate))
    elif flow == 'study' and not action and decision.reason == 'TARGET_REQUIRED':
        return _answer(machine, content, '当前没有可确认的寻优预览。请先生成寻优方案并核对配置。')
    elif not action and decision.phase == 'needs_input':
        return _answer(machine, content, describe(decision))
    elif flow == 'study' or implicit or t and t.kind == 'approval':
        return _answer(machine, content, describe(decision))
    if action:
        return (inference if flow == 'inference' else experiment)(
            machine, content, ui_action=action, confirmation=target)
    return _confirm(machine, dialogue, content, flow, target, implicit=implicit)


def direct(machine, dialogue, content):
    text = content.strip()
    bare = text.strip(' 。！!')
    owner = machine.session_id
    if re.fullmatch(r'(?:请)?(?:继续|查看|返回|放弃|开始|核对)(?:本次)?(?:回归重建|回归回溯|历史回归方案)',bare):
        from backend.database import connect_database
        from .rebuild import link
        base = getattr(machine.tools,'base',machine.tools)
        plans = getattr(base,'regression_plans',None)
        if plans and not getattr(machine.tools,'work',False):
            with connect_database(plans.database) as db:
                source = link(db,owner)
            if source:
                note = ('请从当前会话的回归重建入口打开原任务，核对全部成员后选择继续或放弃。'
                        if source['status']=='draft' else '完整方案已建立，请打开回归方案卡核对划分和参数，再独立确认训练。')
                return _answer(machine,content,note,clarify=False)
        return _answer(machine,content,'请在全局会话进入项目结果，选择一条成功的工作台回归训练，再核对原方案。')
    if not getattr(machine.tools, 'work', False):
        if re.fullmatch(r'(?:请)?(?:恢复|返回|回到|切回)(?:原来?的?|之前的|当前)?训练(?:方案|草稿|方案草稿)(?:编辑)?', bare):
            # Only a real chat draft can be resumed locally. A saved workspace
            # without a draft needs the agent's workspace preparation tool.
            if getattr(machine, 'llm', None) is not None and not (dialogue._read(owner) or {}).get('document'):
                return None
            from .workflow import generate
            from .experiment_authorization import RESUME
            return generate(machine, content=content, edit_action=(RESUME, {}))
        if re.fullmatch(r'(?:请)?(?:查看|展示|显示|看看)(?:原来?的?|之前的|当前|历史)?训练(?:方案|草稿|方案草稿)', bare):
            return experiment(machine, content, view_training=True)
    if (wavelength_proposal.ADOPT.fullmatch(text)
            or wavelength_proposal.CROP.fullmatch(text) and dialogue.can_crop_wavelength(owner)):
        return experiment(machine,content,wavelength_action=True)
    if study.CONFIRM.fullmatch(text):
        return confirmation_route(machine, dialogue, content, 'study')
    if bare == pairing.TRAIN_COMMAND:
        return experiment(machine,content,paired_training='load')
    train_confirmation, infer_confirmation = CONFIRM.fullmatch(text), infer.CONFIRM.fullmatch(text)
    if (train_confirmation and infer_confirmation) or bare == '确认':
        if bare == '确认':
            from .workflow_display import choice_note
            from .workflow_rules import decide
            choice = decide(machine_facts(machine), 'confirm')
            note = '请在对应卡片上单独确认，或明确指定训练、寻优或推理方案。'
            return _answer(machine, content, choice_note(choice) if choice.phase in ('choose', 'blocked') else note)
        return confirmation_route(machine, dialogue, content)
    if infer_confirmation:
        return confirmation_route(machine, dialogue, content, 'inference')
    if not getattr(machine.tools,'work',False) and bare in infer.PROBE_ACTIONS | {'探查前景','前景探查'}:
        from .band_eligibility import previous
        probe_id = previous(machine.tools,'experiments.foreground_probe').get('probe_id')
        action = {'采用前景建议':'adopt','关闭前景筛选':'disable'}.get(bare,'probe')
        if action=='adopt' and not probe_id:
            return _answer(machine,content,'请先重新探查并核对建议，未改草稿。')
        draft = dialogue.inference.read(owner) or {}
        return inference(machine,content,ui_action=dict(kind='inference_probe',action=action,
            revision=draft.get('revision'),probe_id=probe_id if action=='adopt' else None))
    if not getattr(machine.tools, 'work', False) and re.fullmatch(r'(?:请)?(?:查看|展示|显示|重新审阅|审阅)(?:当前|更新后的?)?推理方案', bare):
        return inference(machine, content, view_draft=True)
    if (not getattr(machine.tools, 'work', False) and infer.QUERY.fullmatch(text)
            and text.removeprefix('请').startswith('打开')):
        return inference(machine, content, ui_action={'kind':'inference_view_latest'})
    if not getattr(machine.tools, 'work', False) and (infer.CANCEL.fullmatch(text) or bare == '取消推理草稿'):
        from .ui_actions import dispatch
        return dispatch(machine, {'kind': 'inference_cancel'})
    if train_confirmation:
        return confirmation_route(machine, dialogue, content, 'experiment')
    if not getattr(machine.tools, 'work', False) and bare in ('取消训练草稿', '取消训练方案', '取消寻优预览', '取消寻优'):
        from .ui_actions import dispatch
        return dispatch(machine, {'kind': 'study_cancel' if '寻优' in bare else 'experiment_cancel'})
    if pairing.PAGE.fullmatch(text) or pairing.REPLAY.match(text) or bare == pairing.PREPARE_REPLAY:
        return experiment(machine,content,pairing=True)
    if bare.startswith('配对预览') and PATHS.search(text):
        pairing_intake.save(dialogue.database,owner,{})
        return experiment(machine,content,pairing=True)
    semantic = PATHS.sub(' ',text)
    if (bare == '查看划分方案' or group_split.PAGE.fullmatch(semantic.strip()) or bare.startswith('调整划分')):
        draft = dialogue._read(owner)
        if draft and draft['active'] and draft['document'].get('workspace_selection'):
            return None
    if (group_split.BASELINE.fullmatch(bare) or group_split.PAGE.fullmatch(semantic.strip())
            or bare in {group_split.CONFIRM,'查看划分方案','按实物划分','按批次划分','自动选择测试组'}
            or group_split.INDIVIDUAL.fullmatch(bare) or group_split.HOLD.fullmatch(bare)
            or re.fullmatch(r'(?:提供分组表|调整划分[，, ].+)', semantic.strip())):
        return experiment(machine,content,group_split=True)
    if (bare in {pairing.APPROVE,pairing.EDIT,'配对预览'}
            or len(bare) > 2 and (pairing.ACCEPT.fullmatch(bare) or pairing.DISMISS.fullmatch(bare))):
        action = pairing_intake.route(dialogue,owner,content)
        if action:
            return experiment(machine,content,pairing_intake_action=action)
    return None
