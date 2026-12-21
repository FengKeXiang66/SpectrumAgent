"""Handle explicit local commands before the model sees the turn."""
import re
from spectrumagent.experiments import group_split, pairing, pairing_intake, study, wavelength_proposal
from spectrumagent.experiments.conversation import PATHS, CONFIRM
from spectrumagent.experiments.confirmation import TextConfirmation
from spectrumagent.experiments import inference_dialogue as infer
from .experiment_flow import generate as experiment
from .inference_flow import generate as inference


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


def direct(machine, dialogue, content):
    text = content.strip()
    bare = text.strip(' 。！!')
    owner = machine.session_id
    if (wavelength_proposal.ADOPT.fullmatch(text)
            or wavelength_proposal.CROP.fullmatch(text) and dialogue.can_crop_wavelength(owner)):
        return experiment(machine,content,wavelength_action=True)
    if study.CONFIRM.fullmatch(text):
        return _confirm(machine, dialogue, content, 'study', dialogue.confirmation(owner, 'study'))
    if bare == pairing.TRAIN_COMMAND:
        return experiment(machine,content,paired_training='load')
    train_confirmation, infer_confirmation = CONFIRM.fullmatch(text), infer.CONFIRM.fullmatch(text)
    if (train_confirmation and infer_confirmation) or bare == '确认':
        if machine.store.pending_candidates(owner):
            from .state import _choose_card
            return _choose_card()
        pending = dialogue.confirmations(owner)
        if len(pending) > 1:
            labels = {'experiment': '训练', 'inference': '推理', 'study': '寻优'}
            kinds = [labels[flow] for flow, _, _ in pending]
            question = ('当前有' + '、'.join(kinds) + '方案待确认。请点击对应卡片的确认按钮，或明确回复'
                        + '或'.join(f'「确认{kind}」' for kind in kinds) + '。')
            return experiment(machine, content, confirmation_question=question)
        if bare == '确认':
            return None
        if not pending:
            return experiment(machine, content, confirmation_question='当前没有有效的待确认方案。请重新展示要执行的训练或推理方案。')
        target = pending[0]
        return _confirm(machine, dialogue, content, target[0], target, implicit=True)
    if infer_confirmation:
        return _confirm(machine, dialogue, content, 'inference', dialogue.confirmation(owner, 'inference'))
    if train_confirmation:
        return _confirm(machine, dialogue, content, 'experiment', dialogue.confirmation(owner, 'experiment'))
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
