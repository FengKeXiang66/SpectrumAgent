"""A semantic read, never an execution target. Selection stays in the local journal."""
from typing import Literal

from . import ToolInput
from ..tool_context import observation_request, owner_session
from spectrumagent.data import DataError


class TaskObserve(ToolInput):
    domain: Literal['any', 'training', 'study', 'inference', 'annotation', 'operator',
                    'preprocess', 'operation', 'adoption'] = 'any'
    detail: Literal['progress', 'errors', 'empty', 'results', 'stop', 'retry'] = 'progress'


def observe(args):
    from ..task_query import read
    request = observation_request.get()
    if not request or not request[1] or request[0].session_id != owner_session.get():
        raise DataError('SESSION_SCOPE_MISMATCH', '请在原会话重新查询任务。')
    return read(*request)
