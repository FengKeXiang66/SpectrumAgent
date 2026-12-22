"""Bounded, read-only analysis of a single authorized SQLite snapshot.

Keep exact refs inside the domain. An impact is an explanation, never a grant.
"""
from collections import defaultdict, deque
from dataclasses import dataclass, replace
from typing import NamedTuple

from .provenance import Ref, digest, ref


@dataclass(frozen=True)
class Limits:
    nodes: int = 480
    edges: int = 2400
    depth: int = 12
    pages: int = 650
    width: int = 64
    reasons: int = 6000


@dataclass(frozen=True)
class Reason:
    original: Ref
    field: str
    state: str
    scope: str = ''
    member: int | None = None
    sample: str | None = None
    role: str = ''
    depth: int = 0


class Finding(NamedTuple):
    reference: Ref
    state: str
    reasons: tuple
    status: str | None
    availability: str
    coverage: str


@dataclass
class Analysis:
    findings: list
    coverage: str
    truncated: bool
    gaps: set
    preview: bool = False


_FIELDS = {'annotation': ('raster_index_sha256', 'document_sha256'),
           'recipe': ('algorithm', 'pipeline_sha256'), 'target': ('value_sha256',),
           'schema': ('definition_sha256',)}
_REVIEWS = {'regression_review', 'preprocess_review', 'numerical_review'}
_AUDIT = {'task','claim','reviewed_plan','copied_from','saved_draft','saved_as','based_on',
          'confirmed_draft','publication'}
_SELECTION = {'candidate','selected_candidate','adopted','edited_after_adoption','adoption_unchecked','study'}
_PREDICTIONS = {'inference','classification_prediction','experiment_inference','csv_prediction'}
_ORDER = ('recompute','review','possible','unknown','frozen','unchanged','reusable')


def _live(book, key, evidence):
    """Return current content, current save and an outstanding draft flag."""
    db = book.db
    kind, identifier, _ = key
    if kind == 'annotation':
        row = db.execute("""SELECT c.annotation_version_id,c.document_sha256,
            (d.revision IS NULL OR d.revision<>c.draft_revision OR EXISTS(
                SELECT 1 FROM annotation_review_open o WHERE o.cube_id=c.cube_id))
            FROM annotation_confirmation_state c JOIN dataset_registry r ON r.id=c.cube_id
            LEFT JOIN annotation_draft d ON d.cube_id=c.cube_id
            WHERE c.cube_id=? AND r.project_id=?""", (evidence.get('cube_id'), book.project)).fetchone()
        if row:
            head = book.head(kind, row[0])
            current = book.identity(head).evidence if head else {}
            if current.get('document_sha256') == row[1] and current.get('cube_id') == evidence.get('cube_id'):
                return current, head, bool(row[2])
    elif kind == 'recipe':
        row = db.execute("""SELECT h.algorithm,h.sha256,r.builtin FROM recipe_pipeline_hash h
            JOIN preprocess_recipe_version v ON v.id=h.recipe_version_id
            JOIN preprocess_recipe r ON r.id=v.recipe_id WHERE v.id=?""", (identifier,)).fetchone()
        if row:
            head = book.head(kind, identifier)
            if row[2]:
                head = ref(kind, identifier, 'builtin:' + row[1])
            current = dict(algorithm=row[0], pipeline_sha256=row[1])
            if head and all(book.identity(head).evidence.get(k) == v for k,v in current.items()):
                return current, head, False
    elif kind == 'target':
        row = db.execute("""SELECT value FROM sample_target WHERE id=? AND cube_id=? AND schema_id=?
            AND project_id=?""", (identifier,evidence.get('cube_id'),evidence.get('schema_id'),book.project)).fetchone()
        head = book.head(kind, identifier)
        if row and head:
            current = book.identity(head).evidence
            if (current.get('value_sha256') == digest(float(row[0])) and
                    all(current.get(k) == evidence.get(k) for k in ('cube_id','schema_id'))):
                return current, head, False
    elif kind == 'schema':
        row = db.execute("""SELECT project_id,tree_path,name,unit,config FROM label_schema
            WHERE project_id=? AND id=? AND field_type='continuous'""", (book.project, identifier)).fetchone()
        if row:
            value = digest(tuple(row))
            return dict(definition_sha256=value), ref(kind, identifier, value), False
    return None, None, False


def _affected(reason, product, use, member_role, sample, evidence):
    """Transport one cause in the input -> consumer direction."""
    role = use.role
    if role in _AUDIT:
        return None
    kind = product.kind
    scope, state = reason.scope, reason.state
    if role in _SELECTION:
        scope = 'edited_selection' if role=='edited_after_adoption' else 'selection'
        state = 'frozen' if state != 'unknown' else state
    elif kind in _PREDICTIONS and role in ('model','preprocess_reference','preprocess'):
        # Historical prediction uses the selected frozen model. A run reference
        # is not proof that its pipeline was applied during prediction.
        scope = 'historical_model' if role == 'model' else 'reference'
        state = 'frozen' if state != 'unknown' else state
    elif kind in _REVIEWS:
        scope = 'approval'
        state = 'review' if state in ('recompute','review','unchanged') else state
    elif state == 'unchanged':
        return None
    elif kind == 'workspace_roi':
        scope = 'roi'
    elif role == 'statistics_mask':
        scope = 'mask'
    elif role in ('independent_test_roi','development_regression_roi','independent_test','development_regression'):
        scope = 'evaluation'
    elif role in ('optimization_roi','optimization'):
        scope = 'optimization'
    elif kind == 'experiment' and role in ('train_roi','train'):
        scope = 'experiment_training'
    elif kind == 'training' or kind == 'model' and member_role == 'calibration':
        scope = {'holdout':'evaluation', 'train':'training', 'calibration':'calibration'}.get(member_role, 'member')
        if scope == 'member' and state == 'recompute':
            state = 'possible'
    elif kind == 'preprocess':
        scope = 'preprocess'
    elif scope == 'evaluation' and (kind in ('model','experiment_model','classification_model')
            or kind == 'model_artifact' and evidence.get('kind') in ('model','calibration','lv_sweep')):
        state = 'frozen' if state == 'recompute' else state
    if reason.field == 'document_sha256' and scope in ('mask','roi','training','evaluation','experiment_training','optimization'):
        return None
    if scope == 'mask' and kind == 'inference_artifact':
        return None
    is_member = kind in ('training','experiment','study','regression_review','preprocess_review') or member_role
    return replace(reason, scope=scope, state=state, role=role if is_member or not reason.role else reason.role,
                   member=use.member if is_member else reason.member, sample=sample or reason.sample,
                   depth=reason.depth+1)


class _Trace:
    def __init__(self, book, limits):
        self.book, self.limits = book, limits
        self.identities, self.paths = {}, defaultdict(list)
        self.roles, self.samples = {}, {}
        self.gaps, self.truncated = set(), False
        self.pages = self.edges = 0
        self.causes = defaultdict(dict)

    def cut(self):
        self.truncated = True
        self.gaps.add('limit')

    def fetch(self, key):
        if key not in self.identities:
            if len(self.identities) >= self.limits.nodes:
                self.cut()
                return None
            identity = self.book.identity(key)
            self.identities[key] = identity
            if identity.coverage != 'complete' or key.kind.endswith('_read'):
                self.gaps.add('evidence')
        return self.identities[key]

    def pages_of(self, method, *args):
        offset = 0
        while True:
            if self.pages >= self.limits.pages:
                self.cut()
                return
            self.pages += 1
            page = method(*args, limit=self.limits.width, offset=offset)
            if page.coverage != 'complete':
                self.gaps.add('scope' if method != self.book.upstream else 'evidence')
            yield from page.items
            if not page.more:
                break
            offset += self.limits.width

    def _members(self, product, use):
        if use.role in ('train','holdout','calibration','independent_test','development_regression','optimization') and use.source.kind == 'cube':
            slot = product, use.member
            pair = use.role, use.source.object_id
            if slot in self.roles and (self.roles[slot],self.samples[slot]) != pair:
                self.gaps.add('conflict')
                self.roles[slot], self.samples[slot] = None, None
            else:
                self.roles[slot], self.samples[slot] = pair

    def collect(self, roots, reverse):
        pending = deque((r,0) for r in roots)
        seen = set()
        method = self.book.downstream if reverse else self.book.upstream
        while pending:
            key, depth = pending.popleft()
            if key in seen:
                continue
            seen.add(key)
            identity = self.fetch(key)
            if not identity or identity.coverage == 'unknown':
                continue
            if depth >= self.limits.depth:
                self.cut()
                break
            if not reverse and (key.kind in _FIELDS or key.kind.endswith('_read')):
                continue
            if reverse and key.kind in ('training','model'):
                for sibling in self.pages_of(self.book.upstream, key):
                    self.edges += 1
                    if self.edges > self.limits.edges:
                        self.cut()
                        return
                    self._members(key, sibling)
            for edge in self.pages_of(method, key):
                self.edges += 1
                if self.edges > self.limits.edges:
                    self.cut()
                    return
                product, source = (edge.source, key) if reverse else (key, edge.source)
                if not isinstance(edge.role,str) or type(edge.member) is not int or edge.member < 0:
                    self.gaps.add('conflict')
                    continue
                if edge.role in _AUDIT:
                    continue
                if not self.fetch(edge.source):
                    return
                self._members(product, edge._replace(source=source))
                self.paths[source].append((product, edge))
                if edge.source not in seen:
                    pending.append((edge.source, depth+1))

    def compare(self, key, candidate=None, hypothetical=False):
        identity = self.fetch(key)
        if not identity or identity.coverage == 'unknown':
            self.gaps.add('evidence')
            return []
        old = identity.evidence
        base = Reason(key, 'unknown', 'unknown', sample=old.get('cube_id'))
        if key.kind.endswith('_read'):
            self.gaps.add('evidence')
            return [base]
        if hypothetical:
            self.gaps.add('candidate')
            return [replace(base, field='candidate', state='possible')]
        current, head, dirty = _live(self.book, key, old)
        if not current:
            self.gaps.add('conflict')
            return [base]
        observed = candidate if candidate is not None else current
        reasons = []
        for name in _FIELDS[key.kind]:
            if not old.get(name) or not observed.get(name):
                self.gaps.add('evidence')
                reasons.append(base)
            elif old[name] != observed[name]:
                reasons.append(replace(base, field=name,
                                       state='review' if name=='document_sha256' else 'recompute'))
        if dirty and candidate is None:
            reasons.append(replace(base, field='draft', state='review'))
        if not reasons and (head != key or candidate is not None):
            reasons.append(replace(base, field='save', state='unchanged'))
        return reasons

    def propagate(self, seeds):
        queue = deque((r.original,r) for r in seeds)
        count = 0
        while queue:
            key, reason = queue.popleft()
            signature = replace(reason, depth=0)
            if signature in self.causes[key]:
                continue
            count += 1
            if count > self.limits.reasons:
                self.cut()
                break
            self.causes[key][signature] = reason
            for product, edge in self.paths[key]:
                slot = product, edge.member
                change = _affected(reason, product, edge, self.roles.get(slot), self.samples.get(slot),
                                   self.identities[product].evidence)
                if change:
                    if change.depth > self.limits.depth or len(queue) >= self.limits.reasons:
                        self.cut()
                        return
                    queue.append((product,change))

    def result(self, keys, preview=False):
        findings = []
        for key in keys:
            identity = self.identities.get(key)
            if not identity:
                continue
            reasons = tuple(self.causes[key].values())
            states = {r.state for r in reasons}
            if not preview and (self.truncated or self.gaps):
                states.add('unknown')
            state = next((s for s in _ORDER if s in states), 'reusable')
            findings.append(Finding(key, state, reasons, identity.status, identity.availability, identity.coverage))
        coverage = 'unknown' if not findings and 'evidence' in self.gaps else 'partial' if self.gaps else 'complete'
        return Analysis(findings, coverage, self.truncated, self.gaps, preview)


def assess_product(book, product, *, limits=Limits()):
    trace = _Trace(book, limits)
    trace.collect([product], False)
    seeds = []
    for key in trace.identities:
        if key.kind in _FIELDS or key.kind.endswith('_read'):
            seeds.extend(trace.compare(key))
    trace.propagate(seeds)
    return trace.result([product])


def preview_change(book, original, *, candidate=None, hypothetical=False, history=False, limits=Limits()):
    """candidate is validated domain evidence only. With no candidate compare to
    today's confirmed workspace. history includes prior saves of the same slot.
    """
    trace = _Trace(book, limits)
    trace.gaps.add('scope')
    roots = {}
    if original.kind not in _FIELDS or book.identity(original).coverage == 'unknown':
        trace.gaps.add('evidence')
        return trace.result([], True)
    roots[original] = None
    if history:
        slots = [original.object_id]
        if original.kind == 'annotation':
            cube = book.identity(original).evidence.get('cube_id')
            slots += [row[0] for row in book.db.execute("""SELECT id FROM annotation_version
                WHERE cube_id=? AND id<>? ORDER BY version_no DESC LIMIT ?""",
                (cube,original.object_id,limits.nodes))]
        inspected = 0
        for identifier in slots:
            for key in trace.pages_of(book.versions, original.kind, identifier):
                if key in roots:
                    continue
                inspected += 1
                if inspected >= max(1,limits.nodes//2):
                    trace.cut()
                    break
                # A preview of the current slot also covers older saves with
                # equivalent consumed content. Other historical differences are
                # reported separately by the post-change query.
                if hypothetical or candidate is not None:
                    old, baseline = book.identity(key).evidence, book.identity(original).evidence
                    fields = ('raster_index_sha256',) if key.kind == 'annotation' else _FIELDS[key.kind]
                    if not all(baseline.get(k) and old.get(k)==baseline[k] for k in fields):
                        continue
                roots[key] = None
            if trace.truncated:
                break
    seeds = [r for key in roots for r in trace.compare(key, candidate, hypothetical)]
    trace.collect(list(dict.fromkeys(r.original for r in seeds)), True)
    trace.propagate(seeds)
    return trace.result([key for key in trace.causes if key not in roots], True)
