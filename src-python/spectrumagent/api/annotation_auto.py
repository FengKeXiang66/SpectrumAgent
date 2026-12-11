"""Fixed annotation-only L2 endpoints."""
from uuid import UUID
from fastapi import APIRouter
from spectrumagent.annotation.automatic import AutoStart, AutoRead, AutoPreview, AutoReview, AutoPick


def make_router(service):
    router = APIRouter(prefix='/api/v1/datasets/{identifier}/annotations/auto', tags=['annotation-auto'])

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

    return router
