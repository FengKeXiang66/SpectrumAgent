"""Project existing operations without invoking dispatch, by_card, query or reconcile."""
from collections import Counter
import json

from spectrumagent import projects
from spectrumagent.actions.service import OperatorActions
from spectrumagent.preprocess.retry import action_parent
from .observations import digest
from .task_index import INVALID, LIMIT, record, stamp, date

BATCH = 'preprocess.run_batch'
DRAFT = ('preprocess.draft_execute', 'preprocess.draft_retry')
CHANNELS = {'native-extraction':'光谱提取', 'native-csv':'CSV 导入',
            'native-csv-preprocessing':'CSV 预处理', 'native-csv-modeling':'CSV 建模',
            'native-prediction':'预测', 'agent-chat':'业务操作'}
REASONS = {'PREPROCESS_RUN_FAILED':'预处理失败', 'INVALID_REQUEST':'输入不符合要求',
           'ANNOTATION_NOT_FOUND':'标注不可用', 'DATASET_NOT_FOUND':'数据不可用',
           'ACTION_STALE':'执行依据已变化', 'SESSION_SOURCE_MISMATCH':'来源变化'}
MAX_MEMBERS = 4096


def _cube(db, tools, cube):
    projects.require(db, 'cube', cube)
    if tools.work and not db.execute('SELECT 1 FROM agent_session_member WHERE session_id=? AND cube_id=?',
                                     (tools.session_id, cube)).fetchone():
        raise ValueError()


def _stage(db, tools, project, ref):
    from spectrumagent.tasks import Caller
    from spectrumagent.tasks.service import digest as signature
    from spectrumagent.tasks.ledger import row
    raw = row(db, ref)
    intent = json.loads(raw['document_json'])['intent']
    caller = Caller.model_validate(intent['caller'])
    if (tools.work or caller.project_id != project or caller.session_id != tools.session_id
            or caller.principal != 'authenticated-desktop-user' or caller.channel not in CHANNELS
            or signature(intent) != raw['intent_sha256']
            or raw['kind'] != 'stage.' + intent['operation']['canonical_id']):
        raise ValueError()
    # Same immutable caller check as TaskProtocol.query. Never reconstruct an executor.
    tools.service.csv_draft_protocol._record(db, caller, ref)
    return caller.channel, intent['draft']['revision'], raw['intent_sha256']


def _action(db, tools, ref, submission):
    action = OperatorActions.read_in(db, tools.session_id, submission)
    binding = json.loads(action['binding_json'])
    if (action['operation_id'] != ref or binding['session_id'] != tools.session_id
            or binding['project_id'] != action['project_id']):
        raise ValueError()
    OperatorActions._input_scope(db, tools.session_id, binding['inputs'])
    return action


def operations(db, tools, project):
    sid = tools.session_id
    # Exclude only actual descendants, including attempts whose member link hasn't been written yet.
    rows = db.execute("""SELECT operation_id,submission_ref,action_ref,status,created_at,kind,
            payload_sha256,authorization_source,run_id FROM business_operation o
        WHERE owner_session_id=? AND NOT (authorization_source='ui_operator_action' AND kind='preprocess.run')
        AND NOT EXISTS (SELECT 1 FROM business_operation p WHERE p.submission_ref=o.submission_ref
            AND p.owner_session_id=o.owner_session_id AND (
              (o.kind='preprocess.run' AND p.kind IN ('preprocess.run_batch','preprocess.compare')
               AND substr(o.action_ref,1,length(p.action_ref)+1)=p.action_ref||'.') OR
              (o.kind='preprocess.run_batch' AND p.kind IN ('preprocess.draft_execute','preprocess.draft_retry')
               AND (o.action_ref=p.action_ref||'.batch' OR
                    substr(o.action_ref,1,length(p.action_ref)+13)=p.action_ref||'.batch.retry:'))))
        ORDER BY o.rowid DESC LIMIT ?""", (sid, LIMIT))
    for ref, submission, slot, status, created, kind, signature, source, run in rows:
        try:
            evidence = [submission, slot, kind, signature, source, run]
            domain, label, rev, parent, cancel = 'operation', None, None, '', False
            if kind.startswith('operator.'):
                action = _action(db, tools, ref, submission)
                if action['kind']=='operator_add_to_plan':
                    continue
                if source != 'ui_operator_action' or kind != 'operator.'+action['kind'].removeprefix('operator_'):
                    continue
                domain, rev = 'operator', action['plan_revision']
                evidence.extend([action['card_id'], action['intent_sha256'], action['binding_json']])
            elif kind.startswith('stage.'):
                channel, rev, proof = _stage(db, tools, project, ref)
                evidence.append(proof)
                label = CHANNELS[channel]
                if channel == 'native-csv-preprocessing':
                    domain = 'preprocess'
                if channel == 'native-prediction':
                    domain, label = 'prediction', '独立预测'
                    cancel = bool(db.execute("""SELECT 1 FROM business_operation_event
                        WHERE operation_id=? AND stage='prediction_cancel_requested'""",(ref,)).fetchone())
            elif kind in (*DRAFT, BATCH, 'preprocess.run', 'preprocess.compare'):
                domain = 'preprocess'
                if run:
                    projects.require(db, 'preprocess', run)
                    _cube(db, tools, db.execute('SELECT cube_id FROM preprocess_run WHERE id=?',(run,)).fetchone()[0])
                if kind == 'preprocess.compare':
                    label = '预处理比较'
                if kind == BATCH:
                    parent = action_parent(slot)
                if kind == DRAFT[1]:
                    child = _batch(db, sid, submission, slot, kind)
                    parent = action_parent(child[0]) if child else None
            elif kind.startswith('preprocess.'):
                label = '配方操作'
            else:
                # Unknown kinds may have a different ownership protocol.
                continue
            request = source.removeprefix('user_request:') if source.startswith('user_request:') else ''
            yield record(domain, ref, status, created, evidence, label=label, revision=rev,
                         parent=parent, request=request, cancel=cancel, extra='（重试）' if parent else '')
        except INVALID:
            continue


def _batch(db, sid, submission, slot, kind):
    name = slot+'.batch' if kind in DRAFT else slot
    rows = db.execute("""SELECT action_ref,status,receipt_json FROM business_operation
         WHERE owner_session_id=? AND submission_ref=? AND kind='preprocess.run_batch'
         AND (action_ref=? OR substr(action_ref,1,length(?)+7)=?||'.retry:') LIMIT 2""",
         (sid, submission, name, name, name)).fetchall()
    if len(rows) == 1 and bool(action_parent(rows[0][0])) == (kind == DRAFT[1] or bool(action_parent(slot))):
        return rows[0]
    return None


def _members(db, tools, submission, slot, kind, raw):
    sid = tools.session_id
    if kind.startswith('operator.'):
        rows = db.execute("""SELECT m.ordinal,m.status,m.error_json,m.operation_id,m.run_id,
                o.operation_id,o.status,o.run_id,r.status,m.resource_id,r.cube_id,m.recipe_version_id,r.recipe_version_id
            FROM operator_action_member m LEFT JOIN business_operation o ON o.submission_ref=m.action_id
            AND o.action_ref='0.member:'||m.member_id AND o.owner_session_id=? AND o.kind='preprocess.run'
            LEFT JOIN preprocess_run r ON r.id=o.run_id WHERE m.action_id=? ORDER BY m.ordinal LIMIT ?""",
            (sid, submission, MAX_MEMBERS+1))
        for n, state, error, child, run, actual, status, linked, saved, cube, origin, recipe, version in rows:
            _cube(db, tools, cube)
            if ((child and child != actual) or (run and run != linked)
                    or linked and (cube != origin or recipe != version)
                    or state=='succeeded' and (not run or not child or saved!='succeeded' or status!='succeeded')
                    or state=='calling' and status in ('succeeded','failed','needs_reconciliation')):
                state = 'needs_reconciliation'
            yield n, state, json.loads(error or '{}').get('error')
        return
    if raw and kind == 'preprocess.compare':
        # Compare receipts contain run identities, not a batch member manifest.
        runs = json.loads(raw)['runs']
        if len(runs) > MAX_MEMBERS:
            raise ValueError()
        for index, run in enumerate(runs):
            saved = db.execute("""SELECT r.cube_id, r.status, o.status, r.recipe_version_id
                FROM business_operation o JOIN preprocess_run r ON o.run_id=r.id
                WHERE o.owner_session_id=? AND o.submission_ref=? AND o.action_ref=?
                AND o.kind='preprocess.run' AND r.id=?""",
                (sid, submission, slot+'.'+str(index), run['id'])).fetchone()
            if not saved:
                raise ValueError()
            _cube(db, tools, saved[0])
            status = run['status']
            if saved[1:] != (status, status, run['recipe_version_id']):
                status = 'needs_reconciliation'
            yield index+1, status, (run.get('error') or {}).get('error')
        return
    if raw:
        receipt = json.loads(raw)
        items = receipt.get('items', [])
        if len(items)>MAX_MEMBERS or receipt.get('truncated'):
            raise ValueError()
        for n, item in enumerate(items, 1):
            _cube(db, tools, item['cube_id'])
            state, code = item['status'], item.get('error_code')
            if state=='succeeded' or item.get('run_id'):
                row = db.execute("""SELECT r.cube_id,r.status,o.status FROM preprocess_run r
                    JOIN business_operation o ON o.run_id=r.id WHERE o.owner_session_id=? AND r.id=?
                    AND o.submission_ref=? AND o.action_ref=? AND o.kind='preprocess.run'""",
                    (sid,item.get('run_id'),submission,slot+'.'+str(n-1))).fetchone()
                if row != (item['cube_id'],state,state):
                    state = 'needs_reconciliation'
            if code and code.startswith('OPERATION_'):
                state = 'needs_reconciliation'
            yield n, state, code
        return
    for action, state, cube, saved in db.execute("""SELECT o.action_ref,o.status,r.cube_id,r.status
            FROM business_operation o JOIN preprocess_run r ON r.id=o.run_id
            WHERE o.owner_session_id=? AND o.submission_ref=? AND o.kind='preprocess.run'
            AND substr(o.action_ref,1,length(?)+1)=?||'.' ORDER BY o.rowid LIMIT ?""",
            (sid,submission,slot,slot,MAX_MEMBERS+1)):
        _cube(db, tools, cube)
        index = action[len(slot)+1:]
        if index.isdecimal():
            yield int(index)+1, state if state==saved or state in ('registered','running') else 'needs_reconciliation', None


def details(db, tools, item, inquiry, result):
    sid, ref = tools.session_id, item.fact.reference
    submission, slot, status, kind, run, raw, updated = db.execute("""SELECT submission_ref,action_ref,
        status,kind,run_id,receipt_json,updated_at FROM business_operation
        WHERE operation_id=? AND owner_session_id=?""", (ref,sid)).fetchone()
    result['recorded_at'] = date(stamp(updated))
    if status != item.fact.status:
        raise ValueError()
    if kind.startswith('stage.'):
        started = db.execute("""SELECT 1 FROM business_operation_event WHERE operation_id=?
            AND stage='execution_started' LIMIT 1""",(ref,)).fetchone()
        return '有执行开始记录。' if started else '未查到执行开始记录。'
    if run:
        projects.require(db, 'preprocess', run)
        row = db.execute('SELECT status FROM preprocess_run WHERE id=?',(run,)).fetchone()
        if not row or row[0]!=status:
            result['evidence_conflict'] = True
            return '运行记录与受理记录尚未核对一致。'
        return '运行记录一致，产物可访问性未核实。'
    note = ''
    if item.kind == 'operator':
        action = _action(db, tools, ref, submission)
        result['action_status'] = action['status']
        if action['status'] != ('accepted' if status=='registered' else status):
            result['evidence_conflict'] = True
            note = '算子与操作状态不一致，待核对。'
    elif kind in (*DRAFT, BATCH):
        batch = _batch(db, sid, submission, slot, kind)
        if not batch:
            return '尚无可核实的批次成员回执。'
        slot, attempt_status, raw = batch
        if attempt_status != status:
            result['evidence_conflict'] = True
            note = '提交与批次状态不同，待核对。'
        if item.parent:
            original = db.execute("""SELECT receipt_json FROM business_operation WHERE submission_ref=?
                AND owner_session_id=? AND kind='preprocess.run_batch' AND instr(action_ref,'.retry:')=0 LIMIT 2""",
                (item.parent,sid)).fetchall()
            if len(original)==1 and original[0][0]:
                rows = json.loads(original[0][0])['items']
                if len(rows)>MAX_MEMBERS:
                    raise ValueError()
                for row in rows:
                    _cube(db, tools, row['cube_id'])
                note += f"原批次 {len(rows)} 项，当时失败 {sum(i['status']=='failed' for i in rows)} 项。"
    elif kind != 'preprocess.compare':
        return ''
    members = list(_members(db, tools, submission, slot, kind, raw))
    if (not members or len(members)>MAX_MEMBERS or len({n for n, _, _ in members}) != len(members)
            or any(state not in ('pending','calling','running','registered','needs_reconciliation',
                                 'succeeded','failed','canceled','cancelled','not_attempted')
                   for _,state,_ in members)):
        return note+'成员范围暂无法核实。'
    counts = Counter(m[1] for m in members)
    complete = item.kind=='operator' or bool(raw)
    if complete and status=='succeeded' and counts['succeeded']!=len(members):
        result['evidence_conflict'] = True
    done = counts['succeeded']+counts['failed']
    result.update(done=done, succeeded=counts['succeeded'], failed=counts['failed'],
                  processing=counts['calling']+counts['running'], pending=counts['pending'],
                  unresolved=counts['needs_reconciliation'], canceled=counts['canceled']+counts['cancelled'],
                  untouched=counts['not_attempted']+counts['pending'])
    if complete:
        result['total'] = len(members)
    denominator = f'/{len(members)}' if complete else '（仅已登记成员，总数未知）'
    note += f"本次已处理 {done}{denominator} 项，成功 {counts['succeeded']}，失败 {counts['failed']}。"
    categories = [('pending','未尝试'),('not_attempted','未尝试'),('canceled','已取消'),('cancelled','已取消'),
                  ('calling','调用中'),('running','最后记录处理中'),
                  ('registered','已登记'),('needs_reconciliation','待核对')]
    parts = [f'{label} {counts[key]}' for key,label in categories if counts[key]]
    if parts:
        note += '，'.join(parts)+'。'
    if inquiry.detail=='errors':
        failed = [(n, REASONS.get(code,'原因待核实')) for n,s,code in members if s=='failed']
        page = inquiry.page
        result.update(pages=max(1,(len(failed)+5)//6),page=page,page_binding=digest(failed))
        if (page > result['pages'] or page<1 or inquiry.basis=='prior'
                and inquiry.previous.get('page_binding') not in (None,digest(failed))):
            result['page_changed'] = True
            return note+'失败列表或页码已变化，请从第一页重新查询。'
        if failed:
            note += f"失败项第 {page}/{result['pages']} 页。" + '，'.join(
                f'第 {n} 项（{reason}）' for n,reason in failed[(page-1)*6:page*6])+'。'
    return note
