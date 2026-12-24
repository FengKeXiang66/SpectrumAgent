"""Bind an image trial to one authorized source, current save and recipe revision."""
import json

import numpy as np

from spectrumagent import projects, provenance
from spectrumagent.annotation import schemes, references
from spectrumagent.api.band_quality import stamp
from spectrumagent.api.relink import source_signature
from spectrumagent.dataset_version.store import cube_content_hash
from spectrumagent.experiments import source_use
from spectrumagent.exports import snapshots
from spectrumagent.exports.common import safe_path
from spectrumagent.preprocess import recipes
from spectrumagent.preprocess.preview import Invalid
from .band_snapshot import file_hash
from .sam_snapshot import select
from .tools.preprocess_preview import TOOL

STALE = '影像试算已过期或图片、标注、配方、权限发生变化，请重新试算。'
PURPOSE = 'preprocess_preview'


def baseline(db, tools, spec):
    if spec['baseline'] == 'input':
        return [], None, None
    if spec['baseline'] == 'draft':
        row = db.execute("""SELECT d.draft_id,d.revision,d.pipeline,d.source_recipe_version_id
            FROM recipe_current_draft c JOIN recipe_draft d USING(draft_id,owner_session_id)
            WHERE c.owner_session_id=?""", (tools.session_id,)).fetchone()
        if not row:
            raise Invalid('当前没有已绑定的影像配方草稿。要从校正后输入开始吗？', 'baseline')
        if getattr(tools, 'preview_draft', row[:2]) != row[:2]:
            raise Invalid('请求期间草稿已更改，请核对当前修订后重新试算。', 'baseline')
        tools._draft_in(db, row[0])
        if row[3]:
            from spectrumagent.preprocess.drafts import assert_available
            assert_available(db, version_id=row[3])
        return json.loads(row[2])['steps'], source_use.digest(row), row[3]
    ids = [r[0] for r in db.execute("""SELECT r.id FROM preprocess_recipe r
        LEFT JOIN recipe_runtime_state s ON s.recipe_id=r.id
        WHERE (r.name=? OR r.code=?) AND COALESCE(s.deleted,0)=0""", (spec['recipe'],)*2)]
    selected = None
    if spec['baseline'] == 'selected':
        selected = db.execute("""SELECT p.recipe_id,p.selected_at FROM project_recipe p
            LEFT JOIN recipe_runtime_state s ON s.recipe_id=p.recipe_id
            WHERE p.project_id=? AND COALESCE(s.deleted,0)=0""", (projects.current(db),)).fetchall()
        ids = [item[0] for item in selected]
    ids = list(projects.filter_ids(db, 'recipe', ids))
    if len(ids) != 1:
        raise Invalid('未找到唯一可用的已保存配方，请给出完整名称或代码。', 'recipe')
    row = db.execute("""SELECT v.id,v.pipeline,h.algorithm,h.sha256 FROM preprocess_recipe_version v
        JOIN recipe_pipeline_hash h ON h.recipe_version_id=v.id WHERE v.recipe_id=?
        ORDER BY v.version_no DESC LIMIT 1""", (ids[0],)).fetchone()
    if (not row or row[2] != recipes.RECIPE_HASH_ALGORITHM
            or recipes.pipeline_identity(row[1], tools.base.preview_runner.operators)[1] != row[3]):
        raise Invalid('已保存配方当前版本或算子签名无法核实。', 'recipe')
    return json.loads(row[1])['steps'], source_use.digest([row,selected,provenance.Sources(db).head('recipe',row[0])]), row[0]


def metadata(db, tools, workspace, spec):
    selection = select(db, tools, workspace, spec['scope'], [spec['image']], tool=TOOL)
    cube = selection['cubes'][0]
    graph = source_use.Graph(db)
    graph.protect(source_use.image(cube, None))
    stored, _, declaration = tools.service.registry._lookup(cube, db)
    h, w, bands = stored.shape
    if h*w > 4_194_304 or bands > 4096 or min(h,w,bands) < 1:
        raise Invalid('影像试算上限为 4194304 个像素、4096 个波段。')
    saved = db.execute("""SELECT a.id,a.snapshot_ref,c.draft_revision,c.document_sha256,d.document_json,
            p.operation,p.source_hash,p.parts FROM annotation_version a
        JOIN annotation_confirmation_state c ON c.annotation_version_id=a.id AND c.cube_id=a.cube_id
        JOIN annotation_draft d ON d.cube_id=c.cube_id AND d.revision=c.draft_revision
        LEFT JOIN annotation_reference_proof p ON p.cube_id=c.cube_id
        WHERE a.cube_id=? AND NOT EXISTS (SELECT 1 FROM annotation_review_open WHERE cube_id=a.cube_id)
        AND a.version_no=(SELECT MAX(version_no) FROM annotation_version WHERE cube_id=a.cube_id)""",
        (cube,)).fetchone()
    if not saved or provenance.digest(json.loads(saved[4])) != saved[3]:
        raise Invalid('需要与当前标注一致的已保存快照，请先核对未保存修改。没有扩大到整图。')
    if saved[5]:
        receipt = db.execute('SELECT result FROM annotation_save_item WHERE cube_id=? AND operation=?',
                             (cube, saved[5])).fetchone()
        if (not receipt or not saved[6] or not saved[7]
                or (json.loads(receipt[0] or '{}').get('saved') or {}).get('id') != saved[0]):
            raise Invalid('标注保存回执与当前版本不一致，请重新核对。')
    if workspace.get('cube_id') == cube:
        canvas = workspace.get('band_canvas') or {}
        if canvas.get('unfinished') or canvas.get('revision', saved[2]) != saved[2]:
            raise Invalid('画布还有未完成或未同步的标注，请先核对并保存。')
    projects.require(db, 'annotation', saved[0])
    book = provenance.Sources(db)
    head = book.head('annotation', saved[0])
    raster = book.identity(head).evidence.get('raster_index_sha256') if head else None
    directory = safe_path(tools.annotations.paths.snapshots, saved[1])
    states = [(s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)
              for s in ((directory/name).stat() for name in snapshots.PARTS)]
    registered = db.execute('SELECT signature FROM dataset_source_signature WHERE cube_id=?', (cube,)).fetchone()
    # Direct saves without a reference ticket require a full registered source and raster proof.
    if not saved[6] and not (raster and registered and (registered[0] or '').startswith('full:')):
        raise Invalid('旧标注缺少原图和快照的绑定证据，请重新核对并保存标注。')
    steps, revision, recipe_version = baseline(db, tools, spec)
    if len(steps)>12 or len(json.dumps(steps))>32768:
        raise Invalid('原链超过 12 步或参数过大，无法在预算内完整试算。', 'steps')
    binding = source_use.digest([selection, saved, head, raster, states, registered, declaration,
                                 schemes.revisions(db,cube), revision, spec])
    return dict(directory=directory, states=states, binding=binding, cube=cube, bands=bands, selection=selection, steps=steps, recipe_version=recipe_version,
                version=saved[0], document=saved[3], source=saved[6] or registered[0][5:], parts=saved[7], raster=raster,
                registered=registered[0] if registered else None)


def source(db, tools, meta, check, previous=None):
    cube = meta['cube']
    ds, _ = tools.service.registry.readable(cube, raw=True, db=db)
    signature = stamp(ds)
    meta['image_files'] = ds, signature, meta['directory'], meta['states']
    if previous is None:
        binary = file_hash(ds.data_path, check)
        identity = cube_content_hash(file_hash(ds.header_path, check), binary)
        registered = meta['registered']
        if registered and registered != 'full:' + identity and (
                not registered.startswith('sample:') or registered != source_signature(ds)):
            raise Invalid(STALE)
    else:
        identity, binary = previous['source'], previous['binary']
    if (identity != meta['source'] or signature != stamp(ds)
            or meta['selection']['expected'][0] not in (None, identity)):
        raise Invalid(STALE)
    row = source_use.image(cube, binary)
    graph = source_use.Graph(db, [row])
    graph.protect(row)
    group = graph.group(row)
    if tools.experiment_dialogue and getattr(tools.experiment_dialogue, 'data_profiles', None):
        from spectrumagent.experiments.csv_usage import protect_images
        protect_images(db, tools.experiment_dialogue.data_profiles.csv_store, [row], graph)
    if group & graph.conflicts:
        raise Invalid('关联实物、批次或来源信息冲突，请先核对。')
    profile = schemes.profile(db, cube, ds, identity)
    version = source_use.digest([meta['binding'], signature, profile.model_dump(mode='json'),
                                 graph.association_binding(group)])
    origin = dict(source=identity, binary=binary, version=version)
    if previous and previous != origin:
        raise Invalid(STALE)
    return ds, profile, origin


def capture(tools, meta):
    snap = snapshots.capture(tools.annotations, meta['cube'], meta['version'])
    if (snap.document.get('cube_id') != meta['cube']
            or snap.label_map.shape != tools.service.registry.get(meta['cube'])[0].shape[:2]
            or meta['parts'] and references.digest(snap.parts) != meta['parts']
            or provenance.digest(snap.document) != meta['document']
            or meta['raster'] and recipes.annotation_identity(snap.label_map, snap.label_index) != meta['raster']):
        raise Invalid(STALE)
    return snap


def spectral_axis(profile):
    axis = np.asarray(profile.wavelengths, dtype=float)
    if (profile.unit in ('nm','um') and len(axis) == profile.shape[2] and np.all(axis > 0)
            and np.isfinite(axis).all() and np.all(np.diff(axis) > 0)):
        return axis * (1000 if profile.unit == 'um' else 1), 'nm'
    return np.arange(1,profile.shape[2]+1,dtype=float), '波段序号'


def verify_files(files):
    ds, signature, directory, states = files
    current = [(s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns)
               for s in ((directory/name).stat() for name in snapshots.PARTS)]
    if stamp(ds) != signature or current != states:
        raise Invalid(STALE)


def verify(db, tools, workspace, entry, check):
    check()
    live = metadata(db, tools, workspace, entry['spec'])
    if live['binding'] != entry['binding']:
        raise Invalid(STALE)
    if 'origin' in entry:
        source(db, tools, live, check, entry['origin'])
    if entry.get('operation') and not db.execute("""SELECT 1 FROM image_source_use WHERE project_id=?
            AND operation=? AND cube_id=? AND purpose=? AND binary_hash=? AND version_digest=? AND verified=1""",
            (live['selection']['project'], entry['operation'], live['cube'], PURPOSE, entry['origin']['binary'],
             entry['record'])).fetchone():
        raise Invalid(source_use.UNRECORDED)
    check()
    return live
