"""Idempotent startup migration; DDL copied verbatim from TASK-04 §4.1 (R13)."""
from uuid import uuid4

from .labels import now


DDL = r"""-- 项目由用户创建；旧版无归属记录仅在迁移时使用兼容项目
CREATE TABLE IF NOT EXISTS project (
  id         TEXT PRIMARY KEY,
  name       TEXT NOT NULL,
  created_at TEXT NOT NULL,
  note       TEXT
);

-- 标签字段（schema）：枚举/布尔/连续/序数
CREATE TABLE IF NOT EXISTS label_schema (
  id         TEXT PRIMARY KEY,
  project_id TEXT NOT NULL REFERENCES project(id),
  name       TEXT NOT NULL,
  tree_path  TEXT NOT NULL,
  field_type TEXT NOT NULL CHECK (field_type IN ('enum','bool','continuous','ordinal')),
  unit       TEXT,
  config     TEXT,                    -- JSON：连续值域 {min,max} / 序数档位 / 布尔默认值
  created_at TEXT NOT NULL,
  UNIQUE (project_id, tree_path)
);

-- 枚举值（标签）
CREATE TABLE IF NOT EXISTS label (
  id          TEXT PRIMARY KEY,
  project_id  TEXT NOT NULL REFERENCES project(id),
  schema_id   TEXT NOT NULL REFERENCES label_schema(id),
  code        TEXT NOT NULL,
  name        TEXT NOT NULL,
  tree_path   TEXT NOT NULL,
  color_hex   TEXT NOT NULL,
  shortcut_key INTEGER,               -- 0 仅背景；1–9 其余；>9 类超出部分留 NULL（仅鼠标点选）
  sort_order  INTEGER NOT NULL,
  is_background INTEGER NOT NULL DEFAULT 0,
  created_at  TEXT NOT NULL,
  UNIQUE (project_id, code),
  UNIQUE (project_id, shortcut_key),
  CHECK (shortcut_key IS NULL
         OR (shortcut_key = 0 AND is_background = 1)
         OR (shortcut_key BETWEEN 1 AND 9))
);

-- 标注版本（先建版本表，annotation 对它有外键）
CREATE TABLE IF NOT EXISTS annotation_version (
  id             TEXT PRIMARY KEY,
  cube_id         TEXT NOT NULL,
  version_no      INTEGER NOT NULL,
  snapshot_ref    TEXT NOT NULL,      -- 快照目录（label_map.npz / spectra.npz / label_index.json）
  n_pixels        INTEGER NOT NULL,
  labeled_pixels  INTEGER NOT NULL,
  auto_ratio      REAL NOT NULL DEFAULT 0,   -- 阶段一恒 0
  params          TEXT NOT NULL,             -- JSON：当次分割参数（n_segments/compactness/pca_components/k/block_size/特征口径版本），复现性凭据
  note            TEXT,
  created_at      TEXT NOT NULL,
  UNIQUE (cube_id, version_no)
);

-- 标注区域（**每 label 一条/版本**，不是操作日志；几何 = 该 label 全覆盖的超像素 id 集合，仅供追溯）
-- granularity 描述【记录粒度】，非操作粒度：'sample'=阶段一落库形态（每 label 每版本一条，
-- 由像素级标注聚合而来，即 FR-E01"整条平均谱一个标签"）；'pixel'=像素级明细记录（阶段一
-- 不落库，由工作态 label_map/撤销栈/快照承载，阶段二扩展）；'scene'=场景级（阶段二预留，无写入路径）
-- 'scene' 无写入路径（见 5.4）
CREATE TABLE IF NOT EXISTS annotation (
  id          TEXT PRIMARY KEY,
  cube_id     TEXT NOT NULL,
  version_id  TEXT NOT NULL REFERENCES annotation_version(id),
  granularity TEXT NOT NULL CHECK (granularity IN ('pixel','sample','scene')),
  label_id    TEXT,                   -- enum 时引用 label.id
  label_value TEXT,                   -- JSON：bool / continuous / ordinal 取值
  geometry    TEXT,                   -- JSON：{"superpixels":[...]} 或 {"polygon":[[l,s],...]}
  pixel_count INTEGER NOT NULL,
  source      TEXT NOT NULL DEFAULT 'manual'
              CHECK (source IN ('manual','library','cluster','transfer','model','unmix')),
  confidence  REAL,                   -- 预留，阶段一恒 NULL
  evidence    TEXT,                   -- 预留，阶段一恒 NULL
  annotator_id TEXT,                  -- 预留，阶段一恒 NULL
  created_at  TEXT NOT NULL,
  CHECK (label_id IS NOT NULL OR label_value IS NOT NULL)
);

-- 样本级光谱（带标签样本光谱）
CREATE TABLE IF NOT EXISTS sample_spectrum (
  id          TEXT PRIMARY KEY,
  cube_id     TEXT NOT NULL,
  version_id  TEXT NOT NULL REFERENCES annotation_version(id),
  label_id    TEXT,
  label_value TEXT,
  sample_code TEXT NOT NULL,          -- 样品标识：阶段一取数据集名（cube name）
  n_pixels    INTEGER NOT NULL,
  mean_ref    TEXT NOT NULL,          -- spectra.npz 内键名
  std_ref     TEXT NOT NULL,
  created_at  TEXT NOT NULL,
  CHECK (label_id IS NOT NULL OR label_value IS NOT NULL)
);
CREATE TABLE IF NOT EXISTS sample_label (
  project_id TEXT NOT NULL,
  cube_id TEXT NOT NULL,
  label_id TEXT NOT NULL,
  source TEXT NOT NULL CHECK(source IN ('folder','manual','dialog')),
  created_at TEXT NOT NULL,
  PRIMARY KEY(cube_id, label_id)
);
CREATE INDEX IF NOT EXISTS sample_label_project_cube ON sample_label(project_id, cube_id);
CREATE TABLE IF NOT EXISTS annotation_class_change (
  cube_id TEXT PRIMARY KEY REFERENCES dataset_registry(id) ON DELETE CASCADE,
  label_id TEXT NOT NULL,
  previous TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS label_alias (
  project_id TEXT NOT NULL REFERENCES project(id),
  alias TEXT NOT NULL,
  label_id TEXT NOT NULL REFERENCES label(id) ON DELETE CASCADE,
  PRIMARY KEY(project_id, alias)
);
"""


def default_project_id(db):
    row = db.execute("SELECT id FROM project WHERE name=? ORDER BY created_at,id LIMIT 1", ("默认项目",)).fetchone()
    return row[0] if row else None


def legacy_project(db):
    """Only existing unassigned records need a compatibility project."""
    project_id = default_project_id(db)
    if project_id is None:
        project_id = str(uuid4())
        db.execute('INSERT INTO project(id,name,created_at) VALUES(?,?,?)', (project_id, '默认项目', now()))
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='label_schema'").fetchone() and not db.execute(
            "SELECT 1 FROM label_schema WHERE project_id=? AND tree_path='材料'", (project_id,)).fetchone():
        db.execute("INSERT INTO label_schema(id,project_id,name,tree_path,field_type,created_at) VALUES(?,?,'材料','材料','enum',?)",
                   (str(uuid4()), project_id, now()))
    return project_id


def migrate(db):
    db.execute("BEGIN IMMEDIATE")
    for statement in DDL.split(";"):
        if statement.strip():
            db.execute(statement)
    from spectrumagent.experiments.workspace_evidence import initialize as initialize_usage
    initialize_usage(db)
    db.execute("""CREATE TABLE IF NOT EXISTS annotation_reference_proof(
        cube_id TEXT PRIMARY KEY REFERENCES dataset_registry(id) ON DELETE CASCADE,
        operation TEXT NOT NULL, source_hash TEXT NOT NULL, parts TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS annotation_reference_usage(
        identity TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
        cube_id TEXT NOT NULL, binary_hash TEXT NOT NULL, object_id TEXT NOT NULL,
        batch TEXT NOT NULL, purpose TEXT NOT NULL, allowed INTEGER NOT NULL, revision INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS annotation_reference_identity(
        identity TEXT PRIMARY KEY REFERENCES annotation_reference_usage(identity) ON DELETE CASCADE,
        fingerprint TEXT NOT NULL, region_id TEXT NOT NULL, image TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS annotation_reference_audit(
        project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
        identity TEXT NOT NULL, previous TEXT NOT NULL, successor TEXT, changed_at TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS annotation_reference_round(
        id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
        payload BLOB NOT NULL, created_at TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS annotation_standard_version(
        id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
        previous TEXT, payload BLOB, created_at TEXT NOT NULL)""")
    db.execute("""CREATE INDEX IF NOT EXISTS standard_by_project
        ON annotation_standard_version(project_id)""")
    db.execute("""CREATE TABLE IF NOT EXISTS folder_batch(
        id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
        request_hash TEXT NOT NULL, root TEXT NOT NULL, depth INTEGER NOT NULL, mode TEXT NOT NULL,
        created_at TEXT NOT NULL, receipt TEXT NOT NULL, undone TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS folder_item(
        batch_id TEXT NOT NULL REFERENCES folder_batch(id) ON DELETE CASCADE,
        cube_id TEXT NOT NULL, label_id TEXT NOT NULL, directory TEXT NOT NULL,
        header TEXT NOT NULL, source_hash TEXT NOT NULL, same_class INTEGER NOT NULL,
        inserted INTEGER NOT NULL, live INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY(batch_id,cube_id))""")
    db.execute("CREATE INDEX IF NOT EXISTS folder_by_image ON folder_item(cube_id)")
    db.execute("CREATE INDEX IF NOT EXISTS folder_by_label ON folder_item(label_id)")
    db.execute("""CREATE TABLE IF NOT EXISTS folder_mapping(
        batch_id TEXT PRIMARY KEY REFERENCES folder_batch(id) ON DELETE CASCADE,
        intake_id TEXT NOT NULL, config TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS folder_expectation(
        batch_id TEXT NOT NULL REFERENCES folder_mapping(batch_id) ON DELETE CASCADE,
        cube_id TEXT NOT NULL, detail TEXT NOT NULL, PRIMARY KEY(batch_id,cube_id))""")
    db.execute("CREATE INDEX IF NOT EXISTS expectation_by_cube ON folder_expectation(cube_id)")
    db.execute('''CREATE TRIGGER IF NOT EXISTS folder_label_renamed
        AFTER UPDATE OF name,code ON label WHEN NEW.name<>OLD.name OR NEW.code<>OLD.code BEGIN
        UPDATE folder_item SET same_class=0 WHERE label_id=OLD.id;
    END''')
    db.execute('''CREATE TRIGGER IF NOT EXISTS folder_source_moved
        AFTER UPDATE OF payload ON dataset_registry WHEN
          json_extract(OLD.payload,'$.header_path') IS NOT json_extract(NEW.payload,'$.header_path') OR
          json_extract(OLD.payload,'$.data_path') IS NOT json_extract(NEW.payload,'$.data_path') BEGIN
        UPDATE folder_item SET same_class=0 WHERE cube_id=OLD.id;
    END''')
    # A delete/reinsert can reuse both the association key and the timestamp.
    # Invalidate ownership on the actual write, including merges and raw SQL.
    # SQLite REPLACE may suppress the delete trigger. A successful insert
    # always starts a new identity, before apply() records its new owner.
    db.execute("""CREATE TRIGGER IF NOT EXISTS folder_link_insert
        AFTER INSERT ON sample_label BEGIN
        UPDATE folder_item SET live=0 WHERE cube_id=NEW.cube_id AND label_id=NEW.label_id;
    END""")
    for action in ('delete', 'update'):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS folder_link_{action}
            AFTER {action} ON sample_label BEGIN
            UPDATE folder_item SET live=0 WHERE cube_id=OLD.cube_id AND label_id=OLD.label_id;
        END""")
    if 'deleted_at' not in {row[1] for row in db.execute('PRAGMA table_info(label)')}:
        # Deleted labels remain read-only metadata for already saved results.
        db.execute('ALTER TABLE label ADD COLUMN deleted_at TEXT')
    db.execute('CREATE TABLE IF NOT EXISTS annotation_review_open ('
               'cube_id TEXT PRIMARY KEY REFERENCES dataset_registry ON DELETE CASCADE)')
    db.execute('CREATE TABLE IF NOT EXISTS annotation_confirmation_state ('
               'cube_id TEXT PRIMARY KEY,annotation_version_id TEXT NOT NULL REFERENCES annotation_version(id) ON DELETE CASCADE,'
               'draft_revision INTEGER NOT NULL,document_sha256 TEXT NOT NULL)')
    columns = {row[1] for row in db.execute("PRAGMA table_info(dataset_registry)")}
    if "project_id" not in columns:
        db.execute("ALTER TABLE dataset_registry ADD COLUMN project_id TEXT")
    if db.execute('SELECT 1 FROM dataset_registry WHERE project_id IS NULL LIMIT 1').fetchone():
        db.execute('UPDATE dataset_registry SET project_id=? WHERE project_id IS NULL', (legacy_project(db),))
