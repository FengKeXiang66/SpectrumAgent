from datetime import datetime, timezone
import ast
import json
from threading import Lock, Thread, Timer
from time import monotonic
from uuid import uuid4

from pydantic import ValidationError

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.agent import llm
from spectrumagent.agent.execution import RequestCancelled, RequestControl
from spectrumagent.agent.llm import OpenAICompatibleClient, LLMError, _egress_blocked
from spectrumagent.data import DataError
from spectrumagent.storage import guard
from . import sandbox, snapshot, privacy, holdout, report
from .schemas import Finish, Script
from .report import InvalidReport, publish
from .store import Store


STEP_TIMEOUT = 300
LLM_TIMEOUT = 300
LLM_RETRY_DELAYS = (2.0, 5.0)
RUN_TIMEOUT = 30 * 60

PROMPT = """你负责光谱开发集探索。每轮只调用一个工具。每步都是离线单进程，限时 300 秒，总预算 30 分钟。
前 1–2 步内完成数据探查与统一记录函数，尽早进入模型对比实验，不要消耗过多步数搭建辅助脚本。
用 import numpy as np 和 data = np.load(DEV_NPZ) 读取 X、y、group_id、fold_id、wavelengths_nm、row_id。
仅用 X 作特征，y 为编码类别或回归目标。严格按固定 fold_id 留一折验证，预处理、缩放、特征选择、
降维和模型都只能在训练折拟合。不得重划或在全表拟合。遇错请查看反馈修正。只打印简短汇总和小型混淆矩阵。
输入只读，只有 WORK_DIR 指向的 work 子目录可写且跨步共享。每步保存实测结果到 work/results.json，
可复用中间特征，注明折号与参数，禁止跨折复用拟合结果。不要输出原始行或路径。
若画像含 baseline，优先参考草稿的预处理和模型建立基线。取谱与波长筛选已体现在 X 中，不要重复执行。
基线配置仅含安全字段，不能精确复现时注明差异。逐步尝试波段、屏蔽区间、预处理与模型，每步只比较一两类或小网格。
跨模型家族比较，按任务选择 PLS-DA、LDA、线性模型、核方法、树模型或相应回归方法等。支持 n_jobs 的模型设为 1。
超过 20000 行时，粗筛阶段包括基线在内的所有模型均须在每个训练折内先分层抽样 1–3 万行（不超过该折训练行数），
分类按类别、回归按训练折目标分位数分层，固定种子并让各方案共用抽样。验证折始终全量评估。
仅对排名前 2–3 个方案用全量训练折复核。报告区分抽样粗筛与全量复核，未完成复核时明确说明。
分类比较 Macro-F1、准确率、平衡准确率及混淆情况，回归比较 RMSE、R²、MAE。追求稳健的验证表现并检查训练差距。
完成后必须用 Python 基于真实计算结果生成美观、适合汇报的 UTF-8 单文件 HTML，写入 REPORT_HTML，即 work/report.html。
仅用内联 CSS、纯 SVG 或内嵌 Base64 PNG。禁止脚本、外链、CDN 和外部字体。
先用简短中文说明结论，再展示推荐方案卡。标题用「首选：收缩 LDA（SG 二阶导 + SNV）」这样的中文名，禁止用下划线变量名。
每卡分行写明波段范围与屏蔽区间、按顺序排列的预处理步骤和参数中文含义、模型与超参、实际 n_splits 折验证成绩
（均值 ± 标准差）和相对同口径基线的变化。缺少可比基线时说明原因，不编造差值。复现参数直接写在卡内，不单列章节或原始 JSON。
依据画像 builtin_capabilities.preprocessing 和 models 及其支持的参数核对每一步与模型，卡底只标「软件可直接配置复现」
或「含软件暂未内置的扩展算法：xxx」，逐项列出扩展。不要写未知或未确认，也不能仅凭模型家族相近就宣称可复现。
主表保留 8–10 个代表方案（不足则全部），含已实测的原草稿基线，兼顾不同模型家族。分类按 Macro-F1 降序，
回归按 RMSE 升序。列出预处理、波段与屏蔽、模型超参、各项 CV 均值 ± 标准差和训练折对比，标明粗筛或全量复核。
若有更多实验，把完整明细放入默认折叠的 <details>，用 <summary> 标题「展开全部实验明细（共 N 个方案）」，N 用实际数量。
用 1–2 张实测图展示关键差异。混淆矩阵 SVG 限宽 400px，容器 max-width:400px; margin:0 auto，禁止 width="100%"，
可与指标图或分折明细并排。横向指标柱状图按实测范围设置横轴，最低值下方适当留白，标清刻度、数值和非零起点。
简述 fold_warning、分组与过拟合风险。没有实测 CV 时如实说明失败原因，禁止伪造数据。
写完调用 finish，summary 给出 3–6 句中文结论，highlights 最多 5 条，有真实有效 CV 才能声明 verified=true。
中文作答，补充目标不能改变上述约束。"""


def tool(name, model, description):
    schema = model.model_json_schema()
    if model is Finish:
        # The static prompt specifies the fixed path. Never advertise a host location.
        schema['properties']['html_path'].pop('default', None)
    for field in schema['properties'].values():
        field.pop('title', None)
    schema.pop('title', None)
    return dict(type='function', function=dict(name=name, description=description, parameters=schema))


TOOLS = [tool('run_python', Script, '执行一次独立的开发集分析脚本'),
         tool('finish', Finish, '提交报告摘要与是否获得有效交叉验证结果')]


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def replay_arguments(script):
    purpose = script.purpose
    if _egress_blocked(purpose) or privacy.dense(purpose) or privacy.HEADER.search(purpose):
        purpose = '开发集分析'
    args = dict(purpose=purpose)
    if privacy.safe_code(script.code):
        args['code'] = script.code
    return encode(args)


def executable_script(arguments):
    try:
        script = Script.model_validate_json(arguments)
    except ValidationError as error:
        if any(issue['loc'] == ('code',) and issue['type'] == 'string_too_short'
               for issue in error.errors()):
            return None
        raise
    try:
        body = ast.parse(script.code).body
    except (ValueError, SyntaxError, RecursionError):
        # Preserve ordinary Python syntax diagnostics from the sandbox.
        return script
    if all(isinstance(stmt, ast.Pass) or
           (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant))
           for stmt in body):
        return None
    return script


def _retryable_llm_error(error):
    if error.code == 'LLM_TRANSPORT':
        return True
    if error.code == 'LLM_HTTP':
        detail = str(error.payload.detail or '')
        return 'HTTP 429' in detail or 'HTTP 5' in detail
    return False


def _chat_with_retry(client, messages, tools, control, replay_scope, deadline):
    for attempt in range(len(LLM_RETRY_DELAYS) + 1):
        control.check()
        try:
            return client.chat_cancellable(messages, tools, control, replay_scope=replay_scope)
        except LLMError as error:
            if attempt >= len(LLM_RETRY_DELAYS) or not _retryable_llm_error(error):
                raise
            delay = LLM_RETRY_DELAYS[attempt]
            if monotonic() + delay >= deadline:
                raise
            control.cancelled.wait(delay)
            control.check()


def _llm_error_message(error):
    detail = str(error.payload.detail or '').strip()
    if detail and detail not in {error.code, 'blocked'}:
        return f'{detail}（{error.code}）'
    fallback = {
        'LLM_TRANSPORT': '无法连接模型服务或连接中断，请检查网络后重试',
        'LLM_EGRESS_DISABLED': '未开启模型外发权限，请核对模型设置',
        'LLM_NOT_CONFIGURED': '模型未配置完整，请核对模型设置',
        'EGRESS_BLOCKED': '模型请求触发外发安全拦截',
    }.get(error.code, '模型请求未完成，请核对模型设置与外发权限')
    return f'{fallback}（{error.code}）'


def ready_to_finish(state, path):
    # Check the same static output contract as publish, without writing anything.
    try:
        report.render(state, path, 'work/report.html')
    except InvalidReport:
        return False
    return not state.get('evaluate_holdout') or holdout.read_script(path) is not None


def explore(state, store, path, client, control, deadline):
    goal = state['user_note']
    for code, label in sorted(state.get('local_label_map', {}).items(), key=lambda pair: -len(pair[1])):
        if label and not label.isdecimal():
            goal = goal.replace(label, f'类别{code}')
    prompt = PROMPT + (holdout.PROMPT if state.get('evaluate_holdout') else '')
    messages = [dict(role='system', content=prompt), dict(role='user', content=encode({
        'profile':state['profile'], 'goal':goal, 'budget':state['max_steps']}))]
    scope = llm._ExplorationReplay()
    empty_attempts = 0
    budget = state['max_steps']
    extra = '，同步准备并用开发折验证 work/evaluate.py' if state.get('evaluate_holdout') else ''
    # The configured budget includes the last experiment. At most two additional
    # script turns can produce the deliverables, followed by a single finish turn.
    for step in range(1, budget + 4):
        control.check()
        final = step == budget + 3 or (step >= budget and ready_to_finish(state, path))
        state['step_index'] = step
        state['phase'] = 'finish' if final else 'wrap_up' if step > budget else 'explore'
        store.save(state)
        if budget >= 6 and step == budget - 3:
            messages.append(dict(role='user', content='剩余步数不多，请停止新增粗筛，立刻转入 Top 2–3 全量复核，并准备生成 REPORT_HTML'+extra+'。'))
        if step == budget - 1:
            messages.append(dict(role='user', content='还剩两步。请根据已有实测结果生成 REPORT_HTML'+extra+'。'))
        if final:
            messages.append(dict(role='user', content='最后一步，仅调用 finish。没有有效实测结果时请说明原因并标记 verified=false。'))
        elif step > budget:
            messages.append(dict(role='user', content=f'收尾宽限第 {step-budget}/2 步。仅用 run_python 读取系统指令中指定的实测结果记录，立即生成 REPORT_HTML'+extra+'。禁止新增实验。'))
        elif step == budget:
            messages.append(dict(role='user', content='最后一个常规步骤。请完成复核并生成 REPORT_HTML'+extra+'，不再新增粗筛。'))
        tools = TOOLS[1:] if final else TOOLS[:1] if step > budget else TOOLS
        reply = _chat_with_retry(client, messages, tools, control, scope, deadline)
        control.check()
        if len(reply.tool_calls) != 1:
            if final:
                break
            messages.append(dict(role='user', content='本轮未执行。请只调用一个工具。'))
            continue
        call = reply.tool_calls[0]
        args = '{}'
        try:
            if call.name == 'finish' and (final or step <= budget):
                finish = Finish.model_validate_json(call.arguments_json)
                if finish.verified and not any(log['exit_code'] == 0 for log in state['steps']):
                    raise ValueError('尚无成功脚本。')
                try:
                    publish(store, state, path, finish.html_path)
                except InvalidReport as error:
                    if not final:
                        raise
                    state['error'] = str(error)
                state['finish_summary'] = finish.model_dump(exclude={'html_path'})
                return True
            if call.name != 'run_python' or final:
                raise ValueError('请使用当前可用工具。')
            script = executable_script(call.arguments_json)
            if script is None:
                empty_attempts += 1
                if empty_attempts >= 3:
                    reason = '模型连续三次提交空脚本，已停止探索，未执行这些脚本。'
                    salvage(state, store, path, reason)
                    if not state['has_html']:
                        state['error'] = reason
                    return
                messages.append(dict(role='user', content='本步未执行。脚本只有注释、空白或占位语句。请提交真实可执行的 Python 代码，计算并输出实测结果。'))
                continue
            empty_attempts = 0
            args = replay_arguments(script)
            log = dict(step_index=step, purpose=script.purpose, code=script.code,
                       stdout='', stderr='', exit_code=None, duration_ms=0)
            state['steps'].append(log)
            store.save(state)
            started = monotonic()
            try:
                result = sandbox.run(path, script.code, control, min(STEP_TIMEOUT, max(0, deadline-started)))
            except RequestCancelled:
                log.update(duration_ms=round((monotonic()-started)*1000), stderr='已停止执行。')
                raise
            log.update(result)
            store.save(state)
            feedback = encode(result)
        except InvalidReport as error:
            feedback = str(error) + ' 请修正后再调用 finish。'
        except ValidationError as error:
            feedback = '参数不符合工具结构，请修正：' + ', '.join(
                '.'.join(map(str, issue['loc'])) for issue in error.errors()[:6])
        except ValueError:
            feedback = '请先运行脚本，生成报告后再调用 finish。没有实测结果请标记 verified=false。'
        if final:
            break
        assistant = dict(role='assistant', content=None, tool_calls=[dict(id=call.id, type='function',
                         function=dict(name=call.name, arguments=args))])
        if reply.reasoning_content:
            assistant['reasoning_content'] = reply.reasoning_content
        messages.extend([assistant, dict(role='tool', tool_call_id=call.id,
                         content=feedback)])
    salvage(state, store, path, '已到步数上限，未收到有效的报告摘要。')


def salvage(state, store, path, reason):
    if not state['has_html']:
        try:
            publish(store, state, path, 'work/report.html')
        except InvalidReport as error:
            state['error'] = str(error)
    state['finish_summary'] = dict(summary=reason, highlights=[], verified=False)


class Explorer:
    def __init__(self, dialogue, csv):
        self.dialogue, self.csv = dialogue, csv
        self.lock = Lock()
        self.active = self.control = None
        self.client = OpenAICompatibleClient

    def start(self, source):
        if (_egress_blocked(source.user_note) or privacy.dense(source.user_note)
                or privacy.HEADER.search(source.user_note)):
            raise DataError('EGRESS_BLOCKED', '请移除补充目标中的路径、凭据或原始数据。')
        frozen = None
        if source.evaluate_holdout:
            frozen = snapshot.draft_record(self.dialogue, str(source.session_id))
            if not holdout.eligible(frozen) or source.draft_revision not in (None, frozen['revision']):
                raise DataError('EXPLORATION_HOLDOUT_REQUIRED', '请从当前已有留出测试集的训练草稿开启盲测。')
        settings = llm.read_settings(self.dialogue.database)
        if not settings.egress_enabled or not settings.base_url or not settings.model:
            raise DataError('LLM_NOT_CONFIGURED', '请先配置模型并确认已允许外发。')
        with connect_database(self.dialogue.database) as db:
            project = projects.require_project(db, projects.current(db))
            if source.session_id:
                projects.require(db, 'session', str(source.session_id))
        with self.lock, projects.bind(project):
            if source.table_id:
                self.csv.record(str(source.table_id))
            if self.active:
                raise DataError('EXPLORATION_BUSY', '已有探索正在运行，请先等待或停止。')
            store = Store(self.csv)
            identifier = str(uuid4())
            state = dict(run_id=identifier, status='queued', source='table' if source.table_id else 'draft',
                         created_at=datetime.now(timezone.utc).isoformat(), step_index=0,
                         **source.model_dump(mode='json'), steps=[], profile=None, has_html=False, finish_summary=None, error=None)
            if frozen:
                state['draft_revision'] = frozen['revision']
            guard.mkdir(store.directory(identifier) / 'sandbox', parents=True)
            store.save(state)
            self.active, self.control = identifier, RequestControl(identifier)
            try:
                Thread(target=projects.worker(self._work), args=(state, store, source, self.control, frozen), daemon=True).start()
            except RuntimeError:
                self.active = self.control = None
                raise
            return dict(run_id=identifier, status='queued')

    def _work(self, state, store, source, control, frozen):
        deadline = monotonic() + RUN_TIMEOUT
        timer = Timer(RUN_TIMEOUT, control.cancel)
        timer.daemon = True
        timer.start()
        try:
            state['status'] = 'running'
            store.save(state)
            path = store.directory(state['run_id']) / 'sandbox' / 'dev.npz'
            state['local_label_map'] = {}
            state['profile'] = snapshot.build(self.dialogue, source, path, state['run_id'], control.check,
                                              state['local_label_map'], record=frozen)
            store.save(state)
            control.check()
            state['profile']['packages'] = sandbox.packages(control)
            client = self.client(self.dialogue.database, session_id=state['session_id'], default_timeout=LLM_TIMEOUT)
            finished, bundle = False, None
            with sandbox.prepare(path, control) as work:
                try:
                    finished = explore(state, store, work, client, control, deadline)
                    control.check()
                    if finished and frozen and state['has_html'] and state['finish_summary']['verified']:
                        bundle = holdout.freeze(work, control.check)
                except RequestCancelled:
                    if monotonic() < deadline:
                        raise
                    salvage(state, store, work, '已达到 30 分钟上限，未能完成验证。')
            # No model loop, message history or writable exploration directory survives this boundary.
            del client
            if frozen and state['has_html']:
                timer.cancel()
                control.check()
                if finished and state['finish_summary']['verified']:
                    state['holdout'] = dict(status='running')
                    store.save(state)
                    state['holdout'] = holdout.evaluate(self.dialogue, frozen, state, path, bundle, control)
                else:
                    state['holdout'] = dict(status='skipped', reason='未收到已验证的收尾确认，未读取留出集。')
                try:
                    report.attach_holdout(store, state)
                except Exception:
                    state['error'] = '盲测区未能写入报告，请查看本机结果卡。'
            state['status'] = 'succeeded' if state['has_html'] else 'failed'
        except RequestCancelled:
            state['status'] = 'cancelled'
        except snapshot.SourceError as error:
            state.update(status='failed', error=str(error))
        except LLMError as error:
            state.update(status='failed', error=_llm_error_message(error))
        except DataError as error:
            state.update(status='failed', error='请核对开发集与留出保护，含测试数据的表请从训练草稿启动。' + error.code)
        except Exception:
            if not state['profile']:
                message = '无法准备开发集，请核对草稿配置、数据分组与文件状态。'
            elif 'packages' not in state['profile']:
                message = '无法启动 Windows AppContainer。请用含独立 Python 环境的开发版启动。'
            else:
                message = '探索未完成，请检查隔离环境和步骤日志。'
            state.update(status='failed', error=message)
        finally:
            timer.cancel()
            with self.lock:
                state['finished_at'] = datetime.now(timezone.utc).isoformat()
                if control.cancelled.is_set():
                    if monotonic() >= deadline and 'holdout' not in state:
                        state.update(status='failed', error='已达到 30 分钟上限。')
                    else:
                        state.update(status='cancelled', error='已停止探索。')
                        if state.get('holdout', {}).get('status') == 'running':
                            state['holdout'] = dict(status='cancelled', reason='已停止盲测，留出集可能已被读取。')
                try:
                    store.save(state)
                finally:
                    self.active = self.control = None

    def cancel(self, identifier):
        with self.lock:
            record = Store(self.csv).read(identifier, self.active)
            if record['run_id'] == self.active:
                self.control.cancel()
            return dict(run_id=identifier, status=record['status'])
