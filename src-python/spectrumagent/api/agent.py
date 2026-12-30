"""R9/R10 Agent HTTP adapters: preflight failures or finite SSE event streams."""
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Request, Query, BackgroundTasks
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator
from starlette.responses import FileResponse, StreamingResponse
from starlette.responses import Response

from spectrumagent.agent.llm import OpenAICompatibleClient, _json
from spectrumagent.agent.state import AgentStore, StateMachine
from spectrumagent.agent.ui_actions import UiAction
from spectrumagent.extraction.sampling import SamplingProposal
from spectrumagent.agent.tools.experiments import CsvImportDraft, CsvProbe, CsvSplit, DraftGet, WorkspaceSplit, WorkspaceSplitPreview
from spectrumagent.agent.tools.inference import InferenceGet, ForegroundPreview
from spectrumagent.agent.tools.annotation_observe import AnnotationObserve
from spectrumagent.agent.tools.task_observe import TaskObserve
from spectrumagent.agent.tools.band_trials import TOOLS as BAND_TOOLS
from spectrumagent.agent.tools.sam_preview import TOOLS as SAM_TOOLS
from spectrumagent.agent.tools.preprocess_preview import TOOLS as PREPROCESS_TOOLS
from spectrumagent.annotation.band_selection import Parameters as BandParameters
from spectrumagent.agent.annotation_planner import TOOLS as ANNOTATION_PLANS
from spectrumagent.experiments.schema import StudySpec
from spectrumagent.experiments.session_state import SessionWorkflowResponse
from spectrumagent.agent.skill import active_skill, ensure_workflow_skill, _write
from backend.database import connect_database
from spectrumagent.storage import guard


class ZipDownload(FileResponse):
    """Stage verified bundles on disk and release the file when the response ends."""

    def __init__(self, write):
        self.staging = guard.temporary_directory(prefix='spectrum-export-')
        path = Path(self.staging.__enter__()) / 'results.zip'
        try:
            with guard.resolve_write(path, kind='EXPERIMENT_EXPORT').open('xb') as output:
                write(output)
            super().__init__(path, media_type='application/octet-stream')
        except BaseException:
            self.staging.__exit__(None, None, None)
            raise

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.staging.__exit__(None, None, None)


class AgentInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class RegionVoteRequest(AgentInput):
    expected: str = Field(pattern=r'^[0-9a-f]{64}$')


UUIDText = Annotated[str, Field(pattern=r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')]


class ObjectQuery(AgentInput):
    project_id: UUIDText
    search: str = Field(default='', max_length=128)
    offset: int = Field(default=0, ge=0, le=1000000)
    browse: bool = False
    bring: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')
    vote: str | None = Field(default=None, pattern=r'^投票[0-9]{1,10}$')
    region: int | None = Field(default=None, ge=1, le=9223372036854775807)
    group: str | None = Field(default=None, pattern=r'^影像组[0-9]{1,10}$')


class ObjectPin(AgentInput):
    alias: str = Field(min_length=2, max_length=32)
    kind: str = Field(pattern=r'^[a-z]{1,24}$')
    id: str = Field(pattern=r'^[a-f0-9-]{36,64}$')
    version: str = Field(pattern=r'^[a-f0-9]{64}$')
    position: int = Field(ge=0)


ObjectPins = Annotated[list[ObjectPin], Field(min_length=1, max_length=32)]


class Instruction(AgentInput):
    references: ObjectPins | None = None
    project_id: UUIDText
    request_id: UUIDText
    goal_id: UUIDText | None
    goal_version: Annotated[int, Field(ge=0)]
    mode: Literal['message','revise','keep']
    content: Annotated[str, Field(min_length=1, max_length=2048)]


class ExperimentSelection(AgentInput):
    experiment_id: UUIDText


class ExperimentComparison(AgentInput):
    first_id: UUIDText
    second_id: UUIDText


class GlobalScope(AgentInput):
    kind: Literal['global']


class CreateSession(AgentInput):
    project_id: UUIDText | None = None
    # 2026-11-13 simplification: only global sessions exist; dataset work
    # sessions and their preflight/confirmation flow were removed.
    scope: GlobalScope | None = None
    request_id: UUIDText | None = None
    partial_confirmation_token: Annotated[str, Field(min_length=1, max_length=4096)] | None = None


class SessionSelection(AgentInput):
    cube_id: UUIDText | None


class LocalExchange(AgentInput):
    request_id: UUIDText
    user_input: str = Field(min_length=1, max_length=8192)
    answer: str = Field(max_length=8192)
    view_kind: Literal['settings'] | None = None
    failed: bool = False


class BatchPrepareCheck(AgentInput):
    dataset_version_id: UUIDText | None = None


class AnnotationFlow(AgentInput):
    request_id: UUIDText
    cube_ids: list[UUIDText] = Field(min_length=1)
    mode: Literal['per_image', 'all']


class TaskSubmit(AgentInput):
    request_id: UUIDText
    authorization_id: UUIDText | None = None


class TaskRetry(TaskSubmit):
    mode: Literal['failed', 'remaining'] = 'failed'


class BatchPrepareAssessment(AgentInput):
    schema_version: Literal[1]
    session_id: UUIDText
    dataset_version_id: UUIDText
    binding_source: Literal['explicit', 'session_scope']
    profile: Literal['annotation-default-v1']
    member_count: int = Field(ge=1)
    checked_at: str
    assessment: Literal['blocked', 'within_profile', 'unknown']
    check_code: Literal['MEMBER_COUNT_LIMIT', 'SHAPE_LIMIT', 'BANDS_LIMIT', 'DTYPE_LIMIT',
                        'ITEM_SOURCE_BYTES_LIMIT', 'TOTAL_SOURCE_BYTES_LIMIT', 'TOTAL_PIXELS_LIMIT',
                        'MEMBERS_UNAVAILABLE', 'METADATA_UNAVAILABLE', 'WITHIN_PROFILE']
    constraint: Literal['member_count', 'shape', 'bands', 'dtype', 'item_source_bytes',
                        'total_source_bytes', 'total_pixels', 'members_available', 'metadata', 'static_profile']
    actual: int | float | Annotated[str, Field(max_length=64, pattern=r'^[A-Za-z0-9_.x-]+$')] | None
    limit: int | float | Annotated[str, Field(max_length=64, pattern=r'^[A-Za-z0-9_.x-]+$')] | None
    runtime_memory_checked: Literal[False]
    execution_guaranteed: Literal[False]
    detail: Annotated[str, Field(max_length=512)]


class RequestMessage(AgentInput):
    request_id: UUIDText | None = None


class BandStrokes(AgentInput):
    generation: UUIDText
    runs: list[Annotated[list[int], Field(min_length=3, max_length=3)]] = Field(max_length=2000)

    @model_validator(mode='after')
    def canonical(self):
        previous = (-1, 0)
        pixels = 0
        for y, x, length in self.runs:
            pixels += abs(length)
            if (not length or min(y, x) < 0 or max(y, x) >= 16_777_216 or
                    (y, x) < previous or pixels > 32768):
                raise ValueError('波段笔画区间无效，请清空后重画')
            previous = y, x+abs(length)
        return self


class BandCanvas(AgentInput):
    strokes: BandStrokes | None = None
    revision: int = Field(ge=0)
    display_index: int | None = Field(default=None, ge=0)
    configuration: str | None = Field(default=None, pattern='^[0-9a-f]{64}$')
    selection: BandParameters | None = None
    label_id: UUIDText | None = None
    unfinished: bool


class Workspace(AgentInput):
    band_canvas: BandCanvas | None = None
    canvas_detached: bool | None = None
    cube_id: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")]
    gesture_ref: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")] | None = None
    candidate_ref: Annotated[str, Field(pattern=r'^c-[a-f0-9]{32}$')] | None = None
    view_ref: Annotated[str, Field(pattern=r'^v-[a-f0-9]{64}$')] | None = None
    annotation_method: Literal['sam', 'superpixels'] | None = None


def workspace_payload(workspace):
    value = workspace.model_dump(mode='json', exclude_none=True)
    if workspace.band_canvas and workspace.band_canvas.strokes and (
            not workspace.band_canvas.selection or workspace.canvas_detached):
        from spectrumagent.agent.state import _failure
        raise _failure('INVALID_REQUEST', '笔画需要当前波段选区')
    if workspace.band_canvas and workspace.band_canvas.selection:
        if not workspace.band_canvas.configuration:
            from spectrumagent.agent.state import _failure
            raise _failure('INVALID_REQUEST', '波段选区缺少配置版本')
        # Preserve explicit null (Otsu) inside an otherwise sparse envelope.
        value['band_canvas']['selection'] = workspace.band_canvas.selection.model_dump(mode='json')
    return value


class ValidationEdit(AgentInput):
    slot: int = Field(ge=0, le=4096)
    index: int = Field(ge=0, le=65536)
    object_id: str = Field(default='', max_length=128)
    batch: str = Field(default='', max_length=128)


class ValidationReview(AgentInput):
    preparation: UUIDText
    grouping: Literal['object', 'batch']
    protocol: Literal['fixed', 'leave_one_group_out']
    objective: Literal['recall', 'iou', 'miss_rate'] | None = None
    edits: list[ValidationEdit] = Field(max_length=4096)


class ValidationRead(AgentInput):
    review: ValidationReview | None = None
    workspace: Workspace | None = None


class ValidationPlan(AgentInput):
    letter: str
    source: str
    band: int
    wavelength: float | None
    threshold: float | None
    polarity: Literal['bright', 'dark']
    min_area: int
    fill: bool


class ValidationSmall(AgentInput):
    small: int
    missed: int
    partial: int
    unrated: int


class ValidationScore(ValidationSmall):
    threshold: float
    predicted: int
    valid: int
    fn_threshold: int
    fn_area: int
    fp_fill: int | None
    tp: int
    fn: int
    fp: int | None
    tn: int | None
    recall: float
    precision: float | None
    iou: float | None
    false_rate: float | None


class ValidationImage(AgentInput):
    number: int
    ready: bool
    declared: bool
    reason: str
    version: int | None = None
    pixels: int | None = None
    foreground: int | None = None
    candidate: int | None = None
    background_confirmed: bool | None = None
    reused: bool | None = None
    background: int | None = None
    ignored: int | None = None
    invalid: int | None = None
    lost: int | None = None
    common: int | None = None
    evaluated_fg: int | None = None
    evaluated_bg: int | None = None
    scores: dict[str, ValidationScore] | None = None
    error: str | None = None


class ValidationAverage(AgentInput):
    mean: float
    pooled: float
    counts: dict[str, int]


class ValidationMetric(AgentInput):
    numbers: list[int]
    values: dict[str, ValidationAverage]


class ValidationSummary(AgentInput):
    metrics: dict[str, ValidationMetric]
    small: dict[str, ValidationSmall]
    included: int


class ValidationSlot(AgentInput):
    index: int
    region: str
    pixels: int
    object_id: bool
    batch: bool


class ValidationSource(AgentInput):
    slot: int
    title: str
    number: int
    version: int | None
    sources: list[str]
    slots: list[ValidationSlot]
    mapping: str


class ValidationGroup(AgentInput):
    id: str
    numbers: list[int]
    basis: list[str]


class ValidationSplit(AgentInput):
    training: list[str]
    held: str


class ValidationGrouping(AgentInput):
    focus: str | None
    rule: str
    grouping: Literal['object', 'batch']
    protocol: Literal['fixed', 'leave_one_group_out']
    objective: Literal['recall', 'iou', 'miss_rate'] | None
    groups: list[ValidationGroup]
    folds: list[ValidationSplit]
    objects: int
    batches: int
    inputs: list[ValidationSource]
    errors: list[str]
    warnings: list[str]


class ValidationPaired(AgentInput):
    numbers: list[int]
    excluded: dict[str, str]
    counts: dict[str, dict[str, int | None]]
    rates: dict[str, float]


class ValidationGroupScore(AgentInput):
    metrics: dict[str, ValidationPaired]
    small: dict[str, ValidationSmall]


class ValidationSpread(AgentInput):
    min: float
    max: float
    sd: float | None
    mean: float | None


class ValidationGroupMean(ValidationSpread):
    pooled: float
    image_mean: float


class ValidationOmission(AgentInput):
    mean: float
    change: float
    reversed: bool


class ValidationDifference(ValidationSpread):
    by_group: dict[str, float]
    largest: list[str]
    better: int
    same: int
    worse: int
    without: dict[str, ValidationOmission] | None = None
    low: float | None = None
    high: float | None = None
    influential: list[str] | None = None
    reversal: bool | None = None


class ValidationAcross(AgentInput):
    groups: list[str]
    numbers: list[int]
    values: dict[str, ValidationGroupMean]
    differences: dict[str, ValidationDifference]


class ValidationHeld(AgentInput):
    numbers: list[int]
    excluded: dict[str, str]
    score: float
    counts: dict[str, int | None]


class ValidationFold(ValidationSplit):
    scores: dict[str, float]
    usable: list[str]
    selected: str | None
    tied: list[str]
    reason: str | None = None
    held_scores: dict[str, ValidationHeld]
    missing: dict[str, str]


class ValidationHeldMean(AgentInput):
    n: int
    mean: float | None


class ValidationSelection(AgentInput):
    wins: dict[str, int]
    successful: int
    folds: list[ValidationFold]
    metrics: dict[str, ValidationHeldMean]


class ValidationStatistics(AgentInput):
    metrics: dict[str, ValidationAcross]
    groups: dict[str, ValidationGroupScore]
    selection: ValidationSelection | None = None


class ValidationCard(AgentInput):
    grouping: ValidationGrouping | None = None
    statistics: ValidationStatistics | None = None
    stage: Literal['prepare', 'report']
    preparation: UUIDText | None = None
    expires_in: int | None = None
    created: str | None = None
    scope: str
    plans: list[ValidationPlan]
    rows: list[ValidationImage]
    rule: str
    limit: int
    label: str
    reading: str
    mode: str
    unit: str | None
    scale: float | str | None
    origin: str | None
    level: str
    summary: ValidationSummary | None = None


class ValidationOverlay(AgentInput):
    images: dict[str, str]


class ValidationInterrupted(AgentInput):
    interrupted: str


class PreprocessTrialRead(AgentInput):
    view_step: int | None = Field(None, ge=1, le=12)
    workspace: Workspace | None = None
    nm: list[float] | None = Field(None, min_length=2, max_length=2)


class SpectrumLine(AgentInput):
    axis: list[float] | None = Field(None, min_length=1, max_length=4096)
    name: str
    unit: str
    parameters: str
    values: list[float] = Field(min_length=1, max_length=4096)


class PreprocessTrialView(AgentInput):
    scope: str
    paired: int
    sampled: int
    axis_unit: Literal['nm', '波段序号']
    axis: list[float] = Field(min_length=1, max_length=4096)
    lines: list[SpectrumLine] = Field(min_length=2, max_length=6)
    expires_in: int


class ForegroundLayerRead(AgentInput):
    number: int = Field(ge=1, le=2_147_483_647)
    plan: Literal['current','A','B','C']
    reference: Literal['current','A','B','C']
    layer: Literal['input','mask','reasons','difference']


class ForegroundLayerView(AgentInput):
    png_base64: str
    width: int
    height: int
    expires_in: int


class SamTrialRead(AgentInput):
    workspace: Workspace | None = None


class SamTrialConfig(AgentInput):
    radius: int
    minimum: int
    density: int
    actual: int
    limit: int
    expanded: bool
    single: bool
    background: bool
    raw: int
    bands: list[int]
    edited: bool
    saved: bool


class SamTrialPlan(AgentInput):
    letter: Literal['A', 'B', 'C', 'D']
    radius: int
    minimum: int


class SamTrialFailure(SamTrialPlan):
    error: str


class SamTrialResult(SamTrialPlan):
    count: int
    pixels: int
    coverage: float
    smallest: int | None
    median: float | None
    largest: int | None
    small: int
    overlap: int
    excess: int
    duplicates: int
    at_limit: bool
    unprocessed: int
    removed: int
    subject_missing: bool
    overlay: str
    common: int | None = None
    added: int | None = None
    lost: int | None = None
    net: int | None = None
    retained: int | None = None
    disappeared: int | None = None
    delta: int | None = None
    difference: str | None = None


class SamTrialUnavailable(AgentInput):
    number: int
    error: str


class SamTrialImage(AgentInput):
    number: int
    name: str
    base: str
    width: int
    height: int
    config: SamTrialConfig
    rows: list[SamTrialResult | SamTrialFailure] = Field(min_length=1, max_length=4)


class SamTrialView(AgentInput):
    expires_in: int
    current: bool
    scope: Literal['current', 'intake', 'session']
    based_on: str | None
    small_limit: int
    images: list[SamTrialImage | SamTrialUnavailable] = Field(min_length=1, max_length=3)


class BandTrialChannel(AgentInput):
    index: int
    original: int
    valid_position: int
    wavelength: float | None
    unit: str | None
    requested: float | None = None
    requested_unit: str | None = None
    delta_nm: float | None = None
    tolerance_nm: float | None = None


class BandTrialDistribution(AgentInput):
    valid: int
    low: float | None = None
    high: float | None = None
    p05: float | None = None
    median: float | None = None
    p95: float | None = None
    otsu: float | None = None


class BandTrialFailure(AgentInput):
    letter: Literal['A', 'B', 'C']
    error: str
    channel: BandTrialChannel | None = None
    distribution: BandTrialDistribution | None = None
    source: str | None = None


class BandTrialSettings(AgentInput):
    polarity: Literal['bright', 'dark']
    min_area: int
    fill: bool
    picks: int


class BandStrokeCounts(AgentInput):
    target: int
    background: int
    hits: int
    missed: int
    false_hits: int
    retention: float
    false_rate: float


class BandLocalEvidence(AgentInput):
    preference: Literal['balanced', 'target', 'background', 'gentle_background']
    score: float
    contrast: float
    neighbors: int
    suggested: float
    raw: BandStrokeCounts
    selected: BandStrokeCounts


class BandTrialResult(AgentInput):
    threshold_mode: Literal['otsu', 'manual', 'strokes', 'adjacent'] | None = None
    local: BandLocalEvidence | None = None
    shared: BandStrokeCounts | None = None
    hits_delta: int | None = None
    false_delta: int | None = None
    threshold_delta: float | None = None
    changed_fraction: float | None = None
    small_delta: int | None = None
    selection: BandTrialSettings
    letter: Literal['A', 'B', 'C']
    channel: BandTrialChannel
    distribution: BandTrialDistribution
    source: str
    threshold: float
    low: float
    high: float
    valid: int
    candidates: int
    components: int
    kept: int
    pixels: int
    missed: bool
    unmatched_picks: bool
    coverage: float
    overlap: int
    available: int | None
    small: int
    area_min: int | None = None
    area_median: float | None = None
    area_max: int | None = None
    common_coverage: float | None = None
    added: int | None = None
    lost: int | None = None
    small_lost_pixels: int | None = None
    small_added_pixels: int | None = None
    small_lost_at: list[int] | None = Field(default=None, min_length=2, max_length=2)
    small_added_at: list[int] | None = Field(default=None, min_length=2, max_length=2)


class BandApplied(AgentInput):
    evidence: Literal['L0', 'L1'] = 'L0'
    stage: Literal['applied']
    band_group: UUIDText
    letter: Literal['A', 'B', 'C']
    cube_id: UUIDText
    label_id: UUIDText
    image: str
    label: str
    added: int
    before: int
    revision: int
    saved_version: int | None


class BandTrialView(AgentInput):
    evidence: Literal['L0', 'L1'] = 'L0'
    drawn_target: int | None = None
    drawn_background: int | None = None
    common_target: int | None = None
    common_background: int | None = None
    inherited_channel: Literal['A', 'B', 'C'] | None = None
    image: str
    label: str | None
    blocked: str
    current: bool
    selected: Literal['A', 'B', 'C'] | None
    parent: Literal['A', 'B', 'C'] | None = None
    changes: list[str] | None = None
    apply_refs: dict[str, UUIDText] = Field(default_factory=dict)
    common: int
    rows: list[BandTrialResult | BandTrialFailure] = Field(min_length=1, max_length=3)
    images: dict[str, str]
    small_limit: int
    width: int
    height: int
    notes: list[str]
    reading: str
    known: bool
    selection: BandTrialSettings
    expires_in: int


class PromptReference(AgentInput):
    prompt_id: UUIDText
    verification_id: UUIDText


class ContentMessage(RequestMessage):
    sampling_stamp: Annotated[str, Field(pattern=r'^[a-f0-9]{64}$')] | None = None
    sampling_cubes: Annotated[list[UUIDText], Field(min_length=1, max_length=1000)] | None = None
    references: ObjectPins | None = None
    content: Annotated[str, Field(min_length=1)]
    workspace: Workspace | None = None
    operator_prompt: PromptReference | None = None


class RecoveryMessage(AgentInput):
    request_id: UUIDText
    recover_request_id: UUIDText


class ActionMessage(RequestMessage):
    ui_action: UiAction
    workspace: Workspace | None = None

    @model_validator(mode='after')
    def band_context(self):
        if self.ui_action.kind in ('band_trial_select', 'band_trial_apply', 'band_validation_start'):
            if not self.request_id or not self.workspace or not self.workspace.band_canvas or self.workspace.canvas_detached:
                raise ValueError('请在当前画布重新选择方案')
        elif 'workspace' in self.model_fields_set:
            raise ValueError('该动作不接受工作区')
        return self


class CheckMessage(RequestMessage):
    check_id: Annotated[str, Field(min_length=1)]
    decision: Literal["approve", "reject"]


class PlanApproval(RequestMessage):
    plan_id: Annotated[str, Field(min_length=1)]
    action: Literal["approve"]


class PlanRejection(RequestMessage):
    plan_id: Annotated[str, Field(min_length=1)]
    action: Literal["reject"]
    reason: Annotated[str, Field(min_length=1)]


class PlanChange(RequestMessage):
    plan_id: Annotated[str, Field(min_length=1)]
    action: Literal["skip", "rollback"]
    step_ref: Annotated[int, Field(ge=1)]
    reason: Annotated[str, Field(min_length=1)]


PlanMessage = Annotated[PlanApproval | PlanRejection | PlanChange, Field(discriminator="action")]


def make_router(database, tools, llm_factory=None, runtime_info=None, *, session_service=None, engine=None, annotations=None, batch=None, operator_prompts=None):
    router = APIRouter(prefix="/api/v1/agent", tags=["agent"])
    store = AgentStore(database)
    if session_service is None:
        # Compatibility for isolated router users: schema initialization is
        # explicit, never in a connection/import/first-message path.
        from spectrumagent.agent.session_migrations import initialize
        from spectrumagent.agent.sessions import SessionService
        initialize(database)
        session_service = SessionService(database, None, 'isolated-router')
    from spectrumagent.agent.scope import ScopedToolRegistry
    from spectrumagent.agent.session_history import SessionHistory
    from spectrumagent.agent.sessions import identifier
    from spectrumagent.agent.state import _failure
    history = SessionHistory(session_service)
    history.startup()
    if operator_prompts is not None:
        from spectrumagent.operator_prompts import PromptPreview, PromptVerification

        @router.get('/sessions/{session_id}/operator-prompts')
        def prompt_options(session_id: UUIDText, cube_id: UUIDText | None = None):
            return operator_prompts.options(session_id, cube_id)

        @router.post('/sessions/{session_id}/operator-prompts')
        def prompt_preview(session_id: UUIDText, body: PromptPreview):
            return operator_prompts.preview(session_id, body.model_dump())

        @router.get('/sessions/{session_id}/operator-prompts/{prompt_id}')
        def prompt_get(session_id: UUIDText, prompt_id: UUIDText):
            return operator_prompts._public(operator_prompts.get(session_id, prompt_id))

        @router.post('/sessions/{session_id}/operator-prompts/{prompt_id}/verify')
        def prompt_verify(session_id: UUIDText, prompt_id: UUIDText, body: PromptVerification):
            return operator_prompts.verify(session_id, prompt_id, body.text)
    from spectrumagent.annotation.tasks import AnnotationTasks
    tasks = AnnotationTasks(batch, session_service.boot_id) if batch else None
    if engine is not None:
        engine.preparation_tasks = tasks
    session_service.annotation_tasks = tasks

    def scoped(session_id, request_id=None):
        return ScopedToolRegistry(tools(), session_service, session_id, engine=engine,
                                  annotations=annotations, batch=batch, request_id=request_id, tasks=tasks)

    @router.get('/sessions/{session_id}/preprocessing-editor')
    def preprocessing_editor(session_id: UUIDText, request: Request,
                             kind: Literal['classification', 'recipe'], cube_id: UUIDText | None = None):
        queries(request, {'kind', 'cube_id'})
        session_service.scope(session_id)
        from spectrumagent.agent.preprocessing_editor import editor_view
        return editor_view(tools(), session_id, kind, cube_id)

    @router.get('/sessions/{session_id}/regression-plan')
    def regression_plan(session_id: UUIDText, request: Request):
        queries(request, set())
        binding = session_service.scope(session_id)
        if binding['scope_kind'] != 'global':
            from spectrumagent.data import DataError
            raise DataError('SESSION_SCOPE_MISMATCH', '请进入全局会话配置回归方案')
        return tools().regression_plans.view(session_id)

    @router.get('/sessions/{session_id}/experiments/{task_id}')
    def experiment_task(session_id: UUIDText, task_id: UUIDText):
        session_service.scope(session_id)
        return tools().experiment_dialogue.tasks.view(session_id, task_id)

    @router.post('/sessions/{session_id}/experiments/{task_id}/cancel')
    def cancel_experiment_task(session_id: UUIDText, task_id: UUIDText):
        session_service.scope(session_id)
        return tools().experiment_dialogue.tasks.cancel(session_id, task_id)

    def experiment_results(session_id):
        from spectrumagent.experiments.results import ExperimentResults
        session_service.scope(session_id)
        return ExperimentResults(tools().experiment_dialogue)

    def experiment_archive(session_id):
        if session_service.scope(session_id)['scope_kind'] != 'global':
            raise _failure('SESSION_SCOPE_MISMATCH', '请在全局会话查看历史实验', 409)
        return experiment_results(session_id)

    def inference_service(session_id):
        return experiment_archive(session_id).dialogue.inference.service

    @router.get('/sessions/{session_id}/pairing-view')
    def pairing_view(session_id: UUIDText, preview_id: UUIDText | None = None,
                     section: Literal['pairs', 'unused', 'issues'] = 'pairs',
                     offset: int = Query(default=0, ge=0), limit: int = Query(default=20, ge=1, le=50),
                     search: str = Query(default='', max_length=200),
                     role: Literal['训练', '测试'] | None = None,
                     label: str | None = Query(default=None, max_length=100)):
        report = experiment_archive(session_id).dialogue.pairing_report(session_id)
        if not report or preview_id and report['preview_id'] != preview_id:
            return {'status':'stale' if report else 'empty', 'preview_id':report['preview_id'] if report else None}
        pairs = report['pairs']
        match = search.strip().casefold()
        items = []
        for index, entry in enumerate(report[section]):
            if section == 'pairs':
                if ((role and entry['role'] != role) or (label and label not in entry['labels'])
                        or match and not any(match in str(entry[key]).casefold() for key in ('hdr','annotation','labels'))):
                    continue
                items.append({'index':index, **{key:entry[key] for key in ('role','hdr','annotation','labels','regions')}})
            elif match in entry.casefold():
                items.append({'index':index, 'text':entry})
        return {'status':'ready', 'preview_id':report['preview_id'], 'items':items[offset:offset+limit], 'total':len(items),
                'labels':sorted({name for pair in pairs for name in pair['labels']}),
                'counts':{key:len(report[key]) for key in ('pairs','unused','issues')}}

    @router.get('/sessions/{session_id}/pairing-view/{preview_id}/files/{index}/{kind}')
    def pairing_file(session_id: UUIDText, preview_id: UUIDText, index: int,
                     kind: Literal['hdr', 'annotation']):
        import hashlib
        report = experiment_archive(session_id).dialogue.pairing_report(session_id)
        if not report or report['preview_id'] != preview_id:
            raise _failure('PAIRING_STALE', '该配对预览已替换，请打开最新预览。', 409)
        if not 0 <= index < len(report['pairs']):
            raise _failure('PAIRING_ROW_NOT_FOUND', '这条配对记录已不可用。', 404)
        row = report['pairs'][index]
        path = Path(row[kind])
        if path.suffix.lower() != {'hdr':'.hdr','annotation':'.json'}[kind] or path.resolve() != path:
            raise _failure('PAIRING_FILE_INVALID', '只能预览这条配对记录中的 HDR 或 JSON 文本。', 422)
        limit = 1024 * 1024
        try:
            with path.open('rb') as stream:
                data = stream.read(limit+1)
            if len(data)>limit:
                raise _failure('PAIRING_FILE_TOO_LARGE', '文件超过 1 MiB，请使用本机编辑器查看。', 413)
            if row.get(kind+'_sha256') and hashlib.sha256(data).hexdigest() != row[kind+'_sha256']:
                raise _failure('PAIRING_FILE_CHANGED', '文件自配对后发生变化，请重新预览。', 409)
            try:
                text = data.decode('utf-8-sig')
            except UnicodeDecodeError:
                if kind != 'hdr':
                    raise
                text = data.decode('gb18030')
        except (OSError, UnicodeError):
            raise _failure('PAIRING_FILE_UNREADABLE', '文件无法读取或文本编码不受支持。', 422) from None
        if chr(0) in text:
            raise _failure('PAIRING_FILE_UNREADABLE', '无法预览二进制文件。', 422)
        return {'name':path.name, 'text':text}

    @router.get('/sessions/{session_id}/foreground-probe')
    def foreground_probe(session_id: UUIDText, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        return experiment_archive(session_id).dialogue.inference.probe_result(session_id)

    @router.get('/sessions/{session_id}/studies/{study_id}')
    def study_status(session_id: UUIDText, study_id: UUIDText):
        return experiment_archive(session_id).dialogue.study.status(session_id,study_id)

    @router.get('/sessions/{session_id}/studies/{study_id}/result')
    def study_result(session_id: UUIDText, study_id: UUIDText):
        return experiment_archive(session_id).dialogue.study.result(session_id,study_id)

    @router.post('/sessions/{session_id}/studies/{study_id}/cancel')
    def cancel_study(session_id: UUIDText, study_id: UUIDText):
        return experiment_archive(session_id).dialogue.study.cancel(session_id,study_id)

    @router.get('/sessions/{session_id}/experiment-history/{model_id}/inferences')
    def inference_history(session_id: UUIDText, model_id: UUIDText):
        return {'items': inference_service(session_id).history(model_id)}

    @router.get('/sessions/{session_id}/experiment-history/{model_id}/inferences/{run_id}')
    def inference_task(session_id: UUIDText, model_id: UUIDText, run_id: UUIDText):
        return inference_service(session_id).status(model_id,run_id,session_id)

    @router.post('/sessions/{session_id}/experiment-history/{model_id}/inferences/{run_id}/focus')
    def focus_inference(session_id: UUIDText, model_id: UUIDText, run_id: UUIDText):
        return experiment_archive(session_id).dialogue.inference.focus_run(session_id,model_id,run_id)

    @router.post('/sessions/{session_id}/experiment-history/{model_id}/inferences/{run_id}/cancel')
    def cancel_inference(session_id: UUIDText, model_id: UUIDText, run_id: UUIDText):
        return inference_service(session_id).cancel(session_id,model_id,run_id)

    @router.get('/sessions/{session_id}/experiment-history/{model_id}/inferences/{run_id}/result')
    def inference_result(session_id: UUIDText, model_id: UUIDText, run_id: UUIDText):
        return inference_service(session_id).result(model_id,run_id)

    vote_path = '/sessions/{session_id}/experiment-history/{model_id}/inferences/{run_id}/region-votes/{file_index}'

    def votes(session_id):
        from spectrumagent.experiments.vote_archive import RegionVotes
        return RegionVotes(inference_service(session_id))

    @router.get(vote_path)
    def read_vote(request: Request, session_id: UUIDText, model_id: UUIDText, run_id: UUIDText, file_index: int):
        queries(request, set())
        return votes(session_id).request(session_id, model_id, run_id, file_index)

    @router.post(vote_path)
    def generate_vote(request: Request, session_id: UUIDText, model_id: UUIDText, run_id: UUIDText,
                      file_index: int, body: RegionVoteRequest):
        queries(request, set())
        return votes(session_id).request(session_id, model_id, run_id, file_index, expected=body.expected)

    @router.get(vote_path+'/export', response_class=Response,
                responses={200: {'content': {'application/octet-stream': {'schema': {'type':'string','format':'binary'}}}}})
    def export_vote(request: Request, session_id: UUIDText, model_id: UUIDText, run_id: UUIDText, file_index: int,
                    expected: str = Query(pattern=r'^[0-9a-f]{64}$')):
        queries(request, {'expected'})
        return ZipDownload(lambda output: votes(session_id).request(
            session_id, model_id, run_id, file_index, expected=expected, output=output))

    @router.get('/sessions/{session_id}/experiment-history/{model_id}/inferences/{run_id}/plots/{file_index}')
    def inference_plot(session_id: UUIDText, model_id: UUIDText, run_id: UUIDText, file_index: int, kind: Literal['prediction','input']='prediction'):
        return inference_service(session_id).plot(model_id,run_id,file_index,kind)

    @router.post('/sessions/{session_id}/experiment-history/{model_id}/inferences/{run_id}/report')
    def prepare_inference_report(session_id: UUIDText, model_id: UUIDText, run_id: UUIDText):
        return inference_service(session_id).prepare_report(model_id,run_id)

    @router.get('/sessions/{session_id}/experiment-history/{model_id}/inferences/{run_id}/report-location')
    def inference_report_location(session_id: UUIDText, model_id: UUIDText, run_id: UUIDText):
        from spectrumagent.experiments.inference_report import comparison_name
        service = inference_service(session_id)
        ready = service.prepare_report(model_id, run_id, owner=session_id)
        digest = ready.get('report_sha256')
        name = comparison_name('report',digest,'html') if digest else 'report.html'
        return {'path': str(service.folder(model_id, run_id).resolve() / name),
                **({'report_sha256':digest} if digest else {}),
                'archive_root': str(service.experiments.root.parent.resolve())}

    @router.get('/sessions/{session_id}/experiment-history/{model_id}/inferences/{run_id}/export', response_class=Response,
                responses={200: {'content': {'application/octet-stream': {'schema': {'type':'string','format':'binary'}}}}})
    def export_inference(session_id: UUIDText, model_id: UUIDText, run_id: UUIDText):
        service = inference_service(session_id)
        return ZipDownload(lambda output: service.export(model_id, run_id, output=output, owner=session_id))

    @router.get('/sessions/{session_id}/experiment-history')
    def experiment_history(session_id: UUIDText, request: Request,
                           offset: int = Query(default=0, ge=0), limit: int = Query(default=20, ge=1, le=50)):
        queries(request, {'offset', 'limit'})
        result = experiment_archive(session_id)
        return {**result.service.archive.list(offset=offset, limit=limit),
                'selected_experiment_id': result.dialogue.selected(session_id)}

    @router.post('/sessions/{session_id}/experiment-history/selection')
    def select_experiment(session_id: UUIDText, body: ExperimentSelection):
        return experiment_archive(session_id).dialogue.select(session_id, body.experiment_id)

    @router.post('/sessions/{session_id}/experiment-history/comparison')
    def compare_experiments(session_id: UUIDText, body: ExperimentComparison):
        return experiment_archive(session_id).service.archive.compare(body.first_id, body.second_id)

    @router.get('/sessions/{session_id}/experiment-history/{experiment_id}/result')
    def archived_experiment_result(session_id: UUIDText, experiment_id: UUIDText):
        return experiment_archive(session_id).summary(session_id, experiment_id=experiment_id)

    @router.get('/sessions/{session_id}/experiment-history/{experiment_id}/image-errors/{role}')
    def archived_image_errors(session_id: UUIDText, experiment_id: UUIDText, role: Literal['train', 'test']):
        return experiment_archive(session_id).image_errors(session_id, experiment_id, role)

    @router.get('/sessions/{session_id}/experiment-history/{experiment_id}/plots/{name}')
    def archived_experiment_plot(session_id: UUIDText, experiment_id: UUIDText, name: str):
        return experiment_archive(session_id).plot(session_id, None, name, experiment_id=experiment_id)

    @router.get('/sessions/{session_id}/experiment-history/{experiment_id}/export/{kind}', response_class=Response,
                responses={200: {'content': {'application/octet-stream': {'schema': {'type': 'string', 'format': 'binary'}}}}})
    def export_archived_experiment(session_id: UUIDText, experiment_id: UUIDText, kind: str):
        results = experiment_archive(session_id)
        if kind == 'bundle':
            return ZipDownload(lambda output: results.export(session_id, None, kind, experiment_id=experiment_id, output=output))
        data = results.export(session_id, None, kind, experiment_id=experiment_id)
        return Response(data, media_type='application/octet-stream')

    @router.post('/sessions/{session_id}/band-validations/{reference}/{number}',
                 response_model=ValidationCard | ValidationOverlay | ValidationInterrupted,
                 response_model_exclude_unset=True)
    def band_validation(session_id: UUIDText, reference: UUIDText, number: int, body: ValidationRead,
                        request: Request, response: Response):
        from spectrumagent import projects
        from spectrumagent.agent import band_validation as validation
        from spectrumagent.annotation.band_trials import Problem
        from spectrumagent.data import DataError
        queries(request, set())
        response.headers['Cache-Control'] = 'no-store'
        try:
            with projects.bind(projects.session_project(database, session_id)), session_service.registry.recycle.coordinator.job():
                workspace = workspace_payload(body.workspace) if body.workspace else {}
                review = body.review.model_dump() if body.review else None
                return validation.view(scoped(session_id), workspace, reference, number, review)
        except (Problem, DataError, ValueError, OSError, KeyError, TypeError):
            raise _failure('SESSION_REFERENCE_INVALID', validation.STALE, 409) from None

    @router.post('/sessions/{session_id}/preprocess-trials/{group}', response_model=PreprocessTrialView)
    def preprocess_trial(session_id: UUIDText, group: UUIDText, body: PreprocessTrialRead, request: Request, response: Response):
        from spectrumagent import projects
        from spectrumagent.agent.preprocess_trials import FAILURES
        from spectrumagent.agent.preprocess_snapshot import STALE
        queries(request, set())
        response.headers['Cache-Control'] = 'no-store'
        try:
            with projects.bind(projects.session_project(database, session_id)):
                workspace = workspace_payload(body.workspace) if body.workspace else {}
                return session_service.preprocess_trials.view(scoped(session_id), workspace, group, body.nm, body.view_step)
        except FAILURES:
            raise _failure('SESSION_REFERENCE_INVALID', STALE, 409) from None

    @router.post('/sessions/{session_id}/foreground-trials/{group}', response_model=ForegroundLayerView)
    def foreground_layer(session_id: UUIDText, group: UUIDText, body: ForegroundLayerRead,
                         request: Request, response: Response):
        from spectrumagent import projects
        from spectrumagent.agent.foreground_trials import ERRORS, EXPIRED
        queries(request, set())
        response.headers['Cache-Control'] = 'no-store'
        try:
            with projects.bind(projects.session_project(database, session_id)):
                return session_service.foreground_trials.view(scoped(session_id), group, body.number,
                                                             body.plan, body.reference, body.layer)
        except ERRORS:
            raise _failure('SESSION_REFERENCE_INVALID', EXPIRED, 409) from None

    @router.post('/sessions/{session_id}/sam-trials/{group}', response_model=SamTrialView,
                 response_model_exclude_unset=True)
    def sam_trial(session_id: UUIDText, group: UUIDText, body: SamTrialRead, request: Request, response: Response):
        from spectrumagent import projects
        from spectrumagent.agent.sam_trials import ERRORS
        from spectrumagent.agent.sam_snapshot import EXPIRED
        from spectrumagent.annotation.band_trials import Problem
        queries(request, set())
        response.headers['Cache-Control'] = 'no-store'
        try:
            with projects.bind(projects.session_project(database, session_id)):
                workspace = workspace_payload(body.workspace) if body.workspace else {}
                return session_service.sam_trials.view(scoped(session_id), workspace, group)
        except (*ERRORS, Problem):
            raise _failure('SESSION_REFERENCE_INVALID', EXPIRED, 409) from None

    @router.post('/sessions/{session_id}/band-trials/{group}', response_model=BandTrialView | BandApplied,
                 response_model_exclude_unset=True)
    def band_trial(session_id: UUIDText, group: UUIDText, workspace: Workspace, request: Request, response: Response):
        from spectrumagent import projects
        from spectrumagent.annotation.band_trials import Problem
        from spectrumagent.agent.band_trials import EXPIRED
        from spectrumagent.data import DataError
        queries(request, set())
        response.headers['Cache-Control'] = 'no-store'
        try:
            with projects.bind(projects.session_project(database, session_id)):
                from spectrumagent.agent.band_application import processed
                registry = scoped(session_id)
                return processed(registry, group) or session_service.band_trials.view(
                    registry, workspace_payload(workspace), group, desktop=True)
        except (Problem, DataError, ValueError, OSError):
            raise _failure('SESSION_REFERENCE_INVALID', EXPIRED, 409) from None

    @router.get('/sessions/{session_id}/spatial-preview/{preview_id}/{number}')
    def spatial_image(session_id: UUIDText, preview_id: UUIDText, number: int):
        from spectrumagent.experiments.spatial_split import image
        return image(experiment_archive(session_id).dialogue, session_id, preview_id, number)

    @router.get('/sessions/{session_id}/data-profiles/{profile_id}')
    def data_profile_summary(session_id: UUIDText, profile_id: UUIDText):
        dialogue = experiment_archive(session_id).dialogue
        return dialogue.data_profiles.summary(session_id, profile_id)

    @router.get('/sessions/{session_id}/data-profiles/{profile_id}/plots/{name}')
    def data_profile_plot(session_id: UUIDText, profile_id: UUIDText, name: str):
        dialogue = experiment_archive(session_id).dialogue
        return dialogue.data_profiles.plot(session_id, profile_id, name)

    @router.get('/sessions/{session_id}/data-profiles/{profile_id}/export/report', response_class=Response,
                responses={200: {'content': {'application/octet-stream': {'schema': {'type': 'string', 'format': 'binary'}}}}})
    def export_data_profile_report(session_id: UUIDText, profile_id: UUIDText):
        dialogue = experiment_archive(session_id).dialogue
        data = dialogue.data_profiles.export_report(session_id, profile_id)
        return Response(data, media_type='application/octet-stream')

    @router.get('/sessions/{session_id}/experiments/{task_id}/result')
    def experiment_result(session_id: UUIDText, task_id: UUIDText):
        return experiment_results(session_id).summary(session_id, task_id)

    @router.get('/sessions/{session_id}/experiments/{task_id}/plots/{name}')
    def experiment_plot(session_id: UUIDText, task_id: UUIDText, name: str):
        return experiment_results(session_id).plot(session_id, task_id, name)

    @router.get('/sessions/{session_id}/experiments/{task_id}/export/{kind}', response_class=Response,
                responses={200: {'content': {'application/octet-stream': {'schema': {'type': 'string', 'format': 'binary'}}}}})
    def export_experiment_result(session_id: UUIDText, task_id: UUIDText, kind: str):
        results = experiment_results(session_id)
        if kind == 'bundle':
            return ZipDownload(lambda output: results.export(session_id, task_id, kind, output=output))
        data = results.export(session_id, task_id, kind)
        return Response(data, media_type='application/octet-stream')

    @router.post('/sessions/{session_id}/annotation-flow')
    def start_annotation(session_id: UUIDText, body: AnnotationFlow, request: Request):
        queries(request, set())
        session_service.scope(session_id)
        if tasks is None:
            raise _failure('TOOL_NOT_IMPLEMENTED', '分割服务不可用', 409)
        if store.pending(session_id):
            raise _failure('SESSION_BUSY', '请先处理当前待确认操作', 409)
        _, prior = history.start(session_id, {'content': 'annotation_mode', **body.model_dump()}, body.request_id)
        if prior:
            response = session_service.flow_requests.get((session_id, body.request_id))
            if not response:
                from spectrumagent.agent.annotation_flow import flow_receipt
                _,response = flow_receipt(store.context(session_id),body.request_id,body.cube_ids,body.mode)
            if response:
                return response
            raise _failure('REQUEST_INTERRUPTED', '原模式请求未完成，请核查任务后发起新请求', 409)
        try:
            result = submit_flow(session_id, body)
        except BaseException:
            history.finish(session_id, body.request_id, 'failed', False)
            raise
        history.finish(session_id, body.request_id, 'completed', True)
        return result

    def submit_flow(session_id, body):
        state = store.context(session_id)
        # A structured UI selection is a user action; model tools cannot call
        # this endpoint or supply this evidence in their tool arguments.
        from spectrumagent.agent.annotation_flow import submit_flow as submit_preparation_flow, flow_reply
        history.append(session_id, 'user', {'content': '选择提前生成全部超像素' if body.mode == 'all' else '选择逐张生成超像素'}, body.request_id, body.request_id+':input')
        response = submit_preparation_flow(session_service, tasks, session_id, body.request_id,
                                          body.cube_ids, body.mode, state)
        history.append(session_id, 'done', flow_reply(response), body.request_id, body.request_id+':task')
        return response

    @router.get('/sessions/{session_id}/batch-prepare/{task_id}')
    def task_status(session_id: UUIDText, task_id: UUIDText, request: Request):
        queries(request, set())
        session_service.scope(session_id)
        if tasks is None:
            raise _failure('TASK_NOT_FOUND', '任务不存在', 404)
        return tasks.view(session_id, task_id)

    @router.post('/sessions/{session_id}/annotation-flow/{cube_id}/prepare')
    def prepare_flow_member(session_id: UUIDText, cube_id: UUIDText, body: TaskSubmit, request: Request):
        queries(request, set())
        session_service.scope(session_id)
        session_service.require_active(session_id)
        if tasks is None:
            raise _failure('TOOL_NOT_IMPLEMENTED', '分割服务不可用', 409)
        from spectrumagent.agent.authorization import AnnotationAuthorization
        state = store.context(session_id)
        if body.authorization_id:
            state = {**state, 'operation_authorization': {'authorization_id': body.authorization_id}}
        grant = AnnotationAuthorization(session_service).require(session_id, state,
                                                               'annotations.prepare', {'cube_id': cube_id})
        return tasks.submit(session_id, body.request_id, [cube_id], grant)

    @router.post('/sessions/{session_id}/annotation-flow/{cube_id}/focus')
    def focus_canvas(session_id: UUIDText, cube_id: UUIDText, request: Request):
        queries(request, set())
        session_service.scope(session_id)
        if engine and engine.resources:
            engine.resources.canvas_focus(session_id, cube_id)
        session_service.remember_canvas(session_id, cube_id)
        return {'cube_id': cube_id, 'focused': True}

    @router.post('/sessions/{session_id}/annotation-flow/{cube_id}/blur')
    def blur_canvas(session_id: UUIDText, cube_id: UUIDText, request: Request):
        queries(request, set())
        session_service.scope(session_id)
        if engine and engine.resources:
            engine.resources.canvas_focus(session_id, cube_id, release=True)
        return {'cube_id': cube_id, 'focused': False}

    @router.get('/sessions/{session_id}/batch-prepare/{task_id}/items')
    def task_items(session_id: UUIDText, task_id: UUIDText, request: Request,
                   after: int = Query(default=0, ge=0), limit: int = Query(default=50, ge=1, le=100),
                   version: int | None = Query(default=None, ge=1)):
        queries(request, {'after', 'limit', 'version'})
        session_service.scope(session_id)
        if tasks is None:
            raise _failure('TASK_NOT_FOUND', '任务不存在', 404)
        return tasks.view(session_id, task_id, after=after, limit=limit, version=version)

    @router.post('/sessions/{session_id}/batch-prepare/{task_id}/cancel')
    def cancel_task(session_id: UUIDText, task_id: UUIDText, request: Request):
        queries(request, set())
        session_service.scope(session_id)
        if tasks is None:
            raise _failure('TASK_NOT_FOUND', '任务不存在', 404)
        return tasks.cancel(session_id, task_id)

    @router.post('/sessions/{session_id}/batch-prepare/{task_id}/retry')
    def retry_task(session_id: UUIDText, task_id: UUIDText, body: TaskRetry, request: Request):
        queries(request, set())
        session_service.scope(session_id)
        session_service.require_active(session_id)
        if tasks is None:
            raise _failure('TASK_NOT_FOUND', '任务不存在', 404)
        with tasks.lock:
            parent = tasks._owned(session_id, task_id)
            grant = parent['grant']
            if body.authorization_id and body.authorization_id != grant['authorization_id']:
                raise _failure('OPERATION_NOT_AUTHORIZED','重试授权不属于原任务',409)
        accepted = tasks.retry(session_id, task_id, body.request_id, grant, body.mode)
        history.append(session_id, 'user', {'content': '重试失败项' if body.mode == 'failed' else '继续未完成的超像素任务'}, body.request_id, body.request_id+':input')
        history.append(session_id, 'done', {'content': '超像素任务已受理。', 'step_count': 0,
            'task_result': 'working', 'annotation_task_id': accepted['task_id']}, body.request_id, body.request_id+':task')
        return accepted

    def queries(request, allowed):
        if set(request.query_params) - set(allowed) or any(len(request.query_params.getlist(k))>1 for k in request.query_params):
            raise _failure('INVALID_REQUEST', '不支持的查询参数')
    factory = llm_factory or (lambda session_id: OpenAICompatibleClient(database, session_id=session_id))

    def describe_runtime(registry):
        """Report which orchestration is actually running, not a guessed version."""
        info = dict(runtime_info or {})
        info.setdefault("tool_catalogue_version", getattr(registry, "catalogue_version", 1))
        info.setdefault("tool_count", len(registry.snapshot()))
        return info

    @router.post("/sessions")
    def create_session(body: CreateSession, request: Request):
        queries(request,set())
        registry = tools()
        if getattr(registry, 'workflow_bound', False):
            try:
                with connect_database(database) as db, _write(db):
                    ensure_workflow_skill(db, registry)
            except Exception as error:
                if getattr(error, "code", None) == "SKILL_NOT_ACTIVE":
                    error.status_code = 409
                raise
        session = session_service.create(body.scope.model_dump() if body.scope else None,
                                         body.request_id, body.partial_confirmation_token, body.project_id)
        with connect_database(database) as db:
            skill = active_skill(db)
        session["skill_name"] = skill["name"]
        session["skill_version_no"] = skill["version_no"]
        session["runtime"] = describe_runtime(registry)
        return session

    @router.post('/sessions/{session_id}/local-exchanges')
    def local_exchange(session_id: UUIDText, body: LocalExchange, request: Request):
        queries(request, set())
        session_service.scope(session_id)
        from spectrumagent.agent.llm import sensitive
        from spectrumagent.agent.sessions import canonical, digest
        from spectrumagent.agent.state import _now
        private = sensitive(body.user_input)
        label = '本地设置（内容已隐藏）' if private else body.user_input
        hidden = private or sensitive(body.answer)
        answer = '本地命令内容已隐藏。' if hidden else body.answer
        with connect_database(database) as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM agent_session_archive WHERE session_id=?', (session_id,)).fetchone():
                raise _failure('SESSION_ARCHIVED', '会话已从列表移除', 404)
            user = {'content': label}
            source = 'local:' + body.request_id
            # Different local commands can have the same redacted label.
            key = source + ':user' + (':' + digest(body.model_dump()) if hidden else '')
            old = db.execute('SELECT payload_json,source_key FROM agent_session_event WHERE session_id=? AND request_id=? AND kind=?',
                             (session_id, body.request_id, 'user')).fetchone()
            if old and (old[0] != canonical(user) or old[1] != key):
                raise _failure('REQUEST_ID_CONFLICT', '请求编号已用于不同消息', 409)
            history._append(db, session_id, 'user', user, body.request_id, source_key=key)
            if body.view_kind:
                history._append(db, session_id, 'step', {'seq': 1, 'tool': 'ui.local', 'status': 'ok',
                    'result_summary': {'view_kind': body.view_kind}}, body.request_id, source_key=source+':step')
            payload = {'code': 'LOCAL_COMMAND_FAILED', 'detail': answer} if body.failed else {
                'content': answer, 'step_count': 0, 'request_status': 'finished', 'reply_status': 'replied'}
            history._append(db, session_id, 'error' if body.failed else 'done', payload, body.request_id, source_key=source+':answer')
            db.execute('UPDATE agent_session SET updated_at=? WHERE id=?', (_now(), session_id))
            db.execute("UPDATE agent_session SET title=? WHERE id=? AND title=''", (label[:80], session_id))
        return history.page(session_id)

    @router.post('/sessions/{session_id}/batch-prepare/check', response_model=BatchPrepareAssessment)
    def check_batch_prepare(session_id: UUIDText, body: BatchPrepareCheck, request: Request):
        queries(request, set())
        from spectrumagent.annotation.prepare_admission import check_version
        binding = session_service.scope(session_id)
        version = body.dataset_version_id
        if binding['scope_kind'] == 'dataset_version':
            if version is not None and version != binding['dataset_version_ref']:
                raise _failure('SESSION_SCOPE_MISMATCH', '检查版本与工作会话绑定不一致，请进入全局或对应工作会话', 409)
            version = version or binding['dataset_version_ref']
        if version is None:
            raise _failure('BATCH_VERSION_REQUIRED', '请明确要核对的冻结版本', 422)
        frozen, result = check_version(session_service.versions, session_service.registry, version)
        return {**result, 'schema_version': 1, 'session_id': session_id, 'dataset_version_id': frozen['id'],
                'binding_source': 'explicit' if body.dataset_version_id else 'session_scope',
                'profile': 'annotation-default-v1', 'member_count': len(frozen['members']),
                'runtime_memory_checked': False, 'execution_guaranteed': False}

    @router.get('/sessions')
    def list_sessions(request: Request, kind: Literal['global','dataset_version'] | None = None,
                      dataset_version_id: UUIDText | None = None,
                      limit: int = Query(default=20, ge=1, le=50),
                      cursor: str | None = Query(default=None, max_length=4096)):
        queries(request, {'kind','dataset_version_id','limit','cursor'})
        return session_service.list(kind=kind,dataset_version_id=dataset_version_id,limit=limit,cursor=cursor)

    def session_projection(session_id,result):
        result['effective_tool_count']=len(scoped(session_id).snapshot())
        return result

    @router.get('/sessions/{session_id}', responses={200: {'model': SessionWorkflowResponse}})
    def get_session(session_id: UUIDText, request: Request):
        queries(request,set())
        return session_projection(session_id,session_service.detail(session_id, include_live=True))

    @router.get('/sessions/{session_id}/automatic')
    def automatic_progress(session_id: UUIDText, request: Request):
        from spectrumagent.agent.automatic_dialogue import progress
        queries(request,set())
        session_service.scope(session_id)
        return {'automatic_task': progress(session_service,session_id)}

    def experiment_active(session_id):
        dialogue = getattr(tools(), 'experiment_dialogue', None)
        return bool(dialogue and (dialogue.tasks.active(session_id) or dialogue.study.has_active(session_id)
                                  or dialogue.inference.service.has_active(session_id)))

    @router.post('/sessions/{session_id}/activate')
    def activate_session(session_id: UUIDText, request: Request):
        queries(request,set())
        session_service.activate(session_id)
        return {'session_id': session_id}

    @router.post('/sessions/{session_id}/archive')
    def archive_session(session_id: UUIDText, request: Request):
        queries(request,set())
        return session_service.archive(session_id, experiment_active=experiment_active)

    @router.get('/sessions/{session_id}/members')
    def list_members(session_id: UUIDText, request: Request, after: int = Query(default=0,ge=0), limit: int = Query(default=50,ge=1,le=100)):
        queries(request,{'after','limit'})
        return {'session_id':session_id,**session_service.members(session_id,after=after,limit=limit)}

    @router.get('/sessions/{session_id}/history')
    def get_history(session_id: UUIDText, request: Request, before: int | None = Query(default=None,ge=0),
                    after: int | None = Query(default=None,ge=0),limit: int = Query(default=50,ge=1,le=100)):
        queries(request,{'before','after','limit'})
        return history.page(session_id,before=before,after=after,limit=limit)

    @router.patch('/sessions/{session_id}/selection', responses={200: {'model': SessionWorkflowResponse}})
    def select_cube(session_id: UUIDText, body: SessionSelection, request: Request):
        queries(request,set())
        return session_projection(session_id,session_service.select(session_id,body.cube_id,include_live=True))

    from spectrumagent.agent import instructions

    @router.post('/sessions/{session_id}/objects')
    def session_objects(session_id: UUIDText, body: ObjectQuery):
        from spectrumagent.agent.object_catalog import listing
        session_service.scope(session_id)
        if body.bring:
            session_service.require_active(session_id)
        if body.vote:
            from spectrumagent.agent.object_catalog import resolve, reject
            with connect_database(database) as db:
                db.execute('BEGIN')
                row, = resolve(db, session_id, body.project_id, '@'+body.vote)
                if row['kind'] != 'vote':
                    reject()
            return votes(session_id).counts(session_id, row['model'], row['parent'], row['index'],
                row['id'], region=body.region, offset=body.offset)
        return listing(database, session_id, body.project_id, **body.model_dump(exclude={'project_id','vote','region'}))

    @router.get('/sessions/{session_id}/instructions')
    def instruction_status(session_id: UUIDText):
        return instructions.describe(history, session_id)

    @router.post('/sessions/{session_id}/instructions')
    def interrupt(session_id: UUIDText, body: Instruction, background: BackgroundTasks):
        status, queued = instructions.accept(history, session_id, body.model_dump(exclude_unset=True))
        if queued:
            background.add_task(instructions.drain, history, session_id, factory, tools)
        return instructions.describe(history, session_id, receipt=status)

    @router.get('/sessions/{session_id}/requests/{request_id}')
    def request_state(session_id: UUIDText, request_id: UUIDText, request: Request):
        queries(request, set())
        return history.request_state(session_id, request_id)

    @router.post('/sessions/{session_id}/requests/{request_id}/cancel')
    def cancel_request(session_id: UUIDText, request_id: UUIDText, request: Request):
        queries(request, set())
        return history.cancel(session_id, request_id)

    @router.post("/sessions/{session_id}/messages", response_class=StreamingResponse,
                 openapi_extra={"x-agent-tools": {**{name: model.model_json_schema()
                                                     for name, (model, _) in ANNOTATION_PLANS.items()},
                                                  **{name: model.model_json_schema()
                                                     for name, (model, _) in (BAND_TOOLS | SAM_TOOLS).items()},
                                                  **{name: TypeAdapter(model).json_schema()
                                                     for name, (model, _) in PREPROCESS_TOOLS.items()},
                                                  "annotations.observe": AnnotationObserve.model_json_schema(),
                                                  "tasks.observe": TaskObserve.model_json_schema(),
                                                  "experiments.csv_probe": CsvProbe.model_json_schema(),
                                                  "experiments.sampling_draft": SamplingProposal.model_json_schema(),
                                                  "experiments.csv_import_draft": CsvImportDraft.model_json_schema(),
                                                  "experiments.draft_get": DraftGet.model_json_schema(),
                                                  "experiments.inference_get": InferenceGet.model_json_schema(),
                                                  "experiments.inference_foreground_preview": ForegroundPreview.model_json_schema(),
                                                  "experiments.workspace_split_preview": WorkspaceSplitPreview.model_json_schema(),
                                                  "experiments.workspace_split": WorkspaceSplit.model_json_schema(),
                                                  "experiments.csv_split": CsvSplit.model_json_schema(),
                                                   "experiments.study_prepare": StudySpec.model_json_schema()}},
                 responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}})
    def message(session_id: str, body: ContentMessage | CheckMessage | PlanMessage | ActionMessage | RecoveryMessage, request: Request, progress: bool = False):
        queries(request,{'progress'})
        identifier(session_id)
        desktop_action = isinstance(body, ActionMessage)
        payload = body.model_dump(exclude_unset=True) if desktop_action else body.model_dump(exclude_none=True)
        if isinstance(body, (ContentMessage, ActionMessage)) and body.workspace:
            payload['workspace'] = workspace_payload(body.workspace)
        request_id = payload.pop('request_id', None)
        reply_stream = progress and request.headers.get('X-SpectrumAgent-Reply') == 'delta-v1'
        if isinstance(body, ContentMessage) and body.operator_prompt is not None:
            from spectrumagent.operator_prompts import PromptMachine, fail
            if operator_prompts is None or body.workspace is not None or body.references or body.sampling_cubes:
                fail('模板通道不可用或附加了不一致的工作区')
            operator_prompts.prepare_send(session_id, body.operator_prompt.prompt_id,
                body.operator_prompt.verification_id, body.content)
            events = history.execute(session_id, payload, lambda rid: PromptMachine(operator_prompts, session_id, factory(session_id)), request_id)
        else:
            # Only an explicit request for AI interpretation may use the client from a desktop action.
            use_model = not desktop_action or payload['ui_action']['kind'] == 'data_profile_advice'
            events = history.execute(session_id, payload, lambda rid: StateMachine(
                store, session_id, factory(session_id) if use_model else None, scoped(session_id, rid)),
                request_id, reply_stream=reply_stream)
        async def encode():
            import anyio
            def pull():
                try:return next(events)
                except StopIteration:return None
            try:
                while True:
                    item = await anyio.to_thread.run_sync(pull, abandon_on_cancel=True)
                    if item is None:break
                    event, data = item
                    if event == 'progress' and not progress:continue
                    if event == 'progress' and not reply_stream and 'activity' in data:
                        data = {key: value for key, value in data.items() if key != 'activity'}
                    yield "event: " + event + "\ndata: " + _json(data) + "\n\n"
            finally:
                close = getattr(events, 'close', None)
                if close:close()
        return StreamingResponse(encode(), media_type="text/event-stream")

    @router.get("/runtime")
    def runtime():
        """Observable runtime version of the orchestration actually in use."""
        registry = tools()
        with connect_database(database) as db:
            try:
                skill = active_skill(db)
            except Exception:
                skill = {"name": None, "id": None, "version_no": None}
            sessions = db.execute(
                "SELECT s.id, v.name FROM agent_session s JOIN skill_version v ON v.id=s.skill_version_id"
            ).fetchall()
        by_skill = {}
        for _identifier, name in sessions:
            by_skill[name] = by_skill.get(name, 0) + 1
        info = describe_runtime(registry)
        info.update({
            "skill_name": skill["name"],
            "skill_version_id": skill["id"],
            "skill_version_no": skill["version_no"],
            "sessions_by_skill": by_skill,
            "assistant_transport": {"protocol": 1, "progress": True, "cancel": True, "context": "journal-v1",
                                    "reply_delta": True, "annotation_actions": 2},
        })
        return info

    @router.get("/sessions/{session_id}/steps")
    def steps(session_id: str):
        columns = ("seq", "tool", "status", "arguments_json", "result_digest", "result_summary", "latency_ms", "created_at")
        return {"session_id": session_id, "steps": [{key: row[key] for key in columns} for row in store.steps(session_id)]}

    return router
