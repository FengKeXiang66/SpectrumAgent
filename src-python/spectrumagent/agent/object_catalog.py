"""Session-local, append-only names. Discovery reads metadata, never resolves a path."""
import json
import re
from collections import Counter
from datetime import datetime, timezone

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.provenance import digest
from .state import _failure
from .sessions import SessionService

LABELS = dict(model='模型', inference='推理', vote='投票', report='报告', training='训练方案',
              prediction='推理方案', task='训练', study='寻优', candidate='候选', group='影像组',
              image='影像', annotation='标注', table='光谱表', snapshot='快照', preprocess='预处理',
              operation='处理', profile='体检', plan='方案')
MENTION = re.compile(r'(?<![A-Za-z0-9._%+-])@(' + '|'.join(LABELS.values()) + r')([0-9]+)')
ID = re.compile(r'(?:[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}|[0-9a-f]{64})')
STALE = '引用已失效、范围不符或版本已变化，请在对话上下文中重新选择。'


def reject():
    raise _failure('INVALID_REQUEST', STALE, 409)


def local_name(name, fallback):
    return (re.split(r'[\\/]', name)[-1][:100] if isinstance(name, str) else '') or fallback


def discover(db, sid, project, *, browse=False):
    projects.require(db, 'session', sid)
    scope = SessionService._scope_in(db, sid)
    if not project or projects.current(db) != project:
        reject()
    frozen = scope['scope_kind'] != 'global'
    if frozen and browse:
        reject()
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    rows = {}

    def add(kind, key, proof, name, source, status='已登记', date='', *, origin=sid, **info):
        if not isinstance(key, str) or not ID.fullmatch(key) or not ID.fullmatch(origin):
            return
        if isinstance(date, (float, int)):
            date = datetime.fromtimestamp(date, timezone.utc).isoformat()
        version = digest([project, sid, origin, kind, key, proof])
        rows[kind, key, version, origin] = dict(kind=kind, id=key, version=version, name=name,
            source=source, status=status, time=date or '', origin=origin, **info)

    def owned(query):
        return db.execute(query, (sid,))

    def evidence(kind, key):
        if 'source_identity' in tables:
            row = db.execute('''SELECT evidence FROM source_identity WHERE project_id=? AND kind=?
                AND object_id=? AND version=? AND (owner IS NULL OR owner=?)''',
                (project, kind, key, key, sid)).fetchone()
            if row:
                return json.loads(row[0])
        return {}

    images = {}
    groups = []
    if frozen:
        members = list(owned('SELECT cube_id,content_hash FROM agent_session_member WHERE session_id=? ORDER BY ordinal'))
        images.update(members)
        groups.append((scope['dataset_version_ref'], list(images), '冻结数据版本', ''))
    else:
        if 'dataset_intake' in tables:
            for key, ids, date in owned("""SELECT json_extract(document_json,'$.id'),
                    json_extract(document_json,'$.imported_ids'),json_extract(document_json,'$.created_at')
                    FROM dataset_intake WHERE session_id=?"""):
                members = json.loads(ids or '[]')
                groups.append((key, members, '数据接入', date))
                images.update(dict.fromkeys(members))
        for cube, in owned('SELECT cube_id FROM agent_canvas_focus WHERE session_id=?'):
            images[cube] = None
        for cube, in owned("SELECT json_extract(context_json,'$.selected_cube_id') FROM agent_session WHERE id=?"):
            images[cube] = None
        # Only structured completed receipts, including history outside the UI window.
        for cube, in owned("""SELECT DISTINCT json_extract(payload_json,'$.result_summary.cube_id')
                FROM agent_session_event WHERE session_id=? AND kind='step'
                AND json_extract(payload_json,'$.status')='ok'"""):
            images[cube] = None
        if 'experiment_dialogue' in tables:
            for cube, in owned("""SELECT json_extract(item.value,'$.cube_id')
                    FROM experiment_dialogue d, json_each(d.document_json,'$.workspace_selection') item
                    WHERE d.session_id=?"""):
                images[cube] = None
    versions = {}
    if 'dataset_registry' in tables:
        from spectrumagent.experiments.workspace_evidence import registry_version
        for key, name in db.execute("""SELECT id,json_extract(payload,'$.name') FROM dataset_registry
                WHERE project_id=? AND id IN (SELECT value FROM json_each(?)) ORDER BY rowid""",
                (project, json.dumps(list(images)))):
            versions[key] = digest([registry_version(db, key), images[key]])
            add('image', key, versions[key], local_name(name, '项目影像'), '本对话使用', frozen=frozen)
            if 'annotation_version' in tables and not frozen:
                for aid, number, date in db.execute('SELECT id,version_no,created_at FROM annotation_version WHERE cube_id=?', (key,)):
                    add('annotation', aid, number, f'标注 · 第 {number} 版', '影像 '+key[:8],
                        '已保存', date, parent=key, revision=number)
    for key, ids, source, date in groups:
        if ids and all(i in versions for i in ids):
            add('group', key, [(i, versions[i]) for i in ids], f'{source} · {len(ids)} 张', source,
                date=date, members=ids, frozen=frozen)
    if frozen:
        return rows

    if 'recipe_draft' in tables:
        for key, rev, date in owned("""SELECT draft_id,revision,updated_at FROM recipe_draft
                WHERE owner_session_id=?"""):
            add('preprocess', key, rev, '预处理草稿', '预处理工作台', '草稿', date, revision=rev)
    if 'data_profile_run' in tables:
        for key, date, hashes in db.execute("""SELECT profile_id,created_at,digests_json
                FROM data_profile_run WHERE session_id=? AND project_id=?""", (sid,project)):
            add('profile', key, hashes, '数据体检', '质量检查', '已归档', date)
    if 'experiment_dialogue' in tables:
        for key, sha in owned("""SELECT json_extract(document_json,'$.csv_snapshot.directory'),
                json_extract(document_json,'$.csv_snapshot.sha256') FROM experiment_dialogue WHERE session_id=?"""):
            if sha:
                add('snapshot', key, sha, '光谱表快照', '训练方案')
    models = {}
    for model, in owned("""SELECT DISTINCT json_extract(payload_json,'$.result_summary.archived_experiment_id')
            FROM agent_session_event WHERE session_id=? AND kind='step'
            AND json_extract(payload_json,'$.status')='ok'"""):
        if model:
            models[model] = ('历史回执', '')
    for kind, table in [('training', 'experiment_dialogue'), ('prediction', 'inference_draft')]:
        if table not in tables:
            continue
        for rev, active, name, model, pre in owned(f"""SELECT revision,active,json_extract(document_json,'$.name'),
                json_extract(document_json,'$.model_id'),json_array_length(document_json,'$.preprocessing')
                FROM {table} WHERE session_id=? AND revision>0"""):
            add(kind, sid, rev, local_name(name, LABELS[kind]), '会话方案', '当前' if active else '已停用', revision=rev)
            if pre:
                add('preprocess', sid, rev, f'预处理 · {pre} 步', '训练方案', revision=rev)
            if model:
                models[model] = ('推理方案', '')
    if 'experiment_selection' in tables:
        for model, in owned('SELECT experiment_id FROM experiment_selection WHERE session_id=?'):
            models[model] = ('历史选择', '')
    if 'experiment_task' in tables:
        for task, rev, status, model, date in owned("""SELECT task_id,revision,status,
                json_extract(snapshot,'$.experiment_id'),json_extract(snapshot,'$.started_at')
                FROM experiment_task WHERE session_id=?"""):
            add('task', task, rev, '训练任务', '训练方案', status, date, revision=rev)
            if model and status == 'succeeded':
                models[model] = ('训练 '+task[:8], date)
    runs = {}
    if 'experiment_inference_task' in tables:
        for run, model, status, rev, date, sha, fmt in db.execute("""SELECT run_id,model_id,status,revision,started_at,
                json_extract(state_json,'$.result_sha256'),json_extract(state_json,'$.kind')
                FROM experiment_inference_task WHERE session_id=? AND project_id=?""", (sid, project)):
            if not projects.owned(db, 'experiment', model):
                continue
            models.setdefault(model, ('推理记录', date))
            if status == 'succeeded' and sha:
                runs[run] = (model, sha)
                add('inference', run, [model, rev, sha], '推理结果', '模型 '+model[:8], status, date,
                    revision=rev, parent=model, fingerprint=sha)
                if fmt in ('csv', 'npz'):
                    add('report', run, sha, 'HTML 报告', '推理 '+run[:8], '已归档', date, parent=model)
    if 'source_identity' in tables:
        for kind, key, version, raw in db.execute("""SELECT kind,object_id,version,evidence FROM source_identity
                WHERE project_id=? AND owner=? AND kind IN ('region_vote','study_candidate','workspace_roi',
                'experiment_plan','inference_report')""", (project, sid)):
            fact = json.loads(raw)
            run = fact.get('run_id')
            if kind == 'region_vote' and run in runs and fact.get('sha256'):
                index = fact['file_index']
                add('vote', key, [fact['sha256'], runs[run]], f'区域投票 · 第 {index+1} 张',
                    '推理 '+run[:8], '已归档', parent=run, model=runs[run][0], index=index)
            elif kind == 'inference_report' and key in runs and fact.get('parent') == runs[key][1]:
                add('report', key, version, 'HTML 对比报告', '推理 '+key[:8], '已核验', parent=runs[key][0])
            elif kind == 'workspace_roi':
                add('snapshot', key, [version, fact.get('sha256')], 'NPZ 区域快照', '工作台取谱')
            elif kind == 'experiment_plan' and key == sid and version.isdecimal():
                add('plan', sid, version, '已审阅训练方案', '训练归档', revision=int(version))
            elif kind == 'study_candidate' and type(fact.get('candidate_id')) is int:
                add('candidate', key, version, '候选 '+str(fact['candidate_id']), '寻优 '+key[:8], '已采用')
    if 'study_task' in tables:
        for key, rev, status, date, count in owned('SELECT study_id,revision,status,started_at,candidate_count FROM study_task WHERE session_id=?'):
            add('study', key, [rev, evidence('study', key)], '自动寻优'+(f' · {count} 个候选' if count else ''),
                '训练方案', status, date, revision=rev)
    if 'business_operation' in tables:
        for key, kind, status, date in owned("""SELECT operation_id,kind,status,created_at FROM business_operation
                WHERE owner_session_id=? AND status='succeeded'"""):
            add('operation', key, kind, '预处理产物' if kind.startswith('preprocess.') else '处理回执', kind, status, date)

    # Only public project assets can be brought in. A private derivative never follows its parent.
    imported = {tuple(r) for r in owned("""SELECT kind,object_id,version,origin FROM agent_object_alias
        WHERE session_id=? AND origin<>session_id""")}
    foreign_keys = {r[1] for r in imported if r[0]=='model'}
    # A local draft that uses an imported asset must not make it session-owned.
    for key in foreign_keys:
        models.pop(key, None)
    if 'experiment_task' in tables and (browse or foreign_keys):
        for owner, key, date in db.execute("""SELECT t.session_id,json_extract(t.snapshot,'$.experiment_id'),
                json_extract(t.snapshot,'$.started_at') FROM experiment_task t JOIN agent_session s ON s.id=t.session_id
                WHERE s.project_id=? AND t.status='succeeded' AND NOT EXISTS
                (SELECT 1 FROM agent_session_archive a WHERE a.session_id=s.id)""", (project,)):
            if owner != sid and key not in models and (browse or key in foreign_keys):
                models[key] = (owner, date)
    for key, (source, date) in models.items():
        sha = evidence('experiment_model', key).get('model_sha256')
        if sha and projects.owned(db, 'experiment', key):
            foreign = bool(ID.fullmatch(source))
            add('model', key, sha, '归档模型', '项目对话 '+source[:8] if foreign else source,
                '已归档', date, fingerprint=sha, origin=source if foreign else sid)
    if 'spectral_table' in tables:
        for key, owner, name, date in db.execute("""SELECT id,session_id,name,created_at FROM spectral_table
                WHERE project_id=? AND (? OR session_id=? OR id IN
                    (SELECT object_id FROM agent_object_alias WHERE session_id=? AND kind='table'))
                AND NOT EXISTS (SELECT 1 FROM agent_session_archive a WHERE a.session_id=spectral_table.session_id)""", (project,browse,sid,sid)):
            add('table', key, [date, evidence('csv_table', key)], local_name(name, '光谱表'),
                    '本对话' if owner == sid else '项目对话 '+owner[:8], date=date, origin=owner)
    return {k:v for k,v in rows.items() if (k[-1] != sid and k not in imported) == browse}


def listing(database, sid, project, *, search='', offset=0, browse=False, bring=None, group=None):
    with connect_database(database) as db:
        db.execute('BEGIN IMMEDIATE')
        rows = discover(db, sid, project, browse=browse or bool(bring))
        if bring:
            rows = {k:v for k,v in rows.items() if v['version']==bring}
            if len(rows)!=1:
                reject()
        aliases, last = {}, Counter()
        for kind, num, key, version, owner in db.execute('''SELECT kind,number,object_id,version,origin
                FROM agent_object_alias WHERE session_id=?''', (sid,)):
            aliases[kind,key,version,owner] = num
            last[kind] = max(last[kind], num)
        ids = sorted(set(k[1] for k in rows))
        prefixes = {}
        for i, key in enumerate(ids):
            n = 8
            while n<len(key) and any(other.startswith(key[:n]) for other in ids[max(0,i-1):i+2] if other!=key):
                n += 1
            prefixes[key] = key[:n]
        for k, row in rows.items():
            kind, key, version, owner = k
            if not browse and k not in aliases:
                last[kind] += 1
                aliases[k] = last[kind]
                db.execute('INSERT INTO agent_object_alias VALUES (?,?,?,?,?,?)',
                           (sid, kind, last[kind], key, version, owner))
            row.update(alias=LABELS[kind]+str(aliases[k]) if not browse else '', prefix=prefixes[key])
        members = next((r['members'] for r in rows.values() if group and r['alias']==group and 'members' in r), [])
        query = search.removeprefix('@').casefold()
        items = [r for r in rows.values() if (not group or r['kind']=='image' and r['id'] in members)
                 and query in ' '.join((r['alias'], r['name'], r['id'], r['source'])).casefold()]
        items.sort(key=lambda r:(r['alias']!=search.removeprefix('@'), list(LABELS).index(r['kind']), r.get('index',0)))
        page = items[offset:offset+30]
        for row in page:
            row.pop('members', None)
        return dict(session_id=sid, project_id=project, items=page, total=len(items), offset=offset)


def resolve(db, sid, project, content, supplied=None):
    matches = list(MENTION.finditer(content))
    if not matches and not supplied:
        return []
    if not matches or len(matches)>32:
        reject()
    rows = discover(db, sid, project)
    by_alias = {LABELS[kind]+str(n): rows.get((kind, key, version, origin))
                for kind,n,key,version,origin in db.execute('''SELECT kind,number,object_id,version,origin
                    FROM agent_object_alias WHERE session_id=?''', (sid,))}
    result = []
    for match in matches:
        alias = match[0][1:]
        row = by_alias.get(alias)
        if not row:
            reject()
        result.append(dict(alias=alias, position=match.start(), **row))
    if supplied is not None and pins(result)!=supplied:
        reject()
    return result


def pins(rows):
    return [{k:r[k] for k in ('alias','kind','id','version','position')} for r in rows]



def saved(db, sid, rid):
    row = db.execute('SELECT bindings FROM agent_message_object WHERE session_id=? AND request_id=?',
                     (sid, rid)).fetchone()
    return json.loads(row[0]) if row else None


def admit_references(db, sid, rid, body):
    if not body.get('references') and not MENTION.search(body['content']):
        return
    project = projects.current(db)
    rows = resolve(db, sid, project, body['content'], body.get('references'))
    db.execute('INSERT INTO agent_message_object VALUES (?,?,?)', (sid, rid, json.dumps(pins(rows))))


def public_refs(rows):
    return json.dumps([{k:r[k] for k in ('alias','kind','position','revision') if k in r}
                       for r in rows], ensure_ascii=False)


def source_stamp(db, registry, cubes, *, foreground=False):
    from pathlib import Path
    from spectrumagent.experiments import source_use
    from spectrumagent.experiments.inputs import file_snapshot
    from spectrumagent.exports.common import digest as file_digest
    from spectrumagent.extraction.scope import foreground_scope, protect
    from spectrumagent.data.readers.fallback import FallbackEnviReader
    from spectrumagent.data.readers.header import resolve_data
    check = foreground_scope if foreground else protect
    check(db,None,projects.current(db),[source_use.image(c,None) for c in cubes],registered=True)
    paths, versions = [], []
    for cube in cubes:
        ds,_ = registry.readable(cube,raw=True,db=db)
        header,binary = Path(ds.header_path),Path(ds.data_path).resolve()
        if header.suffix.lower() != '.hdr' or resolve_data(header,FallbackEnviReader.header(header)) != binary:
            reject()
        snapshot = file_snapshot(binary)
        versions.append([cube,str(binary),file_digest(header),snapshot,
                         file_digest(binary) if snapshot['change_time'] is None else None])
        paths.append(str(header))
    return paths, digest(versions)


def check_bound_inputs(db, owner, row, registry, model_sha=None, *, metadata_only=False, foreground=False):
    """Recheck a cited draft before inspection and within the submission lock."""
    if not row:
        return
    current_row = db.execute("""SELECT revision,document_json,sources_json,reference_stamp
        FROM inference_draft WHERE session_id=?""",(owner,)).fetchone()
    stamp = current_row and current_row[3]
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_inference_binding'").fetchone():
        if stamp:
            reject()
        return
    proof = db.execute("""SELECT request_id,model_id,fingerprint,inputs FROM agent_inference_binding
        WHERE session_id=? AND revision=?""", (owner,row['revision'])).fetchone()
    if not proof and not stamp:
        return
    if (not proof or not current_row or current_row[0]!=row['revision']
            or json.loads(current_row[1])!=row['document'] or json.loads(current_row[2])!=row['sources']
            or row['document'].get('input',{}).get('kind')!='envi'):
        reject()
    request, model, fingerprint, raw = proof
    if model != row['document'].get('model_id') or model_sha is not None and fingerprint != model_sha:
        reject()
    pins = saved(db,owner,request)
    current = {r['version']:r for r in discover(db,owner,projects.current(db)).values()}
    cubes = []
    seen = set()
    models = []
    for pin in pins or ():
        if pin['kind'] not in ('model','image','group') or pin['alias'] in seen:
            continue
        seen.add(pin['alias'])
        item = current.get(pin['version'])
        if not item or pin['id'] != item['id'] or pin['kind'] != item['kind']:
            reject()
        if item['kind']=='model':
            models.append(item['id'])
            if item['fingerprint'] != fingerprint or item['id'] != model:
                reject()
        else:
            cubes.extend(item.get('members',[item['id']]))
    if registry is None or models != [model] or not cubes or cubes != json.loads(raw):
        reject()
    refs = row['document']['input'].get('source_refs') or []
    paths = [row['sources'].get(ref) for ref in refs]
    if (set(refs)!=set(row['sources']) or
            paths != [str(registry._lookup(cube, db)[0].header_path) for cube in cubes]):
        reject()
    if metadata_only:
        from spectrumagent.extraction.scope import foreground_scope, protect
        from spectrumagent.experiments import source_use
        check = foreground_scope if foreground else protect
        check(db,None,projects.current(db),[source_use.image(c,None) for c in cubes],registered=True)
        return fingerprint
    actual_paths, actual = source_stamp(db,registry,cubes,foreground=foreground)
    if paths != actual_paths or stamp and stamp != actual:
        reject()
    return fingerprint
