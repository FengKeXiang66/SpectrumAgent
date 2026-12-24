"""One read transaction per inspection. No working session, grant or candidate publication."""
from contextlib import nullcontext
from hashlib import sha256
import json
from pathlib import Path

import numpy as np

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.annotation import band_selection, contours, image_class, overview, review
from spectrumagent.annotation.automatic import UNRESOLVED
from spectrumagent.annotation.band_trials import Problem
from spectrumagent.annotation.raster import rasterize, rle_window
from spectrumagent.dataset_version.store import cube_content_hash
from spectrumagent.experiments import source_use
from .annotation_observation import _members
from .observations import digest

STALE = '画布、标注、来源或会话已变化，请在当前图片重新试算。'


def isolation(db, project, cube, binary=None):
    graph = source_use.Graph(db)
    if graph.project != project or graph.group(source_use.image(cube, binary)) & graph.held:
        raise Problem(source_use.RESERVED, 'image', 'reserved')


def file_hash(path, check):
    value = sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            check()
            value.update(chunk)
    return value.hexdigest()


def binding_workspace(workspace, strokes):
    """L0 has no dependency on committed brush edits. Never retain the runs in a group."""
    canvas = workspace.get('band_canvas')
    if not canvas or strokes:
        return workspace
    return dict(workspace, band_canvas={k: v for k, v in canvas.items() if k != 'strokes'})


def read(tools, workspace, check, previous=None, *, transaction=None, strokes=False):
    from spectrumagent.api.band_selection import band_context
    from spectrumagent.api.band_quality import stamp
    from spectrumagent.api.relink import source_signature

    if previous:
        strokes = previous.get('strokes', False)
    workspace = binding_workspace(workspace, strokes)
    sid, service = tools.session_id, tools.service
    cube = workspace.get('cube_id')
    canvas = workspace.get('band_canvas') or {}
    if not cube or workspace.get('canvas_detached'):
        raise Problem('请先打开一张标注图片，再指定单波段。', 'image')
    if strokes:
        resources = tools.annotations.resources
        if not resources or not resources.focused(sid, cube):
            raise Problem('标注画布已失焦，请重新打开当前图片。', 'image')
    check()
    with (nullcontext(transaction) if transaction is not None else connect_database(service.database)) as db:
        if transaction is None:
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
        project = projects.current(db)
        members, hashes = _members(tools, db)
        focus = db.execute('SELECT cube_id,updated_at FROM agent_canvas_focus WHERE session_id=?', (sid,)).fetchone()
        if (cube not in members or not focus or focus[0] != cube or
                not db.execute('SELECT 1 FROM desktop_project WHERE singleton=1 AND project_id=?', (project,)).fetchone()):
            raise Problem('请在当前会话打开授权范围内的一张图片，核对画布焦点。', 'image')
        isolation(db, project, cube)
        ds, info = band_context(service.registry, db, cube, project)
        if ds.shape[0] * ds.shape[1] > band_selection.MAX_PIXELS:
            raise Problem('超过单波段选区的 16,777,216 原图像素上限。', 'image', 'budget')
        if previous:
            if previous.get('operation') and not db.execute("""SELECT 1 FROM image_source_use
                    WHERE project_id=? AND operation=? AND cube_id=? AND verified=1""",
                    (project, previous['operation'], cube)).fetchone():
                raise Problem(source_use.UNRECORDED, 'image', 'band_use')
            source, binary = previous['source'], previous['binary']
        else:
            binary = file_hash(ds.data_path, check)
            source = cube_content_hash(file_hash(ds.header_path, check), binary)
            registered = info['registered']
            if registered and registered != 'full:' + source and (
                    not registered.startswith('sample:') or registered != source_signature(ds)):
                raise Problem(STALE)
        isolation(db, project, cube, binary)
        if (tools.work and hashes[cube] != source or info['expected'] and info['expected'] != source
                or stamp(ds) != info['stamp']):
            raise Problem(STALE)
        row = db.execute('SELECT revision,document_json FROM annotation_draft WHERE cube_id=?', (cube,)).fetchone()
        revision = row[0] if row else 0
        if canvas and (canvas.get('revision') != revision or
                       canvas.get('configuration', info['configuration']) != info['configuration']):
            raise Problem(STALE)
        labels = tools.annotations.drafts._labels(db, cube)
        assignment = image_class.samples(db, cube)
        if canvas.get('label_id') and not any(label[0] == canvas['label_id'] for label in labels):
            raise Problem(STALE)
        job = review.latest(db, cube)
        preparing = overview._preparing(db, project).get(cube)
        state = image_class.inspect(db, cube)
        target = canvas.get('label_id')
        foreground = image_class.palette(db, cube)
        blocked = ''
        if state['read_only'] or state['conflict']:
            blocked = state['reason']
        elif not target or target not in foreground.values():
            blocked = '请先在画布选择有效的前景类别，再重新试算。'
        elif (state['label_id'] and state['label_id'] != target or job and job.get('image_label_id') != target):
            blocked = '目标与整图类别或自动任务不一致，请先核对图片类别。'
        elif tools.work:
            blocked = '绑定版本会话仅支持试算，请在项目全局会话打开图片重新试算。'
        elif not tools.allowed('annotations.apply_candidate'):
            blocked = '当前会话没有标注编辑权限。'
        from spectrumagent.api.registry import safe_name
        name, = db.execute("SELECT json_extract(payload,'$.name') FROM dataset_registry WHERE id=?", (cube,)).fetchone()
        change = db.execute('SELECT label_id,previous FROM annotation_class_change WHERE cube_id=?', (cube,)).fetchone()
        pending = bool(job and job['status'] == 'ready' and
                       any(c['status'] in UNRESOLVED for c in job['candidates']))
        issue = bool(job and job.get('needs_refresh'))
        if pending:
            issue = bool(issue or job.get('baseline') != source or job.get('error') or
                         job.get('sample_binding') != assignment or contours.cache_issue(db, cube, job))
        saved = db.execute('SELECT id,version_no FROM annotation_version WHERE cube_id=? ORDER BY version_no DESC LIMIT 1',
                           (cube,)).fetchone()
        binding = digest([sid, project, service.boot_id, tools.annotation_epoch, tools.binding, hashes,
                          focus, workspace, info, source, binary, row, labels, saved, job, preparing, issue,
                          assignment, change, state, foreground, blocked, name,
                          list(db.execute('SELECT ordinal,cube_id,content_hash FROM agent_session_member '
                                                      'WHERE session_id=? ORDER BY ordinal', (sid,)))])
        if previous and previous['binding'] != binding:
            raise Problem(STALE)
    check()
    return dict(binding=binding, strokes=strokes, source=source, binary=binary, ds=ds, info=info, row=row,
                pending=pending, issue=issue, preparing=preparing, job=job, canvas=canvas, saved=saved,
                project=project, image=safe_name(name), blocked=blocked,
                label=next((row[2] for row in labels if row[0] == target), None))


def occupancy(snapshot, check):
    shape = snapshot['ds'].shape[:2]
    row, job, canvas = snapshot['row'], snapshot['job'], snapshot['canvas']
    occupied = (rasterize(json.loads(row[1]), shape) != -1 if row else np.zeros(shape, bool))
    warning = ''
    if snapshot['preparing'] == 'processing' or job and job['status'] in overview.ACTIVE:
        warning = '自动任务处理中'
    elif snapshot['preparing'] == 'failed' or snapshot['issue'] or job and (
            job['status'] not in ('ready', 'canceled') or job.get('error')):
        warning = '自动覆盖层状态无法核实'
    elif snapshot['saved'] and not row:
        warning = '有保存记录但无当前草稿'
    elif not canvas or canvas.get('unfinished', True):
        warning = '画布有未完成操作或缺少画布快照'
    if warning:
        return occupied, warning + '，仅统计普通草稿重叠，可新增未知。'
    if snapshot['pending']:
        for candidate in job['candidates']:
            check()
            if candidate['status'] in UNRESOLVED:
                window, mask = rle_window(candidate['rows'], shape)
                occupied[window] |= mask
    return occupied, ''
