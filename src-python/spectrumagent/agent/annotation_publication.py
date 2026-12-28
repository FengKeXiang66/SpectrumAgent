"""Publish a verified annotation candidate and its native receipt exactly once."""
from contextlib import nullcontext
import json
from time import monotonic

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.annotation import mapping_store, folders
from spectrumagent.annotation.labels import LabelStore
from spectrumagent.annotation.mapping import MappingPlan
from spectrumagent.experiments.session_state import _intake_document
from . import annotation_dialogue as dialogue, context, reference_dialogue, route_trace
from .annotation_selection import invalid
from .llm import require_safe_record
from .skill import _write


def _verify(turn, db, review):
    data = review.data
    project = projects.current(db)
    if data.get('project', data.get('project_id')) != project:
        raise projects.denied()
    if any(code not in turn.live.samples or turn.live.samples[code][2] <= monotonic()
           for code in data.get('handles', ())):
        raise invalid('参考区域引用已过期，请重新查看目录。')
    if review.kind == 'automatic':
        from .automatic_dialogue import verify_preview
        verify_preview(turn, db, review)
    elif review.kind == 'mapping':
        (slot, previous, candidate, identity), = turn.mapping
        if mapping_store.current_preview(*slot) is not previous or candidate.expires <= monotonic():
            raise invalid()
        selection = dialogue.full_batch(db, turn.service, turn.sid, turn.intake, turn.check, preview=turn)
        scope = mapping_store.Scope(db, LabelStore(turn.service.database), project, turn.sid,
                                    data['intake_id'], turn.check)
        _, _, _, current = scope.run(MappingPlan.model_validate(candidate.plan))
        if folders.digest([current, turn.sid, selection]) != identity:
            raise invalid('映射来源已变化，请重新预览。')
    elif review.kind == 'labels':
        if (dialogue.labels_snapshot(db, project) != data['stamp'] or
                dialogue.scope_ref(db, turn.service, turn.sid, turn.check, project_labels=True)[0] != data['selection']):
            raise invalid('标签或选择已变化，请重新预览。')
    elif review.kind == 'permission':
        reference_dialogue.check_sources(turn.service, db, turn.sid, data['cubes'], turn.check)
        if data.get('proposed'):
            from spectrumagent.annotation.references import test_binding
            if test_binding(db, data['proposed'], 'object') != data['use_binding']:
                raise invalid('独立测试用途或分组已变化，请重新预览。')
        if (not data['cubes'] <= reference_dialogue.allowed(db, turn.sid)
                or reference_dialogue.stamp(db, project, data['cubes']) != data['stamp']):
            raise invalid('参考区域已变化，请重新核对。')
    elif review.kind in ('freeze', 'reuse'):
        reference_dialogue.round_guard(turn, data)(db)
        if review.kind == 'reuse':
            reference_dialogue.validate_round(turn.service, db, turn.sid, data['token'],
                                              data['targets'], check=turn.check, preview=True)
        elif reference_dialogue.stamp(db, project, data['sources']) != data['stamp']:
            raise invalid('参考来源已变化，请重新预览。')
    else:
        raise invalid()


def publish(turn, row, name, arguments, summary, answer, latency=0, call_id=None):
    """No live pointer changes before all fallible work and the SQLite commit."""
    from .state import _now
    from . import step_plan
    store, sid = turn.machine.store, turn.sid
    stage = summary['stage']
    preview = stage == 'preview'
    sam_context = stage in ('scope','details') and name == 'automatic.plan'
    browse = stage in ('view', 'catalog') and name in ('labels.plan', 'mapping.plan')
    candidate = turn.state.peek() if preview else None
    require_safe_record(answer)
    if preview and (not candidate or candidate is turn.before or candidate.data.get('blocked')):
        raise invalid()
    with dialogue.LOCK, connect_database(store.database) as db:
        turn.check()
        if anchor_changed(turn):
            raise invalid('方案或目录已更换，请核对最新卡片。')
        selection = (turn.service.selections.publish_plan(*turn.range)
                     if preview and turn.range else nullcontext())
        mapping = mapping_store.publish_plan(turn.mapping) if preview and turn.mapping else nullcontext()
        with selection, mapping:
            with _write(db):
                old = db.execute('SELECT context_json FROM agent_session WHERE id=? AND project_id=?',
                                 (sid, projects.current(db))).fetchone()
                if (not old or json.loads(old[0]) != turn.memory or
                        turn.service._scope_in(db, sid) != turn.machine.tools.binding or
                        dialogue.membership(turn.machine, db) != turn.members or
                        (_intake_document(db, sid) or {}) != turn.intake):
                    raise invalid('会话、导入批次或范围已变化，请重新核对。')
                request = step_plan.current_request(sid)
                if call_id is not None and request and step_plan.read_in(db, sid) != request.record:
                    raise invalid('逐步计划已变化，请核对当前步骤。')
                if name == 'labels.plan' and stage == 'rename':
                    draft = turn.rename_preview
                    if not draft or dialogue.labels_snapshot(db, projects.current(db)) != draft['stamp']:
                        raise invalid('标签已更新，请重新预览。')
                    document = dict(turn.intake, rename_preview=draft)
                    db.execute('UPDATE dataset_intake SET document_json=? WHERE session_id=?',
                               (json.dumps(document, ensure_ascii=False), sid))
                if sam_context:
                    from .sam_transfer import validate
                    validate(turn, db, turn.state.sam_choice)
                if preview:
                    candidate.members = turn.members
                    if candidate.kind=='automatic':
                        candidate.data['preview_request'] = str(turn.machine.request_id)
                    _verify(turn, db, candidate)
                    memory = context.observe(turn.memory, name, arguments,
                                             dict(summary, review_ref=candidate.ref), row['id'])
                    if turn.range:
                        memory['annotation_chosen'] = turn.chosen
                    if turn.range or (candidate.kind=='mapping' and turn.fresh_batch):
                        memory.pop('annotation_scope_expired', None)
                    store.save_context_in(db, sid, memory)
                step = store.add_step_in(db, row, name, arguments, 'ok', summary, latency, call_id)
                if not db.execute("""UPDATE agent_round SET assistant_content=?,status='done'
                    WHERE id=? AND session_id=? AND status='running' AND assistant_content IS NULL""",
                    (answer, row['id'], sid)).rowcount:
                    raise invalid()
                db.execute('UPDATE agent_session SET updated_at=? WHERE id=?', (_now(), sid))
                turn.check()
                if preview and turn.mapping and turn.mapping[0][2].expires <= monotonic():
                    raise invalid()
                if preview and turn.range and min(item.expires for item in turn.range) <= turn.service.selections.clock():
                    raise invalid()
                if anchor_changed(turn) or preview and turn.state.peek() is not candidate:
                    raise invalid()
            if preview:
                turn.state.control = turn.live.control
                turn.service.annotation_dialogue[sid] = turn.state
                turn.live = turn.state
            elif sam_context:
                turn.live.sam_choice = turn.state.sam_choice
            elif browse:
                turn.live.view = turn.state.view
        route_trace.planning('published' if preview else 'observed', stage)
        return step


def anchor_changed(turn):
    return dialogue.anchor(turn.live) != turn.anchor or turn.live.peek() is not turn.before
