"""Index only trusted task evidence. No model deserialization or matrix reads."""
import json

from spectrumagent.provenance import Sources, Use, ref, digest


def registered(db, plan, document):
    book = Sources(db, plan['project_id'], owner=plan['session_id'])
    parents = []
    for i, parent in enumerate(document.parents):
        if parent.kind == 'data_model_v3':
            source = ref('csv_table', parent.artifact_id)
        else:
            source = book.record(ref('csv_parent', parent.artifact_id, parent.content_sha256),
                                 dict(kind=parent.kind, sha256=parent.content_sha256), coverage='partial')
        parents.append(Use(parent.kind, source, i))
    book.record(ref('csv_task', plan['task_id']), dict(intent_sha256=plan['intent_sha256']),
                parents, private=True)


def complete(db, caller, identifier, result):
    outputs = result.outputs if result else ()
    book = Sources(db, caller.project_id, owner=caller.session_id)
    output = outputs[0]
    if output.kind == 'saved-model-prediction':
        rows = db.execute("""SELECT detail_json FROM business_operation_event WHERE operation_id=?
            AND stage='prediction_artifact_plan' LIMIT 2""", (identifier,)).fetchall()
        if len(rows) != 1:
            return
        plan = json.loads(rows[0][0])['plan']
        record = plan['record']
        if (plan['files']['result.json']['sha256'] != output.content_sha256 or
                (record['id'],record['project_id'],record['session_id']) != (identifier,book.project,caller.session_id)):
            return
        model, source = record['model'], record['input']
        if model['source_type'] != 'registered_csv_model':
            return
        registered_model = ref('csv_model', model['id'])
        if book.identity(registered_model).evidence.get('model_sha256') != model['model_sha256']:
            return
        inputs = [Use('model', registered_model)]
        if source['kind'] == 'table':
            inputs.append(Use('table', ref('csv_table', source['table_id'])))
        for i, entry in enumerate(source['files']):
            raw = book.record(ref('prediction_input', identifier, i),
                              dict(kind=source['kind'], sha256=entry['sha256']), private=True)
            inputs.append(Use('file', raw, i))
        book.record(ref('csv_prediction', identifier), dict(result_sha256=output.content_sha256,
                    model_sha256=model['model_sha256'], input_sha256=digest(source)), inputs, private=True)
        return

    dataset = output.kind == 'csv_dataset_file'
    table = 'spectral_table' if dataset else 'spectral_table_run'
    row = db.execute(f"SELECT document FROM {table} WHERE id=? AND project_id=? AND session_id=?",
                     (identifier, book.project, caller.session_id)).fetchone()
    if not row:
        return
    record = json.loads(row[0])
    if dataset:
        task = ref('csv_task', identifier)
        parents = book.upstream(task, limit=500)
        evidence = {k:record[k] for k in ('sha256','snapshot_id','metadata_sha256','data_fingerprint','evidence_sha256')}
        uses = list(parents.items)
        offset = 500
        partial = parents.coverage != 'complete'
        while parents.more:
            parents = book.upstream(task, limit=500, offset=offset)
            partial |= parents.coverage != 'complete'
            uses.extend(parents.items)
            offset += 500
        if parents.coverage != 'unknown':
            uses.append(Use('publication', task))
        book.record(ref('csv_table', identifier), evidence, uses,
                    coverage='partial' if partial else 'complete')
    elif record.get('protocol') in ('csv-model/1','csv-model/2','csv-model/3'):
        book.record(ref('csv_model', identifier),
                    dict(model_sha256=record['model_sha256'], result_sha256=output.content_sha256,
                         protocol=record['protocol'], input_sha256=digest(record['input']),
                         split_sha256=record['split_sha256']),
                    [Use('training_table', ref('csv_table', record['table_id']))])
