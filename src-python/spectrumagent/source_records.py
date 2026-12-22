"""Read-through for stable business rows. Never reconstruct a mutable save from an ID."""
import json
import sqlite3

from . import projects
from .provenance import Identity, Use, Page, ref, encode

# These files already have immutable IDs and SHA256 in the publication transaction.
_ARTIFACTS = {'preprocess_artifact': ('preprocess', 'preprocess_run'),
              'model_artifact': ('training', 'training_run'),
              'inference_artifact': ('inference', 'inference_run')}


def table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()


def training_page(book, key, limit, offset):
    identity = original(book,key)[0]
    if identity.coverage == 'unknown':
        return Page((), 'unknown')
    # Bound even unindexed parallel arrays by member slots. A page
    # of invalid triples must not consume the next valid member.
    row = book.db.execute("""SELECT cube_ids,annotation_version_ids,preprocess_run_ids
        FROM training_run WHERE id=?""",(key.object_id,)).fetchone()
    try:
        cubes, annotations, runs = map(json.loads,row)
        if not all(isinstance(a,list) and len(a)==len(cubes) for a in (cubes,annotations,runs)):
            return Page((), 'partial')
    except (ValueError, TypeError):
        return Page((), 'partial')
    items = []
    for i in range(offset,min(len(runs),offset+limit)):
        triple = runs[i], cubes[i], annotations[i]
        if all(isinstance(v,str) for v in triple) and book.db.execute("""SELECT 1 FROM preprocess_run
                WHERE id=? AND cube_id=? AND annotation_version_id=? AND status='succeeded'""",triple).fetchone():
            items.append(Use('preprocess',ref('preprocess',runs[i]),i))
    return Page(tuple(items),'partial',len(runs)>offset+limit)


def original(book, key):
    unknown = Identity(key, {}, 'unknown'), []
    if not book.project or key.version != key.object_id:
        return unknown
    try:
        return _original(book, key) or unknown
    except (ValueError, TypeError, KeyError, sqlite3.OperationalError):
        return unknown


def _original(book, key):
    db = book.db
    kind, identifier, _ = key
    if kind in _ARTIFACTS:
        parent, runs = _ARTIFACTS[kind]
        row = db.execute(f"""SELECT a.run_id,a.kind,a.sha256 FROM {kind} a JOIN {runs} r ON r.id=a.run_id
            WHERE a.id=? AND r.status='succeeded'""", (identifier,)).fetchone()
        if row and projects.owned(db, parent, row[0]):
            return Identity(key, dict(kind=row[1], sha256=row[2]), 'complete'), [Use('produced_by', ref(parent, row[0]))]
    elif kind == 'evaluation_artifact':
        row = db.execute("""SELECT a.evaluation_id,a.kind,a.sha256 FROM evaluation_artifact a
            JOIN classification_evaluation e ON e.id=a.evaluation_id JOIN training_run t ON t.id=e.run_id
            WHERE a.id=? AND t.status='succeeded' AND a.kind='model'""", (identifier,)).fetchone()
        if row and projects.owned(db, 'evaluation', row[0]):
            return Identity(key, dict(kind=row[1], sha256=row[2]), 'complete'), [Use('produced_by', ref('evaluation', row[0]))]
    elif kind == 'evaluation':
        row = db.execute("""SELECT e.run_id,e.protocol FROM classification_evaluation e
            JOIN training_run t ON t.id=e.run_id WHERE e.id=? AND t.status='succeeded'""", (identifier,)).fetchone()
        if row and projects.owned(db, 'training', row[0]):
            return Identity(key, dict(protocol=row[1]), 'complete'), [Use('evaluated', ref('training', row[0]))]
    elif kind == 'classification_model':
        row = db.execute("""SELECT evaluation_id,model_hash,version FROM classification_model
            WHERE id=? AND project_id=?""", (identifier, book.project)).fetchone()
        if row and projects.owned(db, 'evaluation', row[0]):
            artifact = db.execute("""SELECT id FROM evaluation_artifact WHERE evaluation_id=?
                AND kind='model' AND sha256=?""", (row[0], row[1])).fetchone()
            uses = [Use('evaluation', ref('evaluation', row[0]))]
            if artifact:
                uses.append(Use('model', ref('evaluation_artifact', artifact[0])))
            return Identity(key, dict(model_sha256=row[1], version=row[2]),
                            'complete' if artifact else 'partial'), uses
    elif kind in ('training', 'preprocess', 'model', 'inference') and projects.owned(db, kind, identifier):
        uses = []
        if kind == 'training':
            row = db.execute("SELECT status FROM training_run WHERE id=?", (identifier,)).fetchone()
            evidence = dict(status=row[0])
        elif kind == 'preprocess':
            row = db.execute("SELECT input_fingerprint,status FROM preprocess_run WHERE id=?", (identifier,)).fetchone()
            evidence = dict(input_fingerprint=row[0], status=row[1])
            if table(db, 'current_run_input'):
                pair = db.execute("SELECT annotation_digest,recipe_digest FROM current_run_input WHERE run_id=?", (identifier,)).fetchone()
                if pair:
                    evidence.update(document_sha256=pair[0], pipeline_sha256=pair[1])
        elif kind == 'model':
            row = db.execute("SELECT run_id,version,data_fingerprint FROM model_registry WHERE id=?", (identifier,)).fetchone()
            if not row:
                return
            evidence = dict(version=row[1], data_fingerprint=row[2])
            uses.append(Use('training', ref('training', row[0])))
        else:
            row = db.execute("SELECT model_id,preprocess_run_id,status FROM inference_run WHERE id=?", (identifier,)).fetchone()
            evidence = dict(status=row[2])
            for domain, value in zip(('model', 'preprocess'), row[:2]):
                if value and projects.owned(db, domain, value):
                    uses.append(Use(domain, ref(domain, value)))
        status = evidence.pop('status', None)
        return Identity(key, evidence, 'partial', status=status), uses
    elif kind in ('csv_table', 'csv_model'):
        if table(db, 'business_operation'):
            task = db.execute("SELECT status FROM business_operation WHERE operation_id=?", (identifier,)).fetchone()
            if task and task[0] != 'succeeded':
                return
        name = 'spectral_table' if kind == 'csv_table' else 'spectral_table_run'
        row = db.execute(f"SELECT document,session_id FROM {name} WHERE project_id=? AND id=?", (book.project, identifier)).fetchone()
        if row:
            record = json.loads(row[0])
            if not isinstance(record, dict) or record.get('id') != identifier:
                return
            if kind == 'csv_model':
                if record.get('protocol') not in ('csv-model/1','csv-model/2','csv-model/3'):
                    return
                binding = db.execute("""SELECT i.intent_sha256,json_extract(i.document_json,'$.intent.caller.session_id'),
                        json_extract(i.document_json,'$.intent.caller.project_id'),r.table_id
                    FROM business_operation_intent i JOIN spectral_table_run r ON r.id=i.operation_id
                    JOIN business_operation o ON o.operation_id=i.operation_id
                    WHERE i.operation_id=? AND i.project_id=? AND i.session_id=? AND o.status='succeeded'""",
                    (identifier, book.project, row[1])).fetchone()
                if not binding or tuple(binding) != (record['intent_sha256'], row[1], book.project, record['table_id']):
                    return
                source = ref('csv_table', record['table_id'])
                parent = book.identity(source)
                actual = record['input']
                if (actual['table_id'] != source.object_id or actual['csv_sha256'] != parent.evidence.get('sha256')
                        or actual['metadata_sha256'] != parent.evidence.get('metadata_sha256')):
                    return
                return Identity(key, dict(model_sha256=record['model_sha256']), 'partial'), [Use('training_table', source)]
            return Identity(key, {k:record[k] for k in ('sha256','metadata_sha256','model_sha256','snapshot_id')
                                  if k in record}, 'partial'), []


def products(book, key, limit, offset):
    db = book.db
    queries, args = [], []
    if book.ready:
        queries.append("SELECT role,product,member,position FROM source_use WHERE project_id=? AND input=?")
        args.extend((book.project, encode(key)))
    if key.version == key.object_id:
        for artifact, (kind, runs) in _ARTIFACTS.items():
            if key.kind == kind and table(db, artifact):
                queries.append(f"""SELECT 'produced_by',json_array('{artifact}',a.id,a.id),0,0
                    FROM {artifact} a JOIN {runs} r ON r.id=a.run_id WHERE a.run_id=? AND r.status='succeeded'""")
                args.append(key.object_id)
        if key.kind == 'training' and table(db, 'classification_evaluation'):
            queries.append("""SELECT 'evaluated',json_array('evaluation',id,id),0,0
                FROM classification_evaluation WHERE run_id=?""")
            args.append(key.object_id)
        if key.kind == 'evaluation' and table(db, 'evaluation_artifact'):
            queries.append("""SELECT 'produced_by',json_array('evaluation_artifact',id,id),0,0
                FROM evaluation_artifact WHERE evaluation_id=? AND kind='model'""")
            args.append(key.object_id)
        if key.kind == 'evaluation_artifact' and table(db, 'classification_model'):
            queries.append("""SELECT 'model',json_array('classification_model',m.id,m.id),0,0
                FROM classification_model m JOIN evaluation_artifact a ON a.evaluation_id=m.evaluation_id
                WHERE a.id=? AND a.sha256=m.model_hash AND m.project_id=?""")
            args.extend((key.object_id, book.project))
        if key.kind == 'evaluation' and table(db, 'classification_model'):
            queries.append("""SELECT 'evaluation',json_array('classification_model',id,id),0,0
                FROM classification_model WHERE evaluation_id=? AND project_id=?""")
            args.extend((key.object_id, book.project))
        # Original foreign keys remain useful before the evidence migration.
        # Exclude indexed products so a current run never gets a second edge.
        for source, product, name, column, role in (
                ('training','model','model_registry','run_id','training'),
                ('model','inference','inference_run','model_id','model'),
                ('preprocess','inference','inference_run','preprocess_run_id','preprocess'),
                ('csv_table','csv_model','spectral_table_run','table_id','training_table')):
            if key.kind != source or not table(db, name):
                continue
            query = f"SELECT '{role}',json_array('{product}',p.id,p.id),0,0 FROM {name} p WHERE p.{column}=?"
            args.append(key.object_id)
            if book.ready:
                query += f""" AND NOT EXISTS(SELECT 1 FROM source_identity s WHERE s.project_id=?
                    AND s.kind='{product}' AND s.object_id=p.id AND s.version=p.id)"""
                args.append(book.project)
            queries.append(query)
    rows = db.execute(' UNION ALL '.join(queries)+' ORDER BY 2,4 LIMIT ? OFFSET ?',
                      (*args, limit+1, offset)).fetchall() if queries else []
    return book._page([row[:3] for row in rows], 'partial', limit)
