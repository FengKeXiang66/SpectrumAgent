"""Strict inputs and service bindings for skills, scoped workflows and dedicated tools."""
from dataclasses import dataclass, replace
import math
import json
from types import MappingProxyType
from typing import Annotated, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from backend.database import connect_database
from spectrumagent.projects import current as project_current
from spectrumagent.data import DataError
from spectrumagent.data.error_catalog import DiagnosticValueError, REASON_DIAGNOSTICS
from spectrumagent.data.validation import safe_error, validation_error, PARAMETER_ERRORS
from spectrumagent.preprocess.submissions import RESERVED_INPUT_FIELDS
from ..local_admin import require_agent_access
from ..tool_policy import Access, Caller, ENABLE_KIT, HIDDEN_NAMES, V2_POLICIES, ExperimentGroup, Kit, ToolPolicy, is_retired
from .annotations import draft_get, add_region, select_candidates


class ToolInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)

    @model_validator(mode='after')
    def valid_references(self):
        for key, value in self.__dict__.items():
            if key.endswith(('_id', '_ref', '_ids')):
                values = value if isinstance(value, list) else [value]
                if any(isinstance(v, str) and v.strip().lower() in {'', 'null', 'none', 'undefined', 'nan'} for v in values):
                    raise ValueError(key + ' 需要真实引用，不能使用空值占位字符串')
        return self


Reference = Annotated[str, Field(min_length=1)]
PositiveInt = Annotated[int, Field(gt=0)]


class NoArguments(ToolInput):
    pass


class EnableKitArguments(ToolInput):
    kit: Kit
    group: ExperimentGroup | None = None

    @model_validator(mode="after")
    def experiment_only(self):
        if self.group is not None and self.kit != "experiment":
            raise ValueError("只有 experiment 可以选择工具组")
        return self


class DescribeArguments(ToolInput):
    dataset_id: Reference


class CubeArguments(ToolInput):
    cube_id: Reference


class GestureReference(ToolInput):
    gesture_ref: Reference


class RegionArguments(CubeArguments):
    revision: PositiveInt
    geometry: GestureReference


class AddRegionArguments(RegionArguments):
    op: Literal["add"] = "add"  # TASK-07 §2.4: omitted op means add.
    class_code: Reference
    confidence: Literal["high", "medium", "low"] | None = None


class UncertainRegionArguments(RegionArguments):
    op: Literal["uncertain"]


class EraseRegionArguments(RegionArguments):
    op: Literal["erase"]


# Distinct extra-forbid branches prohibit even null class/confidence on erase
# or uncertain, in JSON Schema as well as Pydantic validation.
DraftRegionArguments = AddRegionArguments | UncertainRegionArguments | EraseRegionArguments


class SLICParameters(ToolInput):
    # Fields/ranges from #04 SuperpixelRequest, with no invented tool defaults.
    n_segments: PositiveInt
    compactness: Annotated[float, Field(gt=0)]
    pca_components: PositiveInt


class SAMParameters(ToolInput):
    # #04 DiffuseRequest's seed is a canvas reference, never free geometry.
    gesture_ref: Reference
    threshold: Annotated[float, Field(ge=-1, le=1)]
    queue_min_similarity: Annotated[float, Field(ge=-1, le=1)]


class SLICCandidates(CubeArguments):
    class_code: Reference
    method: Literal["SLIC"]
    params: SLICParameters


class SAMCandidates(CubeArguments):
    class_code: Reference
    method: Literal["SAM"]
    params: SAMParameters


class ConfirmArguments(CubeArguments):
    revision: PositiveInt
    overwrite: bool | None = None
    note: Annotated[str, Field(max_length=2000)] | None = None  # Existing #04 SaveRequest limit.


class ExportArguments(CubeArguments):
    version_id: Reference


class RunArguments(CubeArguments):
    annotation_version_id: Reference
    recipe_version_id: Reference


class CompareArguments(CubeArguments):
    annotation_version_id: Reference
    recipe_version_ids: Annotated[list[Reference], Field(min_length=1)]


_FORBIDDEN_FIELDS = {"point", "points", "coords", "coordinates", "polygon", "spectra", "spectrum", "values", "bands"}


def validate_schema(schema):
    """Reject geometric fields and free objects at every nested schema level."""
    if not isinstance(schema, dict):
        raise ValueError("schema must be an object")
    def visit(node):
        if isinstance(node, dict):
            if not any(key in node for key in ("type", "$ref", "anyOf", "oneOf", "allOf", "enum", "const")):
                raise ValueError("untyped tool fields are forbidden")
            if (_FORBIDDEN_FIELDS | RESERVED_INPUT_FIELDS).intersection(node.get("properties", {})):
                raise ValueError("geometry/spectrum fields are forbidden")
            if node.get("type") == "object" and node.get("additionalProperties") is not False:
                raise ValueError("tool objects must forbid extra properties")
            for value in node.get("properties", {}).values():
                visit(value)
            for value in node.get("$defs", {}).values():
                visit(value)
            if "items" in node:
                visit(node["items"])
            for key in ("anyOf", "oneOf", "allOf"):
                for value in node.get(key, []):
                    visit(value)
        else:
            raise ValueError("typed schema node required")
    visit(schema)


def validate_snapshot(snapshot):
    if not isinstance(snapshot, list):
        raise ValueError("tools must be a list")
    names = set()
    for tool in snapshot:
        function = tool["function"]
        if tool["type"] != "function" or function["name"] in names:
            raise ValueError("invalid or duplicate tool")
        names.add(function["name"])
        validate_schema(function["parameters"])


def _parameters(adapter):
    """Inline Pydantic local refs for a self-contained wire schema.

    '#/$defs/...' otherwise looks like a path to the unchanged G1 deny scan.
    Keep that backstop intact and mechanically inline the generated schema.
    """
    schema = adapter.json_schema()
    definitions = schema.pop("$defs", {})
    def expand(node, ancestors=()):
        if not isinstance(node, dict):
            return node
        result = {}
        if "$ref" in node:
            reference = node["$ref"]
            prefix = "#/$defs/"
            if not reference.startswith(prefix) or reference in ancestors:
                raise ValueError("tool schema refs must be local and acyclic")
            result.update(expand(definitions[reference[len(prefix):]], (*ancestors, reference)))
        for key, value in node.items():
            # Inline oneOf branches still discriminate by their literal tags.
            # The original discriminator pointers would dangle after inlining.
            if key in {"$ref", "title", "discriminator"}:
                continue
            if key in {"properties", "patternProperties", "dependentSchemas", "$defs", "definitions"}:
                # The keys here are names, including legitimate fields called "title".
                value = {name: expand(child, ancestors) for name, child in value.items()}
            elif key in {"allOf", "anyOf", "oneOf", "prefixItems"}:
                value = [expand(child, ancestors) for child in value]
            elif key in {"items", "additionalProperties", "propertyNames", "contains", "not",
                         "if", "then", "else", "unevaluatedItems", "unevaluatedProperties"}:
                value = expand(value, ancestors)
            result[key] = value
        return result
    return expand(schema)


@dataclass(frozen=True)
class RegisteredTool:
    name: str
    description: str
    adapter: TypeAdapter
    handler: Callable | None
    human_check: bool = False
    gpu: bool = False
    estimate_ms: int | None = None
    policy: ToolPolicy | None = None

    @property
    def ready(self):
        return self.handler is not None


class ToolRegistry:
    def __init__(self):
        self._tools = {}
        self._schemas = {}
        self._assembling = False
        self._bindings = {}
        # Hidden v2 handlers remain addressable only through their scoped callers.
        self.hidden_names = set()

    @property
    def workflow_bound(self):
        """Only _bind_v2 publishes a policy-bound registry, including partial builds."""
        return (not self._assembling and isinstance(self._tools, MappingProxyType)
                and self.catalogue_version == 2)

    def register(self, name, arguments, description, handler=None, *, human_check=False, gpu=False, estimate_ms=None):
        require_agent_access((name,))
        if not self._assembling and is_retired(name):
            raise ValueError(f"retired tool: {name}")
        if isinstance(self._tools, MappingProxyType):
            raise ValueError(f"published v2 catalogue is closed: {name}")
        if name in self._tools:
            raise ValueError(f"duplicate tool: {name}")
        adapter = TypeAdapter(arguments)
        validate_schema(adapter.json_schema())
        self._tools[name] = RegisteredTool(name, description, adapter, handler, human_check, gpu, estimate_ms)
        if self._assembling:
            self._bindings[name] = (adapter, handler)

    @classmethod
    def references(cls, registrations):
        tools = cls()
        tools._assembling = True
        tools.catalogue_version = 2
        for registration in registrations:
            tools.register(*registration)
        tools._bind_v2(complete=False,require_ready=True,references=True)
        tools._assembling = False
        return tools

    def _bind_v2(self, *, complete, require_ready, references=False):
        """Bind only the final registrations. Partial builds may omit whole services."""
        from .. import tool_policy
        policies = tool_policy.REFERENCE_POLICIES if references else V2_POLICIES
        missing = self._tools.keys() - policies.keys()
        orphaned = policies.keys() - self._tools.keys() if complete else set()
        if missing or orphaned:
            raise ValueError(f"v2 missing policies: {sorted(missing)}, orphan policies: {sorted(orphaned)}")
        from ..experiment_authorization import LABELS
        bound = {}
        for name, tool in self._tools.items():
            policy = policies[name]
            if name != tool.name or name != policy.name:
                raise ValueError(f"v2 tool identity mismatch: {name}")
            if (require_ready or tool.ready) and not callable(tool.handler):
                raise ValueError(f"v2 handler unavailable: {name}")
            if (policy is not (tool_policy.REFERENCE_POLICIES if references else tool_policy.V2_POLICIES).get(name)
                    or tool.policy is not None or name not in self._bindings
                    or self._bindings[name][0] is not tool.adapter or self._bindings[name][1] is not tool.handler
                    or (name in LABELS) != (policy.access in {Access.EDIT, Access.SPLIT})
                    or (name in tool_policy.TRIAL_READS) != (policy.access is Access.TRIAL)):
                raise ValueError(f"v2 conflicting binding: {name}")
            if tool.human_check and not policy.human_check:
                raise ValueError(f"undeclared human check: {name}")
            bound[name] = replace(tool, policy=policy, human_check=policy.human_check)
        self._bindings.clear()
        self._tools = MappingProxyType(bound)
        self.hidden_names = HIDDEN_NAMES

    def resolve(self, name):
        require_agent_access((name,))
        if self._assembling:
            raise RuntimeError("tool catalogue is still being assembled")
        try:
            return self._tools[name]
        except KeyError:
            raise DataError("TOOL_NOT_FOUND", "工具未注册") from None

    def snapshot(self):
        if self._assembling:
            raise RuntimeError("tool catalogue is still being assembled")
        # Cache only the adapter's static schema. Callers narrow their private copy.
        def schema(adapter):
            if adapter not in self._schemas:
                self._schemas[adapter] = json.dumps(_parameters(adapter), ensure_ascii=False)
            return json.loads(self._schemas[adapter])

        return [{"type": "function", "function": {"name": tool.name, "description": tool.description,
                 "parameters": schema(tool.adapter)}} for tool in self._tools.values()
                if tool.name not in self.hidden_names]

    def validate(self, name, arguments):
        tool = self.resolve(name)
        def check_reserved(value):
            if isinstance(value, dict):
                if RESERVED_INPUT_FIELDS.intersection(value):
                    raise DataError('TOOL_ARGS_INVALID', '模型不得提供服务端操作身份或授权上下文',
                                    reason_code='operation_context_forbidden')
                for item in value.values():
                    check_reserved(item)
            elif isinstance(value, list):
                for item in value:
                    check_reserved(item)
        try:
            check_reserved(json.loads(arguments) if isinstance(arguments, str) else arguments)
        except (ValueError, TypeError):
            pass  # The strict adapter below reports malformed JSON.
        try:
            # Keep missing-mode feedback local to the selected schema, including legacy image calls.
            if name == 'preprocess.preview':
                from .preprocess_preview import ImageTrial, SpectralTrial
                try:
                    raw = json.loads(arguments) if isinstance(arguments, str) else arguments
                except ValueError:
                    raw = None
                if isinstance(raw, dict):
                    model = SpectralTrial if 'source' in raw else ImageTrial
                    if isinstance(arguments, str):
                        return model.model_validate_json(arguments, strict=True)
                    return model.model_validate(arguments, strict=True)
            if isinstance(arguments, str):
                return tool.adapter.validate_json(arguments, strict=True)
            return tool.adapter.validate_python(arguments, strict=True)
        except ValidationError as error:
            # No raw arguments, coordinate arrays or provider text in errors.
            if name == 'experiments.study_prepare':
                for item in error.errors(include_input=False, include_url=False):
                    cause = item.get('ctx', {}).get('error')
                    if isinstance(cause, DiagnosticValueError):
                        spec = REASON_DIAGNOSTICS.get(cause.reason_code)
                        if spec and 'STUDY_PREPARE_INVALID' in spec.codes:
                            raise DataError('STUDY_PREPARE_INVALID', spec.reason,
                                            reason_code=cause.reason_code) from None
            model = getattr(tool.adapter, '_type', None)
            allowed = tuple(getattr(model, 'model_fields', ()))
            failure = validation_error("TOOL_ARGS_INVALID", error, allowed, schema=_parameters(tool.adapter))
            fields = failure.payload.context.get('fields')
            if isinstance(fields, list):
                if allowed and any(isinstance(item, dict) and item.get('rule') == 'extra_forbidden' for item in fields):
                    failure.payload.context['declared_fields'] = list(allowed[:24])
                if name == 'experiments.inference_update':
                    nested = {'mapping_window_nm', 'nearest_tolerance_nm', 'quality', 'foreground',
                              'wavelength_unit', 'source_refs', 'exclusions', 'exclusions_ref', 'region'}
                    for item in fields:
                        if (isinstance(item, dict) and item.get('rule') == 'extra_forbidden'
                                and item.get('field') in nested):
                            item['rule'] = 'nested_input'
                            item['message'] = '这些字段属于 input 对象，请放入 input 内，不要放在工具顶层'
                elif name == 'experiments.workspace_split':
                    spatial_fields = {'axis', 'position', 'shift', 'test_side', 'image_number', 'basis'}
                    for item in fields:
                        if (isinstance(item, dict) and item.get('rule') == 'extra_forbidden'
                                and item.get('field') in spatial_fields):
                            item['rule'] = 'nested_spatial'
                            item['message'] = '空间分界线字段属于 spatial 对象，请放入 experiments.workspace_split 的 spatial 内'
                elif name == 'experiments.workspace_split_preview':
                    spatial_fields = {'spatial', 'axis', 'position', 'shift', 'test_side', 'image_number', 'basis'}
                    for item in fields:
                        if (isinstance(item, dict) and item.get('rule') == 'extra_forbidden'
                                and item.get('field') in spatial_fields):
                            item['rule'] = 'wrong_spatial_tool'
                            item['message'] = '空间分界线预览请改用 experiments.workspace_split(spatial=...)，不要使用 workspace_split_preview'
            raise failure from None

    def invoke(self, name, arguments):
        """Standalone local helpers and legacy registries have no workflow credentials."""
        tool = self.resolve(name)
        if tool.policy and Caller.LOCAL not in tool.policy.callers(tool.policy.access):
            raise DataError('OPERATION_NOT_AUTHORIZED', '此工具需要专用入口或会话校验。')
        return self._invoke(tool, arguments)

    def _invoke(self, tool, arguments):
        name = tool.name
        validated = self.validate(name, arguments)
        if not tool.ready:
            raise DataError("TOOL_NOT_IMPLEMENTED", "工具底层尚未就绪")
        try:
            summary = tool.handler(validated)
        except DataError as error:
            if getattr(error, "validated_fields", False):
                raise
            safe = safe_error(error)
            metadata = {key: value for key, value in safe.items()
                        if key not in {'error', 'reason', 'detail', 'expected'} and not key.startswith('field_')}
            fields = [dict(field=safe[f'field_{i}_location'], message=safe[f'field_{i}_message'])
                      for i in range(1, 9) if f'field_{i}_location' in safe]
            if fields:
                metadata['fields'] = fields
            failure = DataError(error.code, safe['detail'], **metadata)
            # Never put the original message into serialized context or model history.
            failure.local_detail = error.payload.detail
            raise failure from None
        # Return summaries only. Future draft bindings must implement their
        # specified scalar whitelist here, never return full REST documents.
        if not isinstance(summary, dict) or any(
            not isinstance(key, str) or key in _FORBIDDEN_FIELDS | {"document", "sample_pixels", "bbox", "path", "filename"}
            or value is not None and type(value) not in (str, int, float, bool)
            or isinstance(value, float) and not math.isfinite(value)
            for key, value in summary.items()
        ):
            raise DataError("TOOL_RESULT_INVALID", "工具摘要必须符合标量白名单")
        return summary


def _run_summary(row):
    result = {"run_id": row["id"]}
    for key in ("cube_id", "annotation_version_id", "recipe_version_id", "status", "input_fingerprint"):
        if key in row:
            result[key] = row[key]
    metrics = row.get("metrics") or {}
    for key in ("fisher", "interclass_distance", "intraclass_variance", "snr_nan_count", "nan_spectra_skipped"):
        if key in metrics:
            result[key] = metrics[key]
    for key in ("mean", "median", "p10", "p90", "n_pixels"):
        if key in metrics.get("snr", {}):
            result["snr_" + key] = metrics["snr"][key]
    if row.get("error"):
        result["error_code"] = row["error"]["error"]
        if row['error']['error'] in PARAMETER_ERRORS:
            error = DataError(row['error']['error'],row['error'].get('detail','参数不合法'),**row['error'].get('context',{}))
            result.update(safe_error(error))
    return result


def check_run_error(row,completed_count=0):
    error = row.get('error') or {}
    if error.get('error') in PARAMETER_ERRORS:
        raise DataError(error['error'],'运行参数需要修正',**error.get('context',{}),run_id=row['id'],completed_count=completed_count)


def build_registry(*, datasets=None, runner=None, comparison=None, database=None, sessions=None, diffusion=None, catalogue_version=1, batch_prepare=None,
                   require_complete_v2=False,
                   training=None, models=None, inferences=None, versions=None, engine=None,
                   recycle=None, training_sets=None, paths=None, experiments=None):
    """Build the v1 skill snapshot or publish a policy-bound v2 registry.

    Dedicated planners construct ToolRegistry directly and own their dispatch.
    """
    registry = ToolRegistry()
    if catalogue_version not in (1, 2):
        raise ValueError("unsupported tool catalogue version")
    if require_complete_v2 and catalogue_version != 2:
        raise ValueError("application requires the v2 tool catalogue")
    registry.catalogue_version = catalogue_version
    registry.database = database
    registry._assembling = True

    def list_datasets(arguments):
        with connect_database(datasets.database) as db:
            ids = [row[0] for row in db.execute('SELECT id FROM dataset_registry WHERE project_id=? ORDER BY id', (project_current(db),))]
        return {"count": len(ids), "dataset_ids": ", ".join(ids)}

    def describe(arguments):
        dataset, _ = datasets.get(arguments.dataset_id)
        return {"dataset_id": arguments.dataset_id, "n_lines": dataset.shape[0],
                "n_samples": dataset.shape[1], "n_bands": dataset.shape[2],
                "dtype": dataset.dtype, "interleave": dataset.interleave}

    def run(arguments):
        row = runner.run(arguments.cube_id, arguments.annotation_version_id, arguments.recipe_version_id)
        check_run_error(row)
        result = _run_summary(row)
        if catalogue_version == 2:
            from .workflows import run_provenance
            result.update(run_provenance(runner, row))
        return result

    def compare(arguments):
        result = comparison.compare(arguments.cube_id, arguments.annotation_version_id, arguments.recipe_version_ids)
        summary = {"run_count": len(result["runs"])}
        for index, row in enumerate(result["runs"], 1):
            summary.update({f"run_{index}_{key}": value for key, value in _run_summary(row).items()})
        for row in result["ranking"]:
            for key in ("run_id", "recipe_version_id", "fisher"):
                summary[f"rank_{row['rank']}_{key}"] = row[key]
        if catalogue_version == 2:
            from .workflows import comparison_notes, run_provenance
            summary.update(comparison_notes(result))
            if runner is not None:
                for index, row in enumerate(result["runs"], 1):
                    summary.update({f"run_{index}_{key}": value for key, value in run_provenance(runner, row).items()})
        return summary

    def settings(arguments):
        from ..llm import read_settings
        value = read_settings(database)
        # Provider URL and the credential are not LLM context. Read persisted
        # non-sensitive settings, expose only scalars without paths.
        return {"configured": bool(value.base_url and value.model), "model": value.model,
                "temperature": value.temperature, "max_tokens": value.max_tokens, "timeout_ms": value.timeout_ms}

    registry.register("datasets.list", NoArguments, "数据集列表", list_datasets if datasets is not None else None)
    registry.register("datasets.describe", DescribeArguments, "数据集描述", describe if datasets is not None else None)
    registry.register("annotations.draft_get", CubeArguments,
                      "草稿摘要：cube_id、revision、n_regions、n_classes、updated_at、estimated_mat_bytes，完整 document 只走 REST 响应",
                      (lambda arguments: draft_get(sessions, arguments)) if sessions is not None else None)
    registry.register("annotations.draft_add_region", DraftRegionArguments,
                      "画布手势引用，op=add 必填 class_code，uncertain、erase 禁传 class_code、confidence",
                      (lambda arguments: add_region(sessions, arguments)) if sessions is not None else None)
    registry.register("annotations.draft_select_candidates", SLICCandidates | SAMCandidates, "SLIC、SAM 扩散算法候选",
                      (lambda arguments: select_candidates(sessions, diffusion, arguments)) if sessions is not None else None)
    registry.register("preprocess.run", RunArguments, "预处理运行", run if runner is not None else None)
    registry.register("preprocess.compare", CompareArguments, "预处理配方对比", compare if comparison is not None else None)
    from .training_mat import export
    registry.register("training_mat.export", ExportArguments, "训练 MAT 导出",
                      (lambda arguments: export(sessions, arguments)) if sessions is not None else None, estimate_ms=650)
    registry.register("settings.llm_get", NoArguments, "LLM 设置（无 key）", settings if database is not None else None)
    if catalogue_version == 2:
        from ..goals import Intent, TOOL, propose
        registry.register(TOOL, Intent, "仅当本条用户消息明确设立或修订跨回合科研目标时用 revise，"
                          "沿用用户原文，不能授权或执行。科普直接答或用 question，歧义用 clarify 并提问。", propose)
        registry.register(ENABLE_KIT, EnableKitArguments, "按当前目录展开 kit，experiment 可选 group。下一次请求再调用新工具，不执行或授权业务。",
                          lambda arguments: {"kit": arguments.kit, "enabled": True,
                                             **({"group": arguments.group} if arguments.group else {})})
        from ..annotation_planner import register_planning
        register_planning(registry, sessions)
        from .band_trials import TOOLS as band_tools, run as band_run
        for name, (model, description) in band_tools.items():
            registry.register(name, model, description, band_run if sessions is not None else None)
        from .sam_preview import TOOLS as sam_tools, run as sam_run
        from .preprocess_preview import TOOLS as preview_tools, run as preview_run
        registry.preview_runner = runner
        for name, (model, description) in preview_tools.items():
            registry.register(name, model, description, preview_run if runner and sessions else None)
        for name, (model, description) in sam_tools.items():
            registry.register(name, model, description, sam_run if sessions is not None else None)
        from .annotation_observe import AnnotationObserve, observe
        from .task_observe import TaskObserve, observe as observe_task
        registry.register('tasks.observe', TaskObserve,
                          '只读查询会话任务、断线受理和采用记录。空参查活动任务，detail=stop 查停止状态，'
                          'propose_stop 展示停止操作，reconcile 展示原记录对账。',
                          observe_task if sessions is not None else None)
        registry.register('annotations.observe', AnnotationObserve,
                          '只读核对自动标注进度、结果、失败、未检出或参考区域和轮次。仅 references 可筛选。不会打开卡片。',
                          observe if sessions is not None else None)
        from .workflows import register_workflows
        register_workflows(registry, datasets=datasets, runner=runner, comparison=comparison,
                           sessions=sessions, diffusion=diffusion, batch_prepare=batch_prepare)
        # Bound by the request-local ScopedToolRegistry, never by a shared
        # Workflows.current_session field. v1's pinned snapshot is unchanged.
        from .modeling import register_modeling_tools
        register_modeling_tools(registry, training=training, models=models, inferences=inferences,
                                versions=versions, database=database, datasets=datasets, engine=engine)
        # Import, deletion impact preview, recipe composition and modeling.
        from .operations import register_operations
        register_operations(registry, datasets=datasets, recycle=recycle, runner=runner, models=models,
                            inferences=inferences, training_sets=training_sets, paths=paths, database=database)
        registry.modeling.training_sets = training_sets
        from .interactive import register_interactive
        register_interactive(registry,datasets=datasets,runner=runner,sessions=sessions,paths=paths,
                             database=database,training=training,training_sets=training_sets,diffusion=diffusion)
        if experiments is not None:
            from spectrumagent.experiments.conversation import ExperimentDialogue
            from .experiments import register_experiments
            dialogue = ExperimentDialogue(experiments)
            from .experiment_inputs import register_tools
            register_experiments(registry, dialogue)
            register_tools(registry, dialogue)
    from .current import register_current
    register_current(registry, sessions, runner)
    if catalogue_version == 2 and datasets is not None and sessions is not None and paths is not None:
        from ..data_intake import DatasetIntake
        registry.data_intake = DatasetIntake(datasets, sessions, runner)
        if training is not None:
            from ..regression_plan import register as register_regression_plans
            register_regression_plans(registry, datasets=datasets, runner=runner, sessions=sessions, training=training)
    if database is not None and sessions is not None:
        from spectrumagent.clarification import DraftService
        # Empty controlled registry. N03/N04/N05 register real fields in trusted startup code.
        registry.clarification_drafts = DraftService(database)
    if catalogue_version == 2:
        # These dependencies determine which registration blocks run. Optional
        # runtime services can affect readiness without changing membership.
        complete = all(service is not None for service in
                       (experiments, sessions, runner, datasets, paths, training))
        registry._bind_v2(complete=require_complete_v2 or complete, require_ready=require_complete_v2)
    else:
        registry._bindings.clear()
    registry._assembling = False
    return registry
