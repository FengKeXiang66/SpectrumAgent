"""Read-only SAM source, list, task and permission bindings."""
from contextlib import contextmanager

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.annotation import sam_replay as replay, schemes
from spectrumagent.api.band_quality import stamp
from spectrumagent.dataset_version.store import cube_content_hash
from spectrumagent.experiments import source_use
from .annotation_observation import _display, _members
from .annotation_selection import _scope
from .band_snapshot import file_hash
from .tools.sam_preview import TOOL

SCOPE = {'current': '当前图片', 'session': '会话清单', 'intake': '导入清单'}
EXPIRED = 'SAM 试算已过期或依据发生变化，请核对当前图片、清单和授权后重新试算。'


@contextmanager
def reading(tools):
    with connect_database(tools.service.database) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        yield db


def freeze(tools):
    """Pin the offered numbering before model latency or a correction round."""
    from time import time
    from spectrumagent.data import DataError
    from spectrumagent.experiments.image_preview import latest
    lists = dict(counts={}, keys={}, training=False)
    with reading(tools) as db:
        for kind in ('session', 'intake'):
            if tools.work and kind == 'intake':
                continue
            try:
                src, ids, hashes, _ = _scope(db, tools.session_id, kind, None)
            except DataError:
                continue
            lists['counts'][kind] = len(ids)
            lists['keys'][kind] = source_use.digest([src.source, src.revision, ids, hashes])
        if not tools.work:
            card = latest(db, tools.session_id)
            lists['training'] = bool(card.get('plan_ref') and card.get('expires_at', 0) > time())
    return lists


def select(db, tools, workspace, scope, numbers, *, frozen_plan=False, tool=TOOL):
    tools.resolve(tool)
    sid = tools.session_id
    project = projects.current(db)
    members, hashes = _members(tools, db)
    if not db.execute('SELECT 1 FROM desktop_project WHERE singleton=1 AND project_id=?', (project,)).fetchone():
        replay.fail(EXPIRED)
    if scope == 'current':
        cube = workspace.get('cube_id')
        origin = db.execute('SELECT cube_id,updated_at FROM agent_canvas_focus WHERE session_id=?', (sid,)).fetchone()
        if (workspace.get('canvas_detached') and not frozen_plan or not cube or not origin
                or origin[0] != cube or cube not in members):
            replay.fail('请在本会话打开一张授权图片，或指定会话清单、导入清单和图片编号。')
        ids = [cube]
        numbers = [1]
    else:
        if scope == 'intake' and tools.work:
            replay.fail('绑定版本只能使用会话清单，请明确列出图片编号。')
        src, ids, pinned, _ = _scope(db, sid, scope, None)
        frozen = getattr(tools, 'sam_lists', None)
        if frozen and frozen['keys'].get(scope) != source_use.digest([src.source, src.revision, ids, pinned]):
            replay.fail('模型请求期间清单已变化，请重新核对图号。')
        origin = (src.source, src.revision)
        if not numbers or any(n < 1 or n > len(ids) for n in numbers):
            replay.fail(f'请指定{SCOPE[scope]}编号 1–{len(ids)}，一次最多三张。')
    selected = [ids[n-1] for n in numbers]
    if len(set(selected)) != len(selected) or not set(selected) <= members:
        replay.fail('编号重复或图片不在本会话授权范围，请核对清单。')
    key = source_use.digest([project, sid, tools.service.boot_id, tools.annotation_epoch, tools.binding,
                             sorted(members), hashes, scope, ids, origin, numbers])
    return dict(project=project, scope=scope, numbers=numbers, cubes=selected, key=key,
                expected=[hashes.get(c) for c in selected])


def check_selection(db, tools, workspace, selection, *, frozen_plan=False):
    if select(db, tools, workspace, selection['scope'], selection['numbers'], frozen_plan=frozen_plan) != selection:
        replay.fail(EXPIRED)


def context(db, tools, selection, index, check, previous=None):
    registry = tools.service.registry
    project, cube = selection['project'], selection['cubes'][index]
    projects.require(db, 'cube', cube)
    graph = source_use.Graph(db)
    graph.protect(source_use.image(cube, None))
    ds, _ = registry.readable(cube, raw=False, db=db)
    h, w = ds.shape[:2]
    if h*w > replay.MAX_AUTO_PIXELS or max(h, w) > 4096:
        replay.fail('超过 200 万像素或最长边 4096，请换用较小图片。')
    signature = stamp(ds)
    registered = db.execute('SELECT signature FROM dataset_source_signature WHERE cube_id=?', (cube,)).fetchone()
    if previous is None:
        from spectrumagent.api.relink import source_signature
        binary = file_hash(ds.data_path, check)
        source = cube_content_hash(file_hash(ds.header_path, check), binary)
        if registered and registered[0] and registered[0] != 'full:' + source and (
                not registered[0].startswith('sample:') or registered[0] != source_signature(ds)):
            replay.fail(replay.STALE)
    else:
        binary, source = previous['binary'], previous['source']
    if signature != stamp(ds) or selection['expected'][index] not in (None, source):
        replay.fail(replay.STALE)
    row = source_use.image(cube, binary)
    graph.protect(row)
    group = graph.group(row)
    profile = schemes.profile(db, cube, ds, source)
    binding = source_use.digest([signature, registered, profile.model_dump(mode='json'),
                                 graph.association_binding(group), sorted(group & graph.conflicts)])
    return ds, profile, dict(source=source, binary=binary, version=binding)


def snapshot(db, tools, selection, index, check):
    cube = selection['cubes'][index]
    ds, profile, origin = context(db, tools, selection, index, check)
    raw = replay.inspect(db, selection['project'], cube, ds, origin['source'], profile,
                         tools.annotations.sam_engine, check)
    origin.update({k: raw[k] for k in ('binding', 'stamp', 'weight', 'raw_key', 'search')})
    name, = db.execute("SELECT json_extract(payload,'$.name') FROM dataset_registry WHERE id=?", (cube,)).fetchone()
    return ds, raw, origin, _display(name)


def verify(db, tools, selection, index, origin, check):
    check()
    cube = selection['cubes'][index]
    _, _, live = context(db, tools, selection, index, check, origin)
    if any(origin[key] != value for key, value in live.items()):
        replay.fail(EXPIRED)
    replay.verify(db, selection['project'], cube, tools.annotations.sam_engine, origin)
    if origin.get('operation') and not db.execute("""SELECT 1 FROM image_source_use WHERE project_id=?
            AND operation=? AND cube_id=? AND purpose='sam_preview' AND verified=1 AND binary_hash=?
            AND version_digest=?""", (selection['project'], origin['operation'], cube, origin['binary'],
                                      origin['record'])).fetchone():
        replay.fail(source_use.UNRECORDED)


def exposure(tools, selection, index, origin, plans, check):
    def guard(db):
        check_selection(db, tools, tools.annotation_workspace or {}, selection)
        verify(db, tools, selection, index, origin, check)

    cube = selection['cubes'][index]
    row = dict(source_use.image(cube, origin['binary']), source=origin['source'],
               version=origin['version'], task=origin['binding'])
    origin['record'] = source_use.digest(row)
    return source_use.Exposure(tools.service.database, selection['project'], 'sam_preview',
                               ['agent', selection['key'], plans], [row], guard)
