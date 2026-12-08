"""Action admission/outbox lives in the same SQLite transaction as business work."""
import json

from spectrumagent.preprocess import submissions


TABLES = ('operator_action_card','operator_action','operator_action_member','operator_action_event')
DDL = (
    '''CREATE TABLE IF NOT EXISTS operator_action_card (
    card_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES project(id),
    session_id TEXT NOT NULL REFERENCES agent_session(id), action_json TEXT NOT NULL,
    card_json TEXT NOT NULL, binding_json TEXT NOT NULL, issued_at_ms INTEGER NOT NULL,
    expires_at_ms INTEGER NOT NULL CHECK(expires_at_ms>issued_at_ms))''',
    '''CREATE TABLE IF NOT EXISTS operator_action (
    action_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES project(id),
    session_id TEXT NOT NULL REFERENCES agent_session(id), idempotency_key TEXT NOT NULL,
    card_id TEXT NOT NULL REFERENCES operator_action_card(card_id), intent_sha256 TEXT NOT NULL,
    kind TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN
    ('accepted','running','succeeded','failed','needs_reconciliation')),
    operation_id TEXT NOT NULL REFERENCES business_operation(operation_id),
    intent_json TEXT NOT NULL, binding_json TEXT NOT NULL, output_root TEXT NOT NULL,
    plan_revision INTEGER NOT NULL, executor TEXT, updated_at TEXT NOT NULL,
    UNIQUE(project_id,session_id,idempotency_key))''',
    '''CREATE TABLE IF NOT EXISTS operator_action_member (
    action_id TEXT NOT NULL REFERENCES operator_action(action_id), member_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL, variant_id TEXT NOT NULL, resource_id TEXT NOT NULL,
    recipe_version_id TEXT NOT NULL REFERENCES preprocess_recipe_version(id),
    confirmation_id TEXT NOT NULL REFERENCES recipe_execution_confirmation(confirmation_id),
    status TEXT NOT NULL CHECK(status IN ('pending','calling','succeeded','failed','needs_reconciliation')),
    operation_id TEXT REFERENCES business_operation(operation_id), run_id TEXT,
    result_json TEXT, error_json TEXT, PRIMARY KEY(action_id,member_id), UNIQUE(action_id,ordinal))''',
    '''CREATE TABLE IF NOT EXISTS operator_action_event (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, action_id TEXT NOT NULL REFERENCES operator_action(action_id),
    stage TEXT NOT NULL, detail_json TEXT NOT NULL, created_at TEXT NOT NULL)''',
    '''CREATE TRIGGER IF NOT EXISTS operator_action_event_no_update BEFORE UPDATE ON operator_action_event
    BEGIN SELECT RAISE(ABORT,'ACTION_EVENT_APPEND_ONLY'); END''',
    '''CREATE TRIGGER IF NOT EXISTS operator_action_event_no_delete BEFORE DELETE ON operator_action_event
    BEGIN SELECT RAISE(ABORT,'ACTION_EVENT_APPEND_ONLY'); END''',
    '''CREATE TRIGGER IF NOT EXISTS operator_action_recipe_frozen BEFORE UPDATE ON preprocess_recipe_version
    WHEN EXISTS(SELECT 1 FROM operator_action_member WHERE recipe_version_id=OLD.id)
    BEGIN SELECT RAISE(ABORT,'ACTION_EXECUTION_RECIPE_FROZEN'); END''',
    '''CREATE TRIGGER IF NOT EXISTS operator_action_recipe_hash_frozen BEFORE UPDATE ON recipe_pipeline_hash
    WHEN EXISTS(SELECT 1 FROM operator_action_member WHERE recipe_version_id=OLD.recipe_version_id)
    BEGIN SELECT RAISE(ABORT,'ACTION_EXECUTION_RECIPE_FROZEN'); END''',
)


def migrate(db):
    for sql in DDL:
        db.execute(sql)


def row(db, identifier):
    cursor=db.execute('SELECT * FROM operator_action WHERE action_id=?',(identifier,))
    value=cursor.fetchone()
    return dict(zip([v[0] for v in cursor.description],value)) if value else None


def event(db, identifier, stage, **detail):
    db.execute('INSERT INTO operator_action_event(action_id,stage,detail_json,created_at) VALUES(?,?,?,?)',
               (identifier,stage,submissions.encode(detail),submissions.now()))


def members(db, identifier):
    cursor=db.execute('SELECT * FROM operator_action_member WHERE action_id=? ORDER BY ordinal',(identifier,))
    return [dict(zip([v[0] for v in cursor.description],value)) for value in cursor.fetchall()]


def receipt(db, record):
    result={key:record[key] for key in ('project_id','session_id','card_id','idempotency_key','intent_sha256',
                                      'kind','status','plan_revision')}
    result.update(receipt_id=record['action_id'], task_id=None if record['kind']=='operator_add_to_plan' else record['operation_id'],
                  evidence_directory='actions/'+record['action_id'])
    result['members']=[{key:m[key] for key in ('member_id','variant_id','resource_id','recipe_version_id','confirmation_id','status','operation_id','run_id')} |
        dict(result=json.loads(m['result_json']) if m['result_json'] else None,
             error=json.loads(m['error_json']) if m['error_json'] else None) for m in members(db,record['action_id'])]
    return result
