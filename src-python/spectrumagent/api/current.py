"""Version-free desktop entry points."""
from uuid import UUID
from typing import Literal
from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, StrictFloat
from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.preprocess.schema import Pipeline
from spectrumagent.preprocess.current import CurrentWorkspace
from .preprocess import store_call


class RecipeUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    pipeline: Pipeline


class ProcessInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    recipe_id: UUID


class RebuildInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    project_id: UUID
    session_id: UUID
    source_id: UUID
    request_id: UUID
    kind: Literal['legacy_model','experiment','experiment_task']
    action: Literal['preview','create','compute','assemble','abandon','resume_archive','select_run']
    run_id: UUID | None = None
    revision: int | None = Field(default=None,ge=0,strict=True)
    token: str | None = Field(default=None,pattern='^[0-9a-f]{64}$')


class ImpactInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    project_id: UUID
    session_id: UUID | None = None
    kind: Literal['annotation','recipe','target']
    id: UUID
    mode: Literal['preview','history'] = 'preview'
    revision: int | None = Field(default=None, ge=0, strict=True)
    projected: bool = False
    pipeline: Pipeline | None = None
    value: StrictFloat | None = None


def _annotation_candidate(db, sessions, cube, body):
    """Use only an already materialized working copy. Loading a session may
    normalize and persist a draft, which must never happen on a preview.
    """
    import json
    from spectrumagent.annotation.confirmation import publication_state
    from spectrumagent.preprocess.recipes import annotation_identity
    from spectrumagent.provenance import digest
    row = db.execute('SELECT revision FROM annotation_draft WHERE cube_id=?',(cube,)).fetchone()
    if body.revision is None:
        return None
    if (row[0] if row else 0) != body.revision:
        raise DataError('SAVE_CHANGED', '标注修订已变化，请重新核对保存范围')
    state = sessions._states.get(cube)
    if body.projected or not row or not state or state.revision != body.revision:
        return None
    try:
        state = publication_state(db,cube,state)
        return dict(document_sha256=digest(json.loads(state.document_json)),
                    raster_index_sha256=annotation_identity(state.label_map,
                        {str(i):label for i,label in enumerate(state.label_ids)}))
    except (DataError,ValueError,TypeError,KeyError):
        return None


def _impact(db, book, sessions, runner, body):
    from spectrumagent.impact import preview_change
    from spectrumagent.impact_display import display, unavailable
    key = str(body.id)
    history = body.mode == 'history'
    candidate = None
    if body.kind == 'annotation':
        projects.require(db,'cube',key)
        row = db.execute('SELECT annotation_version_id FROM annotation_confirmation_state WHERE cube_id=?',(key,)).fetchone()
        if not history:
            candidate = _annotation_candidate(db,sessions,key,body)
        head = book.head('annotation',row[0]) if row else None
    elif body.kind == 'recipe':
        from spectrumagent.preprocess.recipes import pipeline_identity, RECIPE_HASH_ALGORITHM
        from spectrumagent.provenance import ref
        projects.require(db,'recipe',key)
        row = db.execute("""SELECT v.id,r.builtin,h.sha256 FROM preprocess_recipe_version v
            JOIN preprocess_recipe r ON r.id=v.recipe_id JOIN recipe_pipeline_hash h ON h.recipe_version_id=v.id
            WHERE r.id=? ORDER BY v.version_no DESC LIMIT 1""",(key,)).fetchone()
        head = book.head('recipe',row[0]) if row else None
        if row and row[1]:
            head = ref('recipe',row[0],'builtin:'+row[2])
        if not history and body.pipeline is not None:
            _, hashed = pipeline_identity(body.pipeline.model_dump(),runner.operators)
            candidate = dict(algorithm=RECIPE_HASH_ALGORITHM,pipeline_sha256=hashed)
    else:
        from spectrumagent.modeling.dataset import SampleTargets
        from spectrumagent.modeling.sources import target_value
        projects.require(db,'target',key)
        cube,schema = db.execute('SELECT cube_id,schema_id FROM sample_target WHERE id=?',(key,)).fetchone()
        head = book.head('target',key)
        if not history and body.value is not None:
            SampleTargets._validate(db,cube,schema,body.value)
            candidate = target_value(cube,schema,body.value)
    if not head:
        return unavailable()
    return display(book,preview_change(book,head,candidate=candidate,history=True,
                                       hypothetical=not history and candidate is None))


def make_router(sessions, runner):
    workspace = CurrentWorkspace(sessions, runner)
    router = APIRouter(prefix='/api/v1/preprocess/current', tags=['current workspace'])

    @router.get('')
    def state():
        return workspace.state()

    @router.post('/rebuild')
    def rebuild(body: RebuildInput, request: Request):
        from spectrumagent.agent.rebuild import Rebuild
        return Rebuild(request.app.state.agent_sessions,body).handle()

    @router.post('/impact')
    def impact(body: ImpactInput, request: Request):
        from contextlib import nullcontext
        from spectrumagent.provenance import Sources
        project = str(body.project_id)
        owner = str(body.session_id) if body.session_id else None
        if owner:
            store = request.app.state.agent_sessions
            epoch = store.annotation_epoch
            store.require_active(owner, epoch)
        lock = sessions._lock if body.kind=='annotation' and body.mode=='preview' else nullcontext()
        with lock, connect_database(workspace.database) as db:
            db.execute('BEGIN')
            book = Sources(db,project,owner=owner)
            result = store_call(_impact,db,book,sessions,runner,body)
        if owner:
            store.require_active(owner, epoch)
        return dict(project_id=project, id=str(body.id), revision=body.revision, impact=result)

    @router.put('/recipes/{recipe_id}')
    def update_recipe(recipe_id: UUID, body: RecipeUpdate):
        store_call(runner.recipes.update_current, recipe_id, body.pipeline.model_dump())
        return workspace.state()

    @router.post('/datasets/{cube_id}/run')
    def process(cube_id: UUID, body: ProcessInput):
        return store_call(workspace.process, cube_id, body.recipe_id)

    return router
