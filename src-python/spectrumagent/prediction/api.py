from uuid import UUID
from typing import Literal
from fastapi import APIRouter
from starlette.responses import StreamingResponse
from spectrumagent import projects
from spectrumagent.tasks import Caller
from spectrumagent.csv_store.models import TaskQuery, Commit, Abandon
from spectrumagent.csv_modeling.models import SessionQuery, ResultQuery, AcceptAnswer
from spectrumagent.data import DataError
from .models import Prepare, Locate


def router(service):
    api=APIRouter(prefix='/api/v1/agent/prediction',tags=['saved-model-prediction'])
    def caller(sid):return Caller(project_id=projects.session_project(service.database,sid),session_id=sid,
        principal='authenticated-desktop-user',channel='native-prediction')
    @api.post('/models')
    def models(body:SessionQuery):return service.models.discover(caller(body.session_id))
    @api.post('/prepare')
    def prepare(body:Prepare):return service.prepare(caller(body.session_id),body)
    @api.post('/current')
    def current(body:SessionQuery):return service.current(caller(body.session_id))
    @api.post('/locate')
    def locate(body:Locate):return service.locate(caller(body.session_id),body.client_request_id)
    @api.post('/history')
    def history(body:SessionQuery):return service.history(caller(body.session_id))
    @api.post('/review')
    def review(body:TaskQuery):return service.review(caller(body.session_id),body.operation_ref)
    @api.post('/accept-answer')
    def accept(body:AcceptAnswer):return service.accept_answer(caller(body.session_id),body.operation_ref,body.review_token)
    @api.post('/commit')
    def commit(body:Commit):
        c=caller(body.session_id)
        try:return service.commit(c,body.operation_ref,body.review_token)
        except DataError as error:
            if error.code!='PREDICTION_CANCELLED':raise
            return service.resume(c,body.operation_ref)
    @api.post('/cancel-draft')
    def cancel_draft(body:Commit):return service.cancel_draft(caller(body.session_id),body.operation_ref,body.review_token)
    @api.post('/cancel')
    def cancel(body:TaskQuery):return service.cancel(caller(body.session_id),body.operation_ref)
    @api.post('/task')
    def task(body:TaskQuery):return service.query(caller(body.session_id),body.operation_ref)
    @api.post('/reconcile')
    def reconcile(body:TaskQuery):return service.resume(caller(body.session_id),body.operation_ref)
    @api.post('/abandon')
    def abandon(body:Abandon):return service.abandon(caller(body.session_id),body.operation_ref,body.reason)
    @api.post('/result')
    def result(body:ResultQuery):return service.artifacts.read(caller(body.session_id),body.run_id)
    @api.get('/sessions/{session_id}/runs/{run_id}/files/{filename}')
    def download(session_id:UUID,run_id:UUID,filename:Literal['predictions.csv','result.json','report.html','maps.zip']):
        c=caller(str(session_id));run=str(run_id)
        # Verify before response headers, then keep mandatory pins throughout streaming.
        with service.artifacts.download(c,run,filename) as (_,sha):pass
        def chunks():
            with service.artifacts.download(c,run,filename) as (path,_),path.open('rb') as stream:
                yield from iter(lambda:stream.read(1024*1024),b'')
        return StreamingResponse(chunks(),media_type='application/octet-stream',headers={
            'Content-Disposition':f'attachment; filename="{filename}"','X-SpectrumAgent-Content-SHA256':sha})
    return api
