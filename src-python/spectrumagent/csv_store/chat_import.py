"""Session-local CSV probe and mapping review. Only a desktop action can publish."""
import json
import math
from uuid import uuid4

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.agent.workflow_rules import review_issue
from spectrumagent.clarification.schema import Scope
from spectrumagent.data import DataError
from spectrumagent.tasks import Caller
from .models import Prepare
from .probe import WAVE, build_llm_probe_summary, probe_csv_file
from .store import bounded, sha


DIALECT = ('encoding', 'delimiter', 'header_row')
COLUMN_FIELDS = ('target_col_ref', 'sample_col_ref', 'batch_col_ref', 'source_col_ref')
CHANGED = '源文件在预览后已被修改，请在聊天中重新探查。'
QUANTITIES = {'raw_dn': 'dn', 'reflectance': 'reflectance', 'absorbance': 'absorbance',
              'preprocessed': 'transformed', 'unknown': 'unknown'}


def conflict(message):
    error = DataError('CSV_REVIEW_STALE', message)
    error.status_code = 409
    raise error


def review_answer(card):
    if card['ready']:
        return '映射已就绪，请核对卡片后点击“确认导入”。'
    reasons = json.loads(card.get('blocking_reasons_json') or '[]')
    if not reasons:
        return '请核对 CSV 导入卡中的待确认项。'
    return '请先确认或处理以下事项：\n' + '\n'.join(
        f'{index}. {reason}' for index, reason in enumerate(reasons, 1))


def feature_refs(spec, probe):
    if 'feature_col_refs_json' in spec:
        try:
            refs = json.loads(spec['feature_col_refs_json'])
        except (ValueError, TypeError):
            return []
        if not isinstance(refs, list) or not all(isinstance(r, str) for r in refs):
            return []
        return refs
    first, last = spec.get('feature_col_start'), spec.get('feature_col_end')
    if not first and not last and len(probe['feature_sections']) == 1:
        section = probe['feature_sections'][0]
        first, last = section['col_start'], section['col_end']
    if not first or not last or int(last[1:]) > len(probe['columns']):
        return []
    return [f'C{i}' for i in range(int(first[1:]), int(last[1:]) + 1)]


def mapping_review(probe, spec, summary):
    """Translate positional refs only against the fixed local header."""
    missing = {}
    layout = probe['layout_kind']
    summary.update(feature_count=0, next_intent=spec.get('next_intent'), unlabeled_confirmed=False,
                   ordinary_without_complete_batches=spec.get('ordinary_without_complete_batches'))
    if layout not in ('wide_spectral', 'canonical_sa_csv_3'):
        return None, {'layout': probe['layout_reason']}
    if probe['irregular_rows'] or probe['empty_header_cells'] or probe['duplicate_columns']:
        missing['header_columns'] = '请修正列数不齐、空列名或重复列名后重新探查。'
    if layout == 'canonical_sa_csv_3':
        section = probe['feature_sections'][0]
        summary.update(feature_col_start=section['col_start'], feature_col_end=section['col_end'])
        meta = probe['canonical_declarations']
        axis = meta['axis']
        wavelengths = axis['wavelengths'] or []
        summary.update(target_kind=meta['targets']['kind'], feature_count=axis['feature_count'], wavelength_unit=axis['wavelength_unit'],
                       feature_wavelength_start=wavelengths[0] if wavelengths else None,
                       feature_wavelength_end=wavelengths[-1] if wavelengths else None,
                       values_stage=meta['values']['stage'], values_quantity=meta['values']['quantity'],
                       values_unit=meta['values']['unit'], unlabeled_confirmed=meta['targets']['kind'] == 'none',
                       target_col_ref=next((r['ref'] for r in probe['target_candidates']), None))
        if meta['batch_declaration']['ordinary_without_complete_batches_confirmed'] and spec.get('ordinary_without_complete_batches') is not True:
            missing['ordinary_without_complete_batches'] = '批次不完整，是否按普通数据保存？'
        return None, missing

    profiles = {p['ref']: p for p in probe['profiles']}
    refs = feature_refs(spec, probe)
    selected = [profiles[r] for r in refs if r in profiles]
    if not refs or len(selected) != len(refs) or len(set(refs)) != len(refs):
        missing['feature_columns'] = '请选择有效且不重复的光谱列。'
    summary.update(feature_count=len(selected), feature_col_start=refs[0] if selected else None,
                   feature_col_end=refs[-1] if selected else None)
    counts = {key: sum(p[key] for p in selected) for key in ('empty_count','non_numeric_count','non_finite_count')}
    summary.update(counts)
    if any(counts.values()):
        missing['feature_values'] = '所选光谱列存在缺失、非数值或非有限值，请核对源表或列范围。'
    roles = {key: spec.get(key) for key in COLUMN_FIELDS}
    for key, candidates in (('sample_col_ref','identifier_candidates'), ('target_col_ref','target_candidates')):
        if key not in spec and len(probe[candidates]) == 1:
            roles[key] = probe[candidates][0]['ref']
    unlabeled = spec.get('unlabeled_confirmed') is True
    if unlabeled:
        roles['target_col_ref'] = None
    elif not roles['target_col_ref']:
        candidates = json.loads(summary['target_candidates_json'])
        choices = '、'.join(f"{entry['ref']} {entry['name']}" for entry in candidates)
        missing['target_column'] = ((f'目标列候选为 {choices}。' if choices else '')
                                    + '请选择目标列，或明确确认此表无标签。')
    target = roles['target_col_ref']
    suggestion = next((p.get('suggested_target_kind') for p in probe['target_candidates'] if p['ref'] == target), None)
    kind = spec.get('target_kind')
    if target and suggestion == 'regression' and not kind:
        missing['target_kind'] = '该列可能是连续量，请明确选择分类或回归。'
    if target and kind == 'regression' and target in profiles:
        col = profiles[target]
        if col['empty_count'] or col['non_finite_count'] or col['non_numeric_count']:
            raise DataError('CSV_MISSING_TARGETS', '回归目标必须逐行提供有限数值。')
    summary.update(target_kind=(kind or ('classification' if suggestion=='classification' else None)) if target else None, suggested_target_kind=suggestion)
    used = [r for r in roles.values() if r]
    if any(r not in profiles or r in refs for r in used) or len(set(used)) != len(used):
        missing['column_roles'] = '目标、样品、批次、来源与光谱列必须有效且互不重叠。'
    clean_names = {p['ref']: p['name'] for p in json.loads(summary['columns_json'])}
    for key, ref in roles.items():
        summary[key] = ref
        summary[key.replace('_ref','_name')] = clean_names.get(ref)
    summary['unlabeled_confirmed'] = unlabeled
    batch = profiles.get(roles['batch_col_ref'], {})
    if not batch or batch['empty_count']:
        if spec.get('ordinary_without_complete_batches') is not True:
            missing['ordinary_without_complete_batches'] = '未指定完整采集批次列。请选择批次列，或明确确认按普通数据保存。'
    if any(profiles.get(roles[k], {}).get('empty_count') for k in ('target_col_ref', 'source_col_ref')):
        missing['incomplete_column'] = '所选目标或来源列含缺失值，请核对。'

    waves = []
    unit = spec.get('wavelength_unit')
    for col in selected:
        match = WAVE.fullmatch(col['name'])
        if not match:
            missing['wavelength_source'] = '波段编号不足以确定物理波长，请提供带真实波长表头的源表或规范表。'
            break
        suffix = match[2]
        if suffix and ('nm' if suffix.lower()=='nm' else 'um' if suffix.lower().endswith('m') else 'cm-1') != (unit or '').replace('µ','u').replace('μ','u'):
            missing['wavelength_unit'] = '表头单位与声明未对齐，请核对。波数轴不能直接作为波长轴发布。'
        waves.append(float(match[1]))
    if not unit:
        missing['wavelength_unit'] = '请确认波长单位（nm 或 µm）；数字表头本身没有单位声明。'
    if any(not math.isfinite(w) or w <= 0 for w in waves) or any(b <= a for a,b in zip(waves, waves[1:])):
        missing['wavelength_order'] = '所选波长必须为正且严格递增。'
    stage = spec.get('values_stage')
    quantity = spec.get('values_quantity') or QUANTITIES.get(stage)
    if not stage:
        missing['values_stage'] = '请声明光谱值的物理含义，例如反射率、吸光度或原始光强 / DN。'
    elif stage in ('raw_dn', 'reflectance', 'absorbance', 'preprocessed') and quantity != QUANTITIES[stage]:
        missing['values_quantity'] = '物理量与声明的数据阶段不一致，请核对。'
    finite_waves = waves and len(waves) == len(refs) and all(math.isfinite(w) for w in waves)
    summary.update(wavelength_unit=unit, values_stage=stage, values_quantity=quantity, values_unit=spec.get('values_unit'),
                   feature_wavelength_start=waves[0] if finite_waves else None,
                   feature_wavelength_end=waves[-1] if finite_waves else None)
    if missing:
        return None, missing
    names = {k: profiles[r]['name'] if r else None for k,r in roles.items()}
    return dict(encoding=probe['encoding'], delimiter=probe['delimiter'], header_row=probe['header_row'],
                feature_columns=[p['name'] for p in selected], storage_dtype='float64', precision='preserve',
                target_column=names['target_col_ref'], target_kind='none' if unlabeled else (kind or 'classification'),
                target_dtype='none' if unlabeled else ('float64' if kind == 'regression' else 'utf8'),
                target_unit=spec.get('target_unit') if kind == 'regression' and target else None, sample_column=names['sample_col_ref'],
                batch_column=names['batch_col_ref'], source_column=names['source_col_ref'], grouping_basis='unknown',
                grouping_scope_id=None, axis=dict(axis_kind='wavelength', feature_count=len(waves), wavelengths=waves,
                wavelength_unit=unit, names=None, units=None, fingerprint_policy='definition_only', implementation=None,
                axis_sha256=None), values=dict(stage=stage, quantity=quantity, unit=spec.get('values_unit'), scale=None,
                offset=None, declaration_source='user', warnings=[]), missing_tokens=[]), missing


class ChatCsvImport:
    def __init__(self, dialogue, intake):
        self.dialogue, self.intake = dialogue, intake
        self.database = intake.database
        with connect_database(self.database) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS chat_csv_review (
                session_id TEXT NOT NULL REFERENCES agent_session(id), source_ref TEXT NOT NULL,
                state_json TEXT NOT NULL, PRIMARY KEY(session_id,source_ref))''')

    def caller(self, owner):
        caller = Caller(project_id=projects.session_project(self.database, owner), session_id=owner,
                        principal='authenticated-desktop-user', channel='native-csv')
        with connect_database(self.database) as db:
            self.intake.protocol._scope(db, caller)
        return caller

    def read(self, owner, ref):
        with connect_database(self.database) as db:
            row = db.execute('SELECT state_json FROM chat_csv_review WHERE session_id=? AND source_ref=?',
                             (owner,ref)).fetchone()
        return json.loads(row[0]) if row else {}

    def has_pending(self, owner):
        with connect_database(self.database) as db:
            row = db.execute('''SELECT 1 FROM chat_csv_review WHERE session_id=?
                AND json_extract(state_json, '$.native.imported') IS NULL
                AND json_extract(state_json, '$.card.stage')='review' LIMIT 1''', (owner,)).fetchone()
        return row is not None

    def save(self, owner, ref, state):
        with connect_database(self.database) as db:
            db.execute('INSERT INTO chat_csv_review VALUES(?,?,?) ON CONFLICT(session_id,source_ref) DO UPDATE SET state_json=excluded.state_json',
                       (owner,ref,json.dumps(state,ensure_ascii=False)))

    def owns_draft(self, owner, draft_id):
        with connect_database(self.database) as db:
            return bool(db.execute("""SELECT 1 FROM chat_csv_review c JOIN csv_user_operation u
                ON u.reference=json_extract(c.state_json,'$.native.operation_ref')
                WHERE c.session_id=? AND u.session_id=c.session_id AND u.draft_id=?""",(owner,draft_id)).fetchone())

    def path(self, owner, ref):
        self.caller(owner)
        try:
            path = self.dialogue._source(self.dialogue._read(owner) or {'sources':{}},ref)
        except (ValueError, OSError):
            raise DataError('EXPERIMENT_SOURCE_INVALID','CSV 文件引用不可用，请重新选择文件。') from None
        if path.suffix.lower() != '.csv' or not path.is_file():
            raise DataError('EXPERIMENT_SOURCE_INVALID','请选择一个 CSV 文件。')
        return path

    def preview(self, owner, ref, *, expected_sha256=None, preview_rows=5, **dialect):
        path = self.path(owner,ref)
        if expected_sha256 and sha(bounded(path)) != expected_sha256:
            conflict(CHANGED)
        p = probe_csv_file(path,preview_rows=preview_rows,**dialect)
        if expected_sha256 and p['sha256'] != expected_sha256:
            conflict(CHANGED)
        return {k:p[k] for k in ('columns','preview','row_count','column_count','encoding','delimiter','header_row','sha256')}

    def retire(self, caller, native):
        if native and not native.get('imported'):
            token = native.get('review_token') or native.get('draft_token')
            self.intake.cancel_draft(caller,native['operation_ref'],token)

    def abandon_failed_preparation(self, caller, reference):
        try:
            _, draft_id, _, authorized = self.intake._operation(caller, reference)
        except DataError as error:
            if error.code != 'CSV_OPERATION_NOT_FOUND':
                raise
            return
        scope = Scope(project_id=caller.project_id, session_id=caller.session_id, draft_id=draft_id)
        if not authorized:
            document = self.intake.drafts.load(scope)
            self.intake.drafts.update(scope, document.revision, cancel=True)

    def inspect(self, owner, args, *, draft=False, expected_sha256=None):
        try:
            return self._inspect(owner, args, draft=draft, expected_sha256=expected_sha256)
        except (OSError, UnicodeError):
            raise DataError('EXPERIMENT_SOURCE_INVALID', 'CSV 文件无法读取，请核对文件和编码。') from None

    def _inspect(self, owner, args, *, draft, expected_sha256):
        ref = args.source_ref
        old = self.read(owner,ref)
        if expected_sha256 is not None:
            card = old.get('card', {})
            if card.get('stage') != 'review' or (old.get('native') or {}).get('imported'):
                conflict('当前没有可更新的 CSV 审阅卡，请重新探查。')
            if card.get('expected_sha256') != expected_sha256:
                conflict(CHANGED)
        path = self.path(owner,ref)
        patch = args.model_dump(exclude_unset=True,exclude={'source_ref'})
        dialect = {k:v for k,v in old.get('dialect',{}).items() if v is not None}
        dialect.update({k:patch.pop(k) for k in DIALECT if k in patch})
        if old and sha(bounded(path)) != old['sha256']:
            if expected_sha256 is not None:
                conflict(CHANGED)
            dialect = {k:getattr(args,k) for k in DIALECT if getattr(args,k) is not None}
        probe = probe_csv_file(path,preview_rows=0,**dialect)
        companions = ([sha(bounded(path.with_name(name))) for name in ('metadata.json', 'evidence.json')]
                      if probe['layout_kind'] == 'canonical_sa_csv_3' else None)
        changed = bool(old and (old.get('companions') != companions or old['sha256'] != probe['sha256']
                                or old['columns'] != probe['columns']
                                or any(old['dialect'][k] != probe[k] for k in DIALECT)))
        if expected_sha256 is not None and (probe['sha256'] != expected_sha256 or changed):
            conflict(CHANGED)
        summary = build_llm_probe_summary(probe,source_ref=ref)
        state = dict(old)
        state.update(sha256=probe['sha256'], columns=probe['columns'], companions=companions,
                     dialect={k:probe[k] for k in DIALECT})
        if changed:
            self.retire(caller=self.caller(owner), native=old.get('native'))
            state.update(spec={},card={},native={},changed=True)
            old = state.copy()
            patch = {}
        if not draft:
            self.save(owner,ref,state)
            return summary

        previous = state.get('spec',{})
        spec = dict(previous)
        if 'feature_col_refs_json' in patch:
            for key in ('feature_col_start','feature_col_end'):
                spec.pop(key,None)
        elif 'feature_col_start' in patch or 'feature_col_end' in patch:
            spec.pop('feature_col_refs_json',None)
        if patch.get('target_col_ref'):
            spec.pop('unlabeled_confirmed',None)
        if patch.get('unlabeled_confirmed'):
            spec.pop('target_col_ref',None)
            spec.pop('target_kind',None)
            spec.pop('target_unit',None)
        spec.update(patch)
        mapping, missing = mapping_review(probe,spec,summary)
        if state.pop('changed',False):
            missing['source_changed'] = CHANGED
        caller = self.caller(owner)
        native = old.get('native') or {}
        if native.get('imported'):
            summary.update(stage='imported', ready=False, needs_confirmation_json='[]', blocking_reasons_json='[]')
            return summary
        if native and (missing or spec != previous or state['dialect'] != old.get('dialect')):
            self.retire(caller,native)
            native = {}
        if not missing and not native:
            source = dict(mode='external',path=str(path),source_sha256=probe['sha256'])
            if probe['layout_kind']=='canonical_sa_csv_3':
                source.update(mode='canonical',metadata_path=str(path.with_name('metadata.json')),
                              evidence_path=str(path.with_name('evidence.json')))
            body = Prepare(session_id=owner,client_request_id=str(uuid4()),source=source,mapping=mapping,
                           name=spec.get('name') or '对话导入光谱表',new_import_intent=True,
                           ordinary_without_complete_batches=spec.get('ordinary_without_complete_batches'))
            _, reference, _ = self.intake.request_identity(caller, body)
            try:
                review = self.intake.prepare(caller,body)
                native = {k:review[k] for k in ('operation_ref','review_token','draft_token') if k in review}
                native['revision'] = review['draft'].get('revision')
            except (DataError,ValueError,OSError) as error:
                self.abandon_failed_preparation(caller, reference)
                code = error.code if isinstance(error,DataError) else 'CSV_INPUT_INVALID'
                missing['native_review'] = f'本机导入校验未通过（{code}），请核对列映射、输入和当前会话草稿。'
        if native and not native.get('review_token'):
            missing['native_review'] = '本机导入草稿尚未就绪，请核对批次声明及输入配置。'
        summary.update(ready=not missing and bool(native.get('review_token')),stage='review',
                       needs_confirmation_json=json.dumps(list(missing),ensure_ascii=False),
                       blocking_reasons_json=json.dumps(list(missing.values()),ensure_ascii=False))
        card = dict(summary,expected_sha256=probe['sha256'])
        if native.get('revision') is not None:
            card['draft_revision'] = native['revision']
        if summary['ready']:
            card.update(operation_ref=native['operation_ref'],review_token=native['review_token'])
        state.update(spec=spec,native=native,card=card)
        self.save(owner,ref,state)
        return summary

    def confirm(self, owner, operation, token):
        caller = self.caller(owner)
        with connect_database(self.database) as db:
            row = db.execute("""SELECT source_ref,state_json FROM chat_csv_review WHERE session_id=?
                AND json_extract(state_json,'$.card.operation_ref')=?""",(owner,operation)).fetchone()
        if not row:
            conflict('导入卡已失效，请重新审阅当前映射。')
        ref, raw = row
        state = json.loads(raw)
        card = state['card']
        if review_issue(token, card.get('review_token')):
            conflict('导入凭据已失效，请重新审阅。')
        native = state.get('native') or {}
        if native.get('imported'):
            return native['imported']
        try:
            binding, _, _ = self.intake._source(caller, self.intake._operation(caller,operation)[0])
            if str(self.path(owner, ref)) != binding['path']:
                conflict(CHANGED)
        except DataError as error:
            if error.code == 'CSV_SOURCE_CHANGED':
                conflict(CHANGED)
            raise
        try:
            receipt = self.intake.commit(caller,operation,token)
        except DataError as error:
            if error.code == 'CSV_SOURCE_CHANGED':
                conflict(CHANGED)
            raise
        dataset = receipt['dataset']
        if not dataset:
            raise DataError('CSV_IMPORT_PENDING','导入任务状态：'+receipt['task']['status']+'。请查询原任务。')
        imported = dict(stage='imported',source_ref=ref,table_id=dataset['id'],has_target=dataset['has_target'],
                        row_count=dataset['n_samples'],feature_count=dataset['n_bands'],next_intent=card['next_intent'])
        native['imported'] = imported
        self.save(owner,ref,state)
        return imported
