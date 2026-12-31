"""Reviewed inference drafts; model parsing cannot submit numerical work."""
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
from threading import RLock
from uuid import uuid4

from pydantic import ValidationError

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.agent.workflow_rules import review_issue
from spectrumagent.data import DataError
from spectrumagent.data.error_catalog import REASON_DIAGNOSTICS
from .admission import Submission
from .confirmation import UNBOUND, command as confirmation_command, matches
from .classifiers import SCORE_NOTES
from .conversation import PATHS, merge
from .inference import InferenceConfig, InferenceService, region_pixel_inference_note, supports_envi_staining, adjustable_window, envi_window_size
from .inference_presentation import change_list, display_groups
from .exclusions import read_exclusions
from .schema import EVALUATION_UNITS
from .service import read_json
from .session_state import inference_receipt

from .language import source_aliases
QUERY = re.compile(r'(?:请)?(?:查询|查看|打开|展示)?(?:本次|上次|最近)?推理(?:结果|进度)[。！!\s]*')
CONFIRM = confirmation_command(r'(?:确认(?:并)?(?:执行|开始)?(?:推理|预测)|开始推理|确认执行)')
CANCEL = re.compile(r'(?:取消|退出|停止)(?:本次|当前)?推理[。！!\s]*')
UUID = re.compile(r'\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b')
PROBE_ACTIONS = {'采用前景建议','关闭前景筛选'}
INLINE_PREFIX = '应用推理参数 '
READ_ONLY = '该方案已执行或已关闭，如需修改请新建推理方案。'


def prediction_note(model):
    if not model:
        return '选定模型后核对输入要求。'
    return model['goal'] + '。复用已拟合模型。' + SCORE_NOTES[model['score_definition']]


def provided(value):
    """Nullable tool fields mean unspecified; saturation=null explicitly disables it."""
    if isinstance(value,dict):
        return {key:provided(item) for key,item in value.items() if item is not None or key=='saturation'}
    if isinstance(value,list):
        return [provided(item) for item in value]
    return value


@dataclass(frozen=True)
class InferenceApproval:
    submission: Submission
    dialogue: 'InferenceDialogue'
    snapshot: tuple
    turn: str
    confirmation: object
    revision: int | None
    review_token: str | None

    def check(self, db):
        submission = self.submission
        owner = submission.owner
        submission.check_session(db)
        submission.check_step(db)
        target, row, tables = self.snapshot
        if (not row or not row['review']
                or row['reviewed_revision'] != row['revision'] or not row['review_turn']
                or self.revision is not None and self.revision != row['revision']
                or self.review_token is not None and self.review_token != row['review_turn']
                or review_issue(('inference', row['revision'], row['review_turn']), target,
                    active=row['active'], consumed=bool(row['run_id']),
                    independent=self.turn and self.turn != row['review_turn'])
                or self.confirmation is UNBOUND and submission.request is not None
                or not matches(db, self.dialogue.base, owner, self.confirmation, target)
                or self.dialogue.review_snapshot(db, owner) != self.snapshot):
            raise DataError('INFERENCE_CONFIRMATION_REQUIRED', '当前推理方案没有等待确认或已变更，请重新审阅。')
        projects.require(db, 'experiment', row['document'].get('model_id'))
        from spectrumagent.agent.object_catalog import check_bound_inputs
        reviewed_sha = json.loads(row['review']).get('model_sha256')
        bound_sha = check_bound_inputs(db, owner, row, getattr(self.dialogue,'registry',None), reviewed_sha)
        if bound_sha and bound_sha!=reviewed_sha:
            raise DataError('INFERENCE_SOURCE_CHANGED','缺少引用模型的审阅指纹。')
        if any(not table or table[0] != submission.project for table in tables):
            raise projects.denied()
        return row

    @property
    def request_id(self):
        request = self.submission.request
        return request.control.request_id if request and request.control else None

    def receipt(self, db):
        self.submission.check_session(db)
        return inference_receipt(db, self.submission.owner, request=self.request_id, turn=self.turn,
                                 revision=self.revision, token=self.review_token)

    def consume(self, db, config, reviewed, state):
        row = self.check(db)
        run_id = state['run_id']
        if (config.model_id != row['document']['model_id']
                or reviewed != json.loads(row['review'])
                or reviewed.get('config_sha256') != sha256(config.model_dump_json().encode()).hexdigest()):
            raise DataError('INFERENCE_SOURCE_CHANGED', '推理配置或输入已变化，请重新审阅。')
        owner = self.submission.owner
        from spectrumagent.review_sources import model_current
        if model_current(db,owner,config.model_id,reviewed.get('model_sha256')) is False:
            raise DataError('INFERENCE_SOURCE_CHANGED','模型与原审阅凭据不一致，请核对所选模型并重新审阅')
        self.dialogue.base.clear_confirmation(db, owner, 'inference')
        db.execute('UPDATE inference_draft SET run_id=?,active=0 WHERE session_id=?', (run_id, owner))
        self.dialogue.base.set_focus(db, owner, 'inference', config.model_id, run_id)
        from spectrumagent.execution_owner import EXECUTOR
        db.execute("""INSERT INTO experiment_inference_task
            (run_id,session_id,model_id,status,project_id,revision,review_turn,request_id,confirm_turn,started_at,state_json,executor)
            VALUES(?,?,?,'queued',?,?,?,?,?,?,?,?)""",
            (run_id, owner, config.model_id, self.submission.project, row['revision'], row['review_turn'],
             self.request_id, self.turn, state['started_at'], json.dumps(state), EXECUTOR))
        return row['revision'], row['review_turn']


def _raise_if_held_probe(error):
    from . import csv_usage, source_use
    if error.code == 'DATA_PROFILE_INPUT_INVALID' or error.payload.detail in (csv_usage.HELD, source_use.RESERVED):
        reason = 'probe_blocked_on_holdout'
        raise DataError('INFERENCE_PROBE_REQUIRED', REASON_DIAGNOSTICS[reason].reason, reason_code=reason) from None


class InferenceDialogue:
    def __init__(self, experiments):
        self.base, self.database = experiments, experiments.database
        self.service = InferenceService(experiments.service)
        self.lock = RLock()
        with connect_database(self.database) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS inference_draft (
                session_id TEXT PRIMARY KEY REFERENCES agent_session(id), revision INTEGER NOT NULL DEFAULT 0,
                document_json TEXT NOT NULL DEFAULT '{}', sources_json TEXT NOT NULL DEFAULT '{}',
                active INTEGER NOT NULL DEFAULT 1, reviewed_revision INTEGER, review_turn TEXT,
                review_json TEXT, run_id TEXT, previous_document_json TEXT)''')
            if 'reference_stamp' not in {row[1] for row in db.execute('PRAGMA table_info(inference_draft)')}:
                db.execute('ALTER TABLE inference_draft ADD COLUMN reference_stamp TEXT')
            if 'previous_document_json' not in {row[1] for row in db.execute('PRAGMA table_info(inference_draft)')}:
                db.execute('ALTER TABLE inference_draft ADD COLUMN previous_document_json TEXT')
            db.execute('''CREATE TABLE IF NOT EXISTS inference_foreground_probe (
                session_id TEXT PRIMARY KEY REFERENCES agent_session(id), revision INTEGER NOT NULL, payload TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS inference_restart_request (
                session_id TEXT PRIMARY KEY REFERENCES agent_session(id), revision INTEGER NOT NULL,
                token TEXT NOT NULL, content TEXT NOT NULL)''')

    def read(self, owner, db=None):
        if db is None:
            with connect_database(self.database) as connection:
                return self.read(owner, connection)
        row = db.execute('SELECT revision,document_json,sources_json,active,reviewed_revision,review_turn,review_json,run_id,previous_document_json '
                         'FROM inference_draft WHERE session_id=?', (owner,)).fetchone()
        if not row:
            return None
        return dict(zip(('revision','document','sources','active','reviewed_revision','review_turn','review','run_id','previous_document_json'),
                        (row[0],json.loads(row[1]),json.loads(row[2]),*row[3:])))

    def review_snapshot(self, db, owner):
        target = self.base.confirmation(owner, 'inference', db)
        row = self.read(owner, db)
        spec = row['document'].get('input') if row and target else None
        tables = tuple(db.execute('SELECT project_id,document FROM spectral_table WHERE id=?',
                                  (identifier,)).fetchone()
                       for identifier in (spec or {}).get('table_ids') or ())
        return target, row, tables

    def capture(self, owner, content, *, expected=None):
        with self.lock:
            return self._capture(owner, content, expected=expected)

    def projected_input(self, owner, content, row, *, online=True):
        """Compute the input revision without creating a draft or invalidating review."""
        paths, model_id = self._input_references(owner, content, online=online)
        current = row or {'revision': 0, 'document': {}, 'sources': {}}
        sources = source_aliases(current['sources'], paths, 'I')
        document = dict(current['document'])
        if model_id:
            document.pop('csv_choices', None)
            document['model_id'] = model_id
        changed = document != current['document'] or sources != current['sources']
        return dict(sources=sources, document=document, revision=current['revision'] + int(changed))

    def _capture(self, owner, content, *, expected=None):
        with connect_database(self.database) as db:
            db.execute('INSERT OR IGNORE INTO inference_draft(session_id) VALUES (?)', (owner,))
        row = self.read(owner)
        if row['run_id'] or not row['active']:
            raise DataError('INFERENCE_DRAFT_READ_ONLY', READ_ONLY)
        projected = self.projected_input(owner, content, row, online=expected is not None)
        if expected is not None and projected != expected:
            raise DataError('INFERENCE_DRAFT_CONFLICT', '推理输入已变化，请重新核对方案。')
        if projected['revision'] == row['revision']:
            return self.redact(owner, content)
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            self._require_current(db, owner, row)
            self._inherit_reference(db, owner, row, projected['document'], projected['sources'])
            db.execute("""UPDATE inference_draft SET sources_json=?,document_json=?,revision=revision+1,
                        previous_document_json=document_json,reviewed_revision=NULL,review_turn=NULL,review_json=NULL
                        WHERE session_id=?""",
                       (json.dumps(projected['sources'],ensure_ascii=False),json.dumps(projected['document'],ensure_ascii=False),owner))
            self.base.clear_confirmation(db, owner, 'inference')
        return self.redact(owner, content)

    def archived_model(self, owner, identifier):
        """Check both project ownership and actual archive identity, including legacy projects."""
        if not identifier or not UUID.fullmatch(identifier):
            return False
        with connect_database(self.database) as db:
            projects.require(db, 'session', owner)
            if not projects.owned(db, 'experiment', identifier):
                return False
        try:
            return self.base.service.archive.item(identifier).get('model_id') == identifier
        except (DataError, OSError, ValueError, KeyError):
            return False

    def _input_references(self, owner, content, *, online=False):
        paths = list(dict.fromkeys(match['quoted'] or match['bare'] for match in PATHS.finditer(content)))
        # Explicit model UUIDs are extracted after paths have been removed.
        ids = UUID.findall(PATHS.sub('输入源', content))
        model_id = ids[0] if len(set(ids)) == 1 else None
        if online:
            # A table ID, session ID or file name is not a model selection.
            # The planner resolves relative references from scoped receipts.
            return paths, model_id if self.archived_model(owner, model_id) else None
        if not model_id and re.search(r'上次|刚才|最近|已选|当前模型|这个模型', content):
            model_id = self.base.selected(owner) if re.search(r'刚才|已选|当前模型|这个模型',content) else None
            candidates = self.base.service.archive.list(limit=50)['items']
            model_id = model_id or next((r['model_id'] for r in candidates if r.get('model_id')), None)
        return paths, model_id

    def request_restart(self, owner, content, *, online=False, expected=None, proposed_model=None):
        """Keep a new request separate from the submitted draft until chosen."""
        paths, model_id = self._input_references(owner, content, online=online)
        if online and not model_id and proposed_model:
            if not self.archived_model(owner, proposed_model):
                raise DataError('TOOL_ARGS_INVALID', '请先核对本项目归档模型编号。')
            model_id = proposed_model
        if online and not paths and not model_id:
            return False
        pending = json.dumps({'text': content, 'paths': paths, 'model_id': model_id}, ensure_ascii=False)
        with self.lock, connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            projects.require(db, 'session', owner)
            row = self.read(owner, db)
            if (not row or row['active'] and not row['run_id']
                    or expected is not None and row != expected):
                raise DataError('INFERENCE_DRAFT_CONFLICT', '推理草稿已更新，请重新打开当前方案')
            db.execute('INSERT OR REPLACE INTO inference_restart_request VALUES (?,?,?,?)',
                       (owner, row['revision'], str(uuid4()), pending))
        return True

    def restart(self, owner, revision=None, token=None, *, require_current_token=False):
        """Create a new draft; never edit or remove the previous run's files."""
        if self.service.has_active(owner):
            raise DataError('INFERENCE_RUNNING', '原推理任务尚未结束，请等待完成或在任务卡请求取消。')
        with self.lock, connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            projects.require(db, 'session', owner)
            row = self.read(owner)
            if (not row or row['active'] and not row['run_id']
                    or revision is not None and revision != row['revision']):
                raise DataError('INFERENCE_DRAFT_CONFLICT', '推理草稿已更新，请重新打开当前方案')
            pending = db.execute('SELECT revision,token,content FROM inference_restart_request WHERE session_id=?', (owner,)).fetchone()
            if ((token or require_current_token and pending and pending[0] == row['revision'])
                    and (not pending or pending[:2] != (row['revision'], token))):
                raise DataError('INFERENCE_DRAFT_CONFLICT', '新建请求已更新，请使用最新方案卡')
            content = pending[2] if pending and pending[0] == row['revision'] else None
            # Old persisted requests are plain text. Text confirmations can
            # still resume them through the existing interpretation loop.
            was_pending = bool(content)
            if content:
                try:
                    saved = json.loads(content)
                except ValueError:
                    saved = None
                if not isinstance(saved, dict) or set(saved) != {'text', 'paths', 'model_id'}:
                    saved = {'text': content, 'paths': [], 'model_id': None}
                content = saved['text']
                model_id = saved['model_id'] if require_current_token else None
                document = {'model_id': model_id or row['document'].get('model_id')}
                sources = {f'I{i}': path for i, path in enumerate(saved['paths'], 1)} if require_current_token else {}
            else:
                document = deepcopy(row['document'])
                sources = row['sources']
            if was_pending:
                db.execute('UPDATE inference_draft SET reference_stamp=NULL WHERE session_id=?',(owner,))
            else:
                self._inherit_reference(db,owner,row,document,sources)
            db.execute('UPDATE inference_draft SET document_json=?,sources_json=?,revision=revision+1,active=1,'
                       'run_id=NULL,reviewed_revision=NULL,review_turn=NULL,review_json=NULL,previous_document_json=NULL WHERE session_id=?',
                       (json.dumps(document,ensure_ascii=False),json.dumps(sources,ensure_ascii=False),owner))
            db.execute('DELETE FROM inference_restart_request WHERE session_id=?', (owner,))
            db.execute('DELETE FROM inference_foreground_probe WHERE session_id=?', (owner,))
            self.base.clear_confirmation(db, owner, 'inference')
            return was_pending if require_current_token else content

    def redact(self, owner, text, *, sources=None):
        if sources is None:
            sources = (self.read(owner) or {}).get('sources',{})
        for ref, path in sorted(sources.items(),key=lambda p:-len(p[1])):
            text = text.replace(json.dumps(path,ensure_ascii=False)[1:-1],ref).replace(path,ref)
        return PATHS.sub('本地输入源',text)

    def inspect(self, owner, ref):
        row = self.read(owner)
        sources = (row or {}).get('sources', {})
        if UUID.fullmatch(ref):
            from spectrumagent.csv_store.store import CsvStore
            from .csv_inference import guard_tables
            guard_tables(self.base.service.paths, [ref])
            data = CsvStore(self.base.service.paths).read(ref, cache=False)
            result = dict(source_ref=ref, csv_files=1, csv_rows=len(data.X), csv_has_metadata=True,
                          csv_columns_json=json.dumps([self.redact(owner,column) for column in data.metadata.csv.feature_columns], ensure_ascii=False))
            if row is not None:
                result['draft_revision'] = row['revision']
            return result
        path = Path(sources.get(ref, ''))
        try:
            result = self._inspect_source(owner, ref, path)
            if row is not None:
                result['draft_revision'] = row['revision']
            return result
        except (OSError, ValueError, KeyError) as error:
            raise DataError('INFERENCE_INPUT_INVALID', '输入源引用不存在或不可读',
                            available_refs='、'.join(key for key in sources if key != ref),
                            reason_code='inference_source_ref_invalid') from error

    def _inspect_source(self, owner, ref, path):
        if not path.is_absolute() or not path.exists():
            raise ValueError('unavailable source')
        from .mat_io import archive_files, inspect_archive

        from spectrumagent.data.readers.header import DATA_EXTENSIONS, find_header
        archives = archive_files(path)
        if path.is_dir():
            headers = sorted(path.rglob('*.hdr'))
        elif path.suffix.lower() == '.hdr':
            headers = [path]
        elif path.suffix.lower() in DATA_EXTENSIONS:
            found_hdr = find_header(path)
            headers = [found_hdr] if found_hdr else []
        else:
            headers = []
        result = {'source_ref':ref, 'npz_files':sum(file.suffix.lower()=='.npz' for file in archives),
                  'mat_files':sum(file.suffix.lower()=='.mat' for file in archives),'envi_files':len(headers)}
        csvs = sorted(path.rglob('*.csv')) if path.is_dir() else ([path] if path.suffix.lower()=='.csv' else [])
        if csvs:
            from .csv_inference import describe, guard_tables
            guard_tables(self.base.service.paths, files=csvs)
            info = describe(csvs[0])
            columns = info.pop('csv_columns')
            result.update(csv_files=len(csvs), csv_columns_json=json.dumps(
                [self.redact(owner,column) for column in columns], ensure_ascii=False), **info)
        if archives:
            data = inspect_archive(archives[0])
            result['archive_format'] = data['format']
            for i, item in enumerate(data['fields'][:12], 1):
                result[f'field_{i}_name'] = self.redact(owner, item['name'])
                result[f'field_{i}_shape'] = ' × '.join(map(str,item['shape']))
                for field in ('dtype', 'supported', 'is_3d_cube', 'note'):
                    result[f'field_{i}_{field}'] = item[field]
        if headers:
            from spectrumagent.data.readers import open_envi
            from spectrumagent.data.readers.header import key_name
            from .inputs import WAVELENGTH_UNITS

            result['envi_metadata_available'] = False
            from .managed import guard_images
            guard_images(self.base.service.paths, *headers, path)
            for header in headers:
                try:
                    dataset = open_envi(header)
                except (DataError, OSError, ValueError):
                    continue
                unit = next((value for key, value in dataset.metadata.items()
                             if key_name(key) == 'wavelengthunits'), None)
                result.update(envi_metadata_available=True, envi_bands=dataset.shape[2],
                              envi_has_wavelength_units=unit is not None)
                if dataset.wavelengths:
                    result.update(envi_wavelength_min=min(dataset.wavelengths),
                                  envi_wavelength_max=max(dataset.wavelengths))
                if isinstance(unit, str):
                    for canonical, aliases in WAVELENGTH_UNITS.items():
                        if unit.strip().lower() in aliases:
                            result['envi_wavelength_unit'] = canonical
                            break
                break
        return result

    def preset(self, model):
        for state in self.service.history(model):
            if state['status'] == 'succeeded' and not state.get('error') and state['kind'] == 'envi':
                try:
                    data = read_json(self.service.artifact(model,state['run_id'],'config.json'))['input']
                    return state['run_id'], {key:data[key] for key in
                                             ('wavelength_unit','mapping_window_nm','nearest_tolerance_nm','quality','foreground')
                                             if key in data}
                except (DataError, OSError, ValueError, KeyError, TypeError):
                    continue
        return None, {}

    def config(self, owner, *, for_probe=False, document=None, row=None, preset=None, model=None):
        if row is None:
            row = self.read(owner)
        doc = provided(deepcopy(row['document'] if document is None else document))
        doc.pop('csv_choices', None)
        spec = doc.get('input',{})
        refs = spec.pop('path_refs' if spec.get('kind')=='csv' else 'source_refs',[])
        if refs or spec.get('kind')!='csv':
            spec['paths'] = [row['sources'][ref] for ref in refs]
        doc['input'] = spec
        if doc.get('model_id') and spec.get('kind') == 'csv' and spec.get('table_ids'):
            model = model or self.base.service.archive.model_metadata(doc['model_id'])
            if model['input_stage'] == 'neighborhood_mean':
                spec.setdefault('input_stage', 'neighborhood_mean')
                spec.setdefault('neighborhood', model['neighborhood'])
        if doc.get('model_id') and spec.get('kind') in ('npz', 'envi'):
            model = model or self.base.service.archive.model_metadata(doc['model_id'])
            if spec.get('kind') == 'npz':
                spec.setdefault('neighborhood',model['neighborhood'])
                spec.setdefault('evaluation_unit',model['evaluation_unit'])
            elif spec.get('kind') == 'envi':
                train = self.base.service.get(doc['model_id'])['config']['train']
                source = spec.pop('exclusions_ref',None)
                if source:
                    rules = read_exclusions(row['sources'][source]).model_dump()
                    supplied = spec.get('exclusions',{})
                    spec['exclusions'] = {
                        'prefixes':rules['prefixes']+supplied.get('prefixes',[]),
                        'name_fragments':rules['name_fragments']+supplied.get('name_fragments',[]),
                        'codes':{**rules['codes'],**supplied.get('codes',{})},
                    }
                _, previous = preset if preset is not None else self.preset(doc['model_id'])
                defaults = ({key:train[key] for key in ('wavelength_unit','mapping_window_nm','nearest_tolerance_nm','quality')}
                            if train['kind']=='roi_images' else {})
                if spatial := model.get('spatial'):
                    axis = spatial['axis_nm']
                    defaults = dict(quality=spatial['quality'], wavelength_unit=train['spectrum']['wavelength_unit'],
                                    mapping_window_nm=min(b-a for a,b in zip(axis,axis[1:])),
                                    nearest_tolerance_nm=0., foreground={'mode':'none'})
                defaults.update(previous)
                spec = merge(defaults,spec)
                if spec.get('foreground',{}).get('mode')=='none':
                    spec['foreground'] = {'mode':'none'}
                if for_probe:
                    spec['foreground'] = {'mode':'none'}
                doc['input'] = spec
        return InferenceConfig.model_validate(doc)

    @staticmethod
    def _shown_config(config, document):
        shown = config.model_dump(mode='json')
        shown['input'].pop('paths',None)
        raw = document.get('input', {})
        shown['input']['source_refs'] = raw.get('path_refs' if config.input.kind=='csv' else 'source_refs',[])
        if 'exclusions_ref' in raw:
            shown['input']['exclusions_ref'] = raw['exclusions_ref']
        return shown

    def prepare_reserved(self, owner, model_id, *, check=None, revision=None):
        """Bind only the archived, project-owned original images. Never load their annotations."""
        from .workspace_evidence import pin, registry_version
        from spectrumagent.data.readers import open_envi

        before = self.read(owner)
        if revision is not None and (before or {}).get('revision', 0) != revision:
            raise DataError('INFERENCE_DRAFT_CONFLICT', '推理草稿已变化，请重新核对。')
        if self.service.has_active(owner) or (before and before['active'] and not before['run_id']
                                             and before['document'].get('input')):
            raise DataError('INFERENCE_DRAFT_CONFLICT', '请先完成或取消当前推理方案，再使用仅推理图片。')
        if not self.archived_model(owner, model_id):
            raise DataError('INFERENCE_INPUT_INVALID', '请指定本项目已归档的模型。',
                            reason_code='inference_archived_model_required')
        config = self.base.service.get(model_id)['config']
        reserved = (config.get('workspace_evidence') or {}).get('inference_reserve', [])
        if not reserved:
            raise DataError('INFERENCE_INPUT_INVALID', '此模型没有预留仅推理整图。',
                            reason_code='inference_model_no_reserved_images')
        paths, stamps = [], {}
        def verify(db, item):
            projects.require(db, 'cube', item['cube_id'])
            if registry_version(db, item['cube_id']) != item['registry_version']:
                raise DataError('INFERENCE_SOURCE_CHANGED', '仅推理图片的登记信息已变化，请重新核对。')
        with connect_database(self.database) as db:
            for item in reserved:
                if check:
                    check()
                verify(db, item)
                dataset, _ = self.registry.readable(item['cube_id'], raw=True, db=db)
                header, data = Path(dataset.header_path), Path(dataset.data_path)
                if not header.is_file() or Path(open_envi(header, raw=True).data_path).resolve() != data.resolve():
                    raise DataError('INFERENCE_SOURCE_CHANGED', '推理原图配对与登记记录不一致。')
                for path, field in ((header, 'header_hash'), (data, 'source_hash')):
                    stamps[path], digest = pin(path, check)
                    if digest != item[field]:
                        raise DataError('INFERENCE_SOURCE_CHANGED', '仅推理原图与建稿时不同，未替换推理输入。')
                paths.append(str(header))
        sources = source_aliases({}, paths, 'I')
        if len(sources) != len(reserved):
            raise DataError('INFERENCE_INPUT_INVALID', '推理清单中存在重复图片。', reason_code='inference_duplicate_images')
        document = dict(model_id=model_id, input=dict(kind='envi', source_refs=list(sources)))
        with self.lock, connect_database(self.database) as db:
            from .inputs import file_snapshot
            db.execute('BEGIN IMMEDIATE')
            for item in reserved:
                verify(db, item)
            if any(file_snapshot(path) != stamp for path, stamp in stamps.items()):
                raise DataError('INFERENCE_SOURCE_CHANGED', '核对期间仅推理图片已变化。')
            self.replace_document(db, owner, before, document, sources=sources)
        return len(sources)

    def prepare_holdout(self, owner, model_id, args=None, *, check=None, revision=None, new_plan=False):
        """Bind the archived model's verified original ENVI images for spatial model_holdout inference."""
        from .inference import matching_train_member
        from .workspace_evidence import pin, registry_version
        from spectrumagent.data.readers import open_envi

        before = self.read(owner)
        if revision is not None and (before or {}).get('revision', 0) != revision:
            raise DataError('INFERENCE_DRAFT_CONFLICT', '推理草稿已变化，请重新核对。',
                            latest_revision=(before or {}).get('revision', 0),
                            reason_code='inference_revision_changed')
        if self.service.has_active(owner):
            raise DataError('EXPERIMENT_BUSY', '推理正在运行，不能修改其方案')
        if before and (before['run_id'] or not before['active']) and not (new_plan or args and args.reset):
            raise DataError('INFERENCE_DRAFT_READ_ONLY', READ_ONLY)
        if not self.archived_model(owner, model_id):
            raise DataError('INFERENCE_INPUT_INVALID', '请指定本项目已归档的模型。',
                            reason_code='inference_archived_model_required')
        record = self.base.service.get(model_id)
        config = record['config']
        train = config.get('train') or {}
        members = train.get('members') if train.get('kind') == 'roi_images' else []
        saved = config.get('workspace_evidence') or {}
        by_ref = {r['roi_ref']: r for r in saved.get('selection', [])}
        train_refs = saved.get('sides', {}).get('train', [])
        if len(train_refs) == len(members):
            paired = [(by_ref.get(ref), member) for ref, member in zip(train_refs, members)]
        else:
            paired = [(None, member) for member in members]
        holdout = [(item, member) for item, member in paired
                   if isinstance(member, dict) and (member.get('region_split') or {}).get('spatial')]
        if not holdout:
            raise DataError('INFERENCE_INPUT_INVALID', '此模型未记录图内空间分界线留出区，无法使用 model_holdout 自动绑定原图。',
                            reason_code='inference_model_no_holdout')
        try:
            sources_json = read_json(self.base.service.artifact(model_id, 'sources.json', check=check))
        except (DataError, OSError, ValueError) as exc:
            raise DataError('INFERENCE_SOURCE_CHANGED', '无法读取训练原图摘要，无法继承模型留出区域。') from exc
        paths, stamps, checked_cubes = [], {}, []

        def verify_cube(db, cube_id, reg_version):
            projects.require(db, 'cube', cube_id)
            if reg_version and registry_version(db, cube_id) != reg_version:
                raise DataError('INFERENCE_SOURCE_CHANGED', '留出区域原图的登记信息已变化，请重新核对。')

        with connect_database(self.database) as db:
            for item, member in holdout:
                if check:
                    check()
                if item and item.get('cube_id') and getattr(self, 'registry', None) is not None:
                    verify_cube(db, item['cube_id'], item.get('registry_version'))
                    checked_cubes.append((item['cube_id'], item.get('registry_version')))
                    dataset, _ = self.registry.readable(item['cube_id'], raw=True, db=db)
                    header, data = Path(dataset.header_path), Path(dataset.data_path)
                    if not header.is_file() or Path(open_envi(header, raw=True).data_path).resolve() != data.resolve():
                        raise DataError('INFERENCE_SOURCE_CHANGED', '留出区域原图配对与登记记录不一致。')
                else:
                    header = Path(member['header_path'])
                    if not header.is_file():
                        raise DataError('INFERENCE_SOURCE_CHANGED', '模型归档记录的训练原图文件不存在或不可读。')
                    opened = open_envi(header, raw=True)
                    data = Path(member.get('data_path') or opened.data_path)
                    if Path(opened.data_path).resolve() != data.resolve():
                        raise DataError('INFERENCE_SOURCE_CHANGED', '留出区域原图配对与模型归档记录不一致。')
                observed = {}
                for path, field in ((header, 'header_hash'), (data, 'source_hash')):
                    stamps[path], digest = pin(path, check)
                    if item and item.get(field) and digest != item[field]:
                        raise DataError('INFERENCE_SOURCE_CHANGED', '留出区域原图与模型训练时不同，未替换推理输入。')
                    observed[str(path.resolve())] = {'sha256': digest}
                if matching_train_member(header, data, record, sources_json, check=check, manifest=observed) is not member:
                    raise DataError('INFERENCE_SOURCE_CHANGED', '无法唯一核验留出区域原图与训练时的文件配对。')
                hdr_str = str(header)
                if hdr_str not in paths:
                    paths.append(hdr_str)
        sources = source_aliases({}, paths, 'I')
        input_doc = dict(kind='envi', source_refs=list(sources), region={'mode': 'model_holdout'})
        advice = None
        if args is not None:
            patch = provided(args.model_dump(mode='json', exclude_unset=True))
            advice = patch.pop('advice', None)
            extra = dict(patch.get('input') or {})
            for key in ('kind', 'source_refs', 'region'):
                extra.pop(key, None)
            input_doc = merge(input_doc, extra)
        document = dict(model_id=model_id, input=input_doc)
        self._check_window(owner, document, {'sources': sources})
        with self.lock, connect_database(self.database) as db:
            from .inputs import file_snapshot
            db.execute('BEGIN IMMEDIATE')
            for cube_id, reg_version in checked_cubes:
                verify_cube(db, cube_id, reg_version)
            if any(file_snapshot(path) != stamp for path, stamp in stamps.items()):
                raise DataError('INFERENCE_SOURCE_CHANGED', '核对期间留出区域原图已变化。')
            self.replace_document(db, owner, before, document, sources=sources)
        if new_plan:
            return
        view = self.view(owner)
        if advice:
            view['inference_advice'] = self.redact(owner, advice)
        return view

    def prepare_csv(self, owner, table_id, model_id=None, *, check=None):
        from spectrumagent.csv_store.store import CsvStore
        from .csv_inference import candidates
        from .csv_training import spectrum, spectrum_label, wavelengths

        before = self.read(owner)
        if self.service.has_active(owner):
            raise DataError('EXPERIMENT_BUSY','本会话的推理仍在运行，请等待完成或取消。')
        from .csv_inference import guard_tables
        guard_tables(self.base.service.paths, [table_id])
        data = CsvStore(self.base.service.paths).read(table_id, cache=False)
        axis = wavelengths(data.metadata.axis, 'INFERENCE_AXIS_MISMATCH')
        archive = self.base.service.archive
        document = {'input': {'kind':'csv','table_ids':[table_id]}}
        if model_id:
            if archive.model_metadata(model_id, check=check)['model_id'] != model_id:
                raise DataError('INFERENCE_INPUT_INVALID', '所选模型与归档记录不一致。', reason_code='inference_model_not_matched')
        else:
            options, message = candidates(archive, data, axis, check)
            if len(options) == 1 and options[0]['verified']:
                model_id = options[0]['model_id']
            else:
                document['csv_choices'] = dict(options=options, message=message,
                                               spectrum=spectrum_label(spectrum(data.metadata)))
        if model_id:
            document['model_id'] = model_id
        with self.lock, connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            self.replace_document(db, owner, before, document, sources={})

    def prepare_files(self, owner, model_id, paths, *, check=None, binding=None):
        from spectrumagent.data.readers.header import DATA_EXTENSIONS
        before = self.read(owner)
        if self.service.has_active(owner):
            raise DataError('EXPERIMENT_BUSY', '推理正在运行，不能修改其方案')
        model = self.base.service.archive.model_metadata(model_id, check=check)
        if model['model_id'] != model_id:
            raise DataError('INFERENCE_INPUT_INVALID', '所选模型与归档记录不一致。', reason_code='inference_model_not_matched')
        if binding and (model['sha256'] != binding.fingerprint or before != binding.before):
            raise DataError('INFERENCE_DRAFT_CONFLICT', '模型或方案已变化，请重新选择。')
        sources = source_aliases({}, paths, 'I')
        formats = {'.csv': 'csv', '.hdr': 'envi', '.npz': 'npz', '.mat': 'npz'}
        kinds = set()
        for path in map(Path, paths):
            if not path.is_absolute() or not path.exists() or binding and not path.is_file():
                raise DataError('INFERENCE_INPUT_INVALID', '请选择可读取的本地文件或目录。', reason_code='inference_select_input')
            if path.is_dir():
                for entry in path.rglob('*'):
                    if check:
                        check()
                    if entry.is_file() and entry.suffix.lower() in formats:
                        kinds.add(formats[entry.suffix.lower()])
            else:
                suffix = path.suffix.lower()
                kinds.add('envi' if suffix in DATA_EXTENSIONS else formats.get(suffix))
        if len(kinds) != 1 or None in kinds or len(sources) != len(paths):
            raise DataError('INFERENCE_INPUT_INVALID', '请选择同一格式且不重复的 CSV、NPZ、MAT 或 ENVI 文件。',
                            reason_code='inference_single_format')
        kind = kinds.pop()
        spec = {'kind': kind, 'path_refs' if kind == 'csv' else 'source_refs': list(sources)}
        if kind == 'npz':
            # Conventional fields are verified by inspect before a review token is issued.
            spec.update(spectra_key='X', wavelengths_key='wavelengths_nm', input_stage='spectra')
        if kind == 'envi' and model.get('spatial'):
            spec['foreground'] = {'mode':'none'}
        if kind == 'envi' and (model['task_type']=='regression' or not supports_envi_staining(model)):
            raise DataError('INFERENCE_INPUT_INVALID', '该模型不支持整图预测，请先采样为 CSV 或选择光谱矩阵。',
                            reason_code='inference_model_no_envi')
        with self.lock, connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            document = {'model_id': model_id, 'input': spec}
            if binding:
                binding.verify(db)
                current_model = self.base.service.archive.model_metadata(model_id, check=check)
                if current_model['model_id']!=model_id or current_model['sha256']!=binding.fingerprint:
                    raise DataError('INFERENCE_DRAFT_CONFLICT','归档模型已变化。')
                if before and before['active'] and not before['run_id']:
                    if before['document'] == document and before['sources'] == sources:
                        if any(before[k] is not None for k in ('review','review_turn','reviewed_revision')):
                            raise DataError('INFERENCE_DRAFT_CONFLICT','已有审阅记录，请先关闭原方案。')
                        binding.record(db, before['revision'])
                        return False
                    raise DataError('INFERENCE_DRAFT_CONFLICT', '请先核对或关闭当前推理草稿。')
            self.replace_document(db, owner, before, document, sources=sources)
            if binding:
                binding.record(db, self.read(owner, db)['revision'])
                return True

    def _presentation(self, owner, row, config, model, preset, question, previous_document):
        document = provided(row['document'])
        shown = self._shown_config(config, document) if config else document
        waiting = (config is not None and config.input.kind=='envi' and not document['input'].get('foreground')
                   and not preset and bool(model) and not model.get('spatial') and supports_envi_staining(model))
        groups = display_groups(shown,model,waiting)
        previous = previous_document
        if previous is None and row['previous_document_json']:
            previous = json.loads(row['previous_document_json'])
        changes = []
        if previous and provided(previous)!=document:
            previous = provided(previous)
            prior_model = model if previous.get('model_id') == document.get('model_id') else {}
            try:
                if previous.get('model_id') and not prior_model:
                    prior_model = self.base.service.archive.model_metadata(previous['model_id'])
                prior = self.config(owner,document=previous,row=row,model=prior_model)
                prior_shown = self._shown_config(prior,previous)
                was_waiting = (prior.input.kind=='envi' and not prior_model.get('spatial') and not previous['input'].get('foreground')
                               and not (preset if prior.model_id==document.get('model_id') else self.preset(prior.model_id)[0]))
            except (DataError,OSError,ValueError,KeyError):
                prior_shown,was_waiting = previous,False
            changes = change_list(display_groups(prior_shown,prior_model,was_waiting),groups)
        details = {'配置':{k:v for k,v in shown.items() if k != 'csv_choices'}}
        if model:
            details['模型 SHA-256'] = model['sha256']
            details['复用的模型参数'] = {key:model[key] for key in ('preprocessing','parameters','wavelengths_nm')}
        science = prediction_note(model)
        if shown.get('input',{}).get('kind')=='envi' and model.get('task_type') != 'regression':
            if scale_note := region_pixel_inference_note(model or {}, shown['input'].get('neighborhood')):
                science += ' ' + scale_note
            science += ' 整图邻域可能跨材质边界，前景筛除与闭集分类均不能识别未知类别。'
        def display(label, value):
            if label == '输入源':
                return '、'.join(f'{ref} · {Path(row["sources"][ref]).name}' if ref in row['sources'] else ref
                                for ref in value.split('、') if ref)
            return self.redact(owner,value,sources=row['sources'])
        return {
            'revision':row['revision'], 'ready':False,
            'review_token':None,
            'envi':shown.get('input',{}).get('kind')=='envi',
            'editable':bool(row['active'] and not row['run_id']),
            'state':'submitted' if row['run_id'] else 'draft' if row['active'] else 'closed',
            'run_id':row['run_id'],
            'window_adjustable':adjustable_window(model or {}),
            'neighborhood':shown.get('input',{}).get('neighborhood') or (model or {}).get('neighborhood'),
            'foreground_pending':waiting,
            'foreground_enabled':shown.get('input',{}).get('foreground',{}).get('mode')=='brightness_edges',
            'todo':question,
            'groups': [{'title':title,'fields':[{'label':label,'value':display(label,pair[1])}
                        for label,pair in fields.items()]} for title,fields in groups.items()],
            'changes': [{**change, 'before':display(change['label'],change['before']),
                         'after':display(change['label'],change['after'])}
                        for change in changes],
            'raw':self.redact(owner,json.dumps(details,ensure_ascii=False,indent=2),sources=row['sources']),
            'science':science,
        }

    def tool_view(self, owner):
        return self.view(owner, for_tool=True)

    def view(self, owner, *, structured=False, previous_document=None, for_tool=False):
        row = self.read(owner)
        return self._view(owner, row, structured=structured, previous_document=previous_document, for_tool=for_tool)[0]

    def _view(self, owner, row, *, structured=False, previous_document=None, for_tool=False, preparing=False):
        if not row:
            empty = {'revision':0,'can_run':False,'plan':'尚未创建推理方案','question':'请提供归档模型与推理数据文件或目录。'}
            return {**empty, 'ready':False, 'fields_complete':False}, None, None, None
        config, model, seed, question = None, {}, None, ''
        missing = []
        try:
            doc = row['document']
            preset = self.preset(doc['model_id']) if doc.get('model_id') and doc.get('input',{}).get('kind')=='envi' else (None,{})
            seed = preset[0]
            if doc.get('model_id'):
                model = self.base.service.archive.model_metadata(doc['model_id'])
            config = self.config(owner, row=row, preset=preset, model=model)
        except ValidationError as error:
            locations = [e['loc'] for e in error.errors(include_input=False)]
            fields = [' → '.join(map(str,location)) for location in locations]
            missing = [location[-1] for location in locations if location]
            question = '请补充或明确：'+'；'.join(fields)+ '。NPZ须确认数据字段、波长字段与已完成的输入阶段；ENVI缺少的映射/质量参数需要明确。'
        except (KeyError, ValueError, OSError, DataError):
            question = '模型或输入源尚未明确或不可读，请选择归档模型并提供有效数据来源。'
        csv = row['document'].get('input', {}).get('kind') == 'csv'
        choices = row['document'].get('csv_choices') if csv and not model else None
        if csv and not row['document'].get('model_id'):
            missing = []
            question = '尚未选定兼容归档模型。可指定已有模型，或先训练与该表波段及输入阶段一致的模型。'
        plan = self.redact(owner,json.dumps(provided(row['document']),ensure_ascii=False,indent=2))
        if choices:
            question = choices['message']
            plan = '当前表 · ' + choices['spectrum']
        if config:
            shown = config.model_dump(mode='json')
            shown['input']['paths'] = [next((ref for ref,p in row['sources'].items() if p==value),'输入源') for value in (config.input.paths or [])]
            neighborhood=config.input.neighborhood or model['neighborhood']
            unit=config.input.evaluation_unit if config.input.kind!='envi' else model['evaluation_unit']
            if config.input.kind=='csv' and config.input.table_ids:
                shown['input']['paths'] = ['项目 CSV '+table_id[:8] for table_id in config.input.table_ids]
            scale_note = region_pixel_inference_note(model, neighborhood) if config.input.kind == 'envi' else None
            unit_note = ('（模型训练按'+EVALUATION_UNITS[model['evaluation_unit']]+'评价）' if config.input.kind=='csv' else
                         '（训练按区域取谱，本次逐像元输出染色图）' if scale_note else
                         '（沿用归档模型）' if unit==model['evaluation_unit'] else
                         '（与归档模型要求的'+EVALUATION_UNITS[model['evaluation_unit']]+'不同）')
            lines=['模型：'+model['name']+'（'+config.model_id+'）',
                   '输入格式：'+{'npz':'NPZ / MAT 光谱矩阵','envi':'ENVI原图','csv':'CSV 光谱表'}[config.input.kind],
                   '输入源：'+'、'.join(shown['input']['paths']),
                   ('按已有光谱逐条预测，不重复进行空间平均。' if config.input.kind == 'csv' else
                    f"空间邻域：{neighborhood}×{neighborhood}（区域取谱模型，可调）" if scale_note else
                    f"空间邻域：{neighborhood}×{neighborhood}（模型要求{model['neighborhood']}×{model['neighborhood']}）"),
                   '评价单位：'+EVALUATION_UNITS[unit]+unit_note]
            if config.input.kind=='npz':
                lines += ['光谱字段：'+config.input.spectra_key+'；波长字段：'+config.input.wavelengths_key+'；波长单位：'+config.input.wavelength_unit,
                          '输入阶段：'+{'spectra':'未做空间平均的光谱矩阵','neighborhood_mean':'已完成邻域均值的光谱矩阵'}[config.input.input_stage]]
            elif config.input.kind=='envi':
                lines += ['波长单位：'+config.input.wavelength_unit+'；映射窗口：'+str(config.input.mapping_window_nm)+' nm；最近通道容差：'+str(config.input.nearest_tolerance_nm)+' nm',
                          '质量筛选：'+json.dumps(config.input.quality.model_dump(),ensure_ascii=False)]
                fg=config.input.foreground
                lines.append('亮度与边缘前景筛选：未启用，仅按质量条件筛除。' if fg.mode=='none' else
                             '亮度与边缘前景筛选：'+json.dumps(fg.model_dump(),ensure_ascii=False))
                if config.input.region and config.input.region.mode != 'full':
                    from .inference_presentation import format_region
                    lines.append('推理区域：' + format_region(config.input.region.model_dump(mode='json')) + '（仅计算并输出该区域子图）。')
                if seed:
                    lines.append(f'可继承上次已核验的 ENVI 预设（推理 {seed[:8]}）。以上显示本次实际生效值。')
            else:
                lines += ['模型输入光谱 · ' + model['spectrum_label'], '按物理波长匹配已有波段。']
            plan='\n'.join(lines)
            plan += '\n复用训练时已拟合预处理：'+json.dumps(model['preprocessing'],ensure_ascii=False)
            plan += '\n' + prediction_note(model)
            if config.input.kind=='envi' and model.get('task_type') != 'regression':
                if scale_note:
                    plan += '\n' + scale_note
                plan += '\n整图推理无训练ROI材质隔离，邻域可能跨材质边界；只输出已知类别，未实现背景或未知类拒识。'
            from spectrumagent.agent.workflow_display import plan_notice
            question = plan_notice(owner, 'inference') or '请核对模型、数据与方案，点击「确认推理」后执行。'
        if row['run_id']:
            question = '该方案已执行，当前为只读记录。如需修改请选择“新建推理方案”，或“查看上次推理结果”。'
        elif not row['active']:
            question = '该方案已关闭，当前为只读记录。如需修改请新建推理方案。'
        editable = bool(row['active'] and not row['run_id'])
        summary={'revision':row['revision'],'can_run':config is not None and editable,
                 'editable':editable,
                 'plan':plan,'question':question,'run_id':row['run_id']}
        try:
            probe = self.probe_result(owner)
            if probe['current']:
                summary['foreground_suggestion_json'] = json.dumps(probe['suggestion'],ensure_ascii=False)
        except DataError:
            pass
        if model:
            summary.update(model_id=model['model_id'], model_neighborhood=model['neighborhood'],
                           model_evaluation_unit=model['evaluation_unit'])
        if structured:
            labels = {'model_id':'归档模型','input':'推理数据及格式','paths':'输入文件或目录','spectra_key':'光谱字段',
                      'table_ids':'项目 CSV','spectral_columns':'有序光谱列名',
                      'wavelengths_key':'波长字段','input_stage':'光谱输入阶段','evaluation_unit':'评价单位','neighborhood':'空间邻域',
                      'wavelength_unit':'波长单位','mapping_window_nm':'映射窗口','nearest_tolerance_nm':'最近通道容差',
                      'quality':'质量筛选','min_mean':'最低均值','min_std':'最低标准差','max_zero_fraction':'零值比例上限',
                      'saturation':'饱和上限','foreground':'前景筛选','threshold':'亮度阈值','wavelengths_nm':'亮度探测波段',
                      'top_min':'顶部屏蔽行数','bottom_min':'底部屏蔽行数',
                      'left_min':'左侧最少屏蔽列数','right_min':'右侧最少屏蔽列数','edge_search_columns':'边缘探查列数',
                      'edge_low':'边缘亮度下限','edge_high':'边缘亮度上限','edge_bad_fraction':'边缘异常比例'}
            if csv:
                labels['wavelengths_nm'] = '对应光谱波长（nm）'
            todo = ('请补充或核对 '+ '、'.join(dict.fromkeys(labels.get(field,'输入设置') for field in missing))+'。'
                    if missing and not row['run_id'] else question)
            card = summary['presentation'] = self._presentation(owner,row,config,model,seed,todo,previous_document)
            if csv:
                ids = row['document']['input'].get('table_ids') or []
                card['csv_input'] = dict(model_id=model.get('model_id'), table_ids=ids, choices=choices)
            if not editable:
                with connect_database(self.database) as db:
                    pending = db.execute('SELECT revision,token,content FROM inference_restart_request WHERE session_id=?', (owner,)).fetchone()
                command = f'新建推理方案 {row["revision"]}'
                if pending and pending[0] == row['revision']:
                    command += ' '+pending[1]
                    try:
                        staged = json.loads(pending[2])
                    except ValueError:
                        staged = None
                    summary['presentation']['todo'] += ' 已暂存本次请求。'
                    if isinstance(staged, dict) and isinstance(staged.get('paths'), list):
                        identifier = staged.get('model_id') or row['document'].get('model_id')
                        count = len(staged['paths'])
                        model_note = '模型 ' + identifier[:8] if identifier else '模型待指定'
                        input_note = f'{count} 个新输入源' if count else '输入待选择'
                        summary['presentation']['todo'] += f'新建后使用{model_note}，{input_note}。参数需重新核对。'
                summary['presentation']['restart_command'] = command
                summary['presentation']['restart_token'] = pending[1] if pending and pending[0] == row['revision'] else None
        confirmed = False
        if not preparing and editable and config and row['review'] and row['review_turn']:
            if self.base.confirmation(owner, 'inference') == ('inference', row['revision'], row['review_turn']):
                reviewed = json.loads(row['review'])
                confirmed = (reviewed.get('config_sha256') == sha256(config.model_dump_json().encode()).hexdigest()
                             and reviewed.get('model_sha256') == model['sha256'])
                if confirmed:
                    self._review_details(summary, reviewed, config.input.kind, row['review_turn'], for_tool=for_tool)
        summary.update(fields_complete=config is not None, can_run=confirmed, ready=confirmed)
        if not preparing and editable and config and not confirmed:
            summary['question'] = '当前推理草稿尚未通过核验，请核对模型和输入后重新审阅。'
            if structured:
                summary['presentation']['todo'] = summary['question']
        return summary, config, seed, model

    def _check_window(self, owner, document, row):
        spec = document.get('input') or {}
        if spec.get('kind') != 'envi' or not document.get('model_id') or spec.get('neighborhood') is None:
            return
        model = self.base.service.archive.model_metadata(document['model_id'])
        envi_window_size(model, spec['neighborhood'])
        if spec.get('source_refs'):
            config = self.config(owner, document=document, row=row, model=model)
            self.service.inspect(config, register=False)

    def apply_inline(self, owner, payload, *, probe_id=None):
        from spectrumagent.agent.tools.inference import InlineInferenceAdjustment, InferenceUpdate
        from spectrumagent.data.validation import validation_error

        with self.lock:
            row = self.read(owner)
            if row and (row['run_id'] or not row['active']):
                raise DataError('INFERENCE_DRAFT_READ_ONLY', READ_ONLY)
            if not row or row['document'].get('input',{}).get('kind')!='envi':
                raise DataError('INFERENCE_PROBE_REQUIRED','请打开当前 ENVI 推理方案后再微调', reason_code='probe_input_required')
            try:
                adjustment = (InlineInferenceAdjustment.model_validate_json(payload) if isinstance(payload, str)
                              else InlineInferenceAdjustment.model_validate(payload))
                patch = provided(adjustment.model_dump(mode='json',exclude_unset=True))
                revision = patch.pop('expected_revision')
                if revision!=row['revision']:
                    raise DataError('INFERENCE_DRAFT_CONFLICT','推理草稿已更新，请按当前方案重新填写')
                patch = {key:value for key,value in patch.items() if value}
                if not patch:
                    raise DataError('INFERENCE_ADJUSTMENT_EMPTY','请填写至少一个要修改的参数')
                # When the card already has effective foreground settings,
                # keep them as the base even if a newer probe is available.
                if patch.get('foreground',{}).get('mode')=='brightness_edges':
                    try:
                        current = self.config(owner)
                    except (ValidationError,KeyError):
                        current = None
                    if current and current.input.foreground.mode=='brightness_edges':
                        patch['foreground'] = merge(current.input.foreground.model_dump(mode='json'),patch['foreground'])
                update = InferenceUpdate(expected_revision=revision,input={'kind':'envi',**patch})
                return self.update(owner,update,validate_inline=True,probe_id=probe_id)
            except ValidationError as error:
                raise validation_error('TOOL_ARGS_INVALID',error) from None

    def update(self, owner, args, *, validate_inline=False, probe_id=None):
        if args.clone_closed:
            self.restart(owner, args.expected_revision, require_current_token=True)
            return self.view(owner)
        if args.probe_id:
            return self.apply_probe(owner, True, revision=args.expected_revision, probe_id=args.probe_id)
        if args.input and args.input.kind == 'reserved_images':
            self.prepare_reserved(owner, args.model_id, revision=args.expected_revision)
            return self.view(owner)
        if (args.input and args.input.kind == 'envi'
                and args.input.region and args.input.region.mode == 'model_holdout'
                and not args.input.source_refs):
            existing = self.read(owner)
            existing_doc = (existing or {}).get('document') or {}
            existing_refs = (existing_doc.get('input') or {}).get('source_refs') or []
            effective_model = args.model_id or (existing_doc.get('model_id') if not args.reset else None)
            model_changed = bool(args.model_id and existing_doc.get('model_id')
                                 and args.model_id != existing_doc.get('model_id'))
            if not existing or args.reset or not existing_refs or model_changed:
                if not effective_model:
                    raise DataError('INFERENCE_INPUT_INVALID', '使用模型留出区域推理请先指定已归档的模型编号。',
                                    reason_code='inference_holdout_requires_model_id')
                return self.prepare_holdout(owner, effective_model, args, revision=args.expected_revision)
        with self.lock:
            row = self.read(owner)
            if not row or args.expected_revision != row['revision']:
                raise DataError('INFERENCE_DRAFT_CONFLICT','推理草稿已更新，请读取最新修订',
                                latest_revision=row['revision'] if row else 0,
                                reason_code='inference_revision_changed')
            if (row['run_id'] or not row['active']) and not args.reset:
                raise DataError('INFERENCE_DRAFT_READ_ONLY', READ_ONLY)
            if probe_id:
                # Inline edits can run a window check before reaching the write transaction.
                with connect_database(self.database) as db:
                    self.require_probe(db, owner, row, probe_id)
            if row['run_id'] and self.service.status(row['document']['model_id'],row['run_id'])['status'] in {'queued','running'}:
                raise DataError('EXPERIMENT_BUSY','推理正在运行，不能修改其方案')
            patch = provided(args.model_dump(mode='json',exclude_unset=True))
            advice = patch.pop('advice', None)
            patch.pop('expected_revision');reset = patch.pop('reset',False)
            previous={} if reset else provided(row['document'])
            if reset and 'model_id' not in patch and row['document'].get('model_id'):
                previous['model_id']=row['document']['model_id']
            if patch.get('input',{}).get('kind') == 'csv':
                current_input = previous.get('input', {})
                if patch['input'].get('table_ids'):
                    for key in ('path_refs','spectral_columns','wavelengths_nm','encoding'):
                        current_input.pop(key,None)
                elif patch['input'].get('path_refs'):
                    current_input.pop('table_ids',None)
            fg=patch.get('input',{}).get('foreground')
            if fg and fg.get('mode')!=previous.get('input',{}).get('foreground',{}).get('mode'):
                previous.get('input',{}).pop('foreground',None)
                if not reset and probe_id and fg.get('mode')=='brightness_edges':
                    probe = self.probe_result(owner,row=row)
                    if not probe['current'] or probe.get('probe_id')!=probe_id:
                        raise DataError('INFERENCE_DRAFT_CONFLICT','探查建议已变化，请重新核对。')
                    if probe['suggestion']['mode']==fg['mode']:
                        patch['input']['foreground'] = merge(probe['suggestion'],fg)
            region = patch.get('input', {}).get('region')
            if region is not None:
                previous.get('input', {}).pop('region', None)
                if region.get('mode') == 'full':
                    patch['input'].pop('region', None)
            doc = merge(previous,patch)
            if 'model_id' in patch or {'neighborhood', 'source_refs', 'region'} & (patch.get('input') or {}).keys():
                self._check_window(owner, doc, row)
            if 'input' in patch or 'model_id' in patch:
                doc.pop('csv_choices', None)
            if validate_inline:
                if doc==row['document']:
                    raise DataError('INFERENCE_ADJUSTMENT_EMPTY','填写的值与当前草稿相同，没有生成新修订')
                try:
                    self.config(owner,document=doc)
                except ValidationError as error:
                    # A partial draft may still need more inputs. Invalid
                    # submitted values must not replace the previous revision.
                    errors = error.errors(include_input=False)
                    if any(item['type']!='missing' for item in errors):
                        raise
                    prior_mode = row['document'].get('input',{}).get('foreground',{}).get('mode')
                    if (fg and fg.get('mode')=='brightness_edges' and prior_mode!='brightness_edges'
                            and any('foreground' in item['loc'] for item in errors)):
                        raise DataError('INFERENCE_PROBE_REQUIRED',REASON_DIAGNOSTICS['probe_missing_params'].reason, reason_code='probe_missing_params') from None
            if doc != row['document'] or reset:
                with connect_database(self.database) as db:
                    db.execute('BEGIN IMMEDIATE')
                    if probe_id:
                        self.require_probe(db,owner,row,probe_id)
                    self.replace_document(db,owner,row,doc)
        view = self.view(owner)
        if advice:
            view['inference_advice'] = self.redact(owner, advice)
        return view

    def _inherit_reference(self, db, owner, row, doc, sources):
        from spectrumagent.agent.object_catalog import check_bound_inputs
        if not check_bound_inputs(db,owner,row,getattr(self,'registry',None)):
            return
        previous = row['document']
        if (doc.get('model_id')!=previous.get('model_id') or sources!=row['sources']
                or any(doc.get('input',{}).get(k)!=previous['input'].get(k) for k in ('kind','source_refs'))):
            raise DataError('INFERENCE_DRAFT_CONFLICT','引用目标已变化，请单独新建方案。')
        db.execute('''INSERT INTO agent_inference_binding
            SELECT session_id,revision+1,request_id,model_id,fingerprint,inputs
            FROM agent_inference_binding WHERE session_id=? AND revision=?''',(owner,row['revision']))

    def replace_document(self, db, owner, row, doc, *, sources=None):
        if sources is not None:
            projects.require(db, 'session', owner)
            if doc.get('model_id'):
                projects.require(db, 'experiment', doc['model_id'])
        if self.read(owner, db) != row:
            raise DataError('INFERENCE_DRAFT_CONFLICT','推理草稿已更新，请读取最新修订')
        if row is None:
            db.execute('INSERT INTO inference_draft(session_id) VALUES (?)', (owner,))
        if row and sources is None:
            self._inherit_reference(db,owner,row,doc,row['sources'])
        elif sources is not None:
            db.execute('UPDATE inference_draft SET reference_stamp=NULL WHERE session_id=?',(owner,))
        db.execute('UPDATE inference_draft SET previous_document_json=document_json,document_json=?,revision=revision+1,'
                   'sources_json=COALESCE(?,sources_json),reviewed_revision=NULL,review_turn=NULL,review_json=NULL,'
                   'run_id=NULL,active=1 WHERE session_id=?',
                   (json.dumps(doc,ensure_ascii=False), json.dumps(sources,ensure_ascii=False) if sources is not None else None, owner))
        self.base.clear_confirmation(db, owner, 'inference')
        db.execute('DELETE FROM inference_restart_request WHERE session_id=?', (owner,))

    def _require_current(self, db, owner, row):
        projects.require(db, 'session', owner)
        if not row or not row['active'] or row['run_id'] or self.read(owner, db) != row:
            raise DataError('INFERENCE_DRAFT_CONFLICT', '推理草稿或审阅已更新，请使用最新方案卡。')

    def _invalidate(self, owner, row):
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            if row and row['active'] and not row['run_id'] and self.read(owner, db) == row:
                db.execute("""UPDATE inference_draft SET reviewed_revision=NULL,review_turn=NULL,review_json=NULL
                    WHERE session_id=?""", (owner,))
                db.execute("""DELETE FROM experiment_confirmation WHERE session_id=? AND flow='inference'
                    AND revision=? AND plan_id=?""", (owner, row['revision'], row['review_turn']))

    @staticmethod
    def _review_details(view, reviewed, kind, turn, *, for_tool=False):
        count = len(reviewed['files'])
        view['plan'] += f"\n已核验 {count} 个输入文件；模型SHA-256：{reviewed['model_sha256']}。"
        if kind == 'envi':
            from .inference_presentation import show_region_review
            show_region_review(view, reviewed)
        if kind == 'csv':
            from .inference_presentation import show_resampling
            show_resampling(view, reviewed)
            from .csv_training import spectrum_label
            from .csv_inference import counts_text
            fields = []
            for i, info in enumerate(reviewed.get('csv_inputs', []), 1):
                value = info['name'] + ' · ' + spectrum_label(info['spectrum'])
                if info.get('row_counts'):
                    value += ' · ' + counts_text(info['row_counts'])
                value += ' · 有匹配真值' if info['has_truth'] else ' · 无匹配真值，仅预测'
                if info.get('input_note'):
                    value += '。' + info['input_note']
                if info['conflict']:
                    value += '。⚠ 与模型的' + info['conflict'] + '不一致，未自动转换，请更换输入。'
                fields.append(dict(label=f'输入表 {i}', value=value))
                view['plan'] += '\n' + value
            if fields and (card := view.get('presentation')):
                card['groups'].append(dict(title='光谱含义核对', fields=fields))
                inputs = reviewed['csv_inputs']
                sizes = [info.get('row_counts', {}).get('spectrum_rows') for info in inputs]
                if all(type(n) is int and n > 0 for n in sizes):
                    truth = sum(n for n, info in zip(sizes, inputs) if info['has_truth'])
                    warnings = list(dict.fromkeys(info['input_note'] for info in inputs if info.get('input_note')))
                    warnings.extend(dict.fromkeys(f"输入与模型的{info['conflict']}不一致，未自动转换，请更换输入。"
                                                  for info in inputs if info.get('conflict')))
                    card['csv_summary'] = dict(rows=sum(sizes), matched=truth,
                        names=[info['name'] for info in inputs[:3]], warnings=warnings,
                        unknown=any((info.get('spectrum') or {}).get('quantity', 'unknown') == 'unknown' for info in inputs))
        excluded = reviewed.get('excluded_files', [])
        if excluded and for_tool:
            view['plan'] += f'\n按范围排除 {len(excluded)} 幅。'
        elif excluded:
            view['plan'] += f'\n按范围排除 {len(excluded)} 幅。' + '\n' + '\n'.join(
                f"• {item['file']} · {item['reason']}" for item in excluded[:12])
        view.update(ready=True, can_run=True)
        if card := view.get('presentation'):
            card.update(ready=True, checked_files=count, review_token=turn, excluded_files=len(excluded),
                        todo='请核对方案，确认后开始推理。')
            if card.get('csv_summary'):
                card['todo'] = '核对后回复“确认预测”，或选择其他数据。'

    def presented(self, owner, turn, *, check=None, previous_document=None, expected_revision=None, expected_record=None):
        row = self.read(owner)
        if ((expected_revision is not None and (not row or row['revision'] != expected_revision))
                or (expected_record is not None and row != expected_record)):
            raise DataError('INFERENCE_DRAFT_CONFLICT','推理草稿已更新，请重新审阅。')
        from spectrumagent.agent.object_catalog import check_bound_inputs
        with connect_database(self.database) as db:
            db.execute('BEGIN')
            # Defer opening cited inputs until the probe has checked the entire
            # development scope. Fixed-parameter inference keeps its own preflight.
            expected_sha = check_bound_inputs(db, owner, row, getattr(self,'registry',None), metadata_only=True)
        view, config, seed, meta = self._view(owner, row, structured=True, previous_document=previous_document, preparing=True)
        if expected_sha and (meta.get('sha256') != expected_sha or meta.get('model_id') != row['document']['model_id']):
            raise DataError('INFERENCE_SOURCE_CHANGED','引用模型已变化。')
        if not view.get('editable'):
            return view
        probing = (config and turn and config.input.kind=='envi' and not row['document']['input'].get('foreground') and not seed
                   and not meta.get('spatial') and supports_envi_staining(meta))
        if expected_sha and not probing:
            with connect_database(self.database) as db:
                db.execute('BEGIN')
                check_bound_inputs(db, owner, row, self.registry, expected_sha)
        if not config or not turn:
            self._invalidate(owner, row)
            return view
        try:
            if probing:
                probe = self.probe(owner, revision=row['revision'], expected=row, check=check)
                view['foreground_suggestion_json'] = json.dumps(probe['suggestion'], ensure_ascii=False)
                view['presentation']['probe_id'] = probe['probe_id']
                view.update(probe=True, question=self.probe_text(probe),
                            plan=view['plan'].replace('未启用，仅按质量条件筛除。','等待用户选择前景建议。'))
                view['presentation']['todo'] = '请选择采用前景建议、微调或关闭前景筛选。'
                return view
            reviewed = self.service.inspect(config, check=check)
            if reviewed['model_sha256'] != meta['sha256']:
                raise DataError('INFERENCE_SOURCE_CHANGED', '核验期间模型已变化，请重新审阅。')
            if check:
                check()
        except (DataError,OSError,ValueError,KeyError) as error:
            if not probing:
                self._invalidate(owner, row)
            elif isinstance(error, DataError) and error.payload.context.get('reason_code') == 'probe_blocked_on_holdout':
                view['presentation']['probe_reason'] = 'probe_blocked_on_holdout'
            view.pop('foreground_suggestion_json', None)
            view['question'] = self.redact(owner,error.payload.detail) if isinstance(error,DataError) else '无法按声明读取输入，请核对格式、字段和波长。'
            view['presentation']['todo'] = view['question']
            return view
        self._review_details(view, reviewed, config.input.kind, turn)
        from spectrumagent.agent.workflow_display import plan_notice
        if notice := plan_notice(owner, 'inference'):
            view['question'] = notice
            view['presentation']['todo'] = notice
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            self._require_current(db, owner, row)
            projects.require(db, 'experiment', config.model_id)
            check_bound_inputs(db, owner, row, getattr(self,'registry',None), reviewed['model_sha256'])
            db.execute("""UPDATE inference_draft SET reviewed_revision=revision,review_turn=?,review_json=?
                          WHERE session_id=?""", (turn,json.dumps(reviewed),owner))
            self.base.set_confirmation(db, owner, 'inference', row['revision'], turn)
        return view

    def probe(self, owner, sample=None, *, revision=None, expected=None, check=None):
        from .foreground_sources import legacy_probe, verify_probe
        row = self.read(owner)
        if (revision is not None and (not row or row['revision'] != revision)
                or expected is not None and expected != row):
            raise DataError('INFERENCE_DRAFT_CONFLICT', '推理草稿已更新，请使用最新方案卡。')
        if not row or not row['active'] or row['run_id']:
            raise DataError('INFERENCE_PROBE_REQUIRED','请先配置本次 ENVI 推理数据与模型', reason_code='probe_input_required')
        try:
            probe, proof = legacy_probe(self, owner, row, sample, check)
            with connect_database(self.database) as db:
                db.execute('BEGIN IMMEDIATE')
                verify_probe(db, self, owner, row, proof, check)
                probe['probe_id'] = str(uuid4())
                db.execute('INSERT OR REPLACE INTO inference_foreground_probe VALUES (?,?,?)',
                           (owner,row['revision'],json.dumps(dict(probe, _proof=proof),ensure_ascii=False)))
                db.execute('UPDATE inference_draft SET reviewed_revision=NULL,review_turn=NULL,review_json=NULL WHERE session_id=?',(owner,))
                self.base.clear_confirmation(db, owner, 'inference')
        except DataError as exc:
            _raise_if_held_probe(exc)
            raise
        return probe

    def probe_result(self, owner, *, row=None):
        with connect_database(self.database) as db:
            db.execute('BEGIN')
            return self._current_probe(db, owner, row or self.read(owner, db))

    def _current_probe(self, db, owner, row):
        from .foreground_sources import verify_probe
        record = db.execute('SELECT revision,payload FROM inference_foreground_probe WHERE session_id=?',
                            (owner,)).fetchone()
        if record and row and record[0] == row['revision']:
            try:
                value = json.loads(record[1])
                proof = value.pop('_proof')
                verify_probe(db, self, owner, row, proof)
                if value.get('probe_id'):
                    return dict(value, revision=record[0], current=True)
            except DataError as error:
                _raise_if_held_probe(error)
            except (OSError, KeyError, ValueError, TypeError):
                pass
        # Keep the original record and display events, never return stale pixels.
        raise DataError('INFERENCE_PROBE_REQUIRED', '没有可沿用的前景建议，请核对数据用途后重新探查。',
                        reason_code='probe_unverified' if record else 'probe_absent')

    def require_probe(self,db,owner,row,probe_id):
        if not probe_id or self._current_probe(db,owner,row)['probe_id'] != probe_id:
            raise DataError('INFERENCE_DRAFT_CONFLICT','原探查已替换或缺少展示依据，请重新探查并核对。')
        if not db.execute("""SELECT 1 FROM agent_session_request r JOIN agent_session_event s
                USING(session_id,request_id) JOIN agent_session_event d USING(session_id,request_id)
                WHERE r.session_id=? AND r.status='completed' AND r.events_complete=1
                AND s.kind='step' AND s.origin='live' AND json_extract(s.payload_json,'$.status')='ok'
                AND json_extract(s.payload_json,'$.tool')='experiments.foreground_probe'
                AND json_extract(s.payload_json,'$.result_summary.probe_id')=?
                AND d.seq>s.seq AND d.kind IN ('done','clarify') AND d.origin='live'""",
                (owner,probe_id)).fetchone():
            raise DataError('INFERENCE_DRAFT_CONFLICT','建议未完整展示，请重新探查并核对。')

    @staticmethod
    def probe_text(probe):
        return (f"前景探查使用 {probe['sample']} 的 {probe['rows']} 个采样行。{probe['note']}\n"
                f"建议参数 {json.dumps(probe['suggestion'],ensure_ascii=False)}。\n"
                '可采用前景建议、说明要微调的参数或关闭前景筛选。审阅最终方案后点击「确认推理」。')

    def apply_probe(self, owner, enabled, *, revision=None, probe_id=None):
        from spectrumagent.agent.tools.inference import InferenceUpdate
        row = self.read(owner)
        if revision is not None and (not row or row['revision'] != revision):
            raise DataError('INFERENCE_DRAFT_CONFLICT', '推理草稿已更新，请使用最新方案卡。')
        if not row or row['run_id'] or row['document'].get('input',{}).get('kind')!='envi':
            raise DataError('INFERENCE_PROBE_REQUIRED','请先配置待审阅的 ENVI 推理', reason_code='probe_input_required')
        if enabled:
            probe = self.probe_result(owner)
            if not probe['current'] or probe.get('probe_id')!=probe_id:
                raise DataError('INFERENCE_PROBE_REQUIRED','推理草稿已修改，请重新探查', reason_code='probe_stale')
            foreground = probe['suggestion']
        else:
            foreground = {'mode':'none'}
        return self.update(owner,InferenceUpdate(expected_revision=row['revision'],
                                                 input={'kind':'envi','foreground':foreground}),probe_id=probe_id)

    def confirm(self, owner, content, turn, *, confirmation=UNBOUND):
        if not CONFIRM.fullmatch(content.strip()):
            raise DataError('INFERENCE_CONFIRMATION_REQUIRED', '请先审阅推理方案，再点击「确认推理」。')
        return self._confirm(owner, turn, confirmation=confirmation)

    def confirm_action(self, owner, turn, *, revision=None, review_token=None, confirmation=UNBOUND):
        if revision is None or not review_token:
            raise DataError('INFERENCE_CONFIRMATION_REQUIRED', '该按钮缺少原审阅信息，请重新审阅推理方案。')
        return self._confirm(owner, turn, revision=revision, review_token=review_token, confirmation=confirmation)

    def _confirm(self, owner, turn, *, confirmation=UNBOUND, revision=None, review_token=None):
        with self.lock:
            return self._submit_review(owner, turn, confirmation, revision, review_token)

    def _submit_review(self, owner, turn, confirmation, revision, review_token):
        with connect_database(self.database) as db:
            db.execute('BEGIN')
            submission = Submission.capture(db, owner, 'inference')
            snapshot = (submission.request.inference_review if submission.request is not None
                        else self.review_snapshot(db, owner))
            approval = InferenceApproval(submission, self, snapshot, turn, confirmation, revision, review_token)
            if receipt := approval.receipt(db):
                return receipt
            if snapshot is None:
                raise DataError('INFERENCE_CONFIRMATION_REQUIRED', '请先审阅推理方案，再单独确认推理。')
            target, original, tables = snapshot
            current = self.review_snapshot(db, owner)
            changed = bool(target and target == current[0] and original == current[1] and tables != current[2])
            if not changed:
                row = approval.check(db)
        if changed:
            self._invalidate(owner, original)
            raise DataError('INFERENCE_SOURCE_CHANGED', '输入表在审阅后已变化，请重新审阅。')
        try:
            config = self.config(owner, row=row)
            reviewed = json.loads(row['review'])
            if reviewed.get('config_sha256') != sha256(config.model_dump_json().encode()).hexdigest():
                raise DataError('INFERENCE_SOURCE_CHANGED','推理配置或预设已变化，请重新审阅')
        except (DataError, OSError, ValueError, KeyError):
            self._invalidate(owner, row)
            raise DataError('INFERENCE_SOURCE_CHANGED','推理模型、配置或预设已变化，请重新审阅。') from None
        return self.service.submit(owner, config, reviewed, claim=approval)

    def cancel_draft(self, owner, *, expected=UNBOUND):
        with self.lock:
            row = self.read(owner)
            if expected is not UNBOUND and expected != row:
                raise DataError('INFERENCE_DRAFT_CONFLICT','推理方案已更新，请核对当前草稿后再取消。')
            if not row:
                return False
            if row['run_id']:
                state = self.service.status(row['document']['model_id'], row['run_id'], owner=owner)
                if state['status'] in {'queued', 'running'}:
                    raise DataError('INFERENCE_RUNNING', '后台推理正在运行，可单独说“停止这次推理”。')
                return False
            if not row['active']:
                return False
            self._close_draft(owner, row)
            return True

    def cancel(self, owner):
        with self.lock:
            row = self.read(owner)
            if row and row['run_id']:
                return self.service.cancel(owner,row['document']['model_id'],row['run_id'])
            return self.cancel_draft(owner)

    def _close_draft(self, owner, row):
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            self._require_current(db, owner, row)
            db.execute("""UPDATE inference_draft SET active=0,reviewed_revision=NULL,review_turn=NULL,review_json=NULL
                          WHERE session_id=?""",(owner,))
            db.execute('DELETE FROM inference_restart_request WHERE session_id=?', (owner,))
            self.base.clear_confirmation(db, owner, 'inference')

    def _run_target(self, db, owner, query):
        """Resolve a session pointer without opening it. Never skip a stale pointer."""
        projects.require(db, 'session', owner)
        project = projects.current(db)
        draft = db.execute("""SELECT active,run_id,json_extract(document_json,'$.model_id')
                              FROM inference_draft WHERE session_id=?""", (owner,)).fetchone()
        if draft and draft[1]:
            return 'submitted', draft[2], draft[1]
        if query == 'current' and draft and draft[0]:
            return 'unsubmitted', None, None
        focus = db.execute("""SELECT model_id,run_id FROM experiment_result_focus
                              WHERE session_id=? AND flow='inference'""", (owner,)).fetchone()
        if focus:
            return 'focus', *focus
        if query == 'latest':
            # A UUID, file mtime or project-wide history cannot establish submission order.
            rows = db.execute("""SELECT model_id,run_id,started_at FROM experiment_inference_task
                WHERE session_id=? AND project_id=? ORDER BY started_at DESC""", (owner, project)).fetchall()
            if rows:
                if (any(type(t) not in (int, float) or not 0 < t < 253402300799 for _, _, t in rows)
                        or len(rows) > 1 and rows[0][2] == rows[1][2]):
                    return 'ambiguous', None, None
                return 'history', *rows[0][:2]
            if draft and draft[0]:
                return 'unsubmitted', None, None
        return 'absent', None, None

    def run_target(self, owner, query):
        with connect_database(self.database) as db:
            db.execute('BEGIN')
            target = self._run_target(db, owner, query)
            source, model, run = target
            if query != 'open' and source in ('submitted', 'focus', 'history'):
                if not projects.owned(db, 'experiment', model) or not db.execute(
                        """SELECT 1 FROM experiment_inference_task
                           WHERE session_id=? AND project_id=? AND model_id=? AND run_id=?""",
                        (owner, projects.current(db), model, run)).fetchone():
                    return 'unverified', None, None
            return target

    def observe_run(self, owner, query):
        target = self.run_target(owner, query)
        source, model_id, run_id = target
        if source in ('absent', 'unsubmitted', 'ambiguous', 'unverified'):
            return dict(query=query, target=source)
        try:
            result = self.service.observe(owner, model_id, run_id)
        except (DataError, OSError, ValueError, TypeError, KeyError):
            return dict(query=query, target='unverified')
        if self.run_target(owner, query) != target:
            return dict(query=query, target='changed')
        return dict(query=query, target=source, **result)

    def focus_run(self, owner, model_id, run_id, *, view_latest=False):
        pending = None
        if view_latest:
            with connect_database(self.database) as db:
                db.execute('BEGIN')
                target = self._run_target(db, owner, 'open')
                if target[1:] != (model_id, run_id):
                    raise DataError('INFERENCE_DRAFT_CONFLICT', '推理目标已更新，请重新核对当前方案。')
                pending = db.execute('''SELECT token FROM inference_restart_request WHERE session_id=? AND revision=(
                    SELECT revision FROM inference_draft WHERE session_id=? AND run_id=?)''', (owner, owner, run_id)).fetchone()
        state = self.service.status(model_id, run_id, owner=owner)
        with connect_database(self.database) as db:
            if view_latest:
                db.execute('BEGIN IMMEDIATE')
                if self._run_target(db, owner, 'open') != target:
                    raise DataError('INFERENCE_DRAFT_CONFLICT', '推理目标已更新，请重新核对当前方案。')
                if pending:
                    # A newer alternative can share the submitted revision.
                    db.execute('DELETE FROM inference_restart_request WHERE session_id=? AND token=?', (owner, pending[0]))
            self.base.set_focus(db, owner, 'inference', model_id, run_id)
        return state
