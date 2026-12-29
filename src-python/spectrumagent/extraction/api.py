"""Authenticated service transport; N06a will supply the stage controls."""
from fastapi import APIRouter
from spectrumagent import projects
from spectrumagent.tasks import Caller
from spectrumagent.csv_store.models import Commit,TaskQuery
from .models import Prepare,SessionQuery,AcceptAnswer
from .kernel import METHODS,fail,versions
from .sampling import SamplingAction,SamplingQuery,PatchQuery,SpectrumPreviewQuery


def router(service):
    api=APIRouter(prefix='/api/v1/agent/extractions',tags=['extractions'])
    def caller(session_id):
        return Caller(project_id=projects.session_project(service.database,session_id),session_id=session_id,
            principal='authenticated-desktop-user',channel='native-extraction')
    @api.get('/methods')
    def methods():
        from spectrumagent.operator_catalog import describe
        return dict(methods=[describe('extraction.image',m,version=versions(m)[-1]) for m in METHODS])
    @api.post('/inputs')
    def inputs(body:SessionQuery):return service.inputs(caller(body.session_id))
    @api.post('/current')
    def current(body:SessionQuery|SamplingQuery|PatchQuery|SpectrumPreviewQuery):
        who=caller(body.session_id)
        if isinstance(body,SpectrumPreviewQuery):return service.sampling.preview_spectrum(who,body)
        if isinstance(body,PatchQuery):return service.sampling.preview_image(who,body)
        if isinstance(body,SamplingQuery):return dict(card=service.sampling.current_card(who))
        return service.current(who)
    @api.post('/prepare')
    def prepare(body:Prepare|SamplingAction):
        who=caller(body.session_id)
        if isinstance(body,SamplingAction):return service.sampling.action(who,body.ui_action)
        if body.method in ('patch_mean','region_cluster'):fail('请先通过采样卡审阅并确认执行')
        return service.prepare(who,body)
    @api.post('/execute')
    def execute(body:Prepare):
        if body.method in ('patch_mean','region_cluster'):fail('请先通过采样卡审阅并确认执行')
        who=caller(body.session_id);review=service.prepare(who,body)
        if 'task' in review or review.get('review_token') is None:return review
        return service.commit(who,review['operation_ref'],review['review_token'])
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
    return api
