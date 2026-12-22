"""Evidence from the actual arrays/rows, kept out of public metadata and estimators."""
from spectrumagent.provenance import Sources, Use, ref, observed, cube_source, digest
from spectrumagent.preprocess.recipes import RECIPE_HASH_ALGORITHM, pipeline_identity, annotation_identity


class PreparedSamples(dict):
    """Carry private member identities without changing serialized training data."""

    def __init__(self, data, rows):
        super().__init__(data)
        self.members = tuple(rows)


def check_job_inputs(db, binding):
    from spectrumagent.preprocess.current import is_current_run, read_binding
    from .evaluation import digest as job_digest
    from . import ModelingError
    saves = []
    for member in binding['references']:
        row = db.execute("""SELECT annotation_version_id,recipe_version_id FROM preprocess_run
            WHERE cube_id=? AND id=? AND input_fingerprint=? AND status='succeeded'""",
            (member['cube_id'],member['run_id'],member['input_fingerprint'])).fetchone()
        if not row or row[0] != member['annotation']['id'] or not is_current_run(db,
                dict(id=member['run_id'],cube_id=member['cube_id'],annotation_version_id=row[0],recipe_version_id=row[1])):
            raise ModelingError('TRAINING_REFERENCE_CHANGED','样本引用已变化，请重新核对训练输入')
        saves.append(read_binding(db,*row)[1:])
    if 'save_bindings' in binding and binding['save_bindings'] != job_digest(saves):
        raise ModelingError('TRAINING_REFERENCE_CHANGED','标注或配方已重新保存，请重新审阅训练方案')


def capture(row, hashes, labels, index):
    row['read_evidence'] = (hashes, annotation_identity(labels, index), pipeline_identity(row['pipeline'])[1])


def target_value(cube, schema, value):
    return dict(cube_id=cube, schema_id=schema, value_sha256=digest(float(value)))


def members(book, identifier, rows, *, holdout=(), calibration=False):
    inputs = []
    complete = True
    for i, row in enumerate(rows):
        cube, run = row['cube_id'], row['run']
        files, raster, pipeline = row['read_evidence']
        # SQLite and raster IO have different lifetimes. A changed binding
        # cannot prove which save supplied even byte-identical files.
        saved = row['annotation_save']
        if saved and book.head('annotation', saved.object_id) != saved:
            saved = None
        annotation = observed(book, saved, 'annotation', row['annotation']['id'], identifier,
                              dict(raster_index_sha256=raster, document_sha256=row['annotation']['content_digest']))
        recipe = observed(book, row['recipe_save'], 'recipe', run['recipe_version_id'], identifier,
                          dict(algorithm=RECIPE_HASH_ALGORITHM, pipeline_sha256=pipeline))
        complete &= annotation.kind == 'annotation' and recipe.kind == 'recipe'
        role = 'calibration' if calibration else 'holdout' if cube in holdout else 'train'
        inputs.extend((Use(role, cube_source(book, cube, files), i),
                       Use('preprocess', ref('preprocess', run['id']), i),
                       Use('annotation', annotation, i), Use('pipeline', recipe, i)))
        if calibration:
            continue
        if 'target_definition' in row:
            schema, definition = row['target_definition']
            inputs.append(Use('target_definition', book.record(ref('schema', schema, definition),
                                                              dict(definition_sha256=definition)), i))
            target = observed(book, row['target_save'], 'target', row['target_id'], identifier,
                              target_value(cube, schema, row['y']))
            inputs.append(Use('target_value', target, i))
            complete &= target.kind == 'target'
        else:
            label = row['annotation']['image_label_id']
            inputs.append(Use('class', book.record(ref('label', label), {}), i))
    return inputs, complete


def regression_claim(db, identifier, plan):
    book = Sources(db, owner=plan['session_id'])
    reviewed = book.record(ref('regression_plan', plan['session_id'],
                               f"{plan['revision']}:{plan['review_digest']}"),
                           dict(revision=plan['revision'], review_sha256=plan['review_digest']), private=True)
    uses = [Use('reviewed_plan', reviewed)]
    origin = db.execute("""SELECT id,mapping FROM regression_rebuild WHERE owner=? AND project=?
        AND status='assembled' AND plan_revision=?""",(plan['session_id'],book.project,plan['revision'])).fetchone()
    if origin:
        uses.append(Use('copied_from',ref('regression_rebuild',origin[0])))
    return book.record(ref('regression_claim', identifier), dict(mapping_sha256=digest(origin[1])) if origin else {},
                       uses, private=True)


def training(db, identifier, rows, *, holdout=(), plan=None, purpose='fit'):
    book = Sources(db, owner=plan['session_id'] if plan else None)
    uses, complete = members(book, identifier, rows, holdout=set(holdout))
    if plan:
        claim = ref('regression_claim', identifier)
        if book.identity(claim).coverage != 'unknown':
            uses.append(Use('claim', claim))
        else:
            complete = False
    book.record(ref('training', identifier), dict(purpose=purpose), uses,
                coverage='complete' if complete and rows else 'partial')


def registration(db, identifier, version, run, calibration_hash, reconstructed=None):
    book = Sources(db)
    uses = [Use('training', ref('training', run))]
    kinds = {'model','predictions'}
    if reconstructed is None:
        kinds.update(('calibration', 'replay', 'split'))
    else:
        additional, _ = members(book, identifier, reconstructed, calibration=True)
        uses.extend(additional)
    for artifact, kind in db.execute("SELECT id,kind FROM model_artifact WHERE run_id=? ORDER BY kind", (run,)):
        if kind in kinds:
            uses.append(Use(kind, ref('model_artifact', artifact)))
    book.record(ref('model', identifier), dict(version=version, calibration_sha256=calibration_hash,
                origin='registration_reconstruction' if reconstructed is not None else 'training_snapshot'),
                uses, coverage='partial' if reconstructed is not None else 'complete')


def inference(db, identifier, model, calibration, cube, hashes, run, annotation, mask):
    book = Sources(db)
    source = ref('model', model)
    expected = book.identity(source).evidence.get('calibration_sha256')
    complete = expected == calibration
    if expected and not complete:
        source = book.record(ref('model_read', model, identifier),
                             dict(calibration_sha256=calibration), coverage='partial')
    uses = [Use('model', source), Use('sample', cube_source(book, cube, hashes))]
    if run:
        uses.append(Use('preprocess_reference', ref('preprocess', run)))
    if annotation:
        save = mask.get('save')
        if save and book.head('annotation', annotation) != save:
            save = None
        source = observed(book, save, 'annotation', annotation, identifier,
                          dict(raster_index_sha256=mask['raster']))
        complete &= source.kind == 'annotation'
        uses.append(Use('statistics_mask', source))
    book.record(ref('inference', identifier), dict(calibration_sha256=calibration), uses,
                coverage='complete' if complete else 'partial')
