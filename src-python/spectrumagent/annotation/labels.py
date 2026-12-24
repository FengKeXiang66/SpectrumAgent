"""Project label registry, following TASK-04 §§4.1, 4.3, 4.4, 5.1 (R13)."""
from datetime import datetime, timezone
import json
import re
from pathlib import Path
import sqlite3
from threading import RLock
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, ValidationError, model_validator

from backend.database import connect_database
from spectrumagent.data import DataError


Nonempty = Annotated[str, Field(min_length=1, pattern=r".*\S.*")]
LABEL_COLORS = ('#3b82f6', '#f97316', '#22c55e', '#a855f7', '#ef4444', '#06b6d4', '#eab308', '#ec4899')


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SchemaField(Input):
    name: Nonempty
    tree_path: Annotated[str, Field(min_length=1, pattern=r"^[^/\s]+(?:[^/]*[^/\s])?$")]
    field_type: Literal["enum", "bool", "continuous", "ordinal"]
    unit: str | None = None
    config: JsonValue = None


class SchemaRequest(Input):
    project_id: Nonempty
    schema_field: SchemaField = Field(alias="schema")


class CatalogRequest(Input):
    project_id: Nonempty
    from_catalog: Literal["plastic"]
    codes: Annotated[list[Nonempty], Field(min_length=1)]


class CustomRequest(Input):
    project_id: Nonempty
    code: Nonempty
    name: Nonempty
    tree_path: Nonempty
    color_hex: Annotated[str, Field(pattern=r"^#[0-9a-fA-F]{6}$")]
    # TASK-04 §§4.1/4.3: NULL or 0..9; 0 is background-only.
    shortcut_key: Annotated[int, Field(strict=True, ge=0, le=9)] | None = None
    is_background: StrictBool = False


class SimpleLabelRequest(Input):
    """Minimal workbench creation: the user supplies only a name and a color.

    The internal code and tree path are generated here so no structured
    registration ever leaks into the annotation UI.
    """
    project_id: Nonempty
    name: Nonempty
    color_hex: Annotated[str, Field(pattern=r"^#[0-9a-fA-F]{6}$")]


class ProjectLabelNames(Input):
    """Explicitly reviewed names only. Never assign a sample or a region."""
    project_id: Nonempty
    names: Annotated[list[Nonempty], Field(min_length=1, max_length=100)]


LabelRequest = CatalogRequest | CustomRequest | SchemaRequest | SimpleLabelRequest | ProjectLabelNames


class LabelPatch(Input):
    name: Nonempty | None = None
    color_hex: Annotated[str, Field(pattern=r"^#[0-9a-fA-F]{6}$")] | None = None
    shortcut_key: Annotated[int, Field(strict=True, ge=0, le=9)] | None = None
    tree_path: Nonempty | None = None

    @model_validator(mode="after")
    def supplied_values(self):
        if not self.model_fields_set or any(getattr(self, key) is None for key in self.model_fields_set - {"shortcut_key"}):
            raise ValueError("至少提供一个字段，只有 shortcut_key 可清空")
        return self


class FolderRule(Input):
    directory: Nonempty
    label_id: Nonempty | None = None
    name: Annotated[str, Field(max_length=128)] | None = None
    exclude: StrictBool = False
    same_class: StrictBool = False

    @model_validator(mode='after')
    def unique_mapping(self):
        if (self.name is not None and (self.label_id or not self.name.strip())
                or self.exclude and (self.same_class or self.label_id or self.name)):
            raise ValueError('每行只能选择一种映射或排除')
        return self


class FolderProject(Input):
    project_id: Nonempty


class ImportTreeScope(FolderProject):
    root: Nonempty
    cube_ids: Annotated[list[Nonempty], Field(min_length=1, max_length=1000)]
    depth: Annotated[int, Field(strict=True, ge=1, le=10)] | None = None
    mode: Literal['image', 'prefill', 'folder_spectral'] = 'image'
    rules: list[FolderRule] = Field(default_factory=list, max_length=1000)

    @model_validator(mode='after')
    def valid_scope(self):
        if len(set(self.cube_ids)) != len(self.cube_ids) or len({r.directory for r in self.rules}) != len(self.rules):
            raise ValueError('图片或目录重复，请重新预览')
        if self.mode == 'image' and any(r.same_class for r in self.rules):
            raise ValueError('图片赋类不能授权预填')
        return self


class ImportTreeApply(ImportTreeScope):
    @model_validator(mode='before')
    @classmethod
    def require_preview(cls, data):
        if isinstance(data, dict) and 'candidates' in data:
            raise DataError('FOLDER_STALE', '旧请求未绑定选择范围和映射，请在数据页重新预览')
        return data

    preview_token: Annotated[str, Field(pattern=r'^[a-f0-9]{32}\.[a-f0-9]{64}$')]


class FolderUndo(FolderProject):
    batch_id: Annotated[str, Field(pattern=r'^[a-f0-9]{32}$')]


class AssignSamples(Input):
    project_id: Nonempty
    cube_ids: Annotated[list[Nonempty], Field(min_length=1, max_length=1000)]
    label_id: Nonempty
    source: Literal["manual", "dialog"]


def invalid(field, message):
    return DataError("INVALID_LABEL", "标签登记参数不合法", fields=[{"field": field, "message": message}])


def plastic_catalog():
    return json.loads((Path(__file__).parent / "catalog" / "plastic.json").read_text("utf-8"))


def now():
    return datetime.now(timezone.utc).isoformat()


def resolve_schema_id(db, project_id, tree_path):
    """R13: exact first-segment match, never a fallback/default schema."""
    row = db.execute(
        "SELECT id FROM label_schema WHERE project_id=? AND field_type='enum' AND tree_path=?",
        (project_id, tree_path.split("/", 1)[0]),
    ).fetchone()
    if row is None:
        raise invalid("tree_path", "第一段无匹配的 enum schema；请先建对应 schema 或从目录添加")
    return row[0]


def label_sort_order(db, project_id, code, origin):
    """All three write paths use the R13 ordering rules here."""
    if origin == "catalog":
        return next(i for i, item in enumerate(plastic_catalog(), 1) if item["code"] == code)
    row = db.execute("SELECT max(sort_order) FROM label WHERE project_id=?", (project_id,)).fetchone()
    return 1 if row[0] is None else row[0] + 1  # R13, custom append.


def insert_label(db, request: CustomRequest, *, origin):
    schema_id = resolve_schema_id(db, request.project_id, request.tree_path)
    if any(row[0].casefold() == request.name.strip().casefold()
           for row in db.execute('SELECT name FROM label WHERE project_id=? AND deleted_at IS NULL', (request.project_id,))):
        raise invalid('name', '项目内同名标签已存在，请复用现有标签或明确设置别名')
    if request.shortcut_key == 0 and not request.is_background:
        raise invalid("shortcut_key", "0 仅供背景标签使用")
    if db.execute("SELECT 1 FROM label WHERE project_id=? AND code=?", (request.project_id, request.code)).fetchone():
        raise invalid("code", "项目内 code 已登记")
    if request.shortcut_key is not None and db.execute(
        "SELECT 1 FROM label WHERE project_id=? AND shortcut_key=?", (request.project_id, request.shortcut_key)
    ).fetchone():
        raise invalid("shortcut_key", "项目内快捷键已占用")
    row = dict(id=str(uuid4()), project_id=request.project_id, schema_id=schema_id,
               code=request.code, name=request.name, tree_path=request.tree_path,
               color_hex=request.color_hex, shortcut_key=request.shortcut_key,
               sort_order=label_sort_order(db, request.project_id, request.code, origin),
               is_background=int(request.is_background), created_at=now())
    db.execute("INSERT INTO label (id,project_id,schema_id,code,name,tree_path,color_hex,shortcut_key,sort_order,is_background,created_at) "
               "VALUES (:id,:project_id,:schema_id,:code,:name,:tree_path,:color_hex,:shortcut_key,:sort_order,:is_background,:created_at)", row)
    return row


class LabelStore:
    def __init__(self, database):
        self.database = database
        self.lock = RLock()

    def projects(self):
        with connect_database(self.database) as db:
            db.row_factory = sqlite3.Row
            from spectrumagent.projects import current
            return [dict(row) for row in db.execute('SELECT * FROM project WHERE id=?', (current(db),))]

    @staticmethod
    def require_project(db, project_id):
        from spectrumagent import projects
        if project_id != projects.current(db):
            raise projects.denied()
        if not db.execute("SELECT 1 FROM project WHERE id=?", (project_id,)).fetchone():
            raise invalid("project_id", "项目不存在")

    def tree(self, project_id):
        with connect_database(self.database) as db:
            self.require_project(db, project_id)
            db.row_factory = sqlite3.Row
            schemas = [dict(row) for row in db.execute("SELECT * FROM label_schema WHERE project_id=? ORDER BY tree_path", (project_id,))]
            for schema in schemas:
                schema["config"] = json.loads(schema["config"]) if schema["config"] is not None else None
                schema["labels"] = [dict(row) for row in db.execute(
                    "SELECT * FROM label WHERE schema_id=? AND project_id=? AND deleted_at IS NULL ORDER BY sort_order,code", (schema["id"], project_id))]
            return schemas

    def add(self, request: LabelRequest):
        if isinstance(request, ProjectLabelNames):
            return self.ensure_names(request.project_id, request.names)
        with self.lock, connect_database(self.database, timeout=10) as db:
            # Serialize max+1 and uniqueness checks with writes, including batches.
            db.execute("BEGIN IMMEDIATE")
            self.require_project(db, request.project_id)
            if isinstance(request, SchemaRequest):
                if db.execute("SELECT 1 FROM label_schema WHERE project_id=? AND tree_path=?",
                              (request.project_id, request.schema_field.tree_path)).fetchone():
                    raise invalid("schema.tree_path", "项目内 schema 路径已登记")
                row = dict(id=str(uuid4()), project_id=request.project_id, **request.schema_field.model_dump(), created_at=now())
                stored = dict(row, config=json.dumps(row["config"], ensure_ascii=False) if row["config"] is not None else None)
                db.execute("INSERT INTO label_schema (id,project_id,name,tree_path,field_type,unit,config,created_at) "
                           "VALUES (:id,:project_id,:name,:tree_path,:field_type,:unit,:config,:created_at)", stored)
                return row
            if isinstance(request, CustomRequest):
                return insert_label(db, request, origin="custom")
            if isinstance(request, SimpleLabelRequest):
                db.row_factory = sqlite3.Row
                matches = [dict(row) for row in db.execute('SELECT * FROM label WHERE project_id=? AND deleted_at IS NULL',
                    (request.project_id,)) if row['name'].casefold() == request.name.casefold()]
                if len(matches) > 1:
                    raise invalid('name', '项目中有多个大小写同名标签，请先核对')
                if matches:
                    return {key: value for key, value in matches[0].items() if key != 'deleted_at'}
                used = {row[0] for row in db.execute("SELECT code FROM label WHERE project_id=?", (request.project_id,))}
                serial = 1
                while f"L{serial:03d}" in used:
                    serial += 1
                return insert_label(db, CustomRequest(project_id=request.project_id, code=f"L{serial:03d}",
                                                     name=request.name, tree_path="材料",
                                                     color_hex=request.color_hex), origin="custom")
            catalog = {item["code"]: item for item in plastic_catalog()}
            rows = []
            for code in request.codes:
                if code not in catalog:
                    raise invalid("codes", f"塑料目录中不存在 {code}")
                item = catalog[code]
                # §4.3 permits NULL (mouse selection); never guess a shortcut.
                label = CustomRequest(project_id=request.project_id, **item, tree_path=f"材料/塑料/{code}")
                rows.append(insert_label(db, label, origin="catalog"))
            return rows

    def ensure_names(self, project_id, names, *, guard=None):
        """Atomically create explicitly named labels, reusing live names regardless of case.

        Only palette entries are created. Importing samples or defining a label
        never assigns pixels, sample classes, background status or shortcuts.
        """
        if not isinstance(names, list) or not 1 <= len(names) <= 100:
            raise invalid('names', '每次请输入 1 至 100 个标签名称')
        if any(not isinstance(name, str) or not name.strip() or len(name.strip()) > 100
               or re.search(r'[\x00-\x1f\x7f]', name) for name in names):
            raise invalid('names', '标签名称须为 1 至 100 个字符，不能含控制字符')
        unique = {}
        for name in names:
            unique.setdefault(name.strip().casefold(), name.strip())
        names = list(unique.values())
        with self.lock, connect_database(self.database, timeout=10) as db:
            db.execute('BEGIN IMMEDIATE')
            self.require_project(db, project_id)
            if guard:
                guard(db)
            db.row_factory = sqlite3.Row
            live = [dict(row) for row in db.execute('SELECT id,code,name,color_hex FROM label WHERE project_id=? AND deleted_at IS NULL', (project_id,))]
            used = {row[0] for row in db.execute('SELECT code FROM label WHERE project_id=?', (project_id,))}
            for name in names:
                if sum(row['name'].casefold() == name.casefold() for row in live) > 1:
                    raise invalid('names', f'项目中有多个同名标签“{name}”，请先在标注界面核对')
            result, serial = [], 1
            for name in names:
                existing = next((row for row in live if row['name'].casefold() == name.casefold()), None)
                if existing:
                    result.append({**existing, 'existing': True})
                    continue
                while f'L{serial:03d}' in used:
                    serial += 1
                code = f'L{serial:03d}'
                row = insert_label(db, CustomRequest(project_id=project_id, code=code, name=name,
                    tree_path='材料', color_hex=LABEL_COLORS[len(live) % len(LABEL_COLORS)]), origin='custom')
                used.add(code)
                label = {key: row[key] for key in ('id', 'code', 'name', 'color_hex')}
                live.append(label)
                result.append({**label, 'existing': False})
            return result

    @staticmethod
    def require_label(db, label_id):
        from spectrumagent import projects
        projects.require(db, 'label', label_id)
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT * FROM label WHERE id=? AND deleted_at IS NULL", (str(label_id),)).fetchone()
        if row is None:
            raise invalid("label_id", "标签不存在")
        return {key: row[key] for key in row.keys() if key != 'deleted_at'}

    def update(self, label_id, *, guard=None, **changes):
        try:
            patch = LabelPatch.model_validate(changes)
        except ValidationError as error:
            raise invalid("patch", str(error)) from None
        with self.lock, connect_database(self.database, timeout=10) as db:
            db.execute("BEGIN IMMEDIATE")
            if guard is not None:
                guard(db)
            row = self.require_label(db, label_id)
            row.update(patch.model_dump(exclude_unset=True))
            if 'name' in changes and any(r[0].casefold() == row['name'].strip().casefold() for r in db.execute('SELECT name FROM label WHERE project_id=? AND id<>? AND deleted_at IS NULL', (row['project_id'],row['id']))):
                raise invalid('name', '项目内同名标签已存在，请复用现有标签或明确设置别名')
            if row["shortcut_key"] == 0 and not row["is_background"]:
                raise invalid("shortcut_key", "0 仅供背景标签使用")
            if row["shortcut_key"] is not None and db.execute(
                "SELECT 1 FROM label WHERE project_id=? AND shortcut_key=? AND id<>?",
                (row["project_id"], row["shortcut_key"], row["id"]),
            ).fetchone():
                raise invalid("shortcut_key", "项目内快捷键已占用")
            row["schema_id"] = resolve_schema_id(db, row["project_id"], row["tree_path"])
            db.execute("UPDATE label SET name=:name,color_hex=:color_hex,shortcut_key=:shortcut_key,"
                       "tree_path=:tree_path,schema_id=:schema_id WHERE id=:id", row)
            return row

    @staticmethod
    def _draft_references(db, code, project_id=None):
        """Only region references use a label; an unused palette entry does not."""
        rows = db.execute("SELECT a.document_json FROM annotation_draft a JOIN dataset_registry d ON d.id=a.cube_id "
                          "WHERE (? IS NULL OR d.project_id=?)", (project_id, project_id))
        count = 0
        for (text,) in rows:
            document = json.loads(text)
            indices = {item['index'] for item in document['classes'] if item['code'] == code}
            count += any(region.get('op', 'add') == 'add' and region.get('class_index') in indices
                         for region in document['regions'])
        return count

    def delete(self, label_id, *, confirm=False, only_unused=False):
        with self.lock, connect_database(self.database, timeout=10) as db:
            db.execute("BEGIN IMMEDIATE")
            label = self.require_label(db, label_id)
            if confirm is not True:
                error = DataError("LABEL_DELETE_CONFIRM_REQUIRED", "删除标签会清除该标签在所有图片当前工作态中的标注和样品关联；已保存 JSON 及类别信息保留。请确认后删除。")
                error.status_code = 409
                raise error
            if only_unused and (self._draft_references(db, label['code'], label['project_id'])
                                or db.execute('SELECT 1 FROM annotation WHERE label_id=? AND pixel_count>0 LIMIT 1', (label_id,)).fetchone()
                                or db.execute('SELECT 1 FROM sample_label WHERE label_id=? LIMIT 1', (label_id,)).fetchone()):
                error = DataError('LABEL_IN_USE', '该标签已用于标注或样品关联，无法从数据接入卡删除。')
                error.status_code = 409
                raise error
            from .image_class import inspect, codes
            if db.execute('SELECT 1 FROM annotation WHERE label_id=? AND pixel_count>0 LIMIT 1', (str(label_id),)).fetchone():
                raise DataError('LABEL_IN_USE', '已保存标注引用此类别，不能删除')
            protected = set()
            for cube, text in db.execute('SELECT d.id,a.document_json FROM dataset_registry d '
                    'LEFT JOIN annotation_draft a ON a.cube_id=d.id WHERE d.project_id=?', (label['project_id'],)):
                if inspect(db, cube)['read_only']:
                    protected.add(cube)
                    if label['code'] in codes(json.loads(text) if text else None) or db.execute(
                            'SELECT 1 FROM sample_label WHERE cube_id=? AND label_id=?', (cube, str(label_id))).fetchone():
                        raise DataError('LABEL_IN_USE', '历史只读标注引用该类别，不能删除')
            # No restore path: only immutable class metadata for saved results survives.
            db.execute("UPDATE label SET deleted_at=?,shortcut_key=NULL WHERE id=?", (now(), str(label_id)))
            db.execute("DELETE FROM label_alias WHERE label_id=?", (str(label_id),))
            db.execute("DELETE FROM sample_label WHERE label_id=?", (str(label_id),))
            # Keep persisted drafts valid when indices after the removed entry shift.
            from .draft import remap_document
            labels = db.execute("SELECT id,code,name,color_hex FROM label WHERE project_id=? AND deleted_at IS NULL ORDER BY sort_order,code",
                                (label['project_id'],)).fetchall()
            drafts = db.execute("SELECT a.cube_id,a.document_json,a.revision,d.payload FROM annotation_draft a JOIN dataset_registry d ON d.id=a.cube_id "
                                "WHERE d.project_id=?", (label['project_id'],)).fetchall()
            from .raster import rasterize, encode_rle
            import numpy as np
            for cube_id, text, revision, payload in drafts:
                if cube_id in protected:
                    continue
                document = json.loads(text)
                removed = {item['index'] for item in document['classes'] if item['code'] == label['code']}
                mask = None
                if any(region.get('op', 'add') == 'add' and region.get('class_index') in removed for region in document['regions']):
                    mask = np.isin(rasterize(document, json.loads(payload)['shape']), list(removed))
                document['regions'] = [region for region in document['regions']
                                       if not (region.get('op', 'add') == 'add' and region.get('class_index') in removed)]
                if mask is not None and mask.any():
                    # Deleting a class clears its visible pixels; it must not expose
                    # older overlapping regions of another class underneath them.
                    document['regions'].append({'region_id': f'r-{revision + 1:04d}', 'op': 'erase',
                        'geometry': {'type': 'pixel_set', 'rows': encode_rle(mask), 'segments_fingerprint': None},
                        'source': 'manual', 'created_at': now()})
                normalized = remap_document(document, labels)
                if normalized != json.loads(text):
                    db.execute("UPDATE annotation_draft SET document_json=?,revision=revision+1,updated_at=? WHERE cube_id=?",
                               (json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(',', ':')), now(), cube_id))
            return {"deleted": str(label_id)}

    def merge(self, source_id, target_id):
        with self.lock, connect_database(self.database, timeout=10) as db:
            db.execute("BEGIN IMMEDIATE")
            source, target = self.require_label(db, source_id), self.require_label(db, target_id)
            if source["id"] == target["id"] or source["project_id"] != target["project_id"]:
                raise invalid("target_id", "必须合并到同项目的另一标签")
            drafts = self._draft_references(db, source["code"])
            if drafts:
                error = DataError("LABEL_IN_USE", "标签仍被草稿引用，不能合并", references={"draft": drafts})
                error.status_code = 409
                raise error
            if db.execute('SELECT 1 FROM annotation WHERE label_id=? LIMIT 1', (str(source_id),)).fetchone():
                raise DataError('LABEL_IN_USE', '已保存标注引用该类别，不能合并')
            from .image_class import inspect
            for (cube,) in db.execute('SELECT cube_id FROM sample_label WHERE label_id=?', (str(source_id),)):
                info = inspect(db, cube)
                if info['read_only'] or info['conflict'] or info['region_count']:
                    raise DataError('LABEL_IN_USE', '关联标注或冲突标签不能合并')
            counts = {}
            for table in ("annotation", "sample_spectrum"):
                counts[table] = db.execute(f"UPDATE {table} SET label_id=? WHERE label_id=?",
                                           (str(target_id), str(source_id))).rowcount
            counts["sample_label"] = db.execute("SELECT count(*) FROM sample_label WHERE label_id=?", (str(source_id),)).fetchone()[0]
            # A preexisting target now also represents the merged source.
            # A later batch undo may not delete that association.
            db.execute('''UPDATE folder_item SET live=0 WHERE label_id=? AND cube_id IN
                          (SELECT cube_id FROM sample_label WHERE label_id=?)''', (str(target_id),str(source_id)))
            # Preserve an existing target association (including its provenance).
            db.execute("INSERT OR IGNORE INTO sample_label (project_id,cube_id,label_id,source,created_at) "
                       "SELECT project_id,cube_id,?,source,created_at FROM sample_label WHERE label_id=?",
                       (str(target_id), str(source_id)))
            db.execute("DELETE FROM sample_label WHERE label_id=?", (str(source_id),))
            db.execute("DELETE FROM label WHERE id=?", (str(source_id),))
            return {"target": target, "references": counts}

    def _import_root(self, root):
        from spectrumagent.storage import guard as storage
        if '\0' in str(root):
            raise invalid('root', '根目录路径无效')
        path = Path(root)
        if not path.is_absolute() or ".." in path.parts or any(
                p.is_symlink() or p.is_junction() for p in (path, *path.parents)):
            raise invalid("root", "根目录必须位于已登记数据根内，不接受相对或遍历路径")
        try:
            path = path.resolve(strict=True)
        except (OSError, ValueError, RuntimeError):
            raise invalid("root", "根目录不存在或不可访问") from None
        if not path.is_dir() or not any(path.is_relative_to(source) for source in storage.for_database(self.database).sources):
            raise invalid("root", "根目录超出已登记数据根")
        return path

    def _tree_directories(self, root, depth):
        folders = [root]
        for _ in range(depth):
            children = []
            for parent in folders:
                for child in parent.iterdir():
                    if child.is_dir():
                        if not child.resolve().is_relative_to(root) or child.is_symlink() or child.is_junction():
                            raise invalid("root", "目录树包含链接，不能用于归类")
                        children.append(child)
                        if len(children) > 1000:
                            raise invalid('depth', '候选目录超过 1000 个，请缩小范围')
            folders = sorted(children, key=lambda p: (p.relative_to(root).as_posix().casefold(), p.relative_to(root).as_posix()))
        return folders

    def import_tree(self, request: ImportTreeScope):
        from .folders import preview
        return preview(self, request)

    def apply_tree(self, request: ImportTreeApply):
        from .folders import apply
        return apply(self, request)
