"""Cooperative request cancellation; execution results are never rolled back."""
import asyncio
from dataclasses import dataclass

from spectrumagent.data import DataError
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread

from .tool_policy import NUMERICAL_RUNS


def numerical_confirmation(call):
    if call['name'] == 'modeling.classification_task' and call['arguments'].get('action') == 'retry':
        return {key: call['arguments'][key] for key in ('task_id', 'evaluation_id')}
    if call['name'] not in NUMERICAL_RUNS:
        return None
    arguments = call['arguments']
    summary = {key:arguments[key] for key in ('model_id','n_components','max_components','cv_folds',
                                             'outer_folds','evaluation_protocol','target_schema_id','expected_revision','review_digest')
               if arguments.get(key) is not None}
    for key in ('cube_ids','preprocess_run_ids'):
        if isinstance(arguments.get(key),list):
            summary[key+'_count'] = len(arguments[key])
    return summary


def display_only(step, native_names):
    # Legacy native steps have no call id. Their names must still occupy a slot.
    return step.get('tool_call_id') is None and step['tool'] not in native_names


def public_summary(summary):
    if isinstance(summary, dict):
        return {k: v for k, v in summary.items() if k not in {
            'partial_confirmation_token', 'local_answer', 'query_binding', 'filter_binding', 'page_binding',
            'source_binding', 'continuation_binding', 'task_window', 'query_request', 'pending_control', 'control_proof'}}
    return summary


def plan_summary(call):
    return {key:value for key,value in call['arguments'].items()
            if key in {'cube_id','revision','class_code','overwrite'} and value is not None}


@dataclass(frozen=True)
class Confirmation:
    reason: str
    summary: dict

    @property
    def public(self):
        return public_summary(self.summary)


def confirmation_for(tool, call):
    """A plan decision never substitutes for an independent numerical card."""
    numerical = numerical_confirmation(call)
    if numerical is None and not tool.human_check:
        return None
    summary = plan_summary(call)
    if numerical is not None:
        summary.update(numerical)
    reason = '请核对训练或推理输入，确认后提交。' if numerical is not None else '请核对操作并确认。'
    return Confirmation(reason, summary)


class RequestCancelled(BaseException):
    """Must bypass generic model/tool error handlers."""


class RequestControl:
    def __init__(self, request_id):
        self.request_id = request_id
        self.cancelled = Event()
        self.lock = Lock()
        self.phase = 'starting'
        self.reply_stream = False
        self.model_seq = 0
        self.goal = None
        self.intent_check = None

    def check_goal(self):
        self.check()
        if self.goal:
            self.goal.check()
        if self.intent_check:
            self.intent_check()

    def cancel(self):
        with self.lock:
            self.cancelled.set()

    def check(self):
        if self.cancelled.is_set():
            raise RequestCancelled()

    def begin(self, phase):
        self.check_goal()
        # Cancellation and admission to the next operation share one boundary.
        with self.lock:
            self.check()
            self.phase = phase

    async def wait_for(self, operation):
        """Cancel and await the HTTP task so its connection closes before release."""
        task = asyncio.create_task(operation)
        try:
            self.check()
            while not task.done():
                await asyncio.wait({task}, timeout=0.05)
                self.check()
            self.check()
            return await task
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def stream_model(self, call):
        """Pump one async HTTP request while the synchronous lease yields frames."""
        from spectrumagent.projects import worker
        queue = Queue(maxsize=64)
        result = failure = None

        def put(item):
            # A closed consumer will never drain a full queue, even for EOF.
            while not self.cancelled.is_set():
                try:
                    queue.put(item, timeout=.05)
                    return
                except Full:
                    continue
            if item is not None:
                raise RequestCancelled()

        def run():
            nonlocal result, failure
            try:
                result = call(put)
            except BaseException as exc:
                failure = exc
            finally:
                put(None)

        thread = Thread(target=worker(run), name='assistant-model')
        thread.start()
        finished = False
        try:
            while not finished:
                self.check()
                text = ''
                try:
                    # Coalesce queued fragments without waiting for another token.
                    while len(text) < 200:
                        part = queue.get_nowait() if text else queue.get(timeout=.05)
                        if part is None:
                            finished = True
                            break
                        text += part
                except Empty:
                    pass
                if text and self.goal:
                    self.check_goal()
                for start in range(0, len(text), 200):
                    self.check()
                    yield 'reply_delta', dict(seq=self.model_seq, text=text[start:start+200])
            if failure is not None:
                raise failure
            self.check()
            return result
        finally:
            if not finished:
                self.cancel()
            thread.join(timeout=.12)
