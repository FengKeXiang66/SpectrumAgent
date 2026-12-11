"""Fixed local routes shared by the annotation canvas and conversation tools."""
from fastapi import APIRouter
from uuid import UUID

from spectrumagent.annotation.engines.sam import SamView, PredictRequest, AcceptRequest, TrimRequest
from spectrumagent.annotation.draft import Input
from pydantic import Field
from typing import Annotated


class RejectRequest(Input):
    candidate_ref: Annotated[str, Field(pattern=r'^c-[a-f0-9]{32}$')]


def make_router(engine):
    router = APIRouter(prefix='/api/v1', tags=['sam'])

    @router.get('/annotations/sam/status')
    def status():
        return engine.status()

    @router.post('/datasets/{identifier}/annotations/sam/view')
    def prepare(identifier: UUID, request: SamView):
        return engine.prepare(identifier, request)

    @router.post('/datasets/{identifier}/annotations/sam/predict')
    def predict(identifier: UUID, request: PredictRequest):
        return engine.predict(identifier, request)

    @router.post('/datasets/{identifier}/annotations/sam/trim')
    def trim(identifier: UUID, request: TrimRequest):
        return engine.trim(identifier, request)

    @router.post('/datasets/{identifier}/annotations/sam/accept')
    def accept(identifier: UUID, request: AcceptRequest):
        return engine.accept(identifier, request)

    @router.post('/datasets/{identifier}/annotations/sam/reject')
    def reject(identifier: UUID, request: RejectRequest):
        return engine.reject(identifier, request.candidate_ref)

    return router
