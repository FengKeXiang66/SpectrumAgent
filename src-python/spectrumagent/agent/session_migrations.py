"""TASK-47 metadata only. Kept separate from TASK-07's pinned DDL."""
from backend.database import connect_database


DDL = """
CREATE TABLE IF NOT EXISTS agent_inference_binding (
 session_id TEXT NOT NULL REFERENCES agent_session(id), revision INTEGER NOT NULL,
 request_id TEXT NOT NULL, model_id TEXT NOT NULL, fingerprint TEXT NOT NULL, inputs TEXT NOT NULL,
 PRIMARY KEY(session_id,revision)
);
CREATE TABLE IF NOT EXISTS agent_object_alias (
 session_id TEXT NOT NULL REFERENCES agent_session(id), kind TEXT NOT NULL, number INTEGER NOT NULL,
 object_id TEXT NOT NULL, version TEXT NOT NULL, origin TEXT NOT NULL,
 PRIMARY KEY(session_id,kind,number), UNIQUE(session_id,kind,object_id,version,origin)
);
CREATE TABLE IF NOT EXISTS agent_message_object (
 session_id TEXT NOT NULL REFERENCES agent_session(id), request_id TEXT NOT NULL, bindings TEXT NOT NULL,
 PRIMARY KEY(session_id,request_id)
);
CREATE TABLE IF NOT EXISTS dataset_intake (
 session_id TEXT PRIMARY KEY REFERENCES agent_session(id), document_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dataset_external_annotation (
 cube_id TEXT PRIMARY KEY REFERENCES dataset_registry(id) ON DELETE CASCADE,
 source_path TEXT NOT NULL, source_sha256 TEXT NOT NULL, header_sha256 TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_canvas_focus (
 session_id TEXT PRIMARY KEY REFERENCES agent_session(id), cube_id TEXT, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_session_scope (
 session_id TEXT PRIMARY KEY REFERENCES agent_session(id),
 scope_kind TEXT NOT NULL CHECK(scope_kind IN ('global','dataset_version')),
 dataset_version_ref TEXT, version_content_hash TEXT,
 member_count INTEGER NOT NULL CHECK(member_count>=0),
 scope_schema_version INTEGER NOT NULL DEFAULT 1 CHECK(scope_schema_version=1),
 creation_key TEXT UNIQUE, creation_payload_hash TEXT, creation_audit_json TEXT NOT NULL DEFAULT '{}',
 CHECK((scope_kind='global' AND dataset_version_ref IS NULL AND version_content_hash IS NULL AND member_count=0)
 OR (scope_kind='dataset_version' AND dataset_version_ref IS NOT NULL AND length(version_content_hash)=64 AND member_count>0))
);
CREATE TABLE IF NOT EXISTS agent_session_member (
 session_id TEXT NOT NULL REFERENCES agent_session_scope(session_id),
 ordinal INTEGER NOT NULL CHECK(ordinal>0), cube_id TEXT NOT NULL, content_hash TEXT NOT NULL CHECK(length(content_hash)=64),
 PRIMARY KEY(session_id,cube_id), UNIQUE(session_id,ordinal)
);
CREATE TABLE IF NOT EXISTS agent_session_request (
 session_id TEXT NOT NULL REFERENCES agent_session(id), request_id TEXT NOT NULL,
 payload_hash TEXT NOT NULL, input_kind TEXT NOT NULL, boot_id TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('running','completed','failed','interrupted')),
 created_at TEXT NOT NULL, finished_at TEXT, events_complete INTEGER NOT NULL DEFAULT 0 CHECK(events_complete IN (0,1)),
 PRIMARY KEY(session_id,request_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS agent_session_one_running ON agent_session_request(session_id) WHERE status='running';
CREATE TABLE IF NOT EXISTS agent_goal (
 session_id TEXT NOT NULL REFERENCES agent_session(id), project_id TEXT NOT NULL,
 goal_id TEXT NOT NULL, goal_version INTEGER NOT NULL, request_id TEXT NOT NULL,
 source TEXT NOT NULL, document TEXT NOT NULL, created_at TEXT NOT NULL,
 PRIMARY KEY(session_id,goal_version), UNIQUE(session_id,request_id)
);
CREATE TABLE IF NOT EXISTS agent_goal_binding (
 session_id TEXT NOT NULL, request_id TEXT NOT NULL, project_id TEXT, goal_id TEXT, goal_version INTEGER NOT NULL,
 PRIMARY KEY(session_id,request_id), FOREIGN KEY(session_id,request_id) REFERENCES agent_session_request(session_id,request_id)
);
CREATE TABLE IF NOT EXISTS agent_goal_task (
 task_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, project_id TEXT NOT NULL, flow TEXT NOT NULL,
 goal_id TEXT, goal_version INTEGER NOT NULL, request_id TEXT, state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_instruction (
 seq INTEGER PRIMARY KEY, session_id TEXT NOT NULL REFERENCES agent_session(id), project_id TEXT NOT NULL,
 request_id TEXT NOT NULL, payload_hash TEXT NOT NULL, expected INTEGER NOT NULL, goal_id TEXT,
 mode TEXT NOT NULL, content TEXT NOT NULL, status TEXT NOT NULL, boot_id TEXT NOT NULL,
 result_version INTEGER, answer TEXT, created_at TEXT NOT NULL, active_request TEXT, UNIQUE(session_id,request_id)
);
CREATE INDEX IF NOT EXISTS agent_instruction_tip ON agent_instruction(session_id,seq);
CREATE UNIQUE INDEX IF NOT EXISTS agent_instruction_processing ON agent_instruction(session_id) WHERE status='pending';
CREATE TABLE IF NOT EXISTS agent_request_progress (
 session_id TEXT NOT NULL, request_id TEXT NOT NULL, root TEXT NOT NULL, scope_hash TEXT NOT NULL,
 phase TEXT NOT NULL DEFAULT 'admitted', stopped INTEGER NOT NULL DEFAULT 0,
 stamp TEXT, revision INTEGER, PRIMARY KEY(session_id,request_id),
 FOREIGN KEY(session_id,request_id) REFERENCES agent_session_request(session_id,request_id),
 FOREIGN KEY(session_id,root) REFERENCES agent_session_request(session_id,request_id)
);
CREATE TABLE IF NOT EXISTS agent_request_read (
 session_id TEXT NOT NULL, request_id TEXT NOT NULL, round_id TEXT NOT NULL PRIMARY KEY,
 bindings_json TEXT NOT NULL,
 FOREIGN KEY(session_id,request_id) REFERENCES agent_session_request(session_id,request_id)
);
CREATE TABLE IF NOT EXISTS agent_task_control (
 session_id TEXT NOT NULL, request_id TEXT NOT NULL, project_id TEXT NOT NULL,
 action TEXT NOT NULL CHECK(action IN ('stop','reconcile')), target_key TEXT NOT NULL,
 domain TEXT NOT NULL, scope_hash TEXT NOT NULL, phase TEXT NOT NULL, created_at TEXT NOT NULL,
 PRIMARY KEY(session_id,request_id,phase),
 FOREIGN KEY(session_id,request_id) REFERENCES agent_session_request(session_id,request_id)
);
CREATE TABLE IF NOT EXISTS preprocess_adoption (
 session_id TEXT NOT NULL, request_id TEXT NOT NULL, project_id TEXT NOT NULL,
 preview_request TEXT NOT NULL, trial_request TEXT NOT NULL, evidence TEXT NOT NULL,
 source TEXT NOT NULL, target TEXT NOT NULL, revision INTEGER NOT NULL, plan TEXT NOT NULL,
 configuration TEXT NOT NULL, summary TEXT NOT NULL,
 PRIMARY KEY(session_id,request_id), UNIQUE(session_id,preview_request),
 FOREIGN KEY(session_id,request_id) REFERENCES agent_session_request(session_id,request_id),
 FOREIGN KEY(session_id,preview_request) REFERENCES agent_session_request(session_id,request_id),
 FOREIGN KEY(session_id,trial_request) REFERENCES agent_session_request(session_id,request_id)
);
CREATE TABLE IF NOT EXISTS foreground_adoption (
 session_id TEXT NOT NULL, request_id TEXT NOT NULL, project_id TEXT NOT NULL,
 preview_request TEXT NOT NULL, display_request TEXT NOT NULL, trial_request TEXT NOT NULL,
 evidence TEXT NOT NULL, model_id TEXT NOT NULL, revision INTEGER NOT NULL, plan TEXT NOT NULL,
 configuration TEXT NOT NULL, foreground_json TEXT NOT NULL, included INTEGER NOT NULL,
 PRIMARY KEY(session_id,request_id), UNIQUE(session_id,preview_request),
 FOREIGN KEY(session_id,request_id) REFERENCES agent_session_request(session_id,request_id),
 FOREIGN KEY(session_id,preview_request) REFERENCES agent_session_request(session_id,request_id),
 FOREIGN KEY(session_id,display_request) REFERENCES agent_session_request(session_id,request_id),
 FOREIGN KEY(session_id,trial_request) REFERENCES agent_session_request(session_id,request_id)
);
CREATE INDEX IF NOT EXISTS agent_session_list_order ON agent_session(created_at DESC,id DESC);
CREATE TABLE IF NOT EXISTS agent_session_event (
 session_id TEXT NOT NULL REFERENCES agent_session(id), seq INTEGER NOT NULL CHECK(seq>0), request_id TEXT,
 kind TEXT NOT NULL CHECK(kind IN ('user','decision','step','plan','human_check','workspace','clarify','done','error')),
 payload_json TEXT NOT NULL, created_at TEXT NOT NULL, origin TEXT NOT NULL, source_key TEXT NOT NULL,
 PRIMARY KEY(session_id,seq), UNIQUE(session_id,source_key)
);
CREATE INDEX IF NOT EXISTS agent_session_event_request ON agent_session_event(session_id,request_id,seq);
CREATE TRIGGER IF NOT EXISTS agent_session_member_bound_insert BEFORE INSERT ON agent_session_member
 WHEN NOT EXISTS (SELECT 1 FROM agent_session_scope WHERE session_id=NEW.session_id AND scope_kind='dataset_version'
 AND NEW.ordinal<=member_count)
 OR NEW.ordinal<>(SELECT COALESCE(MAX(ordinal),0)+1 FROM agent_session_member WHERE session_id=NEW.session_id)
 BEGIN SELECT RAISE(ABORT,'SESSION_SNAPSHOT_IMMUTABLE'); END;
CREATE TRIGGER IF NOT EXISTS agent_session_request_transition BEFORE UPDATE ON agent_session_request
 WHEN OLD.status<>'running' OR NEW.status NOT IN ('completed','failed','interrupted')
 OR NEW.session_id<>OLD.session_id OR NEW.request_id<>OLD.request_id OR NEW.payload_hash<>OLD.payload_hash
 OR NEW.input_kind<>OLD.input_kind OR NEW.boot_id<>OLD.boot_id OR NEW.created_at<>OLD.created_at
 BEGIN SELECT RAISE(ABORT,'SESSION_REQUEST_IMMUTABLE'); END;
CREATE TRIGGER IF NOT EXISTS agent_session_request_no_delete BEFORE DELETE ON agent_session_request
 BEGIN SELECT RAISE(ABORT,'SESSION_REQUEST_IMMUTABLE'); END;
CREATE TABLE IF NOT EXISTS agent_session_archive (
 session_id TEXT PRIMARY KEY REFERENCES agent_session(id),
 archived_at TEXT NOT NULL
);
"""


def migrate(db):
    """Call explicitly at application startup, after the original domains."""
    # executescript implicitly commits; use individual complete statements so a
    # caller's transaction (including fault-injection tests) remains atomic.
    import sqlite3
    statement = ''
    for line in DDL.splitlines(True):
        statement += line
        if sqlite3.complete_statement(statement):
            db.execute(statement)
            statement = ''
    # CREATE TABLE IF NOT EXISTS does not extend a table created by an earlier
    # build. Add the bindings column to any legacy agent_request_read in place.
    columns = {row[1] for row in db.execute("PRAGMA table_info(agent_request_read)")}
    if columns and 'bindings_json' not in columns:
        db.execute("ALTER TABLE agent_request_read ADD COLUMN bindings_json TEXT NOT NULL DEFAULT '{}'")
    if 'active_request' not in {row[1] for row in db.execute("PRAGMA table_info(agent_instruction)")}:
        db.execute("ALTER TABLE agent_instruction ADD COLUMN active_request TEXT")
    for table in ('agent_inference_binding', 'agent_object_alias', 'agent_message_object', 'agent_goal', 'agent_goal_binding', 'agent_session_scope', 'agent_session_member', 'agent_session_event', 'agent_session_archive',
                  'preprocess_adoption', 'foreground_adoption', 'agent_task_control', 'agent_request_read'):
        for action in ('UPDATE', 'DELETE'):
            db.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_no_{action.lower()} BEFORE {action} ON {table} "
                       "BEGIN SELECT RAISE(ABORT,'SESSION_SNAPSHOT_IMMUTABLE'); END")
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='project'").fetchone():
        from spectrumagent.projects import initialize
        initialize(db)
    db.execute("INSERT OR IGNORE INTO agent_session_scope(session_id,scope_kind,member_count) "
               "SELECT id,'global',0 FROM agent_session")


def initialize(database):
    from spectrumagent.projects import backup_before_migration
    backup_before_migration(database)
    with connect_database(database) as db:
        db.execute('BEGIN IMMEDIATE')
        migrate(db)
