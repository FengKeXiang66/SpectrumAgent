"""Handle explicit local commands before the model sees the turn."""
import re
from spectrumagent.experiments import group_split, pairing, pairing_intake, study, wavelength_proposal
from spectrumagent.experiments.conversation import PATHS, CONFIRM, CANCEL
from spectrumagent.experiments import inference_dialogue as infer
from .experiment_flow import EXPERIMENT_LIST, RECENT_EXPERIMENT, RESUME_DRAFT, RETRAIN_CLARIFICATION, REVIEW_DRAFT, generate as experiment
from .inference_flow import generate as inference


EXPERIMENT_UUID = re.compile(r'(?<![0-9a-f])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![0-9a-f])', re.I)


def direct(machine, dialogue, content):
    text = content.strip()
    bare = text.strip(' 。！!')
    owner = machine.session_id
    if (wavelength_proposal.ADOPT.fullmatch(text)
            or wavelength_proposal.CROP.fullmatch(text) and dialogue.can_crop_wavelength(owner)):
        return experiment(machine,content,wavelength_action=True)
    if REVIEW_DRAFT.fullmatch(text):
        focus = dialogue.focus(owner)
        if (dialogue._read(owner) or {}).get('document') or focus and focus[0] == 'experiment':
            return experiment(machine, content)
        if bare == '查看当前实验方案':
            return experiment(machine, content, wavelength_action=True)
    if (wavelength_proposal.AUTO_STUDY.fullmatch(text) or study.SCORE_SHORTCUT.fullmatch(text) or study.ADOPT.fullmatch(text)
            or study.QUERY.fullmatch(text) or study.CONFIRM.fullmatch(text) or bare == '取消寻优'):
        return experiment(machine,content,study=True)
    if bare == pairing.TRAIN_COMMAND:
        return experiment(machine,content,paired_training='load')
    train_confirmation, infer_confirmation = CONFIRM.fullmatch(text), infer.CONFIRM.fullmatch(text)
    if (train_confirmation and infer_confirmation) or bare == '确认':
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
        if target[0] == 'inference':
            return inference(machine,content,confirmation=target)
        if target[0] == 'study':
            return experiment(machine,content,study=True)
        return experiment(machine,content,confirmation=target)
    if infer_confirmation or infer.QUERY.fullmatch(text) or infer.CANCEL.fullmatch(text) or infer.NEW.fullmatch(text) or infer.probe_requested(text):
        return inference(machine, content)
    if train_confirmation or CANCEL.fullmatch(text):
        return experiment(machine,content)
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
    if re.fullmatch(r'基于此数据寻优\s+[0-9a-f-]{36}',bare):
        return experiment(machine,content,study=True)
    if bare == '查询实验结果':
        return experiment(machine,content)
    if bare == '解释测试混淆情况' or re.fullmatch(r'解释实验 [0-9a-f-]{36} 的测试混淆情况',bare):
        return experiment(machine,content,explain=True)
    if re.fullmatch(r'(?:请|帮我)?(?:预处理用默认的?|发起寻优|开始寻优|进入预处理|配置预处理与训练)[。！! ]*', text):
        entry = workspace_training_entry(machine, dialogue, content)
        if entry is not None:
            return entry
    if RESUME_DRAFT.fullmatch(text):
        if ((dialogue._read(owner) or {}).get('document') or dialogue.focus(owner) or dialogue.selected(owner)
                or ((dialogue.inference.read(owner) or {}).get('document') or {}).get('model_id')):
            return experiment(machine, content)
        entry = workspace_training_entry(machine, dialogue, content, allow_project_labels=True)
        return entry if entry is not None else experiment(machine, content)
    if RECENT_EXPERIMENT.fullmatch(text) or EXPERIMENT_LIST.fullmatch(text):
        return experiment(machine, content)
    if RETRAIN_CLARIFICATION.fullmatch(text) and ((dialogue._read(owner) or {}).get('document') or dialogue.focus(owner)):
        return experiment(machine, content, retrain=True)
    return None


def workspace_training_entry(machine, dialogue, content, *, allow_project_labels=False):
    if PATHS.search(content) or EXPERIMENT_UUID.search(content):
        return None
    owner = machine.session_id
    intake = getattr(machine.tools, 'data_intake', None)
    state = intake.read(owner) if intake else None
    if (dialogue._read(owner) or {}).get('document') or dialogue.focus(owner) or dialogue.has_paired_inputs(owner):
        return None
    if state and state.get('stage') != 'cancelled' and state.get('imported_ids'):
        if not allow_project_labels:
            return intake.generate(machine, content, '统一训练', state)
        intake.refresh_annotations(state)
        if state['ready_ids']:
            return intake.generate(machine, content, '统一训练', state)
    if allow_project_labels and intake and any(
        row.get('workflow_status') in {'need_preprocess', 'ready'} for row in intake.catalog_rows()
    ):
        return intake.generate(machine, content, '统一训练', None)
    return None
