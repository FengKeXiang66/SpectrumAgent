"""Shared draft operations and presentation for local buttons and model tools."""
from spectrumagent.data import DataError
from spectrumagent.data.validation import BAND_REUSE_ERRORS


def reuse_ranked_bands(dialogue, owner, args, *, check):
    archive = None
    if args.source == 'diff_bands':
        profile = dialogue.data_profiles.summary(owner, args.source_id)
        if not profile.get('wavelength_range_nm'):
            raise DataError('BAND_REUSE_AXIS_REQUIRED', BAND_REUSE_ERRORS['BAND_REUSE_AXIS_REQUIRED'])
        waves = [row['position'] for row in profile['top_bands']]
    else:
        archive = args.source_id
        importance = dialogue.service.get(archive).get('wavelength_importance') or {}
        if args.source == 'frozen_bands':
            waves = importance.get('selected_wavelengths_nm') or []
        else:
            waves = [row['wavelength_nm'] for row in importance.get('top_wavelengths', [])]
    if args.top_n is not None:
        if len(waves) < args.top_n:
            raise DataError('BAND_REUSE_INSUFFICIENT', '波段数量不足', available=len(waves))
        waves = waves[:args.top_n]
    elif not waves:
        raise DataError('BAND_REUSE_FROZEN_REQUIRED', BAND_REUSE_ERRORS['BAND_REUSE_FROZEN_REQUIRED'])
    updated = dialogue.apply_explicit_bands(owner, waves, source_experiment_id=archive,
                                            tolerance_nm=args.tolerance_nm, check=check)
    if updated is None:
        raise DataError('BAND_REUSE_DRAFT_REQUIRED', BAND_REUSE_ERRORS['BAND_REUSE_DRAFT_REQUIRED'])
    return {key: updated[key] for key in ('revision', 'draft_changed', 'study_preview_invalidated', 'auto_delta_nm',
                                         'unapplied_notes') if key in updated}


def resume_for_edit(dialogue, owner, *, archive_id=None, expected_revision=None, verify=None):
    summary = {}
    dialogue.resume_training(owner, archive_id=archive_id, require_edit=True, summary=summary,
                             expected_revision=expected_revision, verify=verify)
    return summary


def retained_study(dialogue, owner, previous):
    """A rejected change leaves a usable card only if its exact ticket survived."""
    if previous and previous[0] == 'study' and dialogue.confirmation(owner, 'study') == previous:
        return {'retained_study_preview_id': previous[2]}, '\n上一张寻优方案仍待确认，可以继续使用原卡片上的确认按钮。'
    return None, ''


def training_receipt(dialogue, owner, turn, name, summary, *, check, redact, note, preflight=None):
    """A rejected patch may display the existing review, never issue a fresh one."""
    view = None
    if (name in ('experiments.workspace_split', 'experiments.draft_update', 'experiments.study_adopt')
            and summary.get('draft_changed') is False):
        details = summary.get('unapplied_notes')
        if not details:
            return None, {}, '当前参数与原方案一致，无需重复保存。', False
        view = dialogue.view(owner, include_changes=False)
        if view['revision'] != summary.get('revision'):
            return None, {}, details, True
    card, answer = training_review(dialogue, owner, turn, summary, check=check,
                                   redact=redact, note=note, view=view, preflight=preflight,
                                   split_edit=name == "experiments.workspace_split")
    return 'experiments.draft_presentation', card, answer, True


def training_review(dialogue, owner, turn, summary, *, check, redact, note=None, view=None, title=None, preflight=None,
                    split_edit=False):
    """Build a review against the saved revision. Submission remains a separate user action."""
    changed = summary.get('draft_changed')
    if view is None:
        view = dialogue.presented(owner, turn, check=check, include_changes=changed is not False,
                                  expected_revision=summary.get('revision'), preflight=preflight, split_edit=split_edit)
    if 'auto_delta_nm' in summary:
        view['auto_delta_nm'] = summary['auto_delta_nm']
    card = dialogue.draft_presentation(owner, view, check)
    card.update(submitted=False, run_status=view['run_status'])
    if summary.get('operation') == 'preflight':
        card['preflight'] = 'rechecked'
    for key in ('adopted_study_id', 'adopted_candidate_id', 'study_preview_invalidated', 'draft_changed',
                'previous_revision', 'object_ref', 'turn_draft_changed'):
        if key in summary:
            card[key] = summary[key]
    if changed is False:
        card.pop('draft_changes', None)
    unapplied = summary.get('unapplied_notes')
    if unapplied:
        card['draft_unapplied'] = redact(unapplied.removeprefix('本轮未生效请求\n'))
    if advice := summary.get('draft_advice'):
        card['draft_advice'] = redact(advice)
    if notes := '\n\n'.join(dict.fromkeys(filter(None, (summary.get('draft_notice'), note if note != advice else None)))):
        card['draft_notes'] = redact(notes)
    heading = title or ('训练方案 · 已保存\n' if changed else '当前训练方案\n')
    from .workflow_display import plan_notice
    notice = plan_notice(owner, 'experiment') if card.get('draft_ready') else None
    if notice:
        card['draft_todo'] = notice
    plan = heading + view['plan'] + '\n\n' + (notice or view['question'])
    if 'wavelength_label' in card:
        plan += '\n\n' + card['draft_todo'] + '\n' + card['wavelength_label'] + '\n可回复“采用波长建议”更新方案。'
    answer = '\n\n'.join(filter(None, (unapplied, card.get('draft_advice'), card.get('draft_notes'), plan)))
    return card, answer


def profile_card(result):
    return {key: result[key] for key in ('profile_id', 'source_kind', 'total_count', 'valid_count',
                                           'analysis_revision', 'analysis_variant', 'analysis_folds') if key in result}
