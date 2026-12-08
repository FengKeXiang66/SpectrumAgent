from uuid import UUID

from fastapi import APIRouter
from starlette.responses import StreamingResponse

from spectrumagent.exports.common import export_file, read_manifest


def make_router(paths):
    router = APIRouter(prefix='/api/v1/exports')

    @router.get('/{export_id}')
    def details(export_id: UUID):
        return read_manifest(paths, paths.database, export_id)

    @router.get('/{export_id}/files/{filename}')
    def download(export_id: UUID, filename: str):
        target = export_file(paths, paths.database, export_id, filename)
        def chunks():
            with target.open('rb') as stream:
                yield from iter(lambda: stream.read(1024*1024), b'')
        return StreamingResponse(chunks(), media_type='application/octet-stream',
                                 headers={'Content-Disposition': f'attachment; filename="{target.name}"'})

    return router
