"""Native tool interpretation with an explicit, separate inference confirmation."""
import json
import re
from time import perf_counter_ns

from backend.database import connect_database
from spectrumagent.data import DataError
from spectrumagent.experiments.confirmation import UNBOUND
from spectrumagent.experiments.foreground_sources import probe_receipt
from spectrumagent.experiments.inference_dialogue import CONFIRM
from spectrumagent.experiments.inference_errors import failure_text
from .execution import RequestCancelled
from .workflow_rules import task_phase



INPUT_ACTIONS = {'inference_from_csv', 'inference_from_reserve', 'inference_from_files', 'inference_from_holdout'}


def wants_inputs(text):
    """Only open the input chooser. Never infer a model from a score or launch a job."""
    text = re.sub(r'[\s，,。!?？！]', '', text)
    if re.fullmatch(r'(?:我想|帮我|请|我要)?(?:用(?:刚才|刚训练好|刚训练完|刚训练|这个|该)的?模型)?'
                    r'(?:做|准备|开始|进行)?(?:预测新数据|预测|推理预测|推理|如何预测新数据|下一步怎么预测)', text):
        return True
    return bool(re.fullmatch(r'(?:我想|我要|请|帮我)?用刚(?:才)?训练(?:好|完)?的?[\u4e00-\u9fffA-Za-z]{0,10}模型'
                             r'(?:进行|做)?(?:预测|推理)(?:下一步怎么做)?(?:先告诉我|看看|查看)?'
                             r'(?:能用哪些数据|哪些数据可以用|有哪些可用数据|有哪些表)(?:不要启动|先不运行)?', text))


def prediction_question(content):
    # A verified local receipt answers the numerical question. Leave requests
    # for other actions, comparisons or advice to the normal tool loop.
    text = (content or '').strip()
    return (len(text) <= 120 and re.search(r'推理|预测', text) is not None
            and re.search(r'结果|几条|多少|各类|各个品种|准确率|精度|分布|均值|范围', text) is not None
            and not re.search(r'新数据|新模型|导入|提交|启动|开始|执行|删除|撤销|取消|停止|导出|下载|保存|打开|重新|重跑|改为|换用|采用|再用|然后|并且|对比|比较|调整|建议|原因|为什么|模型训练|训练集|测试集|留出|混淆|前景|阈值|投票|哪个文件|第.{1,4}张|查表|报告|编号', text))


def input_options(inventory):
    rows = json.loads(inventory['tables_json'])
    choices, rejected = [], []
    for row in rows:
        scope = row.get('prediction_scope')
        label = f"{row['spectrum_rows']:,} 行"
        if method := row.get('input_sampling'):
            label += ' · ' + method
        if scope == 'candidate':
            shared = row.get('shared_images')
            note = (f'{shared} 张原图与建模来源重合，仅供复核' if shared else
                    '来源编号与建模数据重合，仅供复核' if row.get('shared_source_ids') else
                    '曾用于建模或评价，仅供复核' if row.get('archived_roles') else '')
            choices.append(dict(id=row['table_id'], label=label, name=row['name'], note=note))
        else:
            reason = ('含留出数据或关联来源' if scope == 'reserved' else '来源未核实' if scope == 'unverified'
                      else '采样方式不符' if row.get('input_check') == '表格取谱方式或参数与训练时不一致。'
                      else '波长不匹配' if row.get('input_check') == '波长缺失或不匹配' else '输入条件不匹配或未核实')
            rejected.append(f"{row['name']} · {label} · {reason}")
    # Different acquisitions often have the same generated table name and size.
    from collections import Counter
    repeats = Counter((c['name'], c['label']) for c in choices)
    for c in choices:
        if repeats[c['name'], c['label']] > 1:
            c['label'] += ' · ' + c['id'][:8]
    spec = [inventory['model_name'],f"{inventory['model_bands']} 个波段"]
    if inventory.get('sampling_label'):
        spec.append(inventory['sampling_label'])
    card = dict(model_id=inventory['checked_model_id'], requirements=' · '.join(spec),
                choices=choices, rejected=rejected)
    if choices:
        answer = ('可选 ' + str(len(choices)) + ' 张表。选好后先核对方案。' if any(not item['note'] for item in choices)
                  else '现有可选表只适合复核。预测新批次，请提供按相同方式采样的新表。')
    else:
        answer = '项目里暂无可直接使用的表。请提供符合下方条件的新光谱表。'
    return card, answer


def review_message(view):
    card = view.get('presentation') or {}
    if card.get('ready') and card.get('csv_summary'):
        return card['todo']
    return '推理方案（修订 '+str(view['revision'])+'）：\n'+view['plan']+'\n\n'+view['question']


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
    elif result.get('result_verified') and result.get('prediction_summary'):
        text = '预测已完成。' + result['prediction_summary']
    elif result.get('result_verified'):
        text += (f"共 {result['file_count']} 个文件，得到 {result['predictions']} 条预测，"
                 f"排除 {result['excluded']} 条。")
        text += f"其中 {result['evaluated']} 条有匹配真值。" if result.get('evaluated') else '没有匹配真值，无法据此评价精度。'
    return text, outcome


def generate(machine, content, *, confirmation=None, ui_action=None, view_draft=False, expected_draft=UNBOUND, guide_model=None):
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
                probe_receipt(view['presentation']),0))
        yield from card_step(view,adjusted=kind=='inference_adjust')
        yield from finish(note+review_message(view),True)
    try:
        prior_document = (dialogue.read(owner) or {}).get('document',{})
        row = store.new_round(owner,content,[],'running')
        if guide_model:
            from .tools.experiments import project_tables
            control = getattr(machine, 'control', None)
            if control:
                control.begin('tool')
            yield 'progress', {'phase':'tool', 'tool':'experiments.tables_list'}
            inventory = project_tables(machine.tools.experiment_dialogue, owner, guide_model, control)
            card, answer = input_options(inventory)
            yield machine._step_event(store.add_step(row,'experiments.tables_list',{'model_id':guide_model},'ok',inventory,0))
            yield machine._step_event(store.add_step(row,'experiments.prediction_options',{},'ok',
                {'prediction_options_json':json.dumps(card,ensure_ascii=False)},0))
            yield from finish(answer,True)
            return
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
                probe_receipt(result),0))
            view = dialogue.view(owner,structured=True,previous_document=prior_document)
            view['presentation']['probe_id'] = result['probe_id']
            if result.get('holdout_notice'):
                view['presentation']['holdout_notice'] = result['holdout_notice']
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
