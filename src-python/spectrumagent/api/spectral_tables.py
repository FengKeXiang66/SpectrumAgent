from typing import Literal
from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field
from spectrumagent.experiments.schema import Step
from spectrumagent.agent.ui_actions import CsvImportUpdateAction
from spectrumagent.spectral_tables import SpectralTables
from spectrumagent.spectral_viewer import (
    FileViewerRequest, TableViewerRequest, SpectralView, view_file, view_table,
    InferencePredictionsRequest, InferencePredictionsView, view_inference_predictions,
)
from spectrumagent.data import DataError
from spectrumagent.csv_store.models import Prepare, Commit, TaskQuery, Download, DatasetQuery
from spectrumagent.tasks import Caller
from spectrumagent.csv_store.store import sha
from backend.database import connect_database
from spectrumagent import projects
from uuid import NAMESPACE_URL, UUID, uuid5
import base64
from starlette.responses import Response


class Input(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)


class ChatReview(Input):
    session_id: str
    ui_action: CsvImportUpdateAction


class Inspect(Input):
    path: str
    encoding: Literal['utf-8-sig','gb18030'] = 'utf-8-sig'


class ProbePreview(Input):
    model_config = ConfigDict(extra='forbid', strict=True)
    session_id: str
    source_ref: str = Field(pattern=r'^S[1-9][0-9]{0,8}$')
    encoding: Literal['utf-8-sig','gb18030'] | None = None
    delimiter: Literal[',','\t',';'] | None = None
    header_row: int | None = Field(default=None,ge=0)
    expected_sha256: str | None = Field(default=None,pattern=r'^[0-9a-f]{64}$')
    preview_rows: int = Field(default=5,ge=0,le=10)


class Import(Inspect):
    session_id: str
    source_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')
    name: str = Field(default='',max_length=100)
    spectral_columns: list[str]
    target_column: str | None = None
    sample_column: str | None = None
    wavelength_unit: Literal['nm','um']
    wavelengths_nm: list[float] | None = None
    stage: Literal['raw_dn','reflectance','preprocessed']


class Transform(Input):
    session_id: str
    table_id: str
    name: str = Field(default='',max_length=100)
    steps: list[Step] = Field(default_factory=list)
    allow_reprocess: bool = False


class Train(Transform):
    task: Literal['classification','regression']
    model: Literal['pls','svm','rf']
    test_fraction: float = Field(gt=0,lt=0.6)
    seed: int = Field(ge=0,le=2**32-1)
    independent_rows: bool = False
    n_components: int = Field(default=2,ge=1,le=1000)
    C: float = Field(default=1,gt=0)
    n_estimators: int = Field(default=100,ge=1,le=500)


class Predict(Input):
    session_id: str
    table_id: str
    run_id: str


def make_router(paths,service=None):
    service=service or SpectralTables(paths)
    router=APIRouter(prefix='/api/v1/agent/spectral-tables',tags=['spectral-tables'])
    router.add_api_route('',service.list,methods=['GET'])
    @router.post('/inspect', responses={200: {'model': SpectralView | dict}})
    def inspect(body:Inspect | FileViewerRequest):
        return view_file(service, body) if isinstance(body, FileViewerRequest) else service.inspect(body)
    def intake(request,session_id):
        caller=Caller(project_id=projects.session_project(paths.database,session_id),session_id=session_id,
                      principal='authenticated-desktop-user',channel='native-csv')
        return request.app.state.csv_intake,caller
    @router.post('/probe-preview')
    def probe_preview(body:ProbePreview, request:Request):
        return request.app.state.agent_tools.experiment_dialogue.csv_import.preview(
            body.session_id,body.source_ref,**body.model_dump(exclude={'session_id','source_ref'}))

    @router.post('/prepare')
    def prepare(body:Prepare,request:Request):
        worker,caller=intake(request,body.session_id)
        return worker.prepare(caller,body)
    @router.post('/import')
    def import_csv(body:Prepare,request:Request):
        worker,caller=intake(request,body.session_id)
        _,reference,request_sha=worker.request_identity(caller,body)
        with connect_database(paths.database) as db:
            original=db.execute('SELECT request_sha256 FROM csv_user_operation WHERE reference=?',(reference,)).fetchone()
        if original:
            if original[0]!=request_sha:raise DataError('CSV_OPERATION_CONFLICT','同一用户操作引用对应不同配置')
            try:return worker.query(caller,reference)
            except DataError as error:
                if error.code!='TASK_NOT_FOUND':raise
        review=worker.prepare(caller,body)
        # Another identical request may have completed between the initial
        # lookup and preparation. Return its real receipt, not a draft shape.
        if 'task' in review:return review
        if review['review_token'] is None:return review
        return worker.commit(caller,review['operation_ref'],review['review_token'])
    @router.post('/commit')
    def commit(body:Commit,request:Request):
        worker,caller=intake(request,body.session_id)
        return worker.commit(caller,body.operation_ref,body.review_token)
    @router.post('/accept-answer')
    def accept_answer(body:Commit,request:Request):
        worker,caller=intake(request,body.session_id)
        return worker.accept_answer(caller,body.operation_ref,body.review_token)
    @router.post('/cancel-draft')
    def cancel_draft(body:Commit,request:Request):
        worker,caller=intake(request,body.session_id)
        return worker.cancel_draft(caller,body.operation_ref,body.review_token)
    @router.post('/task')
    def task(body:TaskQuery,request:Request):
        worker,caller=intake(request,body.session_id)
        return worker.query(caller,body.operation_ref)
    @router.post('/review')
    def review(body:TaskQuery | ChatReview,request:Request):
        if isinstance(body, ChatReview):
            from spectrumagent.agent.tools.experiments import CsvImportDraft
            service = request.app.state.agent_tools.experiment_dialogue.csv_import
            action = body.ui_action
            args = CsvImportDraft(source_ref=action.source_ref, **action.declarations())
            service.inspect(body.session_id, args, draft=True, expected_sha256=action.expected_sha256)
            return service.read(body.session_id, action.source_ref)['card']
        worker,caller=intake(request,body.session_id)
        return worker.review(caller,body.operation_ref)
    @router.post('/resume')
    def resume(body:TaskQuery,request:Request):
        worker,caller=intake(request,body.session_id)
        return worker.resume(caller,body.operation_ref)
    @router.post('/read', responses={200: {'model': SpectralView | InferencePredictionsView | dict}})
    def read(body:DatasetQuery | TableViewerRequest | InferencePredictionsRequest, request:Request):
        if isinstance(body, InferencePredictionsRequest):
            inference = request.app.state.agent_tools.experiment_dialogue.inference.service
            return view_inference_predictions(inference, body)
        if isinstance(body, TableViewerRequest):
            return view_table(service, body)
        record=service.csv_store.record(body.table_id)
        if record.get('storage_kind')!='csv_v3':
            legacy=service.inspect_legacy(body.table_id)
            return dict(record=legacy['record'],sample_mapping_status=legacy['sample_mapping_status'],shape=list(legacy['X'].shape))
        dataset=service.read_dataset(body.table_id)
        from spectrumagent.contracts.csv_v3 import number_text
        preview=[dict(info={k:str(v) if k=='y' and v is not None else v for k,v in info.items()},
                      features=[number_text(v,dataset.metadata.matrix.storage_dtype) for v in values])
                 for info,values in zip(dataset.table.row_info[:5],dataset.table.X[:5])]
        return dict(record=dataset.record,metadata=dataset.metadata.model_dump(mode='json'),cache_status=dataset.cache_status,preview=preview)
    @router.post('/download')
    def download(body:Download):
        raw=service.csv_store.download(body.table_id,body.filename)
        if len(raw)>5*1024*1024:raise DataError('CSV_DOWNLOAD_LIMIT','大文件请使用经过核验的 files 二进制下载入口')
        return dict(filename=body.filename,sha256=sha(raw),content_base64=base64.b64encode(raw).decode('ascii'))
    @router.get('/{table_id}/files/{filename}')
    def download_file(table_id:str,filename:str):
        """Download verified files, including generated SA-CSV-3 data.npz and original legacy NPZ bytes."""
        # Format copies use the verified published snapshot. Later filesystem
        # edits cannot change the frozen bytes of an in-flight download.
        if filename == 'readable.csv':
            raw = service.csv_store.export_readable_csv(table_id)
            return Response(raw, media_type='application/octet-stream', headers={
                'Content-Disposition':'attachment; filename="readable.csv"', 'X-Content-SHA256':sha(raw)})
        if filename not in ('data.csv','metadata.json','evidence.json','original.csv','data.npz'):
            raise DataError('CSV_DOWNLOAD_INVALID','下载文件不在登记白名单内')
        body=Download(table_id=table_id,filename=filename)
        raw=service.csv_store.download(body.table_id,body.filename)
        return Response(raw,media_type='application/octet-stream',headers={
            'Content-Disposition':f'attachment; filename="{body.filename}"','X-Content-SHA256':sha(raw)})
    return router
