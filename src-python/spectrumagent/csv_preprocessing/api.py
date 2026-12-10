"""Authenticated transport only; no model execution tool or stage UI."""
from fastapi import APIRouter
from spectrumagent import projects
from spectrumagent.tasks import Caller
from spectrumagent.csv_store.models import Abandon,Commit,TaskQuery
from .models import Prepare,AcceptAnswer,SessionQuery,MODELS
from .engine import describe

def router(service):
    api=APIRouter(prefix='/api/v1/agent/csv-preprocessing',tags=['csv-preprocessing'])
    def caller(sid):return Caller(project_id=projects.session_project(service.database,sid),session_id=sid,
        principal='authenticated-desktop-user',channel='native-csv-preprocessing')
    @api.get('/methods')
    def methods():return dict(methods=[describe(op) for op in MODELS])
    @api.post('/prepare')
    def prepare(body:Prepare):return service.prepare(caller(body.session_id),body)
    @api.post('/current')
    def current(body:SessionQuery):return service.current(caller(body.session_id))
    @api.post('/execute')
    def execute(body:Prepare):
        who=caller(body.session_id);review=service.prepare(who,body)
        return review if 'task' in review or not review.get('review_token') else service.commit(who,review['operation_ref'],review['review_token'])
    @api.post('/review')
    def review(body:TaskQuery):return service.review(caller(body.session_id),body.operation_ref)
    @api.post('/accept-answer')
    def accept(body:AcceptAnswer):return service.accept_answer(caller(body.session_id),body.operation_ref,body.review_token,adopt_suggestions=body.adopt_suggestions)
    @api.post('/commit')
    def commit(body:Commit):return service.commit(caller(body.session_id),body.operation_ref,body.review_token)
    @api.post('/cancel-draft')
    def cancel(body:Commit):return service.cancel_draft(caller(body.session_id),body.operation_ref,body.review_token)
    @api.post('/task')
    def query(body:TaskQuery):return service.query(caller(body.session_id),body.operation_ref)
    @api.post('/reconcile')
    def reconcile(body:TaskQuery):return service.resume(caller(body.session_id),body.operation_ref)
    @api.post('/abandon')
    def abandon(body:Abandon):
        return service.abandon(caller(body.session_id),body.operation_ref,body.reason)
    return api
