"""Project-owned, fixed annotation preparation endpoints."""
from uuid import UUID
from fastapi import APIRouter
from spectrumagent.annotation.preparation import PrepareOne, PrepareRead, PrepareStart
from spectrumagent.annotation.overview import OverviewRead, overview, thumbnail
from spectrumagent.data import DataError


def make_router(service):
    router = APIRouter(prefix='/api/v1/datasets/{identifier}/annotations/preparation', tags=['annotation-preparation'])

    @router.post('/start')
    def start(identifier: UUID, request: PrepareStart):
        return service.start(identifier, request)

    @router.post('/read')
    def read(identifier: UUID, request: PrepareRead):
        return service.read(identifier, request.job_ref)

    @router.post('/overview')
    def overview_read(identifier: UUID, request: OverviewRead):
        return overview(service, identifier, request)

    @router.post('/thumbnail')
    def thumbnail_read(identifier: UUID):
        return thumbnail(service, identifier)

    @router.post('/cancel')
    def cancel(identifier: UUID, request: PrepareRead):
        if not request.job_ref: raise DataError('INVALID_REQUEST', '停止任务需要明确任务编号')
        return service.cancel(identifier, request.job_ref)

    @router.post('/retry')
    def retry(identifier: UUID, request: PrepareOne | PrepareRead):
        if not request.job_ref: raise DataError('INVALID_REQUEST', '重试需要明确任务编号')
        return service.retry(identifier, request.job_ref,
                             target_id=request.target_id if isinstance(request, PrepareOne) else None)

    return router
