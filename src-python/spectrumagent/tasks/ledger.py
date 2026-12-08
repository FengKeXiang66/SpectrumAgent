"""Intent bindings and append-only evidence extend business_operation, not a task ledger.

business_operation remains the only status, claim, terminal receipt and task identity.
"""
import json
from spectrumagent.preprocess import submissions


def migrate(db):
    submissions.migrate(db)
    db.executescript('''
    CREATE TABLE IF NOT EXISTS business_operation_intent (
        operation_id TEXT PRIMARY KEY REFERENCES business_operation(operation_id),
        project_id TEXT NOT NULL REFERENCES project(id),
        session_id TEXT NOT NULL REFERENCES agent_session(id), execution_ref TEXT NOT NULL,
        intent_sha256 TEXT NOT NULL, document_json TEXT NOT NULL, output_root TEXT NOT NULL,
        UNIQUE(project_id,session_id,execution_ref));
    CREATE TABLE IF NOT EXISTS business_operation_event (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        operation_id TEXT NOT NULL REFERENCES business_operation(operation_id),
        stage TEXT NOT NULL, detail_json TEXT NOT NULL, created_at TEXT NOT NULL);
    CREATE TRIGGER IF NOT EXISTS business_operation_event_immutable_update
        BEFORE UPDATE ON business_operation_event BEGIN SELECT RAISE(ABORT,'append-only task evidence'); END;
    CREATE TRIGGER IF NOT EXISTS business_operation_event_immutable_delete
        BEFORE DELETE ON business_operation_event BEGIN SELECT RAISE(ABORT,'append-only task evidence'); END;
    CREATE TRIGGER IF NOT EXISTS business_operation_intent_immutable_update
        BEFORE UPDATE ON business_operation_intent BEGIN SELECT RAISE(ABORT,'immutable execution intent'); END;
    CREATE TRIGGER IF NOT EXISTS business_operation_intent_immutable_delete
        BEFORE DELETE ON business_operation_intent BEGIN SELECT RAISE(ABORT,'immutable execution intent'); END;
    ''')


def event(db, identifier, stage, **detail):
    db.execute('INSERT INTO business_operation_event(operation_id,stage,detail_json,created_at) VALUES(?,?,?,?)',
               (identifier, stage, submissions.encode(detail), submissions.now()))


def events(db, identifier):
    return [dict(seq=r[0], stage=r[1], detail=json.loads(r[2]), created_at=r[3]) for r in db.execute(
        'SELECT seq,stage,detail_json,created_at FROM business_operation_event WHERE operation_id=? ORDER BY seq', (identifier,))]


def row(db, identifier):
    cursor = db.execute('''SELECT o.*,i.project_id,i.session_id,i.execution_ref,i.intent_sha256,i.document_json,i.output_root
        FROM business_operation o JOIN business_operation_intent i USING(operation_id) WHERE operation_id=?''', (identifier,))
    found = cursor.fetchone()
    return dict(zip([c[0] for c in cursor.description], found)) if found else None


def receipt(db, record):
    history = events(db, record['operation_id'])
    started = any(e['stage'] == 'execution_started' for e in history)
    return dict(protocol='business-task/1', task_id=record['operation_id'],
        project_id=record['project_id'], session_id=record['session_id'],
        execution_ref=record['execution_ref'], intent_sha256=record['intent_sha256'],
        status=record['status'], execution_evidence='started' if started else 'not_started',
        evidence_directory='actions/'+record['operation_id'],
        result=json.loads(record['receipt_json']) if record['receipt_json'] else None,
        created_at=record['created_at'], updated_at=record['updated_at'])
