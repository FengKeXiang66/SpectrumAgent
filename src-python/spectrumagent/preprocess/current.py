"""Current workspace state. Legacy SQL names are retained for database compatibility.

There is one editable annotation and one editable definition per recipe. Run and
model records remain evidence of work, but cannot select historical input states.
"""
import sqlite3
from contextlib import nullcontext

from backend.database import connect_database
from spectrumagent.projects import current as project_current
from spectrumagent.data import DataError


def initialize(database):
    with connect_database(database) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS current_run_input (
            run_id TEXT PRIMARY KEY REFERENCES preprocess_run(id) ON DELETE CASCADE,
            annotation_digest TEXT NOT NULL, recipe_digest TEXT NOT NULL)""")


def input_identity(db, annotation_id, recipe_id):
    row = db.execute("""SELECT c.document_sha256,h.sha256 FROM annotation_confirmation_state c
        JOIN annotation_draft d ON d.cube_id=c.cube_id AND d.revision=c.draft_revision
        JOIN recipe_pipeline_hash h ON h.recipe_version_id=?
        JOIN preprocess_recipe_version v ON v.id=h.recipe_version_id
        WHERE c.annotation_version_id=? AND NOT EXISTS (SELECT 1 FROM annotation_review_open o WHERE o.cube_id=c.cube_id)
        AND v.version_no=(SELECT MAX(n.version_no) FROM preprocess_recipe_version n WHERE n.recipe_id=v.recipe_id)""", (str(recipe_id), str(annotation_id))).fetchone()
    return tuple(row) if row else None


def read_binding(db, annotation_id, recipe_id):
    """Within the caller's snapshot, distinguish equal-content saves."""
    from spectrumagent.provenance import Sources
    book = Sources(db)
    return (input_identity(db, annotation_id, recipe_id), book.head('annotation', annotation_id),
            book.head('recipe', recipe_id))


def changed_runs(db, run_ids):
    """Additional proven conflicts for candidate run IDs only. Indexed direct
    inputs keep the catalog bounded to its page, without a graph walk.
    """
    import json
    from spectrumagent.provenance import Sources
    from spectrumagent.source_records import table
    if not run_ids:
        return set()
    book = Sources(db)
    ids = json.dumps(list(run_ids))
    changed = set()
    if table(db,'recipe_runtime_state'):
        changed.update(r[0] for r in db.execute("""SELECT p.id FROM json_each(?) j
            JOIN preprocess_run p ON p.id=j.value JOIN preprocess_recipe_version v ON v.id=p.recipe_version_id
            JOIN recipe_runtime_state s ON s.recipe_id=v.recipe_id AND s.deleted=1""",(ids,)))
    if book.ready:
        for run, role, old, now in db.execute("""SELECT j.value,u.role,s.evidence,c.evidence
            FROM json_each(?) j JOIN source_use u ON u.project_id=? AND u.product=json_array('preprocess',j.value,j.value)
            JOIN source_identity s ON s.project_id=u.project_id AND s.owner IS NULL
                AND s.kind=json_extract(CASE WHEN json_valid(u.input) THEN u.input END,'$[0]')
                AND s.object_id=json_extract(CASE WHEN json_valid(u.input) THEN u.input END,'$[1]')
                AND s.version=json_extract(CASE WHEN json_valid(u.input) THEN u.input END,'$[2]')
            JOIN source_identity c ON c.project_id=s.project_id AND c.owner IS NULL AND c.live=1
                AND c.kind=CASE u.role WHEN 'annotation' THEN 'annotation' ELSE 'recipe' END AND c.object_id=s.object_id
            WHERE json_valid(u.input) AND u.role IN ('annotation','pipeline') AND json_valid(s.evidence)
                AND json_valid(c.evidence)""",(ids,book.project)):
            old, now = json.loads(old),json.loads(now)
            fields = ('raster_index_sha256','document_sha256') if role=='annotation' else ('algorithm','pipeline_sha256')
            if isinstance(old,dict) and isinstance(now,dict) and any(
                    old.get(k) and now.get(k) and old[k]!=now[k] for k in fields):
                changed.add(run)
    return changed


def is_current_run(db, run):
    identity = input_identity(db, run['annotation_version_id'], run['recipe_version_id'])
    saved = db.execute('SELECT annotation_digest,recipe_digest FROM current_run_input WHERE run_id=?', (run['id'],)).fetchone()
    if identity is None or saved is None or tuple(saved) != identity:
        return False
    if changed_runs(db,[run['id']]):
        return False
    draft = db.execute("""SELECT d.revision,c.draft_revision FROM annotation_draft d
        JOIN annotation_confirmation_state c ON c.cube_id=d.cube_id WHERE d.cube_id=?""", (run['cube_id'],)).fetchone()
    return draft is None or draft[0] == draft[1]


class CurrentWorkspace:
    def __init__(self, sessions, runner):
        self.sessions, self.runner = sessions, runner
        self.database = runner.database
        initialize(self.database)

    def members(self):
        with connect_database(self.database) as db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN')
            members = []
            for cube in db.execute('SELECT id FROM dataset_registry WHERE project_id=? ORDER BY id', (project_current(db),)).fetchall():
                annotation = db.execute('SELECT * FROM annotation_version WHERE cube_id=? ORDER BY version_no DESC LIMIT 1', (cube[0],)).fetchone()
                member = dict(cube_id=cube[0], annotation_id=annotation['id'] if annotation else None,
                              run_id=None, recipe_id=None, status='need_annotation')
                if annotation and db.execute('SELECT 1 FROM annotation_confirmation_state c JOIN annotation_draft d '
                        'ON d.cube_id=c.cube_id AND d.revision=c.draft_revision WHERE c.annotation_version_id=? '
                        'AND NOT EXISTS (SELECT 1 FROM annotation_review_open o WHERE o.cube_id=c.cube_id)',
                        (annotation['id'],)).fetchone():
                    member['status'] = 'need_preprocess'
                    run = db.execute("SELECT * FROM preprocess_run WHERE cube_id=? AND status='succeeded' ORDER BY created_at DESC,id DESC LIMIT 1", (cube[0],)).fetchone()
                    if run is not None and is_current_run(db, run):
                        recipe = db.execute('SELECT recipe_id FROM preprocess_recipe_version WHERE id=?', (run['recipe_version_id'],)).fetchone()
                        member.update(run_id=run['id'], recipe_id=recipe[0], recipe_input_id=run['recipe_version_id'], status='ready')
                members.append(member)
        return members

    def state(self):
        members = self.members()
        recipes = []
        for recipe in self.runner.recipes.list():
            definition = recipe['versions'][-1]
            recipes.append({key: recipe[key] for key in ('id','code','name','description','builtin')} | {'pipeline': definition['pipeline']})
        return {'members': members, 'recipes': recipes}

    def process(self, cube_id, recipe_id, *, review=None):
        # Prevent current annotation/recipe changes while the bounded engine reads
        # them. The lock order matches annotation operations.
        resources = self.sessions.resources
        lease = resources.lease(cube_id, required=False) if resources else nullcontext()
        with lease, self.sessions._lock, self.runner.recipes.lock:
            with connect_database(self.database) as db:
                row = db.execute('SELECT c.annotation_version_id,c.draft_revision,d.revision FROM annotation_confirmation_state c '
                                 'LEFT JOIN annotation_draft d ON d.cube_id=c.cube_id WHERE c.cube_id=? '
                                 'AND NOT EXISTS (SELECT 1 FROM annotation_review_open o WHERE o.cube_id=c.cube_id)', (str(cube_id),)).fetchone()
            if row is None or row[1] != row[2]:
                raise DataError('ANNOTATION_REQUIRED', '还有未保存的核查结果，请返回标注工作台核查并确认保存。')
            else:
                annotation_id = row[0]
            recipe = self.runner.recipes.get(recipe_id)
            if recipe['deleted']:
                raise DataError('RECIPE_NOT_FOUND', '配方已删除')
            version = recipe['versions'][-1]['id']
            if review is not None:
                from spectrumagent.review_sources import preprocess_current
                member = dict(cube_id=cube_id, annotation_version_id=annotation_id, recipe_version_id=version)
                with connect_database(self.database) as db:
                    db.execute('BEGIN')
                    if preprocess_current(db, *review, member) is not True:
                        raise DataError('RECIPE_CONFIRMATION_STALE', '工作台输入已变化，请重新审阅。')
            return self.runner.run(cube_id, annotation_id, version)
