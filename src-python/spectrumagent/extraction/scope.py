"""Whole-image development reads. Keep approved training and archive reads separate."""
import json
from collections import defaultdict
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.annotation.references import skipped_members
from spectrumagent.experiments import csv_usage, source_use, workspace_evidence
from .kernel import fail


def external_id(project, header):
    return str(uuid5(NAMESPACE_URL, project+':'+str(header)))


def endpoints(paths):
    for path in paths:
        if not path:
            continue
        file = Path(path).resolve()
        yield file
        try:
            stat = file.stat()
        except OSError:
            continue
        if stat.st_ino:
            yield stat.st_dev, stat.st_ino


def protect(db, store, project, rows, *, external=None, registered=False, archived_holds=()):
    return _inspect(db, store, project, rows, external, registered, archived_holds, foreground=False)[0]


def foreground_scope(db, store, project, rows, *, external=None, registered=False, archived_holds=()):
    """Frozen-model ENVI previews only. The caller journals actual pixel access via Exposure."""
    return _inspect(db, store, project, rows, external, registered, archived_holds, foreground=True)


def _inspect(db, store, project, rows, external, registered, archived_holds, *, foreground):
    if projects.current(db) != project:
        fail('项目已变化', 'EXTRACTION_SCOPE')
    if not rows:
        return None, False
    # Link paths (including hard links) before opening even the first selected file.
    registry = {key:json.loads(raw) for key,raw in db.execute(
        'SELECT id,payload FROM dataset_registry WHERE project_id=?', (project,))}
    selected = {r['cube_id'] for r in rows}
    if registered and not selected <= registry.keys():
        fail('原图登记已变化', 'EXTRACTION_SCOPE')
    wanted = set(endpoints(p.get(k) for p in external or () for k in ('hdr','img')))
    for key in selected & registry.keys():
        item = registry[key]
        wanted.update(endpoints([item['header_path'], item['data_path']]))
    # A re-import can share a full header + raster signature without sharing a
    # filename. Follow transitive links too (e.g. a hard link to that re-import).
    signatures = dict(db.execute('''SELECT d.id,s.signature FROM dataset_registry d
        JOIN dataset_source_signature s ON s.cube_id=d.id WHERE d.project_id=?
        AND s.signature LIKE 'full:%' ''', (project,)))
    index = defaultdict(list)
    links = {}
    for key,item in registry.items():
        links[key] = list(endpoints([item['header_path'], item['data_path']]))
        if key in signatures:
            links[key].append(signatures[key])
        for endpoint in links[key]:
            index[endpoint].append(key)
    matched = set()
    while wanted:
        for key in index.pop(wanted.pop(), ()):
            if key not in matched:
                matched.add(key)
                wanted.update(links[key])
    aliases = [source_use.image(cube,None) for key in matched
               for cube in (key, external_id(project,registry[key]['header_path']))]
    sources = rows + aliases
    # Reuse known binary identities even on a fresh prepare without a card token.
    known = []
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='sampling_review'").fetchone():
        history = db.execute('''SELECT json_extract(f.value,'$.cube_id'),
                json_extract(f.value,'$.parts."source/data"') FROM sampling_review t
                JOIN agent_session s ON s.id=t.session_id, json_each(t.state_json,'$.fixed') f
                WHERE s.project_id=?
                UNION SELECT json_extract(f.value,'$.cube_id'),json_extract(f.value,'$.parts."source/data"')
                FROM csv_intake_source t, json_each(t.document_json,'$.fixed') f
                WHERE t.project_id=? AND json_extract(t.document_json,'$.kind')='spectral-extraction' ''',
                (project,project))
        known = [source_use.image(key,binary) for key,binary in history if key and binary]
    from spectrumagent.experiments.managed import reservations
    reserved = (list(csv_usage.holds(db,store)) if store is not None else
                [item for _,_,item in reservations(db)])
    if any(r.get('invalid') for r in reserved):
        fail('留出凭据无法核验', 'MANAGED_HOLDOUT')
    held = [image for r in reserved for image in r['images']]
    graph = workspace_evidence.read_graph(db, sources + known + held + list(archived_holds))
    group = set().union(*(graph.group(row) for row in sources))
    cubes = {key[5:] for key in group if key.startswith('cube:')}
    archived = any(group & graph.group(row) for row in archived_holds)
    if not foreground:
        workspace_evidence.check_profile_holdouts(db,cubes)
        if archived:
            fail('当前模型已将该来源或关联组留出，不能用于开发预览。', 'DATA_PROFILE_INPUT_INVALID')
    if (skipped_members(db,project,cubes) or group & graph.conflicts or any(
            r['cube_id'] in cubes and not r.get('retired') and r['purpose']=='exclude'
            for r in graph.reference_rows.values())):
        fail('来源已排除或身份不一致', 'EXTRACTION_SCOPE')
    managed = any(group & graph.group(row) for row in held)
    if foreground:
        return matched, bool(archived or managed or group & graph.held
                             or workspace_evidence.profile_holdout_reason(db, cubes))
    for row in sources:
        graph.protect(row)
    if managed:
        fail('该影像已留出，不能用于开发采样。', 'MANAGED_HOLDOUT')
    return matched, False


def check(store, project, binding, db=None):
    if db is None:
        with connect_database(store.database) as conn:
            conn.execute('BEGIN')
            return check(store,project,binding,conn)
    selected = binding.get('selected') or binding['selections']
    fixed = binding.get('fixed') or []
    hashes = {f['cube_id']:f['parts']['source/data'] for f in fixed}
    rows = [source_use.image(item['cube_id'],hashes.get(item['cube_id'])) for item in selected]
    external = binding.get('external')
    if external and [item['cube_id'] for item in selected]!=[external_id(project,p['hdr']) for p in external]:
        fail('外部配对与固定来源不一致', 'EXTRACTION_SCOPE')
    protect(db,store,project,rows,external=external,registered=not external)


def companions(store, project, headers):
    """Resolve all binary paths before pairing maps a single raster."""
    from spectrumagent.data.readers.fallback import FallbackEnviReader
    from spectrumagent.data.readers.header import resolve_data
    pairs = [dict(hdr=str(h),source_id=external_id(project,h)) for h in headers]
    binding = dict(selected=[dict(cube_id=p['source_id']) for p in pairs],external=pairs)
    if not pairs:
        return {}
    check(store,project,binding)
    for header,pair in zip(headers,pairs):
        pair['img'] = resolve_data(header,FallbackEnviReader.header(header))
    check(store,project,binding)
    return {h:p['img'] for h,p in zip(headers,pairs)}
