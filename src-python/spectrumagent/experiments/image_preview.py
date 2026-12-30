"""Read-only workspace plans. Only the latest local receipt can be applied."""
from copy import deepcopy
import csv
import hashlib
import json
from time import time
from uuid import uuid4

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.parameter_feedback import issue_summary
from .admission import scope
from .inputs import file_snapshot
from .workspace_training import image_plan, save_split
from . import workspace_audit as audit, workspace_evidence as evidence, workspace_plan

TOOL = 'experiments.workspace_split_preview'
CLOSED = 'experiments.workspace_split_closed'
RISK = '数据独立性未验证。不同图片可能来自同一实物或批次。'
REQUIRED = '当前没有可编辑的工作台图片清单。请先从已保存标注建立或恢复工作台训练草稿。'
STALE = '划分预览已失效，草稿、来源或当前预览可能已变化。请重新预览。'
BUSY = '训练或寻优正在运行，请等待任务结束后重新预览。'
LIFETIME = 30 * 60


def _require_session(db, owner):
    projects.require(db, 'session', owner)
    if (scope(db, owner) or [None])[0] != 'global':
        raise DataError('SESSION_SCOPE_MISMATCH', '请在项目全局会话中操作划分预览。')


def latest(db, owner, preview_id=None):
    _require_session(db, owner)
    # A diagnostic audit or a failed attempt does not replace a pending candidate.
    # The last audit can still be used as the parent of a UI re-preview.
    rows = db.execute('''SELECT tool,result_summary FROM agent_step WHERE session_id=?
        AND tool IN (?,?,'experiments.draft_cancelled') AND status='ok'
        AND (tool<>? OR json_extract(result_summary,'$.discarded')=1
             OR json_extract(result_summary,'$.split_details_json') IS NOT NULL)
        ORDER BY seq DESC''', (owner, TOOL, CLOSED, TOOL))
    card = {}
    for index, (tool, summary) in enumerate(rows):
        if tool != TOOL:
            break
        current = json.loads(summary)
        if current.get('discarded'):
            break
        if current.get('preview_mode') != 'audit' or (
                index == 0 and preview_id and current.get('split_preview_id') == preview_id):
            card = current
            break
    if preview_id and card.get('split_preview_id') != preview_id:
        raise DataError('INVALID_SPLIT', STALE, reason_code='spatial_preview_stale')
    return card


def _state(dialogue, db, owner, *, inspect=False, querying=False, prior_to_preview=None):
    _require_session(db, owner)
    dialogue._check_training_change(db, owner)
    record, _, study, _ = dialogue._training_state(owner, db)
    from spectrumagent.agent.workflow_rules import training_editable, training_inspectable
    if record and record['run_status'] == 'running':
        raise DataError('EXPERIMENT_BUSY', BUSY)
    if not inspect and (dialogue.tasks.active(owner) or dialogue.study.has_active(owner)):
        raise DataError('EXPERIMENT_BUSY', BUSY)
    allowed = (training_inspectable(active=record['active'], status=record['run_status'])
               if inspect else training_editable(record)) if record else False
    if not (record and allowed and record['document'].get('workspace_selection')):
        raise DataError('EXPERIMENT_DRAFT_REQUIRED' if querying else 'INVALID_SPLIT', REQUIRED)
    annotations = evidence.check_versions(db, record['document'])
    used = evidence.history(db, record['document'])
    if prior_to_preview:
        from .source_use import Graph
        rows = record['document']['workspace_selection']
        used = evidence.History(Graph(db, rows, prior_to_preview=prior_to_preview),
                                rows, record['document'].get('isolation_goal', 'object'))
    project = projects.current(db)
    # A second access to an already exposed group must invalidate the old receipt too.
    usage = workspace_plan.digest([list(row) for row in db.execute(
        'SELECT run_id,purpose,accessed_at,tokens_json FROM workspace_data_use '
        'WHERE project_id=? ORDER BY run_id,purpose', (project,))])
    return record, (project, owner, annotations, used, used.binding, used.holds, usage, study and study['id'])


def _inputs(record, check):
    # Never hold a database write lock while hashing original images.
    return evidence.check_files(record, check=check)


def _binding(state, files, details):
    record, identity = state
    payload = [identity, record['revision'], record['document'], record['sources'], files, details]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _continuation(state, files, details):
    # Reading or revising a candidate cannot invalidate a parallel Study.
    # Application still requires the full original binding, including its Study.
    record, identity = state
    return _binding((record, identity[:-1]), files, details)


def _matches(card, state, files, details):
    if 'continuation_binding' in card:
        return card['continuation_binding'] == _continuation(state, files, details)
    return card.get('split_binding') == _binding(state, files, details)


def check_discard(dialogue, db, owner, *, preview_id=None, based_on=None, revision=None):
    card = latest(db, owner, preview_id)
    state = _state(dialogue, db, owner, inspect=True)
    record = state[0]
    if (not card.get('split_details_json') or card.get('preview_mode') == 'audit'
            or not preview_id and not based_on or based_on and card.get('plan_ref') != based_on
            or time() >= card['expires_at'] or card['split_revision'] != record['revision']
            or revision is not None and revision != record['revision']
            or not _matches(card, state, _metadata_files(record, None), json.loads(card['split_details_json']))):
        raise DataError('WORKSPACE_PLAN_EXPIRED', STALE)


def _metadata_files(record, check):
    """Reproduce a receipt's file binding from pinned digests and current file identities.

    Only stat files. Never hash or decode held-out observations to answer a question.
    Legacy plans without pins must be re-established before inspection.
    """
    document = record['document']
    members = audit.members(document)
    files = {}
    for row in document['workspace_selection']:
        member = members[row['roi_ref']]
        for key, field in (('header', 'header_hash'), ('data', 'source_hash'), ('roi', 'roi_sha256')):
            path = record['sources'][member[key + '_ref']]
            stamp = file_snapshot(path, check)
            if not row.get(field) or stamp != row.get('stamps', {}).get(key):
                raise DataError('EXPERIMENT_INPUT_CHANGED', evidence.CHANGED)
            files[path] = (stamp, row[field])
    return files


def query_parameters(dialogue, owner, query, check=None):
    """A query never generates an image plan, writes a receipt or extends its lease."""
    from .workspace_parameters import describe
    try:
        with connect_database(dialogue.database) as db:
            db.execute('BEGIN')
            state = _state(dialogue, db, owner, inspect=True, querying=True)
            record = state[0]
            if query.expected_revision is not None and record['revision'] != query.expected_revision:
                raise DataError('EXPERIMENT_DRAFT_CONFLICT', STALE)
            if query.target == 'candidate':
                card = latest(db, owner)
                if (card.get('plan_ref') != query.plan_ref or not card.get('split_details_json')
                        or time() >= card.get('expires_at', 0)):
                    raise DataError('WORKSPACE_PLAN_EXPIRED', STALE)
                if card.get('split_revision') != record['revision']:
                    raise DataError('EXPERIMENT_DRAFT_CONFLICT', STALE)
        files = _metadata_files(record, check)
        original = record['document']
        params = {}
        if query.target == 'candidate':
            details = json.loads(card['split_details_json'])
            request = details['request']
            if (request['mode'] not in ('images', 'group', 'keep') or
                    not _matches(card, state, files, details)):
                raise DataError('WORKSPACE_PLAN_EXPIRED', STALE)
            params = request.get('params', {})
        document = deepcopy(original)
        if params:
            document, _ = workspace_plan.compose(document, params)
        result = describe(document, original, params, query)
        with connect_database(dialogue.database) as db:
            db.execute('BEGIN')
            if _state(dialogue, db, owner, inspect=True, querying=True) != state:
                raise DataError('EXPERIMENT_DRAFT_CONFLICT', STALE)
            if query.target == 'candidate':
                if latest(db, owner) != card or time() >= card['expires_at']:
                    raise DataError('WORKSPACE_PLAN_EXPIRED', STALE)
                result.update(plan_ref=query.plan_ref, can_apply=card.get('can_apply', False),
                              requested_test=card.get('requested_test', ''))
        return dict(result, target=query.target, revision=record['revision'],
                    run_status=record['run_status'], current_model=(original.get('model') or {}).get('kind', 'plsda'))
    except (OSError, KeyError, ValueError, TypeError):
        raise DataError('EXPERIMENT_INPUT_CHANGED', evidence.CHANGED) from None


def _brief(values):
    return '、'.join(map(str, values[:16]))[:220] + ('…' if len(values) > 16 else '')


def _csv_rows(record, text):
    from io import StringIO
    from pathlib import Path
    from .group_split import mapping_table
    doc = record['document']
    members = audit.members(doc)
    paths = {}
    by_number = {row['number']: row for row in doc['workspace_selection']}
    for row in doc['workspace_selection']:
        path = Path(record['sources'][members[row['roi_ref']]['header_ref']])
        paths[path] = row['number'] if path not in paths else None
    rows = []
    for item in mapping_table(StringIO(text.lstrip('\ufeff'))):
        source = (item['source'] or '').strip()
        number = int(source) if source.isascii() and source.isdigit() else paths.get(Path(source))
        if any((item.get(field) or '').strip() and (item[field] or '').strip() != by_number.get(number, {}).get(field)
               for field in ('source_hash', 'annotation_version')):
            number = None
        region = (item.get('region_id') or '').strip()
        obj = (item.get('sample_id') or '').strip()
        batch = (item.get('batch') or '').strip()
        if None in item or len(rows) >= 4096 or any(len(v) > 160 or not v.isprintable() for v in (region, obj, batch)):
            raise ValueError('分组表最多 4096 行，各编号限 160 个可显示字符，请检查列数。')
        rows.append(dict(number=number, region_id=region or None, object_id=obj, batch=batch))
    return rows


def _calculate(dialogue, record, request, token, files):
    database = dialogue.database
    doc = evidence.legacy_sources(record['document'], record['sources'], files)
    mode = request['mode']
    goal = request.get('goal') or doc.get('isolation_goal', 'object')
    numbers = request.get('test_numbers') or []
    original = doc
    issue = ''
    if mode == 'group':
        try:
            numbers = audit.propose(doc, goal, request['fraction'], request['seed'])
        except ValueError as error:
            issue = str(error)
    if mode == 'keep':
        _, details, _ = image_plan(doc, [])
        candidate = deepcopy(doc)
        details['requested'] = details['current']['test']
        used = evidence.history_for_goal(database, doc, goal)
        if not details['requested'] and doc.get('test_usage') != 'none':
            issue = '尚未划分测试集，请先指定测试图片或按组划分。'
    elif mode in ('audit', 'mapping') or issue:
        _, details, _ = image_plan(doc, [])
        candidate = None
        if mode == 'mapping':
            changes = request.get('rows', [])
            if same := request.get('same_numbers'):
                known = {value for r in doc['workspace_selection'] if r['number'] in same
                         for value in audit.identities(r)['object_id']}
                obj = next(iter(known)) if len(known) == 1 else '同物声明-' + token
                changes = [dict(number=n, object_id=obj) for n in same]
            candidate, result = audit.map_rows(doc, changes, request.get('declaration'),
                                                token, request.get('replace', False))
            details['mapping'] = result
            if result['issues']:
                issue = '映射存在重复、冲突、无效区域、未匹配行或旧版来源，请核对明细后重新预览。'
            elif not result['matched']:
                issue = '请在下方录入或导入分组表，再预览匹配结果。'
            doc = candidate
        used = evidence.history_for_goal(database, doc, goal)
        details['audit'] = audit.audit({**doc, 'isolation_goal': goal}, exposed=used)
        if mode == 'audit' and details['audit']['crossed'] and not details['shared']:
            details['alternatives'] = audit.alternatives(doc, details['audit'], details['current']['test'])
        details['images'] = [dict(number=r['number'], regions=r.get('regions', []),
                                  identity=r.get('identity', {}), previous=prev.get('identity', {}))
                             for r, prev in zip(doc['workspace_selection'], original['workspace_selection'])]
    else:
        used = evidence.history_for_goal(database, doc, goal)
        candidate, details, issue = image_plan(doc, numbers, goal=goal, exposed=used)
        if candidate and mode == 'group':
            candidate['split_seed'] = request['seed']
    if 'params' in request:
        # A failed allocation can still display parameter errors, but never yield a partial plan.
        allocation_audit = details.get('audit')
        candidate, problem = workspace_plan.preflight(
            dialogue, record, candidate or deepcopy(doc), request['params'], details, used)
        if issue and allocation_audit:
            details['audit'] = allocation_audit
        if issue or problem:
            candidate = None
            issue = issue or problem
    details.update(mode=mode, request=request)
    return candidate, details, issue, used


def preview(dialogue, owner, test_numbers=None, check=None, *, mode=None, goal=None, fraction=.2,
            seed=42, declaration=None, rows=None, csv_text=None, replace=False, parent=None, same_numbers=None,
            changes=None, based_on=None, expected_revision=None):
    card = dict(split_preview_id=str(uuid4()), can_apply=False, independence=RISK,
                constraint='audit 查现状，mapping 补录，group 按 object 或 batch 分组，images 指定测试编号。保留全部训练类别。',
                expires_at=int(time()) + LIFETIME)
    try:
        with connect_database(dialogue.database) as db:
            db.execute('BEGIN')
            if mode == 'discard':
                check_discard(dialogue, db, owner, based_on=based_on, revision=expected_revision)
                return dict(discarded=True, can_apply=False)
            if based_on:
                previous = latest(db, owner)
                if previous.get('plan_ref') != based_on:
                    raise DataError('WORKSPACE_PLAN_EXPIRED', STALE)
                parent = previous['split_preview_id']
            state = _state(dialogue, db, owner, inspect=mode == 'audit' or
                           mode is None and test_numbers is None and not changes and not based_on)
        record, identity = state
        if expected_revision is not None and expected_revision != record['revision']:
            raise DataError('EXPERIMENT_DRAFT_CONFLICT', STALE)
        files = _inputs(record, check)
        prior = {}
        if parent:
            with connect_database(dialogue.database) as db:
                previous = latest(db, owner, parent)
            if (not previous.get('split_details_json') or time() >= previous['expires_at'] or
                    not _matches(previous, state, files, json.loads(previous['split_details_json']))):
                raise DataError('WORKSPACE_PLAN_EXPIRED', STALE)
            prior = json.loads(previous['split_details_json'])['request']
            if based_on and prior['mode'] not in ('images', 'keep', 'group'):
                raise DataError('INVALID_SPLIT', '映射与审计不能作为参数修改的基础，请先核对正式草稿。', reason_code='preview_mode_conflict')
            if 'params' in prior and mode in ('audit', 'mapping'):
                raise DataError('INVALID_SPLIT', '请先结束训练方案预览，再单独操作映射。', reason_code='preview_mode_conflict')
        if csv_text is not None:
            try:
                rows = _csv_rows(record, csv_text)
            except ValueError as error:
                raise DataError('INVALID_SPLIT', str(error), reason_code='mapping_preview_invalid') from None
        if based_on and mode is None and test_numbers is None:
            mode, test_numbers = prior['mode'], prior.get('test_numbers')
            fraction, seed, goal = prior['fraction'], prior['seed'], prior.get('goal')
        mode = mode or ('images' if test_numbers is not None else 'keep' if changes else 'audit')
        if mode in ('images', 'group') and prior:
            goal = goal or prior.get('goal')
        request = dict(mode=mode, test_numbers=test_numbers, goal=goal, fraction=fraction, seed=seed,
                       declaration=declaration, rows=rows or [], replace=replace, same_numbers=same_numbers)
        if changes or 'params' in prior or mode == 'keep':
            if mode not in ('images', 'group', 'keep'):
                raise DataError('INVALID_SPLIT', '请将身份映射和方案修改分开预览。', reason_code='preview_mode_conflict')
            request['params'] = workspace_plan.parameters(record['document'], prior.get('params', {}), changes or {})
        _, details, reason, _ = _calculate(dialogue, record, request, card['split_preview_id'], files)
        if mode in ('images', 'group', 'keep'):
            card['plan_ref'] = 'P' + uuid4().hex[:12]
        if 'params' in request:
            card.update(combined=True, parameters_valid=not details['parameter_issues'],
                        change_count=len(details['changes']), no_change=not reason and not details['changes'])
            card.update(issue_summary(details['parameter_issues']))
            model = request['params'].get('model') or {}
            if model.get('kind') == 'rf' and 'n_estimators' in model:
                card['candidate_trees'] = model['n_estimators']
        elif mode in ('images', 'group') and not reason:
            card['no_change'] = (not details['shared'] and not details['added'] and not details['removed']
                                 and details['audit']['goal'] == record['document'].get('isolation_goal', 'object'))
        from spectrumagent.agent.workflow_rules import training_editable
        if not training_editable(record):
            card['inspect_only'] = True
        card.update(preview_mode=mode, split_binding=_binding(state, files, details),
                    continuation_binding=_continuation(state, files, details))
        if report := details.get('audit'):
            card.update(independence=report['summary'], risk=report['level'], goal=report['goal'],
                        group_count=len(report['groups']), missing_objects=len(report['unknown']),
                        missing_batches=len(report['no_batch']), conflict_count=len(report['crossed']),
                        coverage=round(100 * (1 - len(report['unknown']) / len(details['available'])), 1))
        if mode == 'mapping' and report and report['band_tuned'] and record['document'].get('test_usage') == 'independent_test':
            reason = report['summary'] + '请先明确改为开发用途或重新划分，再保存映射。'
        if mode == 'mapping':
            card.update(matched=details['mapping']['matched'], mapping_records=details['mapping']['records'],
                        mapping_issues=sum(len(items) for items in details['mapping']['issues'].values()))
        numbers = details['available']
        valid = (f'{numbers[0]}–{numbers[-1]}' if numbers[-1]-numbers[0]+1 == len(numbers)
                 else _brief(numbers))
        card.update(split_revision=record['revision'], valid_numbers=valid, image_count=len(numbers),
                    current_train=len(details['current']['train']), current_test=len(details['current']['test']),
                    shared_images=details['shared'], requested_test=_brief(details['requested']),
                    split_details_json=json.dumps(details, ensure_ascii=False, separators=(',', ':')))
        if 'proposed' in details:
            missing = details['missing']
            card.update(proposed_train=len(details['proposed']['train']), proposed_test=len(details['proposed']['test']),
                        added_test=_brief(details['added']), removed_test=_brief(details['removed']),
                        class_count=len(details['classes']), train_coverage=len(details['covered']['train']),
                        test_coverage=len(details['covered']['test']), missing_train=_brief(missing['train']),
                        missing_test=_brief(missing['test']))
            if missing['test']:
                card['evaluation_limit'] = '测试集缺少部分类别，无法评价这些类别的召回率，整体指标只反映已覆盖类别。'
        if card.get('no_change'):
            return dict(card, issue='候选与正式方案一致，无需更新。原修订和确认保持不变。')
        if identity[-1] and mode != 'audit' and not reason:
            card['study_notice'] = '应用将使原寻优确认失效。'
        if reason:
            return dict(card, issue=reason)
        if dialogue.tasks.active(owner) or dialogue.study.has_active(owner):
            return dict(card, issue=BUSY)
        return dict(card, can_apply=mode != 'audit',
                    expires_at=int(time()) + LIFETIME)
    except DataError as error:
        if error.code not in {'INVALID_SPLIT', 'EXPERIMENT_BUSY', 'EXPERIMENT_INPUT_CHANGED',
                              'WORKSPACE_PLAN_EXPIRED', 'EXPERIMENT_DRAFT_CONFLICT', 'EXPERIMENT_STEP_NOT_FOUND'}:
            raise
        return dict(card, issue=error.payload.detail, issue_code=error.code, outcome='blocked',
                    retryable=False, next_action='wait' if error.code == 'EXPERIMENT_BUSY' else 'check_draft')
    except (OSError, KeyError, ValueError, csv.Error):
        return dict(card, issue='无法核验图片清单或来源，请检查原图和已保存标注后重新建立方案。',
                    issue_code='EXPERIMENT_INPUT_CHANGED', outcome='blocked', retryable=False, next_action='check_sources')


def _valid(card, record):
    if (not card.get('can_apply') or card['split_revision'] != record['revision']
            or time() >= card['expires_at']):
        raise DataError('INVALID_SPLIT', STALE, reason_code='spatial_preview_stale')


def apply(dialogue, owner, preview_id, check=None):
    if dialogue.tasks.active(owner) or dialogue.study.has_active(owner):
        raise DataError('EXPERIMENT_BUSY', BUSY)
    with connect_database(dialogue.database) as db:
        db.execute('BEGIN')
        card = latest(db, owner, preview_id)
        state = _state(dialogue, db, owner)
    record, identity = state
    _valid(card, record)
    try:
        shown = json.loads(card['split_details_json'])
        request = shown['request']
        files = _inputs(record, check)
        document, details, reason, used = _calculate(dialogue, record, request, preview_id, files)
        if reason or not document or details != shown or card.get('no_change'):
            raise DataError('INVALID_SPLIT', STALE, reason_code='spatial_preview_stale')
        if _binding(state, files, details) != card['split_binding']:
            raise DataError('EXPERIMENT_INPUT_CHANGED', STALE)

        def verify(db):
            _valid(latest(db, owner, preview_id), record)
            if (_state(dialogue, db, owner) != state or
                    any(file_snapshot(path, check) != stamp for path, (stamp, _) in files.items())):
                raise DataError('EXPERIMENT_DRAFT_CONFLICT', STALE)
            if 'params' in request:
                evidence.recheck(db, document)
                if not details['changes'] or workspace_plan.digest(document) != shown['candidate_digest']:
                    raise DataError('INVALID_SPLIT', STALE, reason_code='spatial_preview_stale')
            fresh = evidence.history(db, {**document, 'isolation_goal': details['audit']['goal']})
            if fresh != used or fresh.binding != used.binding or fresh.holds != used.holds:
                raise DataError('INVALID_SPLIT', STALE, reason_code='spatial_preview_stale')

        if request['mode'] == 'mapping':
            document['mapping_receipt'] = dict(confirmed_at=evidence.now(), preview_id=preview_id,
                                               version=document['mapping_version'], origin='user',
                                               declaration=request.get('declaration'))
            document.pop('sample_evaluation', None)

        saved = save_split(dialogue, owner, record, record, document, verify=verify)
    except (OSError, KeyError, ValueError):
        raise DataError('EXPERIMENT_INPUT_CHANGED', STALE) from None
    report = saved['document']['workspace_audit']
    if request['mode'] == 'mapping':
        return dict(revision=saved['revision'], draft_changed=True, study_preview_invalidated=bool(identity[-1]),
                    draft_notice='已确认实物与批次映射，未移动图片。' + report['summary'])
    refs = {m['roi_ref'] for m in (saved['document'].get('test') or {}).get('members', [])}
    numbers = [r['number'] for r in saved['document']['workspace_selection'] if r['roi_ref'] in refs]
    if 'params' in request:
        notice = ('已一次更新训练草稿，保留原划分。' if request['mode'] == 'keep' else
                  f'已一次更新训练草稿，测试图片编号为 {_brief(numbers)}。')
    else:
        notice = f'已应用整图划分，测试图片编号为 {_brief(numbers)}。'
    notice += '未启动训练或寻优。' + report['summary']
    return dict(revision=saved['revision'], draft_changed=True, study_preview_invalidated=bool(identity[-1]),
                draft_notice=notice + card.get('evaluation_limit', ''))
