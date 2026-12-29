"""Explicit authenticated service APIs for T05/T06; no model tool dispatch."""
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Body, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from starlette.responses import JSONResponse

from backend.database import connect_database
from spectrumagent.actions.schema import CardProposal, IssuedAction, ActionReceipt
from spectrumagent.actions.image import reject
from spectrumagent.contracts.schema_v2 import UiActionV2
from spectrumagent.data import DataError


class ActionRoute(APIRoute):
    def get_route_handler(self):
        original=super().get_route_handler()
        async def handler(request):
            try:
                return await original(request)
            except RequestValidationError:
                return JSONResponse(DataError('ACTION_INVALID','动作请求结构不合法').as_dict(),status_code=400)
        return handler


def make_router(service):
    router=APIRouter(prefix='/api/v1/agent/sessions/{session_id}/operator-actions',tags=['operator-actions'],route_class=ActionRoute)

    @router.post('/cards',response_model=IssuedAction)
    def issue(session_id:UUID,body:Annotated[CardProposal,Body()],request:Request):
        ref=request.headers.get('X-Operator-Request-Id')
        if ref is not None:
            try:
                ref=str(UUID(ref))
            except ValueError:
                reject('签卡请求标识无效','ACTION_INVALID')
        return service.issue(str(session_id),body.model_dump(),request_id=ref)

    @router.get('/cards/{card_id}',response_model=IssuedAction)
    def card(session_id:UUID,card_id:UUID):
        import json
        with connect_database(service.database) as db:
            project=service._scope(db,str(session_id),writing=False)
            row=db.execute('SELECT card_json,action_json FROM operator_action_card WHERE card_id=? AND project_id=? AND session_id=?',
                           (str(card_id),project,str(session_id))).fetchone()
        if row is None:
            reject('卡片不属于当前项目会话','ACTION_CARD_MISMATCH')
        return dict(card=json.loads(row[0]),action=json.loads(row[1]))

    @router.post('',response_model=ActionReceipt)
    def submit(session_id:UUID,body:Annotated[UiActionV2,Body()],tasks:BackgroundTasks):
        receipt=service.submit(str(session_id),body.model_dump())
        if receipt['status']=='accepted':
            tasks.add_task(service.start,receipt['receipt_id'])
        return receipt

    @router.get('/cards/{card_id}/receipt',response_model=ActionReceipt)
    def receipt_for_card(session_id:UUID,card_id:UUID):
        return service.by_card(str(session_id),str(card_id))

    @router.get('/tasks/{task_id}',response_model=ActionReceipt)
    def task(session_id:UUID,task_id:UUID):
        with connect_database(service.database) as db:
            project=service._scope(db,str(session_id),writing=False)
            row=db.execute('SELECT action_id FROM operator_action WHERE operation_id=? AND project_id=? AND session_id=? AND kind<>?',
                           (str(task_id),project,str(session_id),'operator_add_to_plan')).fetchone()
        if row is None:
            reject('任务不属于当前项目会话','ACTION_SCOPE_MISMATCH')
        return service.query(str(session_id),row[0])

    @router.get('/{receipt_id}',response_model=ActionReceipt)
    def receipt(session_id:UUID,receipt_id:UUID):
        return service.query(str(session_id),str(receipt_id))

    return router
