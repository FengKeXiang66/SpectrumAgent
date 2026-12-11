"""Fixed read-only project result routes, independent of the active chat."""
from typing import Literal
from uuid import UUID
from fastapi import APIRouter, Query, Request
from spectrumagent import projects
from spectrumagent.data import DataError

Kind = Literal['experiment','experiment_task','study','inference','csv_model','prediction','preprocessing','extraction','legacy_model']
Category = Literal['training','study','inference','preprocessing','extraction']


def make_overview_router(service):
    router = APIRouter(prefix='/api/v1/agent/projects', tags=['project-results'])

    @router.get('/overview')
    def overview(request: Request):
        if request.query_params:
            raise DataError('INVALID_REQUEST', '项目概览不接受查询参数')
        return service.overview()

    return router


def make_router(service):
    router = APIRouter(prefix='/api/v1/agent/projects/{project_id}/results', tags=['project-results'])

    @router.get('')
    def listing(project_id: UUID, request: Request, offset: int = Query(default=0, ge=0), limit: int = Query(default=20, ge=1, le=50),
                category: Category | None = None, status: str | None = Query(default=None, max_length=32),
                search: str = Query(default='', max_length=100)):
        if set(request.query_params)-{'offset','limit','category','status','search'}:
            raise DataError('INVALID_REQUEST', '项目结果查询包含未知参数')
        service.require(str(project_id))
        with projects.activity(service.database, str(project_id)):
            return service.listing(str(project_id), offset=offset, limit=limit, category=category, status=status, search=search)

    @router.get('/{kind}/{identifier}')
    def detail(project_id: UUID, kind: Kind, identifier: UUID):
        service.require(str(project_id))
        with projects.activity(service.database, str(project_id)):
            return service.detail(str(project_id), kind, str(identifier))

    @router.get('/{kind}/{identifier}/plots/{name}')
    def plot(project_id: UUID, kind: Literal['experiment','inference'], identifier: UUID, name: str):
        service.require(str(project_id))
        with projects.activity(service.database, str(project_id)):
            return service.plot(str(project_id), kind, str(identifier), name)

    return router
