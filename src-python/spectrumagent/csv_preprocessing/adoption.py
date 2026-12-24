"""CSV V3 draft-only transfer. No native authorization, review or publication."""
import json
from types import SimpleNamespace
from uuid import uuid4

from spectrumagent.clarification import evaluate
from spectrumagent.clarification.schema import Draft, InputRef, Parameter, Scope
from spectrumagent.tasks.service import digest
from spectrumagent.preprocess import submissions
from spectrumagent.preprocess.preview import Invalid
from .engine import compile_plan
from .models import MODELS, REQUEST_MODELS, key
from .service import OP, PROVIDER, content, requires_confirmation


def values(document):
    return {k:p.value for k,p in document.parameters.items()}


def steps(document):
    raw = values(document)
    return [dict(op=op, version=1, params={name:raw[key(i,op,name)]
            for name in MODELS[op].model_fields if name not in ('op','source') and key(i,op,name) in raw})
            for i,op in enumerate(raw.get('order', []))]


def target(db, service, project, owner, binding):
    service._owner(db, project, owner)
    if db.execute("""SELECT 1 FROM business_operation WHERE owner_session_id=?
                     AND status NOT IN ('succeeded','failed')
                     UNION ALL SELECT 1 FROM csv_user_operation u
                     WHERE u.project_id=? AND u.session_id=?
                     AND (u.authorized_sha256 IS NOT NULL OR u.authorization_json IS NOT NULL)
                     AND NOT EXISTS (SELECT 1 FROM business_operation_intent i WHERE i.execution_ref=u.reference)""",
                  (owner,project,owner)).fetchone():
        raise Invalid('会话另有未决操作，请先核对原任务。')
    draft = service.read_active_in(db, project, owner)
    if not draft:
        return None
    if (draft.provider_id != PROVIDER or draft.operation != OP or draft.field_version != 1
            or draft.problem or draft.proposal or draft.status in ('cancelled','stale','uncertain')
            or any(p.verification in ('stale','proposed') for p in draft.parameters.values())):
        raise Invalid('已有其他活动配置、待确认修改或失效字段，请先核对原配置。')
    rows = db.execute("""SELECT u.reference,u.source_id,u.authorized_sha256,u.authorization_json,
            s.input_sha256,s.document_json,i.operation_id
        FROM csv_user_operation u JOIN csv_intake_source s
          ON s.id=u.source_id AND s.project_id=u.project_id AND s.session_id=u.session_id
        LEFT JOIN business_operation_intent i ON i.execution_ref=u.reference
        WHERE u.project_id=? AND u.session_id=? AND u.draft_id=? LIMIT 2""",
        (project, owner, draft.scope.draft_id)).fetchall()
    if len(rows) != 1:
        raise Invalid('原表操作绑定不唯一，请核对原配置。')
    ref, source, authorized, grant, sha, raw, operation = rows[0]
    if (ref != 'csv-ui:'+source or json.loads(raw) != binding or sha != digest(binding)
            or draft.inputs != [InputRef(reference_id=source,kind='registered-csv-v3',content_sha256=sha)]):
        raise Invalid('当前配置不属于这张不可变表，不能切换或覆盖。')
    if authorized or grant or operation:
        raise Invalid('原操作已经授权或提交，请先核对原任务。')
    return draft


def parameter(value):
    return Parameter(value=value, source='user', verification='accepted',
                     evidence='Explicit chat adoption of displayed trial configuration only')


def prepare(db, service, meta, owner, selected, requested, name, ids=None):
    project = meta['project']
    data = SimpleNamespace(record=meta['table_record'], metadata=meta['table'])
    binding = dict(kind='csv-preprocessing', input=content(data))
    original = target(db, service, project, owner, binding)
    repeat = requires_confirmation(data)
    if original:
        draft = original.model_copy(deep=True)
        current = values(original)
        if name and name != current.get('name'):
            raise Invalid('已有配置，采用不会重命名或另建配置。')
        if (current.get('requires_reprocess_confirmation') is not repeat
                or original.parameters['requires_reprocess_confirmation'].verification != 'verified_metadata'
                or current.get('precision') not in ('float64','float32_lossy')):
            raise Invalid('请先核实原配置的处理历史和精度，不能自动补签。')
        if current['precision'] == 'float32_lossy' and original.parameters['precision'].verification != 'accepted':
            raise Invalid('请先在原配置明确有损精度。')
        draft.revision += 1
    else:
        if not name:
            raise Invalid('新建独立 CSV 预处理配置草稿，输出数据集叫什么？')
        identifier, source = ids or (str(uuid4()), str(uuid4()))
        draft = Draft(scope=Scope(project_id=project,session_id=owner,draft_id=identifier),
                      provider_id=PROVIDER,field_version=1,operation=OP,
                      inputs=[InputRef(reference_id=source,kind='registered-csv-v3',content_sha256=digest(binding))],
                      parameters=dict(name=parameter(name),precision=Parameter(value='float64',
                          source='deterministic',verification='derived',evidence='CSV V3 lossless default'),
                          requires_reprocess_confirmation=Parameter(value=repeat,source='trusted_metadata',
                          verification='verified_metadata',evidence='Immutable CSV processing and fitting history')))
    before = steps(original) if original else []
    order = [s['op'] for s in selected]
    if not order:
        raise Invalid('独立 CSV 配置至少需要一个已试算步骤。')
    # Compile against the entire real grid, never a display slice or per-step surrogate.
    desired = dict(order=order)
    derived = set()
    for i, step in enumerate(selected):
        op = step['op']
        explicit = requested[i]['params']
        for field,value in step['params'].items():
            k = key(i, op, field)
            if field not in explicit and not (field == 'target' and 'grid_nm' in explicit):
                derived.add(k)
                if (i < len(before) and before[i]['op'] == op and k in draft.parameters
                        and draft.parameters[k].value != value):
                    raise Invalid(f'第 {i+1} 步未指定的 {field} 与原配置不同，请按目标值重新试算。')
            desired[k] = value
    compile_plan(data.metadata, desired)
    old = values(draft)
    obsolete = {k for k in old if k.startswith('s') and k not in desired}
    for k in obsolete:
        del draft.parameters[k]
    for k,v in desired.items():
        if k not in old or old[k] != v:
            draft.parameters[k] = (Parameter(value=v, source='deterministic', verification='derived',
                evidence='Versioned trial default or verified physical grid') if k in derived else parameter(v))
    # A declaration about the old chain cannot authorize the changed chain.
    draft.parameters.pop('reprocess_confirmed', None)
    draft = evaluate(draft, service.registry)
    if any(issue.field != 'reprocess_confirmed' for issue in draft.issues):
        raise Invalid('配置尚有缺项或不合法的字段，请先核对原配置。')
    notice = '保留原表，精度 '+values(draft)['precision']+'。'
    if obsolete:
        notice += f'清除旧位置的 {len(obsolete)} 个失配字段。'
    if repeat:
        notice += '正式重复处理须重新声明。'
    # Compare effective defaults for complete existing steps, without persisting them.
    normalized = []
    for s in before:
        model = REQUEST_MODELS[s['op']]
        raw = dict(s['params'])
        if 'op' in model.model_fields:
            raw['op'] = s['op']
        try:
            p = model.model_validate(raw).model_dump(mode='json', exclude={'op'})
        except ValueError:
            p = s['params']
        normalized.append({**s, 'params':p})
    return dict(original=original, document=draft, binding=binding, before=normalized,
                notice=notice, obsolete=bool(obsolete))


def persist(db, service, edit, request):
    draft = edit['document']
    scope, binding = draft.scope, edit['binding']
    project, owner, identifier = scope.project_id, scope.session_id, scope.draft_id
    original = target(db, service, project, owner, binding)
    if original != edit['original']:
        raise Invalid('配置或操作已变化，请重新核对。')
    if original:
        changed = db.execute("""UPDATE configuration_draft SET revision=?,document_json=?
            WHERE id=? AND project_id=? AND session_id=? AND revision=?""",
            (draft.revision, service._raw(draft), identifier, project, owner, original.revision))
        if changed.rowcount != 1:
            raise Invalid('配置修订已变化。')
        return
    source = draft.inputs[0].reference_id
    db.execute('INSERT INTO csv_intake_source VALUES(?,?,?,?,?)',
               (source, project, owner, digest(binding), submissions.encode(binding)))
    db.execute('INSERT INTO configuration_draft VALUES(?,?,?,?,?)',
               (identifier, project, owner, draft.revision, service._raw(draft)))
    db.execute('INSERT INTO configuration_draft_active VALUES(?,?,?)', (project, owner, identifier))
    db.execute("""INSERT INTO csv_user_operation(reference,project_id,session_id,source_id,draft_id,request_sha256)
        VALUES(?,?,?,?,?,?)""", ('csv-ui:'+source, project, owner, source, identifier,
                                 digest(['chat-draft', request, binding, values(draft)])))
