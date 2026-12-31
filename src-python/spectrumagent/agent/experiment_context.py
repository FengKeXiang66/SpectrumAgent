"""Request-local source aliases and safe kit-specific model context."""
import json
import re
from pathlib import Path, PureWindowsPath
from time import time

from backend.database import connect_database
from spectrumagent.data import DataError
from spectrumagent.experiments.language import PATHS
from .llm import ABSOLUTE_FRAGMENT, _json
from .experiment_arguments import IMAGE_PREVIEW
from .session_summary import draft_status, workflow_facts
from spectrumagent.experiments.session_state import project_workflow


ROW_HOLDOUT = '按行留出，未验证跨独立样品、来源或批次的泛化。'


def source_path_key(path):
    windows = PureWindowsPath(path)
    return windows if windows.is_absolute() else path


TRAINING_INPUT_TOOLS = frozenset({
    'experiments.input_inspect', 'experiments.csv_probe', 'experiments.csv_import_draft',
    'experiments.archive_split', 'experiments.pairing_preview', 'experiments.group_split_preview',
    'experiments.sampling_draft', 'experiments.draft_update',
})


def input_references(arguments, key=''):
    """Extract typed source fields only. Advice and display names cannot bind paths."""
    if isinstance(arguments, dict):
        for field, value in arguments.items():
            # SampleDefinition.mapping uses report digests, not local input aliases.
            if field != 'sample_evaluation':
                yield from input_references(value, field)
    elif isinstance(arguments, list):
        for item in arguments:
            yield from input_references(item, key)
    elif isinstance(arguments, str) and key in {
            'source_ref', 'source_refs', 'header_ref', 'roi_ref', 'data_ref', 'centers_ref',
            'image_refs', 'annotation_refs', 'train_images', 'train_annotations', 'test_images',
            'test_annotations', 'manifest', 'images', 'annotations', 'groups', 'exclusions',
            'path_refs', 'exclusions_ref'}:
        yield arguments


def _pick(data, *keys):
    return {key: data[key] for key in keys if key in data}


def _numbered(rows, requested, more, *, limit=64):
    # Never slice and re-enumerate. Include explicit references outside the first page.
    shown = [row for i, row in enumerate(rows) if i < limit or row['number'] in requested]
    meta = dict(total=len(rows), shown=len(shown), truncated=len(shown) < len(rows))
    if meta['truncated']:
        meta.update(first_items=limit, additional_numbers=[r['number'] for r in shown[limit:]], more=more)
    return shown, meta


def image_summary(document, *, with_selection=False):
    rows = document.get('workspace_selection') or []
    if not rows:
        return {'image_count': 0}
    by_ref = {row['roi_ref']: row['number'] for row in rows}
    reserved = [r['number'] for r in document.get('inference_reserve', [])]
    result = {'image_count': len(rows) + len(reserved), 'independence': '数据独立性未验证'}
    if reserved:
        result.update(inference_count=len(reserved), inference_numbers=reserved[:64])
    if report := document.get('workspace_audit'):
        result.update(independence=report['summary'], goal=report['goal'], group_count=len(report['groups']),
                      mapping_version=report['mapping_version'], missing_objects=len(report['unknown']))
    result['valid_range'] = [min([*by_ref.values(), *reserved]), max([*by_ref.values(), *reserved])]
    if not with_selection:
        result['classes_by_number'] = {str(r['number']): list(r['counts']) for r in rows[:64]}
    for role in ('train', 'test'):
        members = (document.get(role) or {}).get('members', [])
        result[role + '_count'] = len(members)
        result[role + '_numbers'] = [by_ref.get(m['roi_ref']) for m in members[:64]]
    partitions = [m['region_split'] for m in (document.get('train') or {}).get('members', []) if m.get('region_split')]
    result['shared_images'] = bool(partitions)
    if partitions:
        held = sum(len(part.get('test_ids') or ()) for part in partitions)
        total = sum(part.get('total') or 0 for part in partitions)
        no_test = document.get('test_usage') == 'none' and not document.get('test')
        result['training_regions'] = max(0, total - held)
        result['held_out_regions'] = held
        result['held_out_purpose'] = 'inference_only' if no_test else 'development_test'
        spatial = next((part.get('spatial') for part in partitions if part.get('spatial')), None)
        result['spatial_holdout_saved'] = bool(spatial)
        if spatial:
            info = {key: spatial[key] for key in ('axis', 'basis', 'position', 'test_side') if key in spatial}
            if spatial.get('overrides'):
                info['has_overrides'] = True
            result['spatial_split'] = info
    if len(rows) > 64 and not with_selection:
        result['note'] = '每侧最多列出64个编号。不得推测未展示成员。'
    return result


def _pipeline(steps):
    # Preserve explicit interval endpoints as parameter records, never a matrix.
    return [{**step, 'intervals': [dict(start_nm=lo, stop_nm=hi) for lo, hi in step['intervals']]}
            if step.get('intervals') else step for step in steps]


def plan_summary(document, params=None):
    from spectrumagent.experiments.workspace_plan import compose, summary
    from spectrumagent.experiments.conversation import draft_wavelengths
    result = summary(compose(document, params)[0] if params else document)
    result['preprocessing'] = _pipeline(result['preprocessing'])
    waves = draft_wavelengths(document)
    if waves is not None:
        result['input_bands'] = len(waves)
    return result


def _training_fields(document, requested=()):
    """Only draft parameters and safe references. Never serialize raw documents."""
    result = _pick(document, 'name', 'target_name', 'target_unit', 'additional_metrics', 'excluded_ranges_nm',
                   'split_id', 'split_seed', 'split_counts', 'split_test_uncovered', 'unapplied_requests')
    if axis := document.get('axis'):
        result['axis'] = _pick(axis, 'kind', 'role', 'start_nm', 'stop_nm', 'step_nm', 'method',
                               'declared_unit', 'train_only')
    if sample := document.get('sample_evaluation'):
        result['sample_evaluation'] = _pick(sample, 'mode', 'minimum_valid')
    for role in ('train', 'test'):
        spec = document.get(role)
        if not spec:
            continue
        side = _pick(spec, 'kind', 'source_refs', 'spectra_key', 'labels_key', 'wavelengths_key',
                     'groups_key', 'input_stage', 'wavelength_unit', 'mapping_window_nm',
                     'nearest_tolerance_nm', 'quality', 'neighborhood', 'evaluation_unit',
                     'region_method', 'erosion_radius', 'sampling_stride', 'non_overlapping',
                     'max_per_class', 'sampling_seed')
        if role == 'test' and side.get('kind') == 'roi_images' and (document.get('split_id') or document.get('workspace_selection')):
            train = result.get('train', {})
            side = {k: v for k, v in side.items() if k == 'kind' or k not in train or train[k] != v}
            side['shared_extraction'] = True
        if spec.get('members') and not document.get('workspace_selection'):
            keys = ('header_ref', 'data_ref', 'roi_ref', 'centers_ref', 'sample_id', 'batch')
            members = spec['members']
            side['members'] = [_pick(m, *keys) for i, m in enumerate(members)
                               if i < 64 or any(m.get(k) in requested for k in keys)]
            if len(side['members']) < len(members):
                side['member_page'] = dict(total=len(members), shown=len(side['members']), first_items=64,
                                           truncated=True, more='按原 S 引用核对或查看本地划分明细，禁止用部分成员替换。')
        result[role] = side
    return result


def _draft_header(train):
    if not train:
        return dict(revision=0, state='absent', active=False, ready=False, run_status='idle')
    return dict(revision=train.revision, state=draft_status(train), active=train.active, ready=train.ready,
                run_status=train.run_status, submitted=bool(train.task_id), input_kind=train.input_kind,
                task_type=train.task_type, **({'experiment_id': train.experiment_id} if train.experiment_id else {}))


EMPTY_PLAN = '当前会话尚无已保存的训练草稿。如需建立方案，请调用建稿工具保存。'


def _validation_issues(document):
    """Validate configuration fields only. Never resolve sources or inspect members during a chat read."""
    from pydantic import TypeAdapter, ValidationError
    from spectrumagent.experiments import schema
    from spectrumagent.experiments.conversation import _unmasked_wavelengths, step_output_axis
    from .model_views import location

    issues = []

    def check(prefix, validate, value):
        try:
            return validate(value)
        except ValidationError as exc:
            for error in exc.errors(include_input=False, include_context=False, include_url=False):
                parts = error['loc']
                if (error['type'] == 'missing' and (document.get('axis') or {}).get('kind') in ('saved_native', 'grid')
                        and parts in (('mapping_window_nm',), ('nearest_tolerance_nm',))):
                    # _config derives both values for native and resampled ROI data.
                    continue
                if parts and parts[0] in ('members', 'paths', 'source_refs'):
                    continue
                # Discriminated unions include the selected tag in Pydantic locations.
                if parts and isinstance(value, dict) and parts[0] in (value.get('kind'), value.get('op')):
                    parts = parts[1:]
                path = '.'.join((prefix, *map(str, parts)))
                if location(path) and path not in issues:
                    issues.append(path)

    for role in ('train', 'test'):
        spec = document.get(role) or {}
        if spec.get('kind') == 'roi_images':
            check(role, schema.ImageInput.model_validate, {k: v for k, v in spec.items() if k != 'members'})
        elif spec.get('kind') == 'npz' and not document.get('csv_selection'):
            check(role, schema.ArchiveInput.model_validate,
                  {k: v for k, v in spec.items() if k not in ('paths', 'source_refs')})
    axis = document.get('axis') or {}
    waves = _unmasked_wavelengths(document)
    # Archive-backed axes may require file access. Only check locally known wavelengths.
    if not axis or (axis.get('kind') == 'grid' and waves is None):
        issues.append('axis')
    excluded = document.get('excluded_ranges_nm') or []
    if excluded and waves is not None:
        try:
            waves = schema.masked_axis(waves, excluded)
        except (ValueError, TypeError, KeyError):
            issues.append('excluded_ranges_nm')
            waves = None
    if document.get('preprocessing'):
        step = TypeAdapter(schema.Step)
        known_axis = waves is not None
        for index, value in enumerate(document['preprocessing'], 1):
            path = f'preprocessing[{index}]'
            validated = check(path, step.validate_python, value)
            if validated is None or not known_axis:
                continue
            if isinstance(validated, schema.SG):
                try:
                    validated.check_axis(waves, excluded)
                except ValueError:
                    issues.append(path)
            waves = step_output_axis(waves, value)
    if document.get('model'):
        check('model', TypeAdapter(schema.ClassifierConfig).validate_python,
              schema.ExperimentConfig.legacy_classifier(document['model']))
    return issues[:16]


def draft_metadata(dialogue, owner, *, facts=None, compact=False, requested=(), refs=(), workspace=False):
    facts = facts or workflow_facts(dialogue, owner, include_document=True)
    train = project_workflow(facts).training_draft
    summary = _draft_header(train)
    if not train or summary['state'] == 'closed':
        if not compact:
            if train:
                summary['next_step'] = dialogue.resume_hint
            else:
                summary['plan_summary'] = EMPTY_PLAN
        return summary
    document = facts.training_document or {}
    if document.get('workspace_selection'):
        from spectrumagent.experiments.workspace_audit import refresh
        from spectrumagent.experiments.workspace_evidence import history
        document = dict(document)
        with connect_database(dialogue.database) as db:
            refresh(document, exposed=history(db, document))
    if csv := document.get('csv_selection'):
        # Class and grouping names may be literal CSV cells. Keep display values local.
        labels = {row['name']: f"类别{row['label']}" for row in document['classes']}
        document = {**document, 'classes': [dict(row, name=labels[row['name']]) for row in document['classes']]}
    summary.update(_pick(document, 'preprocessing', 'model', 'comparison', 'classes', 'test_usage', 'excluded_ranges_nm'))
    if train.active and not train.ready and (issues := _validation_issues(document)):
        summary['validation_issues'] = issues
    if not compact:
        from . import model_views as views
        summary['extraction'] = views.project(document.get('train'), views.extraction)
        summary['axis'] = views.project(document.get('axis'), views.axis)
        summary['plan'] = dialogue.describe_plan(document)
    if summary['active'] and 'draft_edit' in facts.training_missing:
        summary['next_step'] = '原实验已完成，恢复后尚未修改。可查看原结果，或修改方案生成新修订后再确认训练。'
    if document.get('workspace_selection'):
        summary['image_split'] = image_summary(document, with_selection=compact and workspace)
        if compact and not workspace:
            aliases = {row['name']: f"类别{row['label']}" for row in document.get('classes') or []}
            by_number = summary['image_split']['classes_by_number']
            for number, names in by_number.items():
                by_number[number] = [aliases[name] for name in names if name in aliases]
        if not compact:
            summary['plan'] = '\n'.join(line for line in summary['plan'].splitlines() if '：HDR ' not in line)
        elif workspace:
            rows = dialogue.workspace_selection(owner, document=document)
            selection, meta = _numbered(rows, requested, '查看本地划分卡明细。可指定原编号继续核对，勿推断未展示成员。')
            summary['workspace_selection'] = selection
            meta.pop('total')  # image_count is already authoritative.
            summary['image_split'].update(meta)
            if requested:
                versions = {r['number']: _pick(r, 'annotation_version', 'registry_version')
                            for r in document['workspace_selection'] if r['number'] in requested}
                for row in selection:
                    row.update(versions.get(row['number'], {}))
    if compact:
        if facts.training_missing:
            summary['missing'] = list(facts.training_missing)
        if train.active and dialogue.can_undo_draft(dialogue._read(owner)):
            summary['can_undo'] = True
        if 'preprocessing' in summary:
            summary['preprocessing'] = _pipeline(summary['preprocessing'])
        summary.update(_training_fields(document, refs))
    if csv:
        def counts(values):
            return {labels.get(name, '观测'): count for name, count in values.items()}
        # Holdout membership and provenance stay local, including compressed masks.
        csv = {k:v for k,v in csv.items() if k not in (
            'test_mask_hex','test_partition_sha256','split_group_counts','split_method','split_strategy')}
        from .experiment_receipts import partition_facts
        partition = partition_facts(document)
        if 'evaluation_scope' in partition:
            summary['evaluation_scope'] = partition['evaluation_scope']
        if compact:
            # The compact view already carries group_kind and both row counts.
            partition = _pick(partition, 'external_test', 'split_method', 'split_basis', 'train_groups', 'test_groups')
        summary['partition'] = partition
        selection = summary['csv_selection'] = {**csv, 'class_counts': counts(csv['class_counts'])}
        groups = selection.pop('groups')
        if compact and selection.get('split_counts') and not requested:
            if groups:
                selection['group_count'] = len(groups)
        else:
            if compact:
                groups, selection['group_page'] = _numbered(
                    groups, requested, '查看项目表划分清单或指定原组号核对。', limit=12)
            selection['groups'] = [dict(number=g['number'], counts=counts(g['counts'])) for g in groups]
        if compact:
            # Internal frozen train/test files are not editable source references.
            summary.pop('train', None)
            summary.pop('test', None)
    from spectrumagent.experiments.conversation import draft_wavelengths
    waves = draft_wavelengths(document)
    if waves is not None and len(waves):
        summary.update(wavelength_range_nm=[float(min(waves)), float(max(waves))], wavelength_count=len(waves))
        if len(waves) > 1:
            from spectrumagent.experiments.schema import grid_hint
            excluded = document.get('excluded_ranges_nm', ())
            steps = [float(b) - float(a) for a, b in zip(waves, waves[1:])]
            summary['wavelength_step_range_nm'] = [min(steps), max(steps)]
            uniform = not grid_hint(waves)
            if excluded:
                summary['uniform_within_segments'] = not grid_hint(waves, excluded)
            summary['wavelength_uniform'] = uniform
            if uniform and csv:
                last_grid = next((op for op in reversed(csv.get('axis_operations', []))
                                  if op['kind'] == 'resample'), None)
                summary['current_grid'] = dict(kind='grid', start_nm=float(waves[0]), stop_nm=float(waves[-1]),
                    step_nm=last_grid['step_nm'] if last_grid else float(waves[1] - waves[0]),
                    method=last_grid['method'] if last_grid else 'linear')
    return redact_values(summary, lambda value: ABSOLUTE_FRAGMENT.sub('本地输入源', value))


def redact_values(value, redact):
    if isinstance(value, dict):
        return {redact(key): redact_values(item, redact) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_values(item, redact) for item in value]
    return redact(value) if isinstance(value, str) else value


def recent_results(store, owner):
    """Keep references across plain Q&A until the next tool turn. A list never selects a model."""
    form = lookup = None
    listed = False
    with connect_database(store.database) as db:
        rows = db.execute("""SELECT s.tool,s.result_summary,
            COALESCE(r.turn_id,r.id)=(SELECT COALESCE(turn_id,id) FROM agent_round
                WHERE session_id=? AND status='done' ORDER BY seq DESC LIMIT 1)
            FROM agent_step s
            JOIN agent_round r ON r.id=s.round_id AND r.session_id=s.session_id
            WHERE s.session_id=? AND r.status='done' AND s.status='ok'
            AND COALESCE(r.turn_id,r.id)=(SELECT COALESCE(a.turn_id,a.id) FROM agent_round a
                WHERE a.session_id=? AND a.status='done' AND EXISTS (
                    SELECT 1 FROM agent_step step WHERE step.round_id=a.id)
                ORDER BY a.seq DESC LIMIT 1)
            AND s.tool IN ('experiments.sample_evaluation_get','experiments.sample_evaluation_update',
                           'experiments.sample_evaluation_form','experiments.history_list',
                           'experiments.explain_result','experiments.tables_list')
            ORDER BY r.seq DESC,s.seq DESC""", (owner, owner, owner))
        for name, raw, latest in rows:
            result = json.loads(raw)
            if name == 'experiments.history_list':
                listed |= bool(result.get('count'))
            elif name in ('experiments.explain_result', 'experiments.tables_list'):
                lookup = lookup or result.get('checked_model_id') or result.get('experiment_id')
            elif latest and not form and result.get('experiment_id') and 'revision' in result:
                form = _pick(result, 'experiment_id', 'revision', 'applicable')
    return form, lookup, listed


class ExperimentContext:
    def __init__(self, machine, tools, content, workflow, *, observation=False):
        self.observation = observation
        self.dialogue = machine.tools.experiment_dialogue
        self.inference = self.dialogue.inference
        self.owner = workflow.session_id
        self.names = {tool['function']['name'] for tool in tools}
        self.form, self.lookup, self.listed = None, None, False
        if 'experiments.sample_evaluation_get' in self.names or 'experiments.inference_update' in self.names:
            self.form, self.lookup, self.listed = recent_results(machine.store, self.owner)
        self.study = None
        self.archive_info = {}
        self.paths = [m['quoted'] or m['bare'] for m in PATHS.finditer(content or '')]
        self.raw = content or ''
        # Numeric references only affect list coverage, never tool or rule selection.
        text = PATHS.sub(' ', self.raw)
        self.requested = {int(n) for n in re.findall(r'(?<!\d)\d{1,9}(?!\d)', text)}
        from .context import ordinal
        self.requested.update(ordinal(value) for value in re.findall(r'[一二三四五六七八九]十[一二三四五六七八九]?', text))
        self.requested_refs = {ref.upper() for ref in re.findall(r'(?<![a-z0-9])[si]\d+(?![a-z0-9])',
                                                                 text, re.I)}
        self.field_aliases = {}
        self.csv_names = set()
        self.probed_csv = {}
        self.captured = set()
        self.image_read_only = False
        self.edit = self.initial_training = self.preflight = None
        if not observation and not machine.tools.work and 'experiments.draft_get' in self.names:
            from .experiment_authorization import pin
            state = pin(self)
            # A concurrent replacement after machine_facts cannot reuse displayed numbering.
            if (state['record'].get('revision', 0) == workflow.training_revision and
                    state['record'].get('document', {}) == (workflow.training_document or {}) and
                    state['record'].get('sources', {}) == (workflow.training_sources or {})):
                self.initial_training = state
        self.sampling_binding = None
        self.sample_alias = None
        if 'experiments.sampling_draft' in self.names:
            from spectrumagent.extraction.sampling import confirmed_versions, intake_scope
            with connect_database(self.dialogue.database) as db:
                self.sampling_binding = dict(token=workflow.sampling_review,
                    batch=intake_scope(workflow.intake_document), saved=confirmed_versions(db,workflow.project_id),
                    canvas=getattr(machine,'sampling_cubes',None), stamp=getattr(machine,'sampling_stamp',None))
            if workflow.sampled_table:
                from uuid import uuid4
                table=workflow.sampled_table['table_id']
                self.sample_alias=(table,str(uuid4()))
                if (not (workflow.training and workflow.training.active)
                        and self.sampling_binding['canvas'] is None and workflow.sampled_table.get('purpose')!='export'):
                    self.sampling_binding.update(table=table,revision=workflow.sampled_table.get('preset_revision',0))
        self.refresh(workflow)
        self.previous_inference = (self.infer or {}).get('document', {})

    def refresh(self, facts):
        """One fact projection shared by the catalogue and messages. No input capture."""
        from .workflow_rules import training_inspectable
        self.kits, self.groups, self.reasons, self.blocked = set(), set(), set(), set()
        self.workspace_revision = self.pending_split = self.projected = None
        self.expired_preview = False
        self.infer = self.inference.read(self.owner) if 'experiments.inference_get' in self.names else None
        self.closed_inference = bool(self.infer and (self.infer['run_id'] or not self.infer['active']))
        self.sources = {'experiment': facts.training_sources or {}, 'inference': (self.infer or {}).get('sources', {})}
        self.csv_names.update(PureWindowsPath(path).name for path in self.paths if path.lower().endswith('.csv'))
        if 'experiments.draft_get' not in self.names:
            return
        train = facts.training
        document = facts.training_document or {}
        workspace = bool(document.get('workspace_selection'))
        inspectable = train and training_inspectable(active=train.active, status=train.run_status)
        busy = {t.domain for t in facts.tasks if t.status in ('queued', 'running')}
        if train and train.run_status in ('queued', 'running'):
            busy.add('training')
        if workspace and inspectable and IMAGE_PREVIEW in self.names:
            from spectrumagent.experiments import image_preview
            self.workspace_revision = train.revision
            with connect_database(self.dialogue.database) as db:
                card = image_preview.latest(db, self.owner)
            if card.get('split_revision') == train.revision and card.get('expires_at', 0) > time():
                self.pending_split = {k: card[k] for k in (
                    'plan_ref', 'combined', 'preview_mode', 'goal', 'requested_test', 'can_apply', 'issue',
                    'no_change', 'parameters_valid', 'independence', 'risk', 'conflict_count', 'missing_objects',
                    'missing_batches', 'evaluation_limit', 'study_notice', 'proposed_train', 'proposed_test',
                    'missing_train', 'missing_test', 'inspect_only') if k in card}
                if card.get('split_details_json'):
                    details = json.loads(card['split_details_json'])
                    previous = details.get('request', {})
                    if previous.get('mode') == 'group':
                        self.pending_split.update(_pick(previous, 'fraction', 'seed'))
                    numbers = details.get('requested', [])
                    if numbers:
                        self.pending_split['test_numbers'] = numbers
                    if card.get('combined'):
                        self.pending_split['parameters'] = plan_summary(document, previous['params'])
                        self.pending_split['changed_fields'] = [item['field'] for item in details['changes']]
                        problems = details.get('parameter_issues', [])
                        self.pending_split.update(test_usage=details.get('test_usage'), issue_count=len(problems),
                            parameter_issues=[_pick(item, 'field', 'code', 'reason', 'allowed', 'next_action',
                                                   'recommendation') for item in problems[:4]])
            elif card.get('combined'):
                self.pending_split = {'expired': True, 'issue': image_preview.STALE}
            elif card.get('plan_ref'):
                # Report expired single-split receipts without changing admission.
                self.expired_preview = True
        else:
            self.blocked.add(IMAGE_PREVIEW)
        if busy & {'training', 'study'}:
            self.blocked.update({IMAGE_PREVIEW, 'experiments.workspace_split', 'experiments.workspace_training_prepare',
                                 'experiments.csv_training_prepare', 'experiments.csv_split', 'experiments.archive_split',
                                 'experiments.study_prepare', 'experiments.paired_training_prepare'})
            self.blocked.update({'experiments.draft_update', 'experiments.draft_resume', 'experiments.draft_cancel',
                                 'experiments.study_adopt', 'experiments.reuse_bands', 'experiments.study_cancel'})
        if (self.pending_split or {}).get('plan_ref'):
            self.reasons.add('candidate')

        # Admission is based on live objects. Only a typed operation narrows the turn.
        from .workflow_rules import training_editable
        editable = training_editable(dict(active=train.active, run_status=train.run_status,
                                          revision=train.revision, document=document)) if train else False
        if document and not editable:
            self.blocked.update({'experiments.workspace_split', 'experiments.reuse_bands'})
        if not train or not train.active:
            self.blocked.add('experiments.draft_cancel')
        selected_archive = (self.initial_training['selected'][0]
                            if self.initial_training and self.initial_training['selected'] else None)
        focus = bool(facts.focus and facts.focus[0] == 'experiment')
        has_explicit_uuid = bool(re.search(
            r'[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}', PATHS.sub(' ', self.raw)))
        if not document and not focus and not selected_archive and not has_explicit_uuid:
            self.blocked.add('experiments.draft_resume')
        if not facts.preview:
            self.blocked.add('experiments.study_cancel')
        if not self.infer or self.closed_inference or 'inference' in busy:
            self.blocked.add('experiments.inference_cancel')
        if self.image_read_only:
            self.reasons.add('workspace_preview')

        def select(group, reason):
            self.groups.add(group)
            self.reasons.add(reason)

        if (focus or selected_archive) and not document:
            # A selected archive is an editable source in its own right. The
            # service still validates ownership and restores a new revision.
            select('draft', 'archive_focus')
        if not document and facts.has_saved_annotations and not self.paths and not (focus or selected_archive):
            select('inputs', 'saved_annotations')
            if (facts.intake and facts.intake.stage == 'imported' and facts.intake.ready_count
                    and not facts.sampling):
                select('sampling', 'saved_annotations')
        if self.sampling_binding and self.sampling_binding['canvas'] is not None:
            select('sampling', 'saved_annotations')
        if facts.sampled_table and not document and not self.paths and not (focus or selected_archive):
            select('inputs', 'sampled_table')
            if self.sampling_binding and self.sampling_binding.get('table'):
                select('sampling', 'sampled_table')
        if train and train.active:
            select('draft', 'training')
            if workspace:
                select('workspace', 'workspace')
            if train.input_kind == 'csv':
                select('inputs', 'csv_draft')
        if train and document and not train.active:
            select('draft', 'inactive_training')
        if editable and document.get('train') and document.get('model') and not busy & {'training','study'}:
            select('study', 'training')
        if facts.preview or facts.latest_study:
            select('study', 'study')
        if facts.sampling == 'review' or facts.pairing_pending or facts.split_pending:
            select('sampling', 'sampling' if facts.sampling == 'review' else 'external')
        if any(card.pending for card in facts.imports):
            select('inputs', 'csv_import')
        # A successful re-probe invalidates the old card. Keep discovery only
        # for this request and only while the verified local reference survives.
        if any(self.sources['experiment'].get(ref) == path for ref, path in self.probed_csv.items()):
            select('inputs', 'csv_probe')
        if not document and any(not path.lower().endswith('.csv') for path in self.sources['experiment'].values()):
            select('inputs', 'inspection')
        if self.paths:
            select('inputs', 'attachment')
        # Pairs of external sources can be images and annotations. Offer both
        # workflows; only the model can choose pairing or grouped splitting.
        if ((self.paths or not document)
                and len(set(self.paths) | set(self.sources['experiment'].values())) >= 2):
            select('sampling', 'attachment')
        if self.groups:
            self.kits.add('experiment')
        if self.form or facts.focus or train and train.experiment_id and not train.active:
            self.kits.add('results')
            self.reasons.add('result')
        from spectrumagent.experiments.inference_dialogue import UUID
        if self.listed or self.lookup or self.infer and (not self.closed_inference or UUID.search(self.raw)):
            self.kits.add('inference')
            self.reasons.add('inference')
        # The same local attachment can supply training or inference. Offer
        # both scoped sets of aliases. Only a validated call binds the input.
        if self.paths:
            self.kits.add('inference')

        # Keep archive restoration and diagnostic reads available. Service-level
        # checks still decide whether a particular mode, source or revision is valid.
        if document or not facts.has_saved_annotations:
            self.blocked.add('experiments.workspace_training_prepare')
        if not workspace and not (focus and not document):
            self.blocked.add('experiments.workspace_split')
        # The preceding call in the same batch can create the CSV draft.
        # split_csv checks the live selection and verifies its revision on save.
        if not facts.pairing_ready:
            self.blocked.add('experiments.paired_training_prepare')
        if not self.paths and not self.sources['experiment']:
            self.blocked.update({'experiments.input_inspect', 'experiments.archive_split'})
            if not facts.pairing_ready:
                self.blocked.add('experiments.pairing_preview')
            if not facts.split_available:
                self.blocked.add('experiments.group_split_preview')
        if not any(p.lower().endswith('.csv') for p in [*self.paths, *self.sources['experiment'].values()]):
            self.blocked.update({'experiments.csv_probe', 'experiments.csv_import_draft'})

    def project_sources(self, kits):
        from spectrumagent.experiments.language import source_aliases
        if not self.image_read_only:
            if 'experiment' in kits and 'experiment' not in self.captured:
                self.sources['experiment'] = source_aliases(self.sources['experiment'], self.paths, 'S')
            if 'inference' in kits and 'inference' not in self.captured and (self.paths or not self.infer):
                if self.closed_inference:
                    # Restart creates a separate source namespace. Its staged
                    # references must match the IDs restart() will actually save.
                    self.sources['inference'] = source_aliases({}, self.paths, 'I')
                else:
                    self.projected = self.inference.projected_input(self.owner, self.raw, self.infer)
                    self.sources['inference'] = self.projected['sources']
        self.csv_names.update(PureWindowsPath(path).name for refs in self.sources.values()
                              for path in refs.values() if path.lower().endswith('.csv'))

    def remember_fields(self, name, result):
        """Only the current request's successful, authorized inspection can issue aliases."""
        from .model_views import decode
        inference = name == 'experiments.inference_inspect'
        namespace = 'inference' if inference else 'experiment'
        ref = result.get('source_ref')
        path = self.sources[namespace].get(ref)
        if not path:
            return
        prefix = '' if inference else 'file_1_'
        aliases = {f'@F{i}': result.get(f'{prefix}field_{i}_name') for i in range(1, 13)}
        columns = decode(result.get('csv_columns_json'))
        if isinstance(columns, list) and len(columns) <= 512:
            aliases.update({f'@C{i}': c for i, c in enumerate(columns, 1)})
        self.field_aliases[namespace, ref] = (path, aliases)

    def resolve_fields(self, name, args):
        """Bind before validation, authorization and dispatch. Never substitute across sources."""
        updated = False
        if self.sample_alias and name.startswith('experiments.'):
            table, alias = self.sample_alias
            for field in ('table_id', 'test_table_id'):
                if args.get(field) == alias:
                    args[field] = table
                    updated = True
            source = args.get('input')
            if isinstance(source, dict) and alias in (source.get('table_ids') or ()):
                source['table_ids'] = [table if v == alias else v for v in source['table_ids']]
                updated = True
        if name not in ('experiments.archive_split', 'experiments.draft_update', 'experiments.inference_update'):
            return updated
        inference = name == 'experiments.inference_update'
        namespace = 'inference' if inference else 'experiment'
        for spec in ([args] if name == 'experiments.archive_split' else
                     [args.get(k) for k in (('input',) if inference else ('train', 'test'))]):
            if not isinstance(spec, dict):
                continue
            refs = spec.get('path_refs') or spec.get('source_refs') or [spec.get('source_ref')]

            def resolve(value, prefix):
                nonlocal updated
                if not isinstance(value, str) or not value.startswith(prefix):
                    return value
                resolved = set()
                for ref in refs:
                    path, aliases = self.field_aliases.get((namespace, ref), (None, {}))
                    field = aliases.get(value)
                    if (not path or path != self.sources[namespace].get(ref)
                            or not isinstance(field, str) or not 0 < len(field) <= 256):
                        raise DataError('TOOL_ARGS_INVALID', '请重新核对当前来源和字段引用。')
                    resolved.add(field)
                if len(resolved) != 1:
                    raise DataError('TOOL_ARGS_INVALID', '不同来源字段不一致，请分别核对。')
                updated = True
                return resolved.pop()

            for key in ('spectra_key', 'wavelengths_key', 'labels_key', 'groups_key'):
                if key in spec:
                    spec[key] = resolve(spec[key], '@F')
            if spec.get('spectral_columns'):
                spec['spectral_columns'] = [resolve(c, '@C') for c in spec['spectral_columns']]
        return updated

    def verify_sources(self, db):
        from .experiment_authorization import snapshot
        if snapshot(db, self.dialogue, self.owner) != self.initial_training:
            raise DataError('EXPERIMENT_DRAFT_CONFLICT', '输入或方案已更新，请重新核对。')

    def sources_bound(self, db):
        from .experiment_authorization import snapshot
        self.initial_training = snapshot(db, self.dialogue, self.owner)

    def bind(self, name, arguments):
        """Called only for an admitted source operation, after batch and scope checks."""
        if self.image_read_only:
            return
        if name in {'experiments.inference_inspect', 'experiments.inference_update'}:
            if 'inference' in self.captured:
                return
            if name == 'experiments.inference_inspect':
                path = self.sources['inference'].get(arguments['source_ref'])
                if path not in self.paths:
                    return
                if self.closed_inference:
                    self.inference.request_restart(self.owner, self.raw, online=True, expected=self.infer)
                    return {'restart_requested': True}
            if self.projected:
                if name == 'experiments.inference_update' and arguments['expected_revision'] != self.projected['revision']:
                    raise DataError('INFERENCE_DRAFT_CONFLICT', '请核对推理输入绑定后的修订号。',
                                    latest_revision=self.projected['revision'],
                                    reason_code='inference_revision_changed')
                self.inference.capture(self.owner, self.raw, expected=self.projected)
                self.captured.add('inference')
            return
        if 'experiment' in self.captured or not self.paths:
            return
        if name in TRAINING_INPUT_TOOLS:
            refs = self.sources['experiment']
            if any(refs.get(ref) in self.paths for ref in input_references(arguments)):
                self.dialogue.capture(self.owner, self.raw, pairing=True, expected_sources=refs, edit=self.edit,
                                      binding=None if self.edit else self)
                self.captured.add('experiment')

    def _candidate(self):
        if not self.pending_split:
            return {'expired': True} if self.expired_preview else None
        # Argument validation still uses the original receipt's requested_test.
        view = dict(self.pending_split)
        if 'test_numbers' in view:
            view.pop('requested_test', None)
            numbers = view['test_numbers']
            if len(numbers) > 64:
                view['test_numbers'] = [n for i, n in enumerate(numbers) if i < 64 or n in self.requested]
                view['test_page'] = dict(total=len(numbers), shown=len(view['test_numbers']), first_items=64,
                                         truncated=len(view['test_numbers']) < len(numbers),
                                         more='查看预览卡明细。续改省略划分即可完整继承，勿用局部编号替换。')
        return view

    def _spatial_preview(self, revision):
        from spectrumagent.experiments.spatial_split import latest
        if card := latest(self.dialogue, self.owner, revision):
            settings = json.loads(card['spatial_json'])
            count = len(settings.pop('overrides', {}) or {})
            return dict(settings, has_overrides=bool(count), override_count=count)

    def _workspace(self, facts):
        document = facts.training_document or {}
        data = _draft_header(facts)
        data['pending_image_preview'] = self._candidate()
        busy = [task.domain for task in facts.tasks
                if task.domain in ('training', 'study') and task.status in ('queued', 'running')]
        if busy:
            data['blocked_by_tasks'] = busy
        if not (data['active'] and document.get('workspace_selection')):
            data['blocked'] = '缺少活动工作台清单'
            return data
        draft = draft_metadata(self.dialogue, self.owner, facts=facts, compact=True,
                               requested=self.requested, workspace=True)
        data.update(current=draft['image_split'], workspace_selection=draft['workspace_selection'],
                    parameters=plan_summary(document), test_usage=draft.get('test_usage'))
        data.update(_pick(draft, 'axis', 'wavelength_range_nm', 'wavelength_step_range_nm',
                          'uniform_within_segments', 'validation_issues'))
        if preview := self._spatial_preview(facts.training_revision):
            data['spatial_preview'] = preview
        from .workflow_rules import training_editable
        if facts.training and not training_editable(dict(
                active=facts.training.active, run_status=facts.training.run_status,
                revision=facts.training.revision, document=document)):
            data['inspect_only'] = True
        if facts.training_missing:
            data['missing'] = list(facts.training_missing)
        return data

    def _study(self, facts, data):
        if facts.preview:
            if not self.study or self.study['study_preview_id'] != facts.preview.study_id:
                self.study = self.dialogue.study.draft_summary(self.owner)
            if self.study and self.study['study_preview_id'] == facts.preview.study_id:
                data['study_draft'] = _pick(self.study, 'training_revision', 'folds', 'grouping',
                                            'evaluation_target', 'spec', 'archive_id')
                data['study_draft'].update(candidate_count=facts.preview.candidate_count,
                                           exploratory=facts.preview.exploratory)
        if facts.preview and 'study_draft' not in data:
            data['study_draft'] = {'status': '预览版本已变化，须重新核对'}
        if latest := facts.latest_study:
            data['latest_study'] = dict(study_id=latest.study_id, status=latest.status,
                                        candidate_count=latest.candidate_count, training_revision=facts.study_revision)

    def _experiment(self, request, facts):
        groups, names = request.offer.groups, request.names
        data = {}
        if ((groups & {'workspace', 'draft', 'study'} and names & {'experiments.draft_get', 'experiments.draft_update'})
                or 'inputs' in groups and 'experiments.csv_split' in names and (facts.training_document or {}).get('csv_selection')):
            view = draft_metadata(self.dialogue, self.owner, facts=facts, compact=True,
                                  requested=self.requested, refs=self.requested_refs, workspace='workspace' in groups)
            if 'workspace' in groups and view.get('workspace_selection'):
                if candidate := self._candidate():
                    view['pending_image_preview'] = candidate
                if 'experiments.workspace_split' in names and (preview := self._spatial_preview(facts.training_revision)):
                    view['spatial_preview'] = preview
            data['experiment_draft'] = view
        elif 'inputs' in groups:
            data['experiment_draft'] = _draft_header(facts.training)
        if 'inputs' in groups and names & {'experiments.csv_probe','experiments.csv_import_draft',
                                            'experiments.workspace_training_prepare'}:
            intake = {}
            if facts.imports:
                cards = [i for index, i in enumerate(facts.imports)
                         if index < 16 or i.pending or i.source_ref in self.requested_refs or
                         (i.table_id and i.table_id in self.raw)]
                intake['csv'] = [dict(source_ref=i.source_ref, pending=i.pending, ready=i.ready,
                                      table_id=i.table_id) for i in cards]
                if len(cards) < len(facts.imports):
                    page = dict(total=len(facts.imports), shown=len(cards), first_items=16, truncated=True,
                                includes='所有待审阅和本轮引用')
                    page['more'] = ('experiments.tables_list 核对项目表' if 'experiments.tables_list' in names
                                    else '查看项目光谱表清单')
                    intake['csv_page'] = page
            if facts.intake and 'experiments.workspace_training_prepare' in names:
                item = facts.intake
                intake['workspace'] = dict(stage=item.stage, imported=item.imported_count, saved=item.ready_count,
                                           paired=item.paired_count, missing_labels=item.missing_labels)
            if intake:
                data['experiment_inputs'] = intake
        if 'inputs' in groups and facts.sampled_table and names & {'experiments.csv_training_prepare','experiments.data_profile'}:
            data.setdefault('experiment_inputs', {})['sampled_table']=facts.sampled_table
        if 'sampling' in groups:
            data['sampling_state'] = dict(status=facts.sampling, pairing_pending=facts.pairing_pending,
                                          pairing_ready=facts.pairing_ready, split_pending=facts.split_pending,
                                          split_available=facts.split_available)
            if facts.pairing_ready and facts.pairing_preview_id:
                data['sampling_state'].update(pairing_preview_id=facts.pairing_preview_id, replay_id=facts.replay_id)
            if facts.sampling_spec and 'experiments.sampling_draft' in names:
                spec = facts.sampling_spec
                plan = _pick(spec, 'target_kind', 'method', 'step', 'patch_size', 'max_per_class', 'max_per_region',
                             'seed', 'finite_spectrum', 'radius', 'minimum_retained_pixels', 'n_clusters',
                             'metric', 'representative', 'image_refs', 'annotation_refs')
                if spec.get('purpose'):
                    plan['purpose']=spec['purpose']
                if spec.get('cube_ids'):
                    plan['cube_count'] = len(spec['cube_ids'])
                if spec.get('export_npz'):
                    plan['export_npz']=True
                if facts.sampling_missing:
                    plan.pop(facts.sampling_missing,None)
                    data['sampling_state']['missing']=facts.sampling_missing
                data['sampling_state']['plan'] = plan
                if facts.patch_estimate:
                    data['sampling_state']['patch_estimate'] = facts.patch_estimate
            if facts.sampling_draft:
                data['sampling_state']['revision'] = facts.sampling_draft[1]
        if 'study' in groups and any(name.startswith('experiments.study_') for name in names):
            self._study(facts, data)
        if facts.focus and facts.focus[0] == 'experiment' and not facts.training_document and 'results' not in request.offer.kits:
            data['focused_experiment_id'] = facts.focus[1]
        request.fact('experiment.facts', data)

    def _archive(self, identifier):
        """Read successful result metadata once per turn, including shared inference focus."""
        if not identifier:
            return {}
        if identifier not in self.archive_info:
            try:
                result = self.dialogue.service.get(identifier)
            except DataError as error:
                if error.code not in {'EXPERIMENT_NOT_FOUND', 'RESOURCE_NOT_FOUND'}:
                    raise
                return {}
            except (OSError, ValueError):
                return {}
            if result.get('status') != 'succeeded':
                return {}
            config = result['config']
            train = config.get('train') or {}
            from spectrumagent.experiments.archive import holdout_summary
            capabilities = holdout_summary(config)
            if reserved := (config.get('workspace_evidence') or {}).get('inference_reserve'):
                capabilities.update(reserved_images_available=True, reserved_image_count=len(reserved))
            self.archive_info[identifier] = dict(
                experiment_id=result['experiment_id'], kind=config['model'].get('kind', 'plsda'),
                task_type=config.get('task_type', 'classification'),
                preprocessing=_pipeline(config.get('preprocessing', [])),
                capabilities=capabilities,
                train=_pick(train, 'neighborhood', 'evaluation_unit', 'input_stage',
                            'wavelength_unit', 'mapping_window_nm', 'nearest_tolerance_nm', 'quality'))
        return self.archive_info[identifier]

    def _results(self, request, facts):
        data = {}
        if facts.focus and facts.focus[0] == 'inference':
            data['inference_focus'] = dict(model_id=facts.focus[1], run_id=facts.focus[2])
            identifier = self.dialogue.selected(self.owner) or (facts.training.experiment_id if facts.training else None)
            if archive := self._archive(identifier):
                data['session_experiment_id'] = archive['experiment_id']
        else:
            identifier = facts.focus[1] if facts.focus else self.dialogue.selected(self.owner)
            if not identifier and facts.training:
                identifier = facts.training.experiment_id
            if archive := self._archive(identifier):
                data.update(current_experiment_id=archive['experiment_id'], current_model_kind=archive['kind'])
        if self.form and 'experiments.sample_evaluation_get' in request.names:
            data['sample_evaluation_form'] = self.form
        request.fact('results.facts', data)

    def _inference(self, request, facts):
        # Use the row already read by refresh. Full artifact validation belongs to
        # inference_get and submission, not repeated prompt construction.
        row = self.infer or {}
        doc = row.get('document') or {}
        view = dict(revision=row.get('revision', 0), editable=not self.closed_inference,
                    model_id=doc.get('model_id'), run_id=row.get('run_id'))
        if facts.inference and facts.inference.revision == view['revision']:
            view.update(ready=facts.inference.ready, run_status=facts.inference.run_status,
                        missing=list(facts.inference_missing))
            if facts.inference.ready and row.get('review') and row['reviewed_revision'] == view['revision']:
                inputs = json.loads(row['review']).get('csv_inputs', [])
                if inputs:
                    view.update(reviewed_tables=len(inputs), tables_with_matching_truth=sum(
                        item['has_truth'] for item in inputs))
                    if len(inputs) == 1:
                        view.update(inputs[0].get('row_counts', {}))
        model = self._archive(view['model_id'])
        if model:
            train = model['train']
            view.update(task_type=model['task_type'], model_neighborhood=train.get('neighborhood'),
                        model_evaluation_unit=train.get('evaluation_unit'))
            view['archived_preprocessing'] = model['preprocessing']
        elif view['model_id']:
            view['model_issue'] = '归档模型当前无法核验，先核对原模型，不自动替换。'
        if spec := doc.get('input'):
            view['input'] = _pick(spec, 'kind', 'source_refs', 'path_refs', 'table_ids', 'spectra_key',
                                  'wavelengths_key', 'wavelength_unit', 'input_stage', 'neighborhood',
                                  'evaluation_unit', 'mapping_window_nm', 'nearest_tolerance_nm', 'quality',
                                  'foreground', 'exclusions_ref', 'exclusions', 'encoding', 'region')
            if spec.get('kind') == 'envi':
                if model:
                    view['training_defaults'] = _pick(model['train'], 'wavelength_unit', 'mapping_window_nm',
                                                      'nearest_tolerance_nm', 'quality')
                try:
                    probe = self.inference.probe_result(self.owner, row=row)
                except DataError as error:
                    if error.code != 'INFERENCE_PROBE_REQUIRED':
                        raise
                else:
                    if probe['current']:
                        view['foreground_suggestion'] = probe['suggestion']
                        view['probe_id'] = probe['probe_id']
            for key in ('spectral_columns', 'wavelengths_nm'):
                if key in spec and spec[key] is not None:
                    if key == 'wavelengths_nm' and len(spec[key]) <= 64:
                        view['input'][key] = spec[key]
                    else:
                        view['input'][key + '_count'] = len(spec[key])
                        view['input']['columns_note'] = '未列出完整列定义，保留原绑定，不能按列序号补造波长。'
            if self.closed_inference and self.paths:
                # The previous run remains immutable. Do not associate its
                # source selectors with the new request's local aliases.
                view['input'].pop('source_refs', None)
                view['input'].pop('path_refs', None)
                view['input'].pop('exclusions_ref', None)
                view['input']['state'] = '只读历史输入。本轮 I 编号仅指新输入。'
        data = {'inference_draft': view}
        # Report each source separately. A selected report and the last
        # training run need not identify the same model.
        choices = {}
        if self.lookup:
            choices['last_queried'] = self.lookup
        if facts.focus:
            choices['focused'] = facts.focus[1]
        if facts.training and facts.training.experiment_id:
            choices['session_training'] = facts.training.experiment_id
        if choices:
            refs, capabilities = {}, {}
            for role, identifier in choices.items():
                info = self._archive(identifier)
                if not info:
                    continue
                refs[role] = identifier
                if info['capabilities']:
                    capabilities[role] = info['capabilities']
            if refs:
                data['model_references'] = refs
            if capabilities:
                data['model_inference_sources'] = capabilities
        if self.projected:
            data['input_revision'] = self.projected['revision']
            if (projected_model := self.projected['document'].get('model_id')) != view['model_id']:
                data['input_model_id'] = projected_model
        request.fact('inference.facts', data)

    def _source_page(self, refs, bound, pages, kind):
        if len(refs) <= 64:
            return refs
        paths = set(self.paths)
        shown = {ref: path for i, (ref, path) in enumerate(refs.items())
                 if i < 64 or path in paths or ref in self.requested_refs or ref in bound}
        if len(shown) < len(refs):
            pages[kind] = dict(total=len(refs), shown=len(shown), first_items=64, truncated=True,
                               more='保留本轮与方案引用。可按原始 S 或 I 编号继续核对，勿猜未列来源。')
        return shown

    def system(self, request, facts):
        from .experiment_prompts import rules
        rules(request, self, facts)
        if request.read_only:
            request.fact('workspace.facts', {'workspace_split': self._workspace(facts)})
            return
        sources, pages = {}, {}
        if request.offer.groups:
            self._experiment(request, facts)
            if request.offer.groups & {'inputs', 'sampling', 'draft'}:
                refs = self.sources['experiment']
                if (facts.training_document or {}).get('csv_selection') or (
                        (facts.training_document or {}).get('workspace_selection')
                        and not request.offer.groups & {'inputs', 'sampling'}):
                    refs = {ref: path for ref, path in refs.items()
                            if path in self.paths or ref in self.requested_refs}
                if refs:
                    bound = {card.source_ref for card in facts.imports if card.pending}
                    bound.update(input_references(facts.sampling_spec or {}))
                    doc = facts.training_document or {}
                    for role in ('train', 'test'):
                        bound.update((doc.get(role) or {}).get('source_refs') or [])
                    refs = self._source_page(refs, bound, pages, 'experiment')
                    sources.update(self.dialogue.source_summary(self.owner, sources=refs))
        if 'results' in request.offer.kits:
            self._results(request, facts)
        if 'inference' in request.offer.kits:
            self._inference(request, facts)
            bound = set(input_references((self.infer or {}).get('document') or {}))
            refs = self._source_page(self.sources['inference'], bound, pages, 'inference')
            sources.update({ref: '目录' if Path(path).is_dir() else Path(path).suffix.lower().lstrip('.')
                            for ref, path in refs.items()})
        if sources:
            data = {'input_sources': sources}
            if pages:
                data['source_pages'] = pages
            request.fact('sources.facts', data)

    def redact(self, value):
        # Replace complete captured paths before masking any other path, including
        # UNC paths and paths in older tool receipts.
        if '/' in value or '\\' in value:
            refs = {}
            for paths in self.sources.values():
                for ref, path in sorted(paths.items(), key=lambda item: -len(item[1])):
                    value = value.replace(json.dumps(path, ensure_ascii=False)[1:-1], ref).replace(path, ref)
                    refs.setdefault(source_path_key(path), ref)
            if refs:
                value = PATHS.sub(lambda match: refs.get(source_path_key(match['quoted'] or match['bare']), match[0]), value)
            value = ABSOLUTE_FRAGMENT.sub('本地输入源', value)
        for name in sorted(self.csv_names, key=len, reverse=True):
            if name.lower() in value.lower():
                value = re.sub(re.escape(name), '本地 CSV 文件', value, flags=re.I)
        return value

    def messages(self, messages, raw, kits):
        refs = {}
        for kit, sources in self.sources.items():
            if kit in kits:
                for ref, path in sources.items():
                    refs.setdefault(source_path_key(path), {}).setdefault(kit, ref)

        def label(match):
            roles = refs.get(source_path_key(match['quoted'] or match['bare']), {})
            if len(roles) == 2:
                return f"同一输入源（推理引用 {roles['inference']}；实验引用 {roles['experiment']}）"
            return next(iter(roles.values()), '本地 CSV 输入源' if (match['quoted'] or match['bare']).lower().endswith('.csv') else '本地输入源')

        safe = PATHS.sub(label, raw)
        # The loop appends this turn's tool exchanges after the current user message.
        user = max(i for i, message in enumerate(messages) if message['role'] == 'user')
        messages[user] = {'role': 'user', 'content': self.redact(safe)}
        return [self._scrub_message(message) for message in messages]

    def _scrub_message(self, message):
        clean = dict(message)
        # Protocol replay is checked intact by the gateway. Never mask a
        # private path piecemeal or transform a formula in that field.
        for key in ('content',):
            value = clean.get(key)
            if isinstance(value, str):
                clean[key] = self.scrub_json(value)
        # Keep replayed tool arguments intact. The gateway rejects unsafe
        # calls rather than turning their values into different arguments.
        return clean

    def scrub_json(self, text):
        try:
            value = json.loads(text)
        except ValueError:
            return self.redact(text)

        return _json(redact_values(value, self.redact))
