"""Small exact review bindings. No dependency walk, file IO or execution grants."""
import json

from . import projects
from .data import DataError
from .provenance import Sources, Use, ref, digest
from .preprocess.current import read_binding, is_current_run


def _input(db, member):
    cube = member['cube_id']
    annotation, recipe = member['annotation_version_id'], member['recipe_version_id']
    row = db.execute("""SELECT draft_revision FROM annotation_confirmation_state
        WHERE cube_id=? AND annotation_version_id=?""", (cube,annotation)).fetchone()
    binding = read_binding(db, annotation, recipe)
    if not row or not binding[0]:
        return None
    return binding, digest([cube,annotation,recipe,row[0],binding])


def bind_preprocess(db, owner, identifier, revision, inputs, prepared=None):
    book = Sources(db, owner=owner)
    tokens, uses = {}, []
    for i, member in enumerate(inputs):
        cube = member['cube_id']
        current = _input(db, member)
        if not current or prepared is not None and prepared[cube] != current[0]:
            raise DataError('RECIPE_CONFIRMATION_STALE', '输入已变化，请重新核对配方和标注')
        binding, tokens[cube] = current
        for role, source in zip(('annotation','pipeline'), binding[1:]):
            if source:
                uses.append(Use(role, source, i))
    book.record(ref('preprocess_review', identifier), dict(revision=revision, tokens=tokens),
                uses, private=True, coverage='partial' if len(uses)<2*len(inputs) else 'complete')


def preprocess_current(db, owner, identifier, member):
    saved = Sources(db, owner=owner).identity(ref('preprocess_review', identifier))
    if saved.coverage == 'unknown':
        return None
    current = _input(db, member)
    return bool(current and saved.evidence.get('tokens', {}).get(member['cube_id']) == current[1])


def _regression(db, book, document, prepared=None):
    schema_id = document['target_schema_id']
    schema = db.execute("""SELECT project_id,tree_path,name,unit,config FROM label_schema
        WHERE id=? AND project_id=? AND field_type='continuous'""", (schema_id,book.project)).fetchone()
    if not schema:
        return None
    definition = digest(tuple(schema))
    rows, uses = [], []
    for i, run_id in enumerate(document['preprocess_run_ids']):
        run = db.execute("""SELECT id,cube_id,annotation_version_id,recipe_version_id,input_fingerprint
            FROM preprocess_run WHERE id=? AND status='succeeded'""", (run_id,)).fetchone()
        if not run or not projects.owned(db, 'cube', run[1]):
            return None
        member = dict(zip(('id','cube_id','annotation_version_id','recipe_version_id','input_fingerprint'),run))
        current = _input(db, member)
        if not current or not is_current_run(db, member):
            return None
        target = db.execute("""SELECT id,value FROM sample_target WHERE cube_id=? AND schema_id=?
            AND project_id=?""", (run[1],schema_id,book.project)).fetchone()
        if not target:
            return None
        binding, stamp = current
        saved = book.head('target',target[0])
        if prepared is not None:
            actual = prepared[i]
            if (actual['target_definition'] != (schema_id,definition) or actual['target_id'] != target[0]
                    or actual['target_save'] != saved or actual['y'] != target[1]
                    or actual['annotation_save'] != binding[1] or actual['recipe_save'] != binding[2]
                    or actual['run']['id'] != run_id or actual['run']['input_fingerprint'] != run[4]):
                return None
        rows.append([run_id,run[4],stamp,target[0],saved,digest(float(target[1]))])
        uses.append(Use('review_input',ref('preprocess',run_id),i))
        for role, source in zip(('annotation','pipeline','target_value'), (*binding[1:],saved)):
            if source:
                uses.append(Use(role, source, i))
    return digest([document,definition,rows]), uses


def bind_regression(db, owner, revision, document, data, numerical_digest):
    book = Sources(db, owner=owner)
    current = _regression(db,book,document,data.members)
    if not current:
        raise DataError('REGRESSION_INPUT_CHANGED','审阅期间输入已变化，请重新核对')
    stamp, uses = current
    # The scientific digest stays untouched. Only the confirmation is bound to saves.
    ticket = digest([revision,numerical_digest,stamp])
    book.record(ref('regression_review',owner,f'{revision}:{ticket}'),
                dict(revision=revision, stamp=stamp, numerical_digest=numerical_digest),
                uses, private=True)
    return ticket


def regression_review(db, owner, revision, ticket):
    return Sources(db,owner=owner).identity(ref('regression_review',owner,f'{revision}:{ticket}'))


def regression_current(db, owner, revision, ticket, document):
    reviewed = regression_review(db,owner,revision,ticket)
    if reviewed.coverage == 'unknown':
        return None
    current = _regression(db,Sources(db,owner=owner),document)
    return bool(current and current[0] == reviewed.evidence.get('stamp'))


def _numerical(db, book, tool, values):
    if tool == 'modeling.regress':
        return _regression(db,book,values)
    if tool == 'modeling.infer':
        # A selected model is frozen. Only explicit input references belong
        # to the current workspace, never its training population.
        annotation = values.get('annotation_version_id')
        run_id = values.get('preprocess_run_id')
        uses = []
        if not annotation and not run_id:
            return None
        cube = values['cube_id']
        if not projects.owned(db,'cube',cube):
            return None
        saved = book.head('annotation',annotation) if annotation else None
        revision = db.execute("""SELECT c.draft_revision,d.revision,c.document_sha256
            FROM annotation_confirmation_state c LEFT JOIN annotation_draft d ON c.cube_id=d.cube_id
            WHERE c.annotation_version_id=? AND c.cube_id=?""",(annotation,cube)).fetchone()
        if saved:
            uses.append(Use('statistics_mask',saved))
        stamp = None
        if run_id:
            run = db.execute("""SELECT recipe_version_id FROM preprocess_run WHERE id=? AND cube_id=?
                AND annotation_version_id=? AND status='succeeded'""",(run_id,cube,annotation)).fetchone()
            if not run:
                return None
            stamp = _input(db,dict(cube_id=cube,annotation_version_id=annotation,recipe_version_id=run[0]))
            if not stamp:
                return None
            uses.append(Use('review_input',ref('preprocess',run_id)))
        return digest([values,saved,tuple(revision) if revision else None,stamp]), uses


def numerical_current(db, owner, identifier, tool, values, *, issue=False):
    if tool not in ('modeling.regress','modeling.infer'):
        return None
    book = Sources(db,owner=owner)
    key = ref('numerical_review',identifier)
    prior = book.identity(key)
    if not issue and prior.coverage == 'unknown':
        return None
    current = _numerical(db,book,tool,values)
    if issue:
        if current:
            book.record(key,dict(stamp=current[0]),current[1],private=True)
        return None
    return bool(current and current[0] == prior.evidence.get('stamp'))


def numerical_approval_current(db, owner, identifier, tool, values):
    """Require a recorded review when the operation consumes workspace versions."""
    if tool == 'modeling.regress' or tool == 'modeling.infer' and (
            values.get('annotation_version_id') or values.get('preprocess_run_id')):
        return numerical_current(db, owner, identifier, tool, values) is True
    # Raw-image inference and plan execution have separate admission checks.
    return None


def model_current(db, owner, model_id, expected):
    if not model_id or not expected:
        return None
    if not projects.owned(db,'experiment',model_id):
        return False
    model = Sources(db,owner=owner).identity(ref('experiment_model',model_id))
    actual = model.evidence.get('model_sha256')
    return actual == expected if actual else None


def stale_reviews(db, workflow, regression):
    """Negative evidence for exactly the reviews present in these session facts."""
    stale = set()
    sid = workflow.session_id
    if regression and regression[1] == 'reviewed':
        row = db.execute('SELECT document FROM agent_regression_plan WHERE session_id=?', (sid,)).fetchone()
        try:
            if row and regression_current(db,sid,regression[0],regression[2],json.loads(row[0])) is not True:
                stale.add('regression')
        except (ValueError,TypeError,KeyError):
            pass
    if workflow.inference and workflow.inference.ready:
        row = db.execute("""SELECT json_extract(document_json,'$.model_id'),json_extract(review_json,'$.model_sha256')
            FROM inference_draft WHERE session_id=? AND active=1 AND revision=? AND reviewed_revision=revision
            AND json_valid(document_json) AND json_valid(review_json)""", (sid,workflow.inference.revision)).fetchone()
        if row and model_current(db,sid,*row) is False:
            stale.add('inference')
    return frozenset(stale)
