"""Recheck mutable resource references on the model copy, including old pages."""
import json
from functools import lru_cache

from backend.database import connect_database
from spectrumagent import projects
from .model_views import uid, decode
from .llm import _json


def scoped_messages(machine, messages):
    """Read only ownership metadata. Dispatch still validates each original argument."""
    from .scope import ScopedToolRegistry
    tools = machine.tools
    if not isinstance(tools, ScopedToolRegistry):
        return messages
    sid = machine.session_id
    owner = getattr(tools, 'training_target', None) or sid
    with connect_database(machine.store.database) as db:
        project = projects.current(db)

        @lru_cache(maxsize=512)
        def allowed(key, identifier):
            if key.endswith('table_id') or key in ('table_ids', 'source_ref'):
                return not tools.work and db.execute(
                    'SELECT 1 FROM spectral_table WHERE project_id=? AND id=?', (project, identifier)).fetchone()
            if key in ('study_id', 'adopted_study_id'):
                return not tools.work and db.execute(
                    'SELECT 1 FROM study_task WHERE session_id=? AND study_id=?', (owner, identifier)).fetchone()
            if key == 'profile_id':
                return not tools.work and db.execute(
                    'SELECT 1 FROM data_profile_run WHERE project_id=? AND session_id=? AND profile_id=? '
                    "AND source_kind='active_draft'", (project, owner, identifier)).fetchone()
            if key == 'experiment_task_id':
                return not tools.work and db.execute(
                    'SELECT 1 FROM experiment_task WHERE session_id=? AND task_id=?', (owner, identifier)).fetchone()
            if key.endswith('experiment_id') or key in ('first', 'second', 'archive_id', 'focused',
                                                      'session_training', 'last_queried'):
                return not tools.work and db.execute(
                    "SELECT 1 FROM project_resource WHERE project_id=? AND kind='experiment' AND resource_id=?",
                    (project, identifier)).fetchone()
            if key in ('job_id', 'last_training_job_id'):
                return db.execute('SELECT 1 FROM training_job WHERE id=? AND owner=?', (identifier, sid)).fetchone()
            if key in ('submission_ref', 'last_preprocess_submission_ref'):
                return db.execute('SELECT 1 FROM business_operation WHERE submission_ref=? AND owner_session_id=?',
                                  (identifier, sid)).fetchone()
            if key in ('training_run_id', 'last_modeling_run_id'):
                return projects.owned(db, 'training', identifier)
            if key == 'inference_run_id':
                return projects.owned(db, 'inference', identifier)
            if key.endswith('run_id'):
                return (projects.owned(db, 'training', identifier) or projects.owned(db, 'preprocess', identifier)
                        or not tools.work and db.execute(
                            'SELECT 1 FROM experiment_inference_task WHERE session_id=? AND run_id=?',
                            (owner, identifier)).fetchone())
            if key == 'dataset_version_id':
                return tools.work and tools.binding.get('dataset_version_ref') == identifier
            if key.endswith('model_id') or key == 'model_artifact_id':
                if db.execute("SELECT 1 FROM project_resource WHERE project_id=? AND kind='experiment' AND resource_id=?",
                              (project, identifier)).fetchone():
                    return not tools.work
                return projects.owned(db, 'model', identifier)
            if key == 'project_id':
                return identifier == project
            if key.endswith(('cube_id', 'dataset_id')) or key == 'catalog_cube':
                if tools.work:
                    return db.execute('SELECT 1 FROM agent_session_member WHERE session_id=? AND cube_id=?',
                                      (sid, identifier)).fetchone()
                return projects.owned(db, 'cube', identifier)
            if key.endswith('recipe_id') or key.startswith('recipe_') and key.endswith('_id') and key[7:-3].isdigit():
                return projects.owned(db, 'recipe', identifier)
            if key.endswith('recipe_version_id'):
                return projects.owned(db, 'recipe_version', identifier)
            if key.endswith('annotation_version_id'):
                return projects.owned(db, 'annotation', identifier)
            if key == 'draft_id':
                return db.execute('SELECT 1 FROM recipe_draft WHERE owner_session_id=? AND draft_id=?',
                                  (sid, identifier)).fetchone()
            # Other handles originate only in scoped handlers or validated transient
            # caches. They are not grants and cannot reconstruct a confirmation.
            return True

        def visit(value, key='', *, row=False):
            if isinstance(value, dict):
                out = {}
                for field, item in value.items():
                    role = field
                    if (field.startswith(('dataset_', 'match_')) and field.endswith('_id') and field.split('_')[1].isdigit()) or (
                            field == 'id' and key in ('dataset_catalog', 'items') and
                            isinstance(value.get('ref'), str) and value['ref'].startswith('D')):
                        role = 'catalog_cube'
                    if uid(item) and not allowed(role, item):
                        if row:
                            return None
                        continue
                    out[field] = visit(item, role)
                return out
            if isinstance(value, list):
                return [entry for i in value if (not uid(i) or allowed(key, i))
                        and (entry := visit(i, key, row=True)) is not None]
            if isinstance(value, str) and key.endswith('_json'):
                nested = decode(value)
                return _json(visit(nested)) if isinstance(nested, (list, dict)) else None
            return value

        result = []
        for msg in messages:
            text = msg.get('content')
            if msg['role'] in ('system', 'tool') and isinstance(text, str) and text.startswith('{'):
                try:
                    payload = json.loads(text)
                except (ValueError, RecursionError):
                    pass  # Built-in prose and custom user instructions are not tool JSON.
                else:
                    msg = dict(msg, content=_json(visit(payload)))
            result.append(msg)
        return result

