"""Desktop-only band actions. A durable receipt shares the draft's edit transaction."""
from hashlib import sha256
import json

from backend.database import connect_database
from spectrumagent.annotation import band_selection as bands, band_strokes, band_trials as trials, image_class
from spectrumagent.annotation.mapping_store import preview_lock
from spectrumagent.annotation.raster import decode_rle
from spectrumagent.data import DataError
from . import band_snapshot
from .band_trials import checker, EXPIRED
from .llm import sensitive
from .sessions import digest

APPLY = 'band_trial_apply'
SELECT = 'band_trial_select'


def committed(database, sid, request):
    with connect_database(database) as db:
        events = [(k, json.loads(raw)) for k, raw in db.execute("""
            SELECT kind,payload_json FROM agent_session_event
            WHERE session_id=? AND request_id=? AND origin='business_receipt'
            AND source_key IN (?,?) ORDER BY seq""", (sid, request, request+':0', request+':1'))]
    if len(events) == 2 and events[0][1].get('tool') in (APPLY, 'band_validation_start') and events[1][0] == 'done':
        return events


def processed(tools, group):
    """Recover the historical fact even when the in-memory authority has gone."""
    from spectrumagent import projects
    tools.resolve('annotations.band_preview')
    with connect_database(tools.service.database) as db:
        row = db.execute("""SELECT e.payload_json FROM agent_session_event e
            JOIN agent_session s ON s.id=e.session_id JOIN desktop_project p ON p.project_id=s.project_id
            WHERE e.session_id=? AND s.project_id=? AND p.singleton=1 AND e.kind='step'
            AND e.origin='business_receipt' AND json_extract(e.payload_json,'$.tool')=?
            AND json_extract(e.payload_json,'$.result_summary.band_group')=? LIMIT 1""",
            (tools.session_id, projects.current(db), APPLY, group)).fetchone()
        if row:
            return json.loads(row[0])['result_summary']


def authorize(tools, action, entry):
    cache = tools.service.band_trials
    if cache.get(tools, action['group']) is not entry or not entry.current:
        raise trials.Problem(EXPIRED)
    if not action.get('apply_ref') or entry.grants.get(action['letter']) != action['apply_ref']:
        raise trials.Problem('该项没有有效应用凭据，请核对可新增量并重新试算。')
    workspace = tools.annotation_workspace
    cache.check_strokes(entry, workspace)
    canvas = workspace.get('band_canvas')
    if not canvas or canvas.get('unfinished', True) or not canvas.get('label_id') or workspace.get('canvas_detached'):
        raise trials.Problem('请完成画布操作并选择目标类别，再重新试算。')
    resources = tools.annotations.resources
    if resources is None or not resources.focused(tools.session_id, workspace.get('cube_id')):
        raise trials.Problem('画布已脱离，请在当前标注图重新试算。')
    tools.resolve('annotations.apply_candidate')
    if tools.work:
        raise trials.Problem('请在当前项目全局会话操作标注草稿。')


def persist(tools, action, entry, snapshot, mask, evidence, check):
    from .session_history import SessionHistory
    workspace = tools.annotation_workspace
    cube, canvas = workspace['cube_id'], snapshot['canvas']
    sid, request = tools.session_id, tools.request_id
    label, before = canvas['label_id'], canvas['revision']
    expected = digest(dict(ui_action=action, workspace=workspace))

    def verify(db):
        check()
        authorize(tools, action, entry)
        claimed = db.execute("""SELECT 1 FROM agent_session_request WHERE session_id=? AND request_id=?
            AND payload_hash=? AND input_kind='ui_action' AND status='running' AND boot_id=?""",
            (sid, request, expected, tools.service.boot_id)).fetchone()
        if not claimed or not entry.published(db, action['group'], tools.service.boot_id):
            raise trials.Problem(EXPIRED)
        band_snapshot.read(tools, workspace, check, entry.snapshot, transaction=db)

    def receipt(db, document, revision):
        row = db.execute('SELECT revision,document_json FROM annotation_draft WHERE cube_id=?', (cube,)).fetchone()
        saved = db.execute('SELECT id,version_no FROM annotation_version WHERE cube_id=? ORDER BY version_no DESC LIMIT 1',
                           (cube,)).fetchone()
        if not row or row[0] != revision or revision != before + 1 or saved != snapshot['saved']:
            raise trials.Problem(band_snapshot.STALE)
        actual = json.loads(row[1])
        region = actual['regions'][-1]
        added = decode_rle(region['geometry']['rows'], mask.shape)
        count = int(added.sum())
        if (document != actual or region['op'] != 'add' or
                image_class.document_target(db, cube, actual) != label or
                count != evidence['available'] or sha256(added).hexdigest() != evidence['available_hash']):
            raise trials.Problem('草稿读回与试算不一致，本次编辑已取消。')
        summary = dict(stage='applied', evidence=entry.result.get('evidence', 'L0'), band_group=action['group'], letter=action['letter'], cube_id=cube,
                       image=snapshot['image'], label=snapshot['label'], label_id=label, before=before,
                       revision=revision, added=count, saved_version=saved[1] if saved else None)
        events = [('step', dict(seq=1, tool=APPLY, status='ok', operation_receipt=True, result_summary=summary)),
                  ('done', dict(content=f"{summary['evidence']} · {snapshot['image']} · {action['letter']} → {snapshot['label']}，实际新增 "
                     f"{count} 像素。草稿修订 {before} → {revision}，可撤销。正式版本未变，请另行保存。",
                     step_count=1, request_status='finished', reply_status='replied', task_result='applied'))]
        for i, (kind, payload) in enumerate(events):
            if sensitive(payload):
                raise trials.Problem('无法安全记录回执，本次编辑已取消。')
            SessionHistory._append(db, sid, kind, payload, request, origin='business_receipt',
                                   source_key=f'{request}:{i}')
        check()
        authorize(tools, action, entry)

    params = bands.Parameters.model_validate(evidence['params'])
    row = next(r for r in entry.result['rows'] if r['letter'] == action['letter'])
    origin = bands.provenance(snapshot['project'], cube, before, label, snapshot['ds'], snapshot['info'],
                              snapshot['source'], params, row)
    if entry.snapshot.get('strokes'):
        local = evidence['local']
        origin['pick_count'] = len(origin.pop('picks'))
        origin.update(stroke_preference=local['preference'], suggested_threshold=local['suggested'],
                      threshold_mode=evidence['threshold_mode'])
        if evidence['threshold_mode'] == 'strokes':
            origin['threshold_method'] = 'stroke_weighted_v1'
    origin.update(choice='band_trial', threshold_source=evidence['source'], evidence_level=entry.result.get('evidence', 'L0'),
                  protected_occupancy=entry.parameters['occupancy'], protect_automatic=True,
                  available_hash=evidence['available_hash'])
    tools.annotations.edit(cube, mask, action='confirm', label_id=label, source='algorithm',
                           provenance=origin, expected_revision=before, before_write=verify,
                           after_edit=receipt, return_snapshot=False)


def apply(tools, action):
    service, workspace = tools.service, tools.annotation_workspace
    cache = service.band_trials
    entry = cache.get(tools, action['group'])
    check = checker(tools)
    if not cache.compute_lock.acquire(blocking=False):
        raise trials.Problem('正在计算另一组方案，请稍后核对当前草稿。')
    try:
        with service.registry.recycle.coordinator.job():
            authorize(tools, action, entry)
            strokes = entry.snapshot.get('strokes', False)
            snapshot = band_snapshot.read(tools, workspace, check, strokes=strokes)
            if snapshot['binding'] != entry.snapshot['binding'] or snapshot['blocked']:
                raise trials.Problem(snapshot['blocked'] or band_snapshot.STALE)
            ds = snapshot['ds']
            letter = action['letter']
            evidence = entry.parameters['schemes'][letter]
            params = bands.Parameters.model_validate(evidence['params'])
            row = next(r for r in entry.result['rows'] if r['letter'] == letter)
            resources = tools.annotations.resources
            amount = 80 * ds.shape[0] * ds.shape[1] + 32 * 1024**2
            with resources.lease(workspace['cube_id'], required=False, restore=False), resources.temporary(amount):
                occupied, warning = band_snapshot.occupancy(snapshot, check)
                if warning or sha256(occupied).hexdigest() != entry.parameters['occupancy']:
                    raise trials.Problem(warning or band_snapshot.STALE)
                mode = trials.threshold_method(params, row['source'])
                if (mode != row.get('threshold_mode', mode) or strokes != (entry.result.get('evidence') == 'L1')
                        or strokes != ('local' in row)
                        or params.band not in trials.channels(ds, snapshot['info']) or params.band != row['channel']['index']):
                    raise trials.Problem(band_snapshot.STALE)
                schemes = entry.parameters['schemes']
                study = band_strokes.Study(snapshot, check, verify_bands={
                    v['params']['band'] for v in schemes.values()}) if strokes else None
                plane = bands.read_plane(ds, params.band, check=check)
                candidates, selected, mask, stats, proof = trials.evaluate(plane, params, occupied, row['source'])
                if study:
                    sample = study.sample(params.band, plane, params.polarity, evidence['local']['preference'])
                    study.evaluate(letter, sample, params, selected, stats, proof, mode)
                    study.verify_shared(entry.result, schemes, row)
                    if study.raw != (entry.result['drawn_target'], entry.result['drawn_background']):
                        raise trials.Problem(band_snapshot.STALE)
                if (not proof['available'] or proof['unmatched_picks'] or proof != evidence or any(row[k] != v for k, v in stats.items())
                        or row['selection'] != dict(min_area=params.min_area, polarity=params.polarity,
                                                   fill=params.fill, picks=len(params.picks))):
                    raise trials.Problem('原图重算与所示方案不一致，请重新试算。')
                del plane, candidates, selected, occupied
                # Rehash after reading pixels, outside the SQLite write lock.
                if band_snapshot.read(tools, workspace, check, strokes=strokes)['binding'] != entry.snapshot['binding']:
                    raise trials.Problem(band_snapshot.STALE)
                # Other canvas operations can take preview_lock before an engine lease.
                if not preview_lock.acquire(blocking=False):
                    raise trials.Problem('画布正在切换或核对其他操作，请稍后重新核对。')
                try:
                    persist(tools, action, entry, snapshot, mask, evidence, check)
                    with cache.lock:
                        for old in cache.owned(tools).values():
                            old.current = False
                            old.grants.clear()
                            old.selected = None
                finally:
                    preview_lock.release()
    finally:
        cache.compute_lock.release()


def dispatch(machine, action):
    tools = machine.tools
    if action['kind'] == SELECT:
        try:
            group, letter = action['group'], action['letter']
            cache = tools.service.band_trials
            view = cache.view(tools, tools.annotation_workspace, group)
            if letter not in cache.get(tools, group).parameters['schemes']:
                raise trials.Problem('请选择已成功的方案。')
            tools.band_preference = group, letter, True
            yield 'step', dict(seq=1, tool=SELECT, status='ok', operation_receipt=True,
                               result_summary=dict(band_group=group, letter=letter, evidence=view.get('evidence', 'L0')))
            yield 'done', dict(content=f'已选择 {letter} 作为续改基准，请说明要改的参数。草稿未变。',
                               task_result='observed', step_count=1, request_status='finished', reply_status='replied')
        except (DataError, trials.Problem, ValueError, OSError):
            yield 'error', dict(code='BAND_STALE', detail=EXPIRED)
        return

    failure = band_snapshot.STALE
    try:
        apply(tools, action)
    except trials.Problem as exc:
        failure = str(exc)
    except (MemoryError, DataError) as exc:
        if isinstance(exc, MemoryError) or exc.code == 'CACHE_MEMORY_BUDGET':
            failure = '内存预算不足，请减小图像或释放资源后重新试算。'
    except Exception:
        failure = '执行中断，请先核对历史回执与草稿。不会自动重做。'
    try:
        events = committed(tools.service.database, tools.session_id, tools.request_id)
    except Exception:
        events = None
        failure = '回执暂不可读，提交状态待核对。请刷新会话和画布，勿重复提交。'
    if events:
        yield from events
    else:
        yield 'error', dict(code='BAND_APPLY_UNVERIFIED', detail=failure)
