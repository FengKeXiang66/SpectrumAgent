"""Native tool interpretation with an explicit, separate inference confirmation."""
import json
from time import perf_counter_ns

from backend.database import connect_database
from spectrumagent.data import DataError
from spectrumagent.experiments.confirmation import UNBOUND
from spectrumagent.experiments.inference_dialogue import CONFIRM
from spectrumagent.experiments.inference_errors import failure_text
from .execution import RequestCancelled
from .workflow_rules import task_phase



INPUT_ACTIONS = {'inference_from_csv', 'inference_from_reserve', 'inference_from_files', 'inference_from_holdout'}


def task_answer(result):
    status = task_phase(result['status'], result.get('cancel_requested'))
    prefix = '已找到原推理任务，未重复提交。' if result.get('recovered') else ''
    if status == 'cancel_requested':
        return prefix + '已请求取消，等待后台任务在数据批次边界停止。', 'working'
    if status in ('queued', 'running', 'registered'):
        return prefix + '推理任务已受理，最新进度和结果见任务卡。可说“停止这次推理”。停止回复不会取消推理。', 'working'
    if status in ('needs_reconciliation', 'completed'):
        return prefix + '推理结果尚待核对，请在原任务卡查看执行记录。', 'needs_input'
    if status == 'succeeded':
        if result.get('error'):
            return prefix + '原任务已完成，结果文件需核对。请查看任务卡。', 'needs_input'
        return prefix + '推理已完成，请在任务卡查看结果。', 'succeeded'
    if status == 'cancelled':
        return prefix + failure_text('INFERENCE_CANCELLED'), 'cancelled'
    note = (failure_text('INFERENCE_INTERRUPTED') if status == 'interrupted'
            else '推理失败。' + failure_text(result.get('error')))
    return prefix + note + '重试需重新审阅方案并单独确认。', 'failed'


def observation_answer(result):
    """A successful observation is not a successful run."""
    target = result['target']
    notices = {
        'absent': ('当前没有可核实的本次推理任务。' if result['query'] == 'current' else
                   '本会话没有可核实的已提交推理。可从归档模型准备推理方案。'),
        'unsubmitted': ('当前推理草稿尚未提交，没有本次进度。可查看推理方案，或查询上次推理。'
                        if result['query'] == 'current' else '本会话只有未提交的推理草稿，尚无可核实的推理结果。'),
        'unverified': '无法核实原任务的归属或状态，请在本会话的原任务卡核对。',
        'changed': '查询期间推理目标已变化，请核对原任务卡后再查。',
        'ambiguous': '无法确定最近一次提交。请先在原任务卡核对要查看的推理。',
    }
    if target in notices:
        return notices[target], 'needs_input'
    status = result['status']
    if status == 'succeeded' and result.get('result_verified') is not True:
        return '推理任务记录显示成功，但结果文件未通过核验。请核对原任务卡和归档。', 'needs_input'
    text, outcome = task_answer(result)
    if status == 'queued':
        text = '推理任务正在排队，请等待启动。'
    elif status == 'running':
        phase = {'checking': '核对输入', 'preparing': '准备数据', 'predicting': '执行预测',
                 'reporting': '整理报告'}.get(result.get('phase'), '执行')
        text = f'推理任务正在{phase}，可在任务卡跟踪进度。'
    if outcome == 'working':
        field = 'checked_files' if result.get('phase') == 'checking' else 'completed_files'
        if field in result:
            label = '已核对' if field == 'checked_files' else '已完成'
            text += f"{label} {result[field]}/{result['total_files']} 个文件。"
        if 'completed_rows' in result and result.get('phase') == 'predicting':
            text += f"当前文件已处理 {result['completed_rows']}/{result['total_rows']} 行。"
    elif result.get('result_verified'):
        text += (f"共 {result['file_count']} 个文件，得到 {result['predictions']} 条预测，"
                 f"排除 {result['excluded']} 条。")
        text += f"其中 {result['evaluated']} 条有匹配真值。" if result.get('evaluated') else '没有匹配真值，无法据此评价精度。'
    return text, outcome


def generate(machine, content, *, confirmation=None, ui_action=None, view_draft=False, expected_draft=UNBOUND):
    from .state import State
    dialogue = machine.tools.experiment_dialogue.inference
    store, owner, row = machine.store, machine.session_id, None
    kind = ui_action['kind'] if ui_action else None
    probe_action = ui_action['action'] if kind == 'inference_probe' else None
    revision = ui_action.get('revision') if ui_action else None
    def finish(text, clarify=False, outcome='needs_input'):
        store.save_answer(row['id'],text);store.round_status(row['id'],'done')
        yield 'clarify' if clarify else 'done', {'question' if clarify else 'content':text,'task_result':outcome,
              'step_count':len(store.steps(owner,row['id'])),'request_status':'finished','reply_status':'needs_input' if clarify else 'replied'}
    def card_step(view, *, adjusted=False):
        if card := view.get('presentation'):
            summary = {'inference_card_json':json.dumps(card,ensure_ascii=False,separators=(',',':'))}
            if adjusted:
                summary['adjustment_saved'] = True
            yield machine._step_event(store.add_step(row,'experiments.inference_presentation',{},'ok',summary,0))

    def present(note=''):
        control = getattr(machine,'control',None)
        if control is not None:
            control.begin('tool')
        yield 'progress', {'phase':'tool', 'tool':'experiments.inference_inspect'}
        view = dialogue.presented(owner,row['turn_id'],check=control.check if control else None,
                                  previous_document=prior_document)
        if view.get('probe'):
            yield machine._step_event(store.add_step(row,'experiments.foreground_probe',{},'ok',
                {'foreground_probe':True,'probe_id':view['presentation']['probe_id']},0))
        yield from card_step(view,adjusted=kind=='inference_adjust')
        yield from finish(note+'推理方案（修订 '+str(view['revision'])+'）：\n'+view['plan']+'\n\n'+view['question'],True)
    try:
        prior_document = (dialogue.read(owner) or {}).get('document',{})
        row = store.new_round(owner,content,[],'running')
        if view_draft:
            yield from present()
            return
        if kind == 'inference_cancel':
            if dialogue.cancel_draft(owner, expected=expected_draft):
                yield machine._step_event(store.add_step(row, 'experiments.inference_draft_cancelled', {}, 'ok', {}, 0))
                yield from finish('已退出未提交的推理草稿。', outcome='cancelled')
            else:
                yield from finish('当前没有待取消的推理草稿。')
            return
        if kind in INPUT_ACTIONS:
            control = getattr(machine, 'control', None)
            if control:
                control.begin('tool')
            check = control.check if control else None
            note = ''
            if kind == 'inference_from_csv':
                dialogue.prepare_csv(owner, ui_action['table_id'], ui_action.get('model_id'), check=check)
            elif kind == 'inference_from_files':
                dialogue.prepare_files(owner, ui_action['model_id'], ui_action['paths'], check=check)
            elif kind == 'inference_from_holdout':
                dialogue.prepare_holdout(owner, ui_action['model_id'], check=check, new_plan=True)
            else:
                count = dialogue.prepare_reserved(owner, ui_action['experiment_id'], check=check)
                note = f'已绑定本模型预留的 {count} 张仅推理原图，不读取标注。\n'
            yield from present(note)
            return
        if kind == 'inference_adjust':
            try:
                payload = {key: value for key, value in ui_action.items() if key != 'kind'}
                probe_id = payload.pop('probe_id',None)
                dialogue.apply_inline(owner,payload,probe_id=probe_id)
            except DataError as error:
                from spectrumagent.data.validation import parameter_answer
                detail = parameter_answer(error) if error.code=='TOOL_ARGS_INVALID' else error.payload.detail
                view = dialogue.view(owner,structured=True,previous_document=prior_document)
                if card := view.get('presentation'):
                    card.update(todo='修改未应用。'+detail)
                    yield from card_step(view)
                yield from finish(detail,True)
                return
            yield from present()
            return
        if probe_action == 'probe':
            result = dialogue.probe(owner, revision=revision,
                                    check=machine.control.check if getattr(machine, 'control', None) else None)
            yield machine._step_event(store.add_step(row,'experiments.foreground_probe',{},'ok',
                {'foreground_probe':True,'probe_id':result['probe_id']},0))
            view = dialogue.view(owner,structured=True,previous_document=prior_document)
            view['presentation']['probe_id'] = result['probe_id']
            view['presentation']['todo'] = '请审阅新探查的建议。可采用建议、微调或关闭前景筛选。'
            yield from card_step(view)
            yield from finish(dialogue.probe_text(result),True)
            return
        if probe_action in {'adopt', 'disable'}:
            if revision is None:
                yield from finish('操作缺少原草稿修订，请重新核对推理方案。',True)
                return
            dialogue.apply_probe(owner, probe_action == 'adopt', revision=revision,probe_id=ui_action.get('probe_id'))
            yield from present()
            return
        if kind == 'inference_confirm' or not ui_action and CONFIRM.fullmatch(content.strip()):
            started = perf_counter_ns()
            try:
                if kind == 'inference_confirm':
                    result = dialogue.confirm_action(owner, row['turn_id'], confirmation=confirmation, revision=revision,
                                                     review_token=ui_action.get('review_token'))
                else:
                    result = dialogue.confirm(owner, content, row['turn_id'], confirmation=confirmation)
            except Exception as error:
                if isinstance(error, DataError) and error.code in {'INFERENCE_CONFIRMATION_REQUIRED', 'CONFIRMATION_AMBIGUOUS'}:
                    yield from finish(error.payload.detail,True)
                    return
                # A storage or thread-start error may follow a committed claim.
                from spectrumagent.experiments.session_state import inference_receipt
                with connect_database(dialogue.database) as db:
                    result = inference_receipt(db, owner, request=getattr(machine, 'request_id', None), turn=row['turn_id'])
                if not result:
                    raise
            step = store.add_step(row,'experiments.inference_run',{},'ok',result,(perf_counter_ns()-started)//1_000_000)
            yield machine._step_event(step)
            answer, outcome = task_answer(result)
            yield from finish(answer, outcome=outcome)
            return
        if kind == 'inference_view_latest':
            _, model_id, run_id = dialogue.run_target(owner, 'open')
            if run_id:
                state = dialogue.focus_run(owner, model_id, run_id, view_latest=True)
                step = store.add_step(row,'experiments.inference_status',{},'ok',
                    {'inference_run_id':run_id,'model_id':model_id,'status':state['status']},0)
                yield machine._step_event(step)
                answer, outcome = task_answer(state)
                yield from finish(answer, outcome=outcome)
                return
            yield from finish('当前会话尚无已提交的推理，可从归档模型的推理记录中查看。')
            return
        if kind == 'inference_restart':
            try:
                staged = dialogue.restart(owner, revision, ui_action.get('token'), require_current_token=True)
            except DataError as error:
                yield from finish(error.payload.detail, True)
                return
            prior_document = {}
            note = '已新建草稿。请补充暂存请求的输入选择和参数后继续。\n' if staged else ''
            yield from present(note)
            return
        raise DataError('INVALID_REQUEST', '无法识别该推理快捷操作。')
    except (GeneratorExit,RequestCancelled):
        if row:store.cancel_running(row['id'])
        raise
    except Exception as error:
        if row:store.cancel_running(row['id'])
        code = error.code if isinstance(error,DataError) else 'INFERENCE_DIALOGUE_FAILED'
        detail = dialogue.redact(owner,error.payload.detail) if isinstance(error,DataError) else '推理对话处理失败，请核对草稿后继续。'
        yield 'error',{'code':code,'detail':detail,'task_result':'needs_input' if code in {'EXPERIMENT_BUSY','INFERENCE_DRAFT_CONFLICT','INFERENCE_CONFIRMATION_REQUIRED'} else 'failed'}
    finally:
        machine.state = State.IDLE
