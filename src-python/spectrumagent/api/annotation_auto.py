"""Fixed annotation-only L2 endpoints."""
from uuid import UUID
from fastapi import APIRouter
from spectrumagent.annotation.evaluation import Evaluations, EvaluationRequest
from spectrumagent.annotation import references, standards
from spectrumagent.annotation.review import Decision, decide
from spectrumagent.annotation.confirmation import Selection, CancelSummary, Submit, summary, submit
from spectrumagent.annotation.automatic import AutoStart, AutoRead, AutoPreview, AutoReview, AutoPick


def make_router(service):
    router = APIRouter(prefix='/api/v1/datasets/{identifier}/annotations/auto', tags=['annotation-auto'])

    evaluations = Evaluations(service)

    @router.post('/evaluation')
    def evaluation(identifier: UUID, request: EvaluationRequest):
        return evaluations.request(str(identifier), request)

    @router.post('/standards')
    def standard_action(identifier: UUID, request: standards.StandardRequest):
        return standards.request(service, str(identifier), request)

    @router.post('/references')
    def reference_action(identifier: UUID, request: references.ReferenceRequest):
        return references.request(service, str(identifier), request)

    @router.get('/models')
    def models(identifier: UUID):
        return service.models(identifier)

    @router.post('/start')
    def start(identifier: UUID, request: AutoStart):
        return service.start(identifier, request)

    @router.post('/read')
    def read(identifier: UUID, request: AutoRead):
        return service.read(identifier, request.job_ref)

    @router.post('/cancel')
    def cancel(identifier: UUID, request: AutoRead):
        if request.job_ref is None:
            from spectrumagent.data import DataError
            raise DataError('INVALID_REQUEST', '取消任务需要明确任务编号')
        return service.cancel(identifier, request.job_ref)

    @router.post('/preview')
    def preview(identifier: UUID, request: AutoPreview):
        return service.preview(identifier, request)

    @router.post('/review')
    def review(identifier: UUID, request: AutoReview):
        return service.review(identifier, request)

    @router.post('/pick')
    def pick(identifier: UUID, request: AutoPick):
        return service.pick(identifier, request)

    @router.post('/decide')
    def decision(identifier: UUID, request: Decision):
        return decide(service, str(identifier), request)

    @router.post('/summary')
    def preview_save(identifier: UUID, request: Selection | CancelSummary):
        return summary(service, str(identifier), request)

    @router.post('/submit')
    def confirm_save(identifier: UUID, request: Submit):
        return submit(service, str(identifier), request)

    return router
