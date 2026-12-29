"""Typed system facts. No full documents, mappings, item names or rendered cards."""
from . import model_views as v

n, b, num, uid = v.count, v.boolean, v.number, v.uid
enum, fields, obj, many = v.enum, v.fields, v.obj, v.many

axis = dict(kind=enum('grid saved_native native train resample'), method=v.method,
            start_nm=num, stop_nm=num, step_nm=num, declared_unit=enum('nm um'), train_only=b)
foreground = dict(mode=v.mode, **fields(n, 'left_min right_min edge_search_columns'),
                  **fields(num, 'threshold edge_bad_fraction edge_low edge_high'))
inputs = dict(kind=v.input_kind, source_refs=many(v.ref, 64), path_refs=many(v.ref, 64), table_ids=many(uid),
              wavelength_unit=enum('nm um'), input_stage=enum('spectra neighborhood_mean'), evaluation_unit=v.unit,
              region_method=v.method, non_overlapping=b, shared_extraction=b, foreground=obj(foreground),
              region=obj(dict(mode=v.mode)), quality=obj(fields(num, 'min_mean min_std max_zero_fraction saturation')),
              **fields(n, 'sampling_stride neighborhood erosion_radius max_per_class sampling_seed '
                          'spectral_columns_count wavelengths_nm_count'),
              **fields(num, 'mapping_window_nm nearest_tolerance_nm'),
              **fields(v.archive_field['name'], 'spectra_key wavelengths_key labels_key groups_key'))
counts = v.keyed(v.pattern(r'类别[0-9]{1,5}|观测'), n)
csv = dict(table_id=uid, test_table_id=uid, group_kind=v.group, group_count=n, split_counts=obj(v.split),
           class_counts=counts, group_page=obj(v.page), groups=many(obj(dict(number=n, counts=counts)), 16))
images = dict(**v.page, **fields(n, 'image_count train_count test_count inference_count group_count mapping_version '
                                'missing_objects training_regions held_out_regions'),
              shared_images=b, spatial_holdout_saved=b, held_out_purpose=enum('inference_only development_test'),
              goal=v.group, valid_range=v.interval, inference_numbers=many(n, 64))
# Ordinals and roles are configuration selectors, never sample records or geometry.
selection = many(obj(dict(number=n, role=enum('train test inference region_split'), regions=n, test_regions=n,
                          annotation_version=n, registry_version=n)), 96)
parameters = dict(model=obj(v.model), extraction=obj(inputs), preprocessing=v.pipeline)
draft = dict(**v.header, input_kind=v.input_kind, can_undo=b, missing=many(v.parameter), model=obj(v.model),
             comparison=obj(v.comparison), preprocessing=v.pipeline, train=obj(inputs), test=obj(inputs),
             axis=obj(axis), current_grid=obj(axis), partition=obj(v.partition), csv_selection=obj(csv),
             split_counts=obj(v.split), split_seed=n, evaluation_scope=v.scope_note, sample_evaluation=obj(v.evaluate),
             additional_metrics=many(enum('kappa weighted_f1 balanced_accuracy')), wavelength_range_nm=v.interval,
             wavelength_count=n, wavelength_uniform=b, image_split=obj(images), workspace_selection=selection,
             pending_image_preview=obj(dict(**v.split_preview, parameters=obj(parameters))))
infer = dict(**v.header, editable=b, model_id=uid, run_id=uid, missing=many(v.parameter),
             input=obj(inputs), model_evaluation_unit=v.unit, archived_preprocessing=v.pipeline,
             training_defaults=obj(inputs), foreground_suggestion=obj(foreground), probe_id=uid,
             **fields(n, 'reviewed_tables tables_with_matching_truth model_neighborhood spectrum_rows '
                         'distinct_sample_ids source_count'))
scope = dict(kind=enum('global work project dataset_version'), scope=enum('project session'), project_id=uid,
             dataset_version_id=uid, member_count=n, total=n, available_members=n, availability_status=v.status)
catalog_entry = dict(id=uid, ref=v.either(v.ref, v.pattern('[PR][0-9]{1,6}')), ordinal=n, revision=n)
catalog = dict(**v.page, items=many(obj(catalog_entry), 64), revision=n)
stage = enum('annotation preprocess compare modeling modeling_query regression inference training')
task = dict(session_scope=obj(scope), dataset_catalog=many(obj(v.dataset), 64),
            catalogs=v.keyed(enum('dataset recipe candidate region'), obj(catalog)),
            annotation_selection=obj(v.selection), annotation_chosen=obj(v.selection),
            annotation_review=obj(v.planning), annotation_method=v.method,
            requested_stages=many(stage), stages_done=many(stage), stage=stage, intent=stage,
            modeling_status=v.status, last_error=v.issue_code,
            **fields(b, 'recipe_editing annotation_scope_expired use_defaults modeling_denied'),
            **fields(n, 'revision candidate_revision annotation_revision'),
            **fields(uid, 'selected_cube_id candidate_ref recipe_version_id view_ref gesture_ref annotation_version_id '
                          'last_preprocess_submission_ref last_training_job_id last_modeling_run_id'))
position = dict(current=n, total=n, completed=b, revision=n, next_step=n, current_kind=v.kind, next_kind=v.kind)
study = dict(training_revision=n, folds=n, grouping=v.group, evaluation_target=v.study['evaluation_target'],
             spec=obj(v.study_spec), archive_id=uid, candidate_count=n, exploratory=b)
sampling = dict(status=v.status, missing=v.parameter, revision=n, pairing_preview_id=uid, replay_id=uid,
                patch_estimate=obj(dict(recommended=n, covered=n, regions=n, estimated_rows=n,
                                        min_class_percent=n, meets_goal=b)),
                **fields(b, 'pairing_pending pairing_ready split_pending split_available'), plan=obj(v.sampling))
sources = v.keyed(v.pattern('[SI][1-9][0-9]{0,6}'), v.input_kind, 96)
roles = 'last_queried focused session_training'
overview = dict(**v.observe, domain=v.topic, pending=n, has_plan=b, active_inference_draft=b,
                linked_inference_task=b, task_types=many(v.topic), expired=b, query=v.topic)
lists = obj(fields(n, 'current intake selected chosen training dataset registered saved workspace'))
letters = v.either(many(v.letter, 8), v.pattern('[A-Z]{1,8}'))
plans = v.keyed(v.letter, v.pipeline, 8)
preview = dict(source=v.source, plans=plans, issue_code=v.issue_code, issue_field=v.location, correction=plans,
               lists=lists, ambiguous_op=v.operator,
               **fields(b, 'current_image training image_draft adjacent other_trials last_curves'))
annotation = dict(stage=v.status, view=v.canonical, task=obj(v.task_state), pending=v.planning['kind'],
                  config=obj(dict(method=v.method, minimum=num, radius=num, density=num, threshold=num)),
                  last_parameter=v.parameter, **fields(n, 'imported saved remaining label_count labels_shown selected browsed'),
                  **fields(b, 'expired mapping_record reference_authorized round_selected labels_truncated'))

FACTS = {
    'project': dict(experiment_draft=obj(draft), inference_draft=obj(infer)),
    'task': dict(task_state=obj(task)),
    'datasets': dict(current_registered_datasets=obj(dict(dataset_count=n, items=many(obj(v.dataset), 8),
                                                        shown=n, truncated=b, shown_refs=many(v.ref, 2)))),
    'steps': dict(step_plan=obj(position)),
    'query.prior': dict(previous_query=obj(overview)),
    'query.facts': dict(session_overview=obj(overview)),
    'experiment.facts': dict(experiment_draft=obj(draft), focused_experiment_id=uid,
                             study_draft=obj(study), latest_study=v.study_view, sampling_state=obj(sampling),
                             experiment_inputs=obj(dict(csv=many(obj(dict(source_ref=v.ref, pending=b, ready=b,
                                                                         table_id=uid)), 32),
                                                        sampled_table=obj(dict(table_id=uid, purpose=enum('classify inspect export'))),
                                                        csv_page=obj(v.page), workspace=obj(dict(
                                                            stage=v.status, imported=n, saved=n, paired=n, missing_labels=n))))),
    'workspace.facts': dict(workspace_split=obj(dict(**v.header, current=obj(images), workspace_selection=selection,
                                                    pending_image_preview=obj(dict(**v.split_preview, parameters=obj(parameters))), parameters=obj(parameters),
                                                    axis=obj(axis), wavelength_range_nm=v.interval, inspect_only=b,
                                                    missing=many(v.parameter), blocked_by_tasks=many(v.kind)))),
    'inference.facts': dict(inference_draft=obj(infer), input_revision=n, input_model_id=uid,
                            model_references=obj(fields(uid, roles)),
                            model_inference_sources=obj(fields(obj(v.capabilities), roles))),
    'results.facts': dict(current_experiment_id=uid, current_model_kind=v.models, session_experiment_id=uid,
                          inference_focus=obj(dict(model_id=uid, run_id=uid)), sample_evaluation_form=obj(v.evaluate)),
    'sources.facts': dict(input_sources=sources, source_pages=obj(fields(obj(v.page), 'experiment inference'))),
    'preprocess.inputs': dict(confirmed_preprocess_inputs=many(obj(fields(uid, 'cube_id annotation_version_id')), 256)),
    'trial.context': dict(displayed_trials=obj(dict(sam=letters, foreground=letters, band=b))),
    'annotation.current_trial': dict(present=b, groups=n),
    'annotation.validation': v.band,
    'annotation.band_report': v.band,
    'annotation.facts': dict(annotation_summary=obj(annotation)),
    'annotation.sam_context': dict(sam_replay=obj(dict(current=b, latest=letters, lists=lists, previous=b))),
    'annotation.band_canvas': dict(single_image=b, display_index=n, selection_index=n, groups=n, picks=n,
                                   stroke_pixels=obj(dict(target=n, background=n)), previous_group=b,
                                   previous_level=v.trial['evidence'], selected=v.letter),
    'foreground.facts': dict(foreground=obj(dict(selected=v.letter, order=letters, last_plan=v.letter,
                                               included=n, plans=v.keyed(v.letter, obj(foreground), 8),
                                               rejected_change=b, pending_correction=b))),
    'recipe.adopt': dict(preprocess_candidates=many(obj(dict(source=v.source, group=uid, revision=n, plans=plans)), 3)),
    'recipe.preview.sources': dict(preview=obj(dict(adjacent=v.source, last_catalog=v.source, groups=many(v.source),
                                                   training=b, training_ops=many(v.operator), csv_training=b,
                                                   tables=n, candidate=b, last_view_step=n))),
    'recipe.preview.focus': dict(spectral_trial=obj(preview)),
    'recipe.preview.facts': dict(image_trial=obj(preview)),
}


def fact(identifier, data):
    out = v.project(data, FACTS.get(identifier, {}))
    if identifier == 'preprocess.inputs' and out:
        out['policy'] = '服务端绑定的已选版本范围。执行须传入这些引用，不换为最新，不添加成员。'
    if identifier == 'datasets' and out:
        out['policy'] = '本轮登记数优先于历史，不代表可读。沿用用户看到的 D 目录，不据此授权。'
    if identifier == 'inference.facts' and 'inference_draft' in out and data['inference_draft'].get('model_id') is None:
        out['inference_draft']['model_id'] = None
    return out

