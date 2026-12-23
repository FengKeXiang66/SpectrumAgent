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


def next_answer(machine, content):
    from .workflow_display import guidance
    lines = guidance(machine_facts(machine), content, local=True)
    note = ('\n'.join(lines) if lines else
            '可查看项目数据，选择图片、项目 CSV 或光谱文件建立方案，也可用已归档模型准备推理。')
    return _answer(machine, content, note, clarify=False)


def confirmation_route(machine, dialogue, content, flow=None, *, action=None):
    """Resolve once before streaming. Explicit requests retain the original receipt path."""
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
            from .ui_actions import dispatch
            return dispatch(machine, {'kind': 'experiment_resume'})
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
    if not getattr(machine.tools, 'work', False) and re.fullmatch(r'(?:请)?(?:查看|展示|显示|重新审阅|审阅)(?:当前)?推理方案', bare):
        return inference(machine, content, view_draft=True)
    if not getattr(machine.tools, 'work', False) and infer.QUERY.fullmatch(text):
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
