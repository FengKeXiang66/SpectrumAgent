"""Read-only project projection of the assistant's existing task/result stores."""
from collections import Counter
from datetime import datetime, timezone
import json
import re

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError


def document(raw):
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


def training_name(task):
    return {'classification':'分类训练任务', 'regression':'回归训练任务'}.get(task.get('task_type'), '训练任务')


def timestamp(value):
    if isinstance(value, (float, int)):
        return datetime.fromtimestamp(value, timezone.utc).isoformat()
    return value if isinstance(value, str) else ''


class ProjectResults:
    def __init__(self, state, database):
        self.state, self.database = state, database

    def require(self, project):
        with connect_database(self.database) as db:
            if projects.current(db) != project:
                raise projects.denied()
            projects.require_project(db, project)

    @property
    def dialogue(self):
        return self.state.agent_tools.experiment_dialogue

    def overview(self):
        """Desktop-owned projects expose summaries; details still require selection.

        Bind each project only for this read. Never change the desktop selection
        or use a client-supplied identity to discover another project's results.
        """
        listing = projects.Projects(self.database).list()
        summaries = []
        for project in listing['projects']:
            identifier = project['id']
            try:
                with projects.bind(identifier), projects.activity(self.database, identifier):
                    rows = self.items(identifier)
                    with connect_database(self.database) as db:
                        created = db.execute('SELECT created_at FROM project WHERE id=?', (identifier,)).fetchone()[0]
                        updated = db.execute('SELECT MAX(updated_at) FROM agent_session WHERE project_id=?', (identifier,)).fetchone()[0]
                    summaries.append(dict(**project, model_count=sum(r['status']=='succeeded' and
                        r['kind'] in {'experiment','legacy_model'} for r in rows),
                        active_count=sum(r['status'] in {'queued','running','registered'} for r in rows),
                        attention_count=sum(r['status'] in {'failed','interrupted','unreadable','needs_reconciliation'} for r in rows),
                        updated_at=max([timestamp(created), timestamp(updated)]+[r['created_at'] for r in rows]), error=None))
            except (DataError, OSError, ValueError):
                # A project may be deleted or its archive become unavailable
                # between discovery and reading. Do not fabricate zero counts.
                summaries.append(dict(**project, model_count=None, active_count=None,
                    attention_count=None, updated_at='', error='项目概览暂时无法读取，请进入项目核对'))
        summaries.sort(key=lambda p: (p['updated_at'], p['id']), reverse=True)
        return dict(projects=summaries, current_project_id=listing['current_project_id'])

    def items(self, project):
        self.require(project)
        with connect_database(self.database) as db:
            sessions = {r[0]: {'title': r[1] or '未命名对话', 'archived': bool(r[2])} for r in db.execute(
                'SELECT s.id,s.title,a.session_id FROM agent_session s LEFT JOIN agent_session_archive a ON a.session_id=s.id WHERE s.project_id=?', (project,))}
            tasks = [(r[0], document(r[1])) for r in db.execute(
                'SELECT t.session_id,t.snapshot FROM experiment_task t JOIN agent_session s ON s.id=t.session_id WHERE s.project_id=?', (project,))]
            studies = [r[0] for r in db.execute("SELECT resource_id FROM project_resource WHERE project_id=? AND kind='study'", (project,))]
            regression_owners = dict(db.execute("""SELECT t.id,s.id FROM training_run t
                JOIN agent_session s ON s.id=json_extract(CASE WHEN json_valid(t.model_params)
                    THEN t.model_params END,'$.reviewed_plan.session_id')
                WHERE s.project_id=? AND t.task='regression'""",(project,)))
            operations = db.execute('''SELECT o.operation_id,o.status,o.created_at,i.session_id,i.document_json
                FROM business_operation o JOIN business_operation_intent i USING(operation_id)
                WHERE i.project_id=? ORDER BY o.created_at,o.operation_id''', (project,)).fetchall()
        rows = []

        def add(kind, identifier, category, name, status, created_at='', session=None, **extra):
            owner = sessions.get(session)
            rows.append(dict(key=f'{kind}:{identifier}', id=identifier, kind=kind, category=category,
                name=name, status=status, created_at=timestamp(created_at), session_id=session if owner else None,
                session_title=owner['title'] if owner else '来源对话未知', session_archived=owner['archived'] if owner else False,
                **extra))

        task_by_experiment = {t.get('experiment_id'): (sid, t) for sid, t in tasks if t.get('experiment_id')}
        archived = set()
        # Archive discovery and ownership checks are the same ones used by chat history.
        for folder in self.state.experiments.archive.folders():
            identifier = folder.name
            archived.add(identifier)
            item = {}
            sid, task = task_by_experiment.get(identifier, (None, {}))
            try:
                item = self.state.experiments.archive.item(identifier)
                add('experiment', identifier, 'training', item['name'], item['status'], item['created_at'], sid,
                    phase=item.get('phase'), metrics={k:item[k] for k in ('test_accuracy','test_r2','test_rmse') if item.get(k) is not None})
            except (DataError, OSError, ValueError, KeyError):
                add('experiment', identifier, 'training', '实验归档不可读', 'unreadable', session=sid)
            for state in self.dialogue.inference.service.history_states(identifier):
                add('inference', state['run_id'], 'inference', item.get('goal', '模型推理')+' · '+item.get('name',identifier[:8]),
                    state['status'], state.get('started_at') or '', state['owner_session_id'],
                    parent_id=identifier, phase=state.get('phase'))
        for sid, task in tasks:
            if task.get('experiment_id') in archived:
                continue
            add('experiment_task', task['task_id'], 'training', training_name(task), task['status'], task.get('started_at'), sid,
                phase=task.get('phase'))
        for identifier in studies:
            try:
                folder = self.dialogue.study.folder(identifier)
                state = document((folder/'status.json').read_text('utf-8'))
                add('study', identifier, 'study', '训练集内自动寻优', state.get('status', 'unreadable'),
                    state.get('started_at'), state.get('session_id'), phase=state.get('phase'))
            except (DataError, OSError, ValueError):
                add('study', identifier, 'study', '寻优归档不可读', 'unreadable')
        for identifier, status, created, sid, raw in operations:
            intent = document(raw).get('intent', {})
            operation, parameters = intent.get('operation', {}), intent.get('parameters', {})
            if (operation.get('canonical_id') or '').startswith('spectral.extract.'):
                add('extraction', identifier, 'extraction', parameters.get('name') or '光谱提取', status, created, sid)
        # Keep already-saved image regression results discoverable; no new training path.
        for run in self.state.training_runs.list():
            add('legacy_model', run['id'], 'training', '影像'+('回归' if run['task']=='regression' else '分类')+' · '+run['id'][:8],
                run['status'], run.get('created_at'), regression_owners.get(run['id']), protocol=run.get('training_protocol'))
        return sorted(rows, key=lambda r: (r['created_at'], r['key']), reverse=True)

    def listing(self, project, *, offset=0, limit=20, category=None, status=None, search=''):
        all_rows = self.items(project)
        rows = [r for r in all_rows if (not category or r['category']==category) and
                (not status or r['status']==status) and
                (not search or search.casefold() in (r['name']+' '+r['session_title']+' '+r['id']).casefold())]
        counts = Counter(r['status'] for r in all_rows)
        active = [r for r in all_rows if r['status'] in ('queued', 'running', 'registered')]
        single = {key: active[0][key] for key in ('kind', 'id')} if len(active) == 1 else None
        return dict(single_active=single, active_statuses=dict(Counter(r['status'] for r in active)),
            model_count=sum(r['kind']=='experiment' and r['status']=='succeeded' for r in all_rows),
            project_id=project, items=rows[offset:offset+limit], total=len(rows), offset=offset, limit=limit,
            counts=dict(total=len(all_rows), succeeded=counts['succeeded'],
                active=len(active),
                attention=sum(counts[s] for s in ('failed','interrupted','unreadable','needs_reconciliation'))),
            categories=dict(Counter(r['category'] for r in all_rows)))

    def find(self, project, kind, identifier):
        row = next((r for r in self.items(project) if r['kind']==kind and r['id']==identifier), None)
        # A queued task can acquire an experiment archive while its detail is
        # open. Keep the original task reference readable after list deduplication.
        if row is None and kind == 'experiment_task':
            with connect_database(self.database) as db:
                saved = db.execute('''SELECT t.session_id,s.title,a.session_id FROM experiment_task t
                    JOIN agent_session s ON s.id=t.session_id LEFT JOIN agent_session_archive a ON a.session_id=s.id
                    WHERE t.task_id=? AND s.project_id=?''', (identifier, project)).fetchone()
            if saved:
                task = self.dialogue.tasks.view(saved[0], identifier)
                row = dict(key=f'{kind}:{identifier}', id=identifier, kind=kind, category='training',
                    name=training_name(task), status=task['status'], created_at=timestamp(task.get('started_at')),
                    session_id=saved[0], session_title=saved[1] or '未命名对话', session_archived=bool(saved[2]), phase=task.get('phase'))
        if row is None:
            raise projects.denied()
        return row

    def detail(self, project, kind, identifier):
        row = self.find(project, kind, identifier)
        if row['status'] != 'succeeded':
            return dict(project_id=project, item=row, data=None)
        if kind in ('experiment', 'experiment_task'):
            from .experiments.results import ExperimentResults
            data = (ExperimentResults(self.dialogue).summary(None, experiment_id=identifier) if kind == 'experiment'
                    else ExperimentResults(self.dialogue).summary(row['session_id'], identifier))
        elif kind == 'study':
            data = self.dialogue.study.result(row['session_id'], identifier)
        elif kind == 'inference':
            data = self.dialogue.inference.service.result(row['parent_id'], identifier)
        elif kind == 'legacy_model':
            data = self.state.training_runs.get(identifier)
        else:
            from .tasks import Caller
            with connect_database(self.database) as db:
                saved = db.execute('SELECT document_json FROM business_operation_intent WHERE operation_id=? AND project_id=?',
                                   (identifier, project)).fetchone()
            intent = document(saved[0])['intent']
            # Reuse the immutable original caller for read-only artifact verification.
            caller = Caller.model_validate(intent['caller'])
            if caller.project_id != project or caller.session_id != row['session_id']:
                raise projects.denied()
            from .tasks import ledger
            with connect_database(self.database) as db:
                record = self.state.task_protocol._record(db, caller, identifier)
                data = dict(parameters=intent['parameters'], receipt=ledger.receipt(db, record))
        return dict(project_id=project, item=row, data=data, impact=self._impact(project,row))

    def _impact(self, project, row):
        """Only enrich a requested terminal detail, never discovery or live polling."""
        from .impact import assess_product
        from .impact_display import display, unavailable
        from .provenance import Sources, ref
        import sqlite3
        identifier = row['id']
        kind = row['kind']
        sessions = getattr(self.state,'agent_sessions',None)
        owner = getattr(sessions,'active_session',None)
        epoch = getattr(sessions,'annotation_epoch',None)
        if owner != row.get('session_id') or row.get('session_archived'):
            owner = None
        try:
            with connect_database(self.database) as db:
                db.execute('BEGIN')
                book = Sources(db,project,owner=owner)
                if kind == 'experiment_task':
                    task = db.execute("""SELECT snapshot FROM experiment_task WHERE task_id=?
                        AND session_id=? AND status='succeeded'""",(identifier,row['session_id'])).fetchone()
                    identifier = document(task[0]).get('experiment_id') if task else None
                    if not identifier or not projects.owned(db,'experiment',identifier):
                        return unavailable()
                    kind = 'experiment'
                domain = {'legacy_model':'training','experiment':'experiment','study':'study',
                          'inference':'experiment_result','extraction':'csv_table'}.get(kind)
                if not domain or (kind in ('study','inference') and not owner):
                    return unavailable()
                key = ref(domain,identifier)
                if book.identity(key).coverage == 'unknown':
                    return unavailable()
                result = display(book,assess_product(book,key))
                if owner:
                    sessions.require_active(owner,epoch)
                return result
        except (DataError,ValueError,TypeError,KeyError,sqlite3.OperationalError):
            return unavailable()

    def image_errors(self, project, identifier, role):
        from .experiments.results import ExperimentResults
        self.find(project, 'experiment', identifier)
        return ExperimentResults(self.dialogue).image_errors(None, identifier, role)

    def plot(self, project, kind, identifier, name):
        row = self.find(project, kind, identifier)
        if kind == 'experiment':
            from .experiments.results import ExperimentResults
            return ExperimentResults(self.dialogue).plot(None, None, name, experiment_id=identifier)
        if kind == 'inference':
            match = re.fullmatch(r'(input|prediction)-([0-9]{1,6})\.png', name)
            if match:
                return self.dialogue.inference.service.plot(row['parent_id'], identifier, int(match[2]), match[1])
        raise DataError('PROJECT_RESULT_PLOT', '当前记录没有此图像')
