from typing import Literal
from uuid import UUID
from fastapi import APIRouter
from starlette.responses import Response
from spectrumagent import projects
from spectrumagent.tasks import Caller
from spectrumagent.csv_store.models import Abandon,Commit,TaskQuery
from spectrumagent.csv_store.store import sha
from .models import Prepare,AcceptAnswer,SessionQuery,ResultQuery
from .training_models import PrepareV2,methods as current_methods
from .search_models import PrepareSearch

def router(service):
    api=APIRouter(prefix='/api/v1/agent/csv-modeling',tags=['csv-modeling'])
    def caller(sid):return Caller(project_id=projects.session_project(service.database,sid),session_id=sid,
        principal='authenticated-desktop-user',channel='native-csv-modeling')
    @api.get('/methods')
    def models():return current_methods()
    @api.post('/inputs')
    def inputs(body:SessionQuery):return service.discover(caller(body.session_id))
    @api.post('/prepare')
    def prepare(body:Prepare|PrepareV2|PrepareSearch):return service.prepare(caller(body.session_id),body)
    @api.post('/current')
    def current(body:SessionQuery):return service.current(caller(body.session_id))
    @api.post('/review')
    def review(body:TaskQuery):return service.review(caller(body.session_id),body.operation_ref)
    @api.post('/accept-answer')
    def accept(body:AcceptAnswer):return service.accept_answer(caller(body.session_id),body.operation_ref,body.review_token,adopt_suggestions=body.adopt_suggestions)
    @api.post('/commit')
    def commit(body:Commit):return service.commit(caller(body.session_id),body.operation_ref,body.review_token)
    @api.post('/cancel-draft')
    def cancel(body:Commit):return service.cancel_draft(caller(body.session_id),body.operation_ref,body.review_token)
    @api.post('/task')
    def task(body:TaskQuery):return service.query(caller(body.session_id),body.operation_ref)
    @api.post('/reconcile')
    def reconcile(body:TaskQuery):return service.resume(caller(body.session_id),body.operation_ref)
    @api.post('/abandon')
    def abandon(body:Abandon):
        return service.abandon(caller(body.session_id),body.operation_ref,body.reason)
    @api.post('/result')
    def result(body:ResultQuery):
        c=caller(body.session_id)
        return service.artifacts_for(c,body.run_id).read(c,body.run_id)
    @api.get('/sessions/{session_id}/runs/{run_id}/files/{filename}')
    def download(session_id:UUID,run_id:UUID,filename:Literal['model.joblib','split.json','evaluation.json','predictions.csv','training.json','result.json','preprocessing.json','search.json']):
        c=caller(str(session_id))
        raw=service.artifacts_for(c,str(run_id)).download(c,str(run_id),filename)
        return Response(raw,media_type='application/octet-stream',headers={
            'Content-Disposition':f'attachment; filename="{filename}"','X-SpectrumAgent-Content-SHA256':sha(raw)})
    return api
