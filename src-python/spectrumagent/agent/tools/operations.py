"""Tool summaries for import, deletion impact, recipes and modeling.

Only import references can be issued here. Deletion confirmation and settings
changes belong to the local desktop APIs.
"""
from pathlib import Path
import os
from typing import Annotated, Literal

from pydantic import Field

from backend.database import connect_database
from spectrumagent.data import DataError
from spectrumagent.preprocess.export import export_run
from . import NoArguments, Reference, ToolInput


MAX_ITEMS = 10
SCAN_LIMIT = 50
HEADER_SUFFIXES = (".hdr", ".json", ".txt")


def label(value, fallback="未命名"):
    """Display name with every path marker, separator and data suffix removed."""
    if not isinstance(value, str) or not value.strip():
        return fallback
    name = value.strip().replace("\\", "/").rstrip("/").split("/")[-1]
    name = name.strip()
    stem, suffix = os.path.splitext(name)
    if suffix.lower() in HEADER_SUFFIXES:
        name = stem
    name = name.replace(":", "").replace("\n", " ").strip()
    return name[:60] or fallback


def finite(value):
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
        return None
    return value if isinstance(value, (str, int, float)) else None


class ReferenceBook:
    """Server-side holder for values the model must never see."""

    def __init__(self, database=None):
        self.database = database
        self.project_owners = {}
        self.sources = {}
        self.entries = {}
        self.counter = {"SRC": 0, "C": 0}

    def issue(self, kind, value):
        self.counter[kind] += 1
        reference = f"{kind}-{self.counter[kind]}"
        if self.database is not None:
            from spectrumagent.projects import current
            with connect_database(self.database) as db:
                self.project_owners[reference] = current(db)
        {"SRC": self.sources, "C": self.entries}[kind][reference] = value
        return reference

    def check_owner(self, reference):
        if self.database is not None and reference in self.project_owners:
            from spectrumagent import projects
            with connect_database(self.database) as db:
                if self.project_owners[reference] != projects.current(db):
                    raise projects.denied()

    def source(self, reference):
        self.check_owner(reference)
        value = self.sources.get(reference, self.entries.get(reference))
        if value is None:
            raise DataError("REFERENCE_EXPIRED", "导入源引用已失效，请重新列出导入源")
        return value


# ---------------------------------------------------------------- import


class ScanArguments(ToolInput):
    source_ref: Reference
    offset: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(ge=1, le=SCAN_LIMIT)] = SCAN_LIMIT


class ImportArguments(ToolInput):
    source_ref: Reference
    raw: bool = False
    confirm_new: bool = False


# ---------------------------------------------------------------- deletion


class DeletePreviewArguments(ToolInput):
    cube_ids: Annotated[list[Reference], Field(min_length=1, max_length=32)]


# ---------------------------------------------------------------- recipes


class SnvStep(ToolInput):
    op: Literal["snv"]
    zero_std: Literal["zeros", "nan", "error"] = "zeros"


class SmoothStep(ToolInput):
    op: Literal["sg_smooth"]
    window: Annotated[int, Field(gt=0)]
    polyorder: Annotated[int, Field(ge=0)]
    mode: Literal["interp", "mirror", "constant", "nearest", "wrap"] = "interp"


class DerivativeStep(ToolInput):
    op: Literal["sg_derivative"]
    order: Annotated[int, Field(ge=1, le=2)]
    window: Annotated[int, Field(gt=0)]
    polyorder: Annotated[int, Field(ge=0)]
    mode: Literal["interp", "mirror", "constant", "nearest", "wrap"] = "interp"


class StandardizeStep(ToolInput):
    op: Literal["standardize"]
    method: Literal["standard", "minmax", "area", "vector"]
    zero_std: Literal["zeros", "nan", "error"] = "zeros"


Step = Annotated[SnvStep | SmoothStep | DerivativeStep | StandardizeStep, Field(discriminator="op")]


class RecipeCreateArguments(ToolInput):
    code: Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9-]*$")]
    name: Annotated[str, Field(min_length=1, max_length=80)]
    steps: Annotated[list[Step], Field(max_length=8)]
    description: Annotated[str, Field(max_length=2000)] | None = None
    note: Annotated[str, Field(max_length=2000)] | None = None


class RunExportArguments(ToolInput):
    run_id: Reference
    scope: Literal['full_cube', 'table'] = 'full_cube'
    format: Literal['envi', 'csv', 'npz', 'mat'] = 'envi'
    precision: Literal['float64', 'float32_lossy'] = 'float64'
    missing_storage: Literal['summary_only', 'sidecar'] = 'summary_only'


# ---------------------------------------------------------------- modeling writes


class RegisterArguments(ToolInput):
    run_id: Reference
    name: Annotated[str, Field(min_length=1, max_length=120)] | None = None


class StageArguments(ToolInput):
    model_id: Reference
    stage: Literal["experiment", "candidate", "production"]


class InferArguments(ToolInput):
    model_id: Reference
    cube_id: Reference
    preprocess_run_id: Reference | None = None
    annotation_version_id: Reference | None = None


# ---------------------------------------------------------------- settings and paths


class ProjectArguments(ToolInput):
    project_id: Reference | None = None


def _pipeline(steps):
    return {"steps": [{"op": step.op, "version": 1, "params": step.model_dump(exclude={"op"})}
                      for step in steps]}


def _recipe_version(row):
    return {"recipe_version_id": row["id"], "recipe_version_no": row.get("version_no", 1)}


def register_operations(registry, *, datasets=None, recycle=None, runner=None, models=None,
                        inferences=None, training_sets=None, paths=None, database=None):
    book = ReferenceBook(database)

    # ------------------------------------------------------------ import
    def known_sources():
        if database is None:
            return []
        values = []
        with connect_database(database) as db:
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_path_settings'").fetchone()
            if exists:
                values = [row[0] for row in db.execute(
                    "SELECT source_path FROM project_path_settings WHERE project_id=? AND source_path<>'' ORDER BY source_path", (__import__("spectrumagent.projects", fromlist=["current"]).current(db),))]
        return [Path(value) for value in values if Path(value).is_dir()]

    def list_sources(arguments):
        roots = known_sources()
        book.sources.clear()
        result = {"status": "ok" if roots else "need_source_setup", "source_count": len(roots)}
        for index, root in enumerate(roots[:MAX_ITEMS], 1):
            result[f"source_{index}_ref"] = book.issue("SRC", root)
            # The configured root is a local path: only its ordinal is model-visible.
            result[f"source_{index}_name"] = f"数据源{index}"
            result[f"source_{index}_children"] = sum(1 for _ in root.iterdir()) if os.access(root, os.R_OK) else 0
        if not roots:
            result["hint"] = "尚无已登记的数据源目录，请先在设置界面登记一次；路径不允许进入模型上下文"
        return result

    def scan(arguments):
        root = book.source(arguments.source_ref)
        if not root.is_dir():
            raise DataError("INVALID_IMPORT", "该引用不是目录")
        children = []
        try:
            for entry in sorted(root.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower())):
                if entry.is_dir():
                    children.append((entry, "dir"))
                elif entry.suffix.lower() in HEADER_SUFFIXES:
                    children.append((entry, "header"))
        except OSError as error:
            raise DataError("DIRECTORY_UNREADABLE", "无法读取该目录") from error
        page = children[arguments.offset:arguments.offset + arguments.limit]
        result = {"status": "ok", "total_count": len(children), "count": len(page), "offset": arguments.offset,
                  "truncated": arguments.offset + len(page) < len(children)}
        for index, (entry, kind) in enumerate(page, 1):
            result[f"entry_{index}_ref"] = book.issue("C", entry)
            result[f"entry_{index}_name"] = label(entry.name)
            result[f"entry_{index}_kind"] = kind
            if kind == "header":
                result[f"entry_{index}_has_header"] = 1
            elif entry.is_dir():
                result[f"entry_{index}_has_header"] = 1 if any(
                    child.suffix.lower() in HEADER_SUFFIXES for child in entry.iterdir() if child.is_file()) else 0
            else:
                result[f"entry_{index}_has_header"] = 0
        return result

    def import_source(arguments):
        root = book.source(arguments.source_ref)
        try:
            response = datasets.import_path(str(root), raw=arguments.raw, confirm_new=arguments.confirm_new)
        except DataError as error:
            if getattr(error, "status_code", None) == 409 or error.code == "REIMPORT_ACTIVE_EXISTS":
                return {"status": "need_confirm", "conflict": error.code,
                        "hint": "该路径已有活跃记录；确认以新记录重新登记后再调用一次，confirm_new=true"}
            raise
        rows = response.datasets
        result = {"status": "imported", "dataset_count": len(rows),
                  "imported_count": sum(1 for row in rows if not row.existing),
                  "existing_count": sum(1 for row in rows if row.existing),
                  "truncated": len(rows) > MAX_ITEMS}
        for index, row in enumerate(rows[:MAX_ITEMS], 1):
            result[f"dataset_{index}_id"] = str(row.id)
            result[f"dataset_{index}_name"] = label(row.display_name)
            result[f"dataset_{index}_existing"] = 1 if row.existing else 0
            result[f"dataset_{index}_lines"] = int(row.dataset.shape[0])
            result[f"dataset_{index}_samples"] = int(row.dataset.shape[1])
            result[f"dataset_{index}_bands"] = int(row.dataset.shape[2])
        return result

    # ------------------------------------------------------------ deletion
    def delete_preview(arguments):
        preview = recycle.preview_batch([str(cube) for cube in arguments.cube_ids])
        return {"status": "ok", "cube_count": len(preview["cube_ids"]),
                "directory_count": len(preview["directories"]),
                "training_runs": preview["training_runs"],
                "total_bytes": preview["total_bytes"],
                "hint": "仅预览影响。永久删除请到数据集界面重新核对清单并确认。"}

    # ------------------------------------------------------------ recipes
    def recipe_create(arguments):
        row = runner.recipes.create(arguments.code, arguments.name, arguments.description,
                                    _pipeline(arguments.steps), note=arguments.note)
        versions = row.get("versions") or []
        result = {"recipe_id": row["id"], "recipe_code": row["code"], "recipe_name": label(row["name"]),
                  "step_count": len(arguments.steps), "version_count": len(versions)}
        if versions:
            result.update(_recipe_version(versions[-1]))
        return result

    def run_export(arguments):
        row = export_run(runner, arguments.run_id, precision=arguments.precision, missing_storage=arguments.missing_storage, scope=arguments.scope, format=arguments.format)
        return {"status": row.get("status", "succeeded"), "run_id": row.get("run_id", arguments.run_id),
                'view_kind':'exports', 'export_id':row['export_id'],
                'scope':row['scope'], 'format':row['format']}

    # ------------------------------------------------------------ modeling writes
    def register_model(arguments):
        row = models.register(arguments.run_id, arguments.name)
        return {"model_id": row["id"], "run_id": row.get("run_id", arguments.run_id),
                "stage": row.get("stage", "experiment"), "version": row.get("version", 1),
                **({'training_protocol': row['training_protocol']} if row.get('training_protocol') else {}),
                "name_available": 1 if row.get("name") else 0}

    def set_stage(arguments):
        row = models.set_stage(arguments.model_id, arguments.stage)
        return {"model_id": row["id"], "stage": row["stage"]}

    def infer(arguments):
        from ..regression_admission import inference_claim
        from ..tool_context import owner_session
        sid = owner_session.get()
        if not sid:
            raise DataError('DRAFT_OWNER_REQUIRED', '需要当前会话')
        row = inferences.create(arguments.model_id, arguments.cube_id,
                                arguments.preprocess_run_id, arguments.annotation_version_id,
                                _claim=inference_claim(inferences.database, sid, arguments))
        stats = row.get("stats") or {}
        return {"inference_run_id": row["id"], "status": row.get("status", "succeeded"),
                "model_id": row.get("model_id", arguments.model_id),
                "n_pixels": int(stats.get("n_pixels", 0)),
                "n_foreground": int(stats.get("n_foreground", 0)),
                "sample_prediction": finite(stats.get("sample_prediction")),
                'calibration_origin': stats.get('calibration_origin', ''),
                'statistics_scope': stats.get('statistics_scope'),
                'input_warning': stats.get('warning'),
                "out_of_domain_count": int(stats.get("out_of_domain_count", 0)),
                "quality_label": stats.get("quality_label", "")}

    # ------------------------------------------------------------ settings and paths
    def project_paths(arguments):
        if database is None:
            raise DataError("TOOL_NOT_IMPLEMENTED", "缺少数据库绑定")
        with connect_database(database) as db:
            from spectrumagent import projects
            project = projects.current(db)
            if arguments.project_id is not None and arguments.project_id != project:
                raise projects.denied()
            row = None
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_path_settings'").fetchone():
                row = db.execute("SELECT source_path<>'',output_root<>'' FROM project_path_settings "
                                 "WHERE project_id=?", (project,)).fetchone()
        source, output = row or (0, 0)
        return {"project_id": project, "source_configured": source, "output_configured": output,
                "source_set": source, "output_set": output}

    tools = [
        ("sources.list", NoArguments, "列出服务端已登记的数据源目录（路径不进模型，只给引用）；无登记时返回 need_source_setup", list_sources, paths is not None or database is not None),
        ("sources.scan", ScanArguments, "按 source_ref 列出下一层的子目录与数据头，返回 entry 引用；不返回真实路径", scan, datasets is not None),
        ("datasets.import", ImportArguments, "按 source_ref 导入整批数据；冲突返回 need_confirm，确认后以 confirm_new=true 重试；不返回路径与谱值", import_source, datasets is not None),
        ("datasets.delete_preview", DeletePreviewArguments, "仅查询删除影响的数量和大小。永久删除请到数据集界面重新预览并确认", delete_preview, recycle is not None),
        ("preprocess.recipe_create", RecipeCreateArguments, "组合算子新建配方（snv、sg_smooth、sg_derivative、standardize）；返回 recipe 与首个版本引用", recipe_create, runner is not None),
        ("preprocess.run_export", RunExportArguments, "导出已成功的 run：full_cube/envi 或 table/csv、npz、mat；返回 export_id、scope 与 format", run_export, runner is not None and paths is not None),
        ("modeling.register", RegisterArguments, "把成功的分类或回归训练 run 注册为模型；返回 model_id", register_model, models is not None),
        ("modeling.set_stage", StageArguments, "设置模型阶段：experiment、candidate、production；同目标只有一个生产模型", set_stage, models is not None),
        ("modeling.infer", InferArguments, "对指定回归模型和cube推理。training_snapshot模型直接使用冻结参数，未标注新数据不需要预处理run或标注；不提供标注时统计整图（含背景），不能称为目标物含量。有明确标注可传其引用限定前景，额外run如提供仍须匹配；历史重建模型仍须两个引用", infer, inferences is not None),
        ("projects.paths_get", ProjectArguments, "读取项目数据源与输出根的登记状态；只返回是否已配置，不返回路径", project_paths, database is not None),
    ]
    for name, arguments, description, handler, ready in tools:
        registry.register(name, arguments, description, handler if ready else None)
    from .recipe_drafts import register_draft_operations
    register_draft_operations(registry,runner)
