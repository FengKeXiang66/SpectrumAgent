"""Isolated replay: no admission to preparation, review, publication or training."""
import base64
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import RLock
from typing import Literal
from uuid import uuid4

import numpy as np
from PIL import Image
from pydantic import Field

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.exports import snapshots
from . import contours, evaluation_inputs as inputs, evaluation_metrics as metrics, references as refs
from .image_class import geometry_quality
from .automatic import AutoStart
from .draft import Input
from .engines.sam import packed, unpacked
from .labels import now
from .preparation import UUIDText
from .raster import decode_rle


class EvaluationRequest(Input):
    action: Literal['catalog', 'preview', 'start', 'read', 'cancel', 'locate']
    cubes: list[UUIDText] = Field(default_factory=list, max_length=1000)
    scope: inputs.Scope | None = None
    token: refs.Token | None = None
    run: UUIDText | None = None
    index: int = Field(default=0, ge=0, lt=1000)


class Stopped(Exception):
    pass


def measured_match(candidate, rec, possible_miss):
    """Offline diagnostics only. Never attach a class to a SAM candidate."""
    geometry_quality(candidate, possible_miss)
    risk, reason = candidate['risk'], candidate['reason']
    if risk == 'normal':
        risk, reason = rec['risk'], rec['reason']
    elif rec['risk'] != 'normal' and rec['reason'] and rec['reason'] != reason:
        reason += '。' + rec['reason']
    for item in (rec, rec.get('project') or {}):
        evidence = item.get('reference') or {}
        if (evidence.get('params', {}).get('algorithm') == refs.ALGORITHM
                and evidence.get('passed') is not True):
            if risk == 'normal':
                risk, reason = 'unknown', '参考谱质量检查未通过，请逐项判断'
            if item.get('reason') and item['reason'] not in reason:
                reason += '。' + item['reason']
    return dict(label_id=rec['label_id'] if risk == 'normal' else None, risk=risk,
                reason=reason, agreement=rec.get('agreement'))


def predict(auto, cube, search, library, basis, check, *, spectral):
    # Deliberately no input for the target label map, draft or active auto job.
    if library and library['axis']['mode'] == 'scaled':
        ds = spectral
    else:
        ds, _ = auto.registry.readable(cube, raw=False)
        if library and 'measurement' not in library['axis']:
            # Rounds frozen before measurement declarations used the scaled view.
            spectral = ds
    shape = ds.shape[:2]
    methods = basis['methods']
    density = search.points_per_side
    def progress(completed, phase, total, preview=None):
        nonlocal density
        check()
        if density == 8 and total >= 256:
            density = 16
    masks = auto._masks(cube, search, check, progress)
    candidates, stats = contours.filter_masks(masks, np.ones(shape, bool), search, check)
    stats['density'] = density
    output = {key: [] for key in methods}
    if candidates and methods:
        rgb = ds.read_subimage(list(range(shape[0])), list(range(shape[1])), search.view.bands)
        edge = np.concatenate((rgb[0], rgb[-1], rgb[:, 0], rgb[:, -1]))
        border = np.median(edge.astype(float), axis=0)
        for candidate in candidates:
            check()
            mask = decode_rle(candidate['rows'], shape)
            distance = np.linalg.norm(np.median(rgb[mask].astype(float), axis=0)-border)
            candidate['like_border'] = not (np.isfinite(distance) and distance > .025*max(np.linalg.norm(border), 1e-10))
            for key in methods:
                source = library if key == 'project' else dict(library, examples=library['external']['examples'])
                rec = refs.match(source, spectral, mask, check)
                if key == 'external' and rec['label_id']:
                    rec['reason'] = '通过外部标准谱距离与类别差距检查'
                output[key].append(measured_match(candidate.copy(), rec, stats['at_limit']))
    return candidates, stats, output


def replay(auto, scope, basis, library, index, check):
    target = scope.targets[index]
    cube = target.cube
    expected = basis['images'][index]
    search = scope.search
    with auto.sam._lease(cube):
        check()
        if auto.sam.superpixels.source_identity(cube, full=True)[0] != expected['source']:
            inputs.fail('评估前源文件发生变化')
        with connect_database(auto.paths.database) as db:
            db.execute('BEGIN')
            inputs.check_use(db, scope, basis['images'], expected=basis['use_binding'])
        spectral = None
        if library:
            with connect_database(auto.paths.database) as db:
                db.execute('BEGIN')
                if inputs.partition(scope, basis['images'], refs.permissions(db, basis['project']))[0] != basis['grouping_digest']:
                    inputs.fail('分组依据变化，请重新预览')
                _, spectral = refs.verify_inputs(auto, db, cube, library, with_reader=True)
        candidates, stats, predictions = predict(auto, cube, search, library, basis, check, spectral=spectral)
    check()
    with auto.sessions._lock, snapshots.publication_lock(), connect_database(auto.paths.database) as db:
        db.execute('BEGIN')
        inputs.check_use(db, scope, basis['images'], expected=basis['use_binding'])
        usage = refs.permissions(db, basis['project'])
        if inputs.partition(scope, basis['images'], usage)[0] != basis['grouping_digest']:
            inputs.fail('分组依据变化，请重新预览')
        info, groups, snap = inputs.inspect(auto, db, cube, usage)
        for r in info['regions']:
            for field, values in (('object_id', target.objects), ('batch', target.batches)):
                if not refs.group_id(r[field]):
                    r[field] = values.get(r['region_id'], '').strip()
        if info != expected or auto._weights() != basis['segmentation']['weights']:
            inputs.fail('目标、确认版本或分割模型已变化')
        if library:
            refs.verify_inputs(auto, db, cube, library)
    foreground = {r['region_id'] for r in info['regions']}
    shape = auto.registry.get(cube)[0].shape[:2]
    owner, objects, ignored = inputs.truth(groups, snap, target, shape, foreground)
    rows = metrics.geometry(owner, objects, candidates, target.complete, ignored, check)
    methods = {}
    for key, recs in predictions.items():
        known = basis['methods'][key]['labels']
        methods[key] = dict(known=known, predictions=recs, matches=metrics.score(rows, recs, known))
    return dict(status='done', cube=cube, count=len(candidates), complete=target.complete, negative=info['negative'],
                excluded=len(foreground)-len(objects), seconds=target.seconds, effort=info['effort'],
                statistics=stats, rows=rows, methods=methods, shape=list(shape),
                contour_digest=refs.digest([c['original_rows'] for c in candidates]),
                boxes=[metrics.bounds(decode_rle(c['original_rows'], shape)) for c in candidates])


def require_idle(db):
    if db.execute("SELECT 1 FROM annotation_evaluation WHERE status IN ('running','canceling')").fetchone():
        inputs.fail('已有评估运行中，请等待或停止')


class Evaluations:
    def __init__(self, auto):
        self.auto = auto
        self.database = auto.paths.database
        self.lock = RLock()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='annotation-evaluation')
        with connect_database(self.database) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS annotation_evaluation (
                id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
                created TEXT NOT NULL, status TEXT NOT NULL, basis BLOB NOT NULL, message TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS annotation_evaluation_image (
                run TEXT NOT NULL REFERENCES annotation_evaluation(id) ON DELETE CASCADE,
                position INTEGER NOT NULL, result BLOB NOT NULL, PRIMARY KEY(run,position))""")
            db.execute("UPDATE annotation_evaluation SET status='interrupted' WHERE status IN ('running','canceling')")

    def request(self, cube, req):
        with connect_database(self.database) as db:
            projects.require(db, 'cube', cube)
            project = projects.current(db)
            if req.action == 'start':
                # Do not wait behind a running image lease and then start twice.
                require_idle(db)
        if req.action == 'catalog':
            return inputs.catalog(self.auto, req.cubes)
        if req.action in ('preview', 'start'):
            if not req.scope:
                inputs.fail('请选择评估范围')
            with projects.activity(self.database, project):
                basis, library = inputs.plan(self.auto, req.scope)
            token = refs.digest(basis)
            if req.action == 'preview':
                return dict(token=token, basis=basis)
            if token != req.token or basis['project'] != project:
                inputs.fail('范围、版本或依赖已变化，请重新预览')
            run = str(uuid4())
            with self.lock, connect_database(self.database) as db:
                db.execute('BEGIN IMMEDIATE')
                if projects.current(db) != project:
                    inputs.fail('项目已切换')
                require_idle(db)
                inputs.check_use(db, req.scope, basis['images'], expected=basis['use_binding'], run=run)
                db.execute("INSERT INTO annotation_evaluation VALUES (?,?,?,'running',?,NULL)",
                           (run, project, now(), packed(basis)))
            self.executor.submit(projects.worker(lambda: self._execute(project, run, req.scope, basis, library)))
            return dict(run=run, status='running')
        if req.action != 'read' and not req.run:
            inputs.fail('请指定评估记录')
        with connect_database(self.database) as db:
            row = db.execute("""SELECT id,created,status,basis,message FROM annotation_evaluation
                WHERE project_id=? AND (? IS NULL OR id=?) ORDER BY rowid DESC LIMIT 1""",
                (project, req.run, req.run)).fetchone()
            if not row:
                if req.run:
                    inputs.fail('找不到本项目评估记录')
                return dict(status='empty')
            run, created, status, data, message = row
            if req.action == 'cancel':
                db.execute("UPDATE annotation_evaluation SET status='canceling' WHERE id=? AND status='running'", (run,))
                return dict(run=run, status=db.execute('SELECT status FROM annotation_evaluation WHERE id=?',(run,)).fetchone()[0])
            basis = unpacked(data)
            limitations = inputs.historical_limitations(basis)
            if req.action == 'locate':
                if req.index >= len(basis['images']):
                    inputs.fail('图片不在评估范围')
                return self._locate(basis, req.index)
            # Retain only one image's full predictions, even for a long replay.
            images, detail = [], None
            def records():
                nonlocal detail
                for pos, blob in db.execute(
                        'SELECT position,result FROM annotation_evaluation_image WHERE run=? ORDER BY position', (run,)):
                    r = unpacked(blob)
                    if pos == req.index:
                        detail = r
                    issues = {k for x in r.get('rows', []) for k in x['issues']}
                    for result in r.get('methods', {}).values():
                        issues.update(k for x in result['matches'] for k in x['issues'])
                    if r.get('count') == 0:
                        issues.add('zero')
                    images.append(dict(cube=r['cube'], status=r['status'], error=r.get('error'),
                                       count=r.get('count'), issues=sorted(issues)))
                    yield r
            if status in ('running', 'canceling'):
                processed = db.execute('SELECT COUNT(*) FROM annotation_evaluation_image WHERE run=?', (run,)).fetchone()[0]
                summary = metrics.summarize([])
            else:
                summary = metrics.summarize(records())
                processed = len(images)
            history = [dict(run=k, created=t, status=state) for k,t,state in db.execute(
                'SELECT id,created,status FROM annotation_evaluation WHERE project_id=? ORDER BY rowid DESC LIMIT 20',
                (project,))]
        return dict(run=run, created=created, status=status, message=message, history=history,
                    processed=processed, total=len(basis['images']), basis=basis, summary=summary,
                    images=images, index=req.index, detail=detail, limitations=limitations)

    def _execute(self, project, run, scope, basis, library):
        def check():
            with connect_database(self.database) as db:
                if db.execute('SELECT status FROM annotation_evaluation WHERE id=?', (run,)).fetchone() != ('running',):
                    raise Stopped
        def work():
            with projects.activity(self.database, project), self.auto.registry.recycle.coordinator.job():
                for i, target in enumerate(scope.targets):
                    check()
                    try:
                        result = replay(self.auto, scope, basis, library, i, check)
                    except Stopped:
                        raise
                    except Exception as exc:
                        result = dict(cube=target.cube, status='failed', error=inputs.reason(exc))
                    check()
                    with connect_database(self.database) as db:
                        db.execute('INSERT INTO annotation_evaluation_image VALUES (?,?,?)', (run, i, packed(result)))
        status, message = 'completed', None
        try:
            tasks = getattr(self.auto.sam.superpixels, 'preparation_tasks', None)
            tasks.run_sync(work) if tasks else work()
        except Stopped:
            status = 'canceled'
        except Exception as exc:
            status, message = 'failed', inputs.reason(exc)
        with connect_database(self.database) as db:
            db.execute("""UPDATE annotation_evaluation SET status=CASE WHEN status='canceling' THEN 'canceled' ELSE ? END,
                          message=? WHERE id=? AND status IN ('running','canceling')""", (status, message, run))

    def _locate(self, basis, index):
        info = basis['images'][index]
        cube = info['cube']
        search = AutoStart.model_validate(basis['scope']['search'])
        def verify():
            if self.auto.sam.superpixels.source_identity(cube, full=True)[0] != info['source']:
                inputs.fail('原图已变化，无法定位历史区域')
        verify()
        rgb = self.auto.sam._render(cube, search.view)
        verify()
        out = BytesIO()
        Image.fromarray(rgb).save(out, format='PNG')
        return dict(cube=cube, png_base64=base64.b64encode(out.getvalue()).decode('ascii'))
