from uuid import UUID
from fastapi import APIRouter

from spectrumagent.data import DataError
from spectrumagent.experiments.csv_usage import metadata
from spectrumagent.exploration.snapshot import draft_record, label_map, table_groups
from spectrumagent.exploration.schemas import Start
from spectrumagent.exploration.store import Store


def make_router(explorer):
    router = APIRouter(prefix='/api/exploration', tags=['exploration'])

    @router.post('/start')
    def start(body: Start):
        return explorer.start(body)

    @router.get('')
    def history(table_id: UUID | None = None, session_id: UUID | None = None):
        if table_id and session_id:
            raise DataError('INVALID_REQUEST', '请只选择一个开发集来源。')
        if session_id:
            draft_record_info = draft_record(explorer.dialogue, str(session_id))
            doc = draft_record_info['document']
            selection = doc.get('csv_selection') or {}
            names = {c['label']: c['name'] for c in doc.get('classes', [])}
            return dict(has_holdout=bool(doc.get('test')) and doc.get('test_usage') != 'none',
                        revision=draft_record_info['revision'], local_label_map=label_map(names), n_samples=selection.get('split_counts', {}).get('train'),
                        n_groups=selection.get('split_group_counts', {}).get('train'),
                        n_images=len(doc['train'].get('members', [])),
                        task_type=doc.get('task_type', 'classification'),
                        n_bands=len(doc.get('wavelengths_nm') or []))
        if table_id:
            _, doc, _, _ = metadata(explorer.csv, str(table_id))
            groups = table_groups(doc)
            return dict(local_label_map=label_map(doc.targets.classes), n_samples=len(doc.rows.row_ids), task_type=doc.targets.kind,
                        n_groups=len(set(groups)) if groups else None, n_bands=doc.matrix.shape[1])
        return Store(explorer.csv).history(explorer.active)

    @router.get('/{run_id}')
    def detail(run_id: UUID):
        return Store(explorer.csv).read(run_id, explorer.active)

    @router.get('/{run_id}/report-location')
    def report_location(run_id: UUID):
        return Store(explorer.csv).report_location(run_id, explorer.active)

    @router.post('/{run_id}/cancel')
    def cancel(run_id: UUID):
        return explorer.cancel(str(run_id))

    return router
