"""Live tool policy. Handler binding and per-request authorization stay separate."""
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, get_args


Kit = Literal['annotation', 'preprocess_recipe', 'regression', 'admin', 'experiment', 'results', 'inference']
Scope = Literal['public', 'cube', 'modeling_write', 'modeling_read', 'run', 'global', 'nested', 'batch', 'discovery']
Access = Literal['read', 'write']
Exposure = Literal['deferred', 'core', 'always', 'hidden']
ENABLE_KIT = 'tools.enable_kit'


@dataclass(frozen=True)
class ToolSpec:
    name: str
    scope: Scope
    access: Access
    kits: tuple[Kit, ...] = ()
    exposure: Exposure = 'deferred'


def index_tools(entries):
    """Reject ambiguous declarations before serving any session."""
    catalog = {}
    for spec in entries:
        if not spec.name or spec.name in catalog:
            raise ValueError(f'Duplicate or missing tool name: {spec.name}')
        if spec.scope not in get_args(Scope) or spec.access not in get_args(Access):
            raise ValueError(f'Invalid tool policy: {spec.name}')
        if spec.exposure not in get_args(Exposure) or (spec.exposure == 'deferred' and not spec.kits):
            raise ValueError(f'Invalid tool exposure: {spec.name}')
        if not set(spec.kits) <= set(get_args(Kit)) or len(set(spec.kits)) != len(spec.kits):
            raise ValueError(f'Invalid tool kits: {spec.name}')
        catalog[spec.name] = spec
    return MappingProxyType(catalog)


# Access follows the workflow's scheduling and approval rules, not the tool name.
# Core tools are offered on cold start. Only "always" stays in every focused kit.
CATALOG = index_tools((
    ToolSpec('annotations.apply_candidate', 'cube', 'write', ('annotation',)),
    ToolSpec('annotations.configure', 'cube', 'write', ('annotation',)),
    ToolSpec('annotations.context', 'cube', 'read', ('annotation',)),
    ToolSpec('annotations.draft_add_region', 'cube', 'write', ('annotation',), exposure='hidden'),
    ToolSpec('annotations.draft_get', 'cube', 'read', ('annotation',)),
    ToolSpec('annotations.draft_select_candidates', 'cube', 'write', ('annotation',), exposure='hidden'),
    ToolSpec('annotations.edit_region', 'cube', 'write', ('annotation',)),
    ToolSpec('annotations.ensure_labels', 'cube', 'write', ('annotation',)),
    ToolSpec('annotations.mark_region', 'cube', 'write', ('annotation',)),
    ToolSpec('annotations.open', 'cube', 'write', ('annotation',)),
    ToolSpec('annotations.prepare', 'cube', 'write', ('annotation',)),
    ToolSpec('annotations.prepare_batch', 'batch', 'write', ('annotation',)),
    ToolSpec('annotations.propose', 'cube', 'write', ('annotation',)),
    ToolSpec('annotations.reject_candidate', 'cube', 'write', ('annotation',)),
    ToolSpec('annotations.review', 'cube', 'write', ('annotation',)),
    ToolSpec('annotations.set_background', 'cube', 'write', ('annotation',)),
    ToolSpec('annotations.status_batch', 'nested', 'read', ('annotation',)),
    ToolSpec('annotations.task', 'public', 'write', ('annotation',)),
    ToolSpec('annotations.undo', 'cube', 'write', ('annotation',)),

    ToolSpec('datasets.delete', 'global', 'write', ('admin',)),
    ToolSpec('datasets.delete_preview', 'global', 'read', ('admin',)),
    ToolSpec('datasets.describe', 'cube', 'read', exposure='always'),
    ToolSpec('datasets.import', 'global', 'write', ('admin',)),
    ToolSpec('datasets.list', 'discovery', 'read', ('experiment',), exposure='core'),
    ToolSpec('datasets.resolve', 'discovery', 'read', ('experiment',), exposure='core'),

    ToolSpec('experiments.archive_split', 'global', 'write', ('experiment',)),
    ToolSpec('experiments.csv_import_draft', 'global', 'write', ('experiment',)),
    ToolSpec('experiments.csv_probe', 'global', 'read', ('experiment',)),
    ToolSpec('experiments.csv_split', 'global', 'write', ('experiment',)),
    ToolSpec('experiments.csv_training_prepare', 'global', 'write', ('experiment',)),
    ToolSpec('experiments.data_profile', 'global', 'read', ('experiment',)),
    ToolSpec('experiments.draft_cancel', 'global', 'write', ('experiment',)),
    ToolSpec('experiments.draft_get', 'global', 'read', ('experiment',)),
    ToolSpec('experiments.draft_resume', 'global', 'write', ('experiment',)),
    ToolSpec('experiments.draft_update', 'global', 'write', ('experiment',)),
    ToolSpec('experiments.explain_result', 'global', 'read', ('results',)),
    ToolSpec('experiments.group_split_preview', 'global', 'write', ('experiment',)),
    ToolSpec('experiments.history_compare', 'global', 'read', ('results',)),
    ToolSpec('experiments.history_list', 'global', 'read', ('experiment', 'inference', 'results')),
    ToolSpec('experiments.history_select', 'global', 'read', ('results',)),
    ToolSpec('experiments.inference_cancel', 'global', 'write', ('inference',)),
    ToolSpec('experiments.inference_get', 'global', 'read', ('inference',)),
    ToolSpec('experiments.inference_inspect', 'global', 'read', ('inference',)),
    ToolSpec('experiments.inference_update', 'global', 'write', ('inference',)),
    ToolSpec('experiments.input_inspect', 'global', 'read', ('experiment',)),
    ToolSpec('experiments.paired_training_prepare', 'global', 'write', ('experiment',)),
    ToolSpec('experiments.pairing_preview', 'global', 'write', ('experiment',)),
    ToolSpec('experiments.reuse_bands', 'global', 'write', ('experiment',)),
    ToolSpec('experiments.sample_evaluation_get', 'global', 'read', ('results',)),
    ToolSpec('experiments.sample_evaluation_update', 'global', 'write', ('results',)),
    ToolSpec('experiments.sampling_draft', 'global', 'write', ('experiment',)),
    ToolSpec('experiments.session_summary', 'global', 'read', ('experiment', 'inference', 'results')),
    ToolSpec('experiments.study_adopt', 'global', 'write', ('experiment',)),
    ToolSpec('experiments.study_cancel', 'global', 'write', ('experiment',)),
    ToolSpec('experiments.study_prepare', 'global', 'write', ('experiment',)),
    ToolSpec('experiments.study_result', 'global', 'read', ('experiment',)),
    ToolSpec('experiments.tables_list', 'global', 'read', ('experiment', 'inference')),
    ToolSpec('experiments.workspace_split', 'global', 'write', ('experiment',)),
    ToolSpec('experiments.workspace_training_prepare', 'global', 'write', ('experiment',)),

    ToolSpec('labels.continuous_create', 'public', 'write', ('regression',)),
    ToolSpec('labels.create', 'public', 'write', ('annotation',)),
    ToolSpec('labels.delete', 'public', 'write', ('annotation',)),
    ToolSpec('labels.merge', 'public', 'write', ('annotation',)),
    ToolSpec('labels.samples', 'public', 'write', ('annotation',)),
    ToolSpec('labels.update', 'public', 'write', ('annotation',)),

    ToolSpec('modeling.classification_infer', 'modeling_write', 'write', ('regression',), exposure='hidden'),
    ToolSpec('modeling.classification_result', 'modeling_read', 'read', ('regression',), exposure='hidden'),
    ToolSpec('modeling.classification_task', 'modeling_write', 'write', ('regression',), exposure='hidden'),
    ToolSpec('modeling.coefficients', 'modeling_read', 'read', ('regression',)),
    ToolSpec('modeling.infer', 'modeling_write', 'write', ('regression',)),
    ToolSpec('modeling.inference', 'modeling_read', 'read', ('regression',)),
    ToolSpec('modeling.metrics', 'modeling_read', 'read', ('regression',)),
    ToolSpec('modeling.register', 'modeling_write', 'write', ('regression',)),
    ToolSpec('modeling.registry', 'modeling_read', 'read', ('regression',)),
    ToolSpec('modeling.regress', 'global', 'write', ('regression',)),
    ToolSpec('modeling.regression_plan_execute', 'global', 'write', ('regression',)),
    ToolSpec('modeling.regression_plan_get', 'global', 'read', ('regression',)),
    ToolSpec('modeling.regression_plan_review', 'global', 'write', ('regression',)),
    ToolSpec('modeling.regression_plan_update', 'global', 'write', ('regression',)),
    ToolSpec('modeling.run', 'modeling_read', 'read', ('regression',)),
    ToolSpec('modeling.runs', 'modeling_read', 'read', ('regression',)),
    ToolSpec('modeling.set_stage', 'modeling_write', 'write', ('regression',)),
    ToolSpec('modeling.target_set', 'cube', 'write', ('regression',)),
    ToolSpec('modeling.targets', 'public', 'read', ('regression',)),
    ToolSpec('modeling.targets_import', 'global', 'write', ('regression',)),
    ToolSpec('modeling.training_task', 'modeling_read', 'write', ('regression',)),

    ToolSpec('preprocess.draft_get', 'public', 'read', ('preprocess_recipe',)),
    ToolSpec('preprocess.draft_save', 'public', 'write', ('preprocess_recipe',)),
    ToolSpec('preprocess.draft_update', 'public', 'write', ('preprocess_recipe',)),
    ToolSpec('preprocess.operators', 'public', 'read', ('experiment', 'preprocess_recipe')),
    ToolSpec('preprocess.recipe_create', 'public', 'write', ('preprocess_recipe',)),
    ToolSpec('preprocess.recipe_delete', 'public', 'write', ('preprocess_recipe',)),
    ToolSpec('preprocess.recipe_ensure', 'public', 'write', ('preprocess_recipe',)),
    ToolSpec('preprocess.recipe_restore', 'public', 'write', ('preprocess_recipe',)),
    ToolSpec('preprocess.recipe_select', 'public', 'write', ('preprocess_recipe',)),
    ToolSpec('preprocess.recipes', 'public', 'read', ('preprocess_recipe',)),
    ToolSpec('preprocess.run_export', 'run', 'write', ('preprocess_recipe',)),
    ToolSpec('preprocess.run_get', 'run', 'read', ('preprocess_recipe',)),
    ToolSpec('preprocess.runs', 'global', 'read', ('preprocess_recipe',)),

    ToolSpec('projects.paths_get', 'public', 'read', ('admin',)),
    ToolSpec('projects.paths_set', 'public', 'write', ('admin',)),

    ToolSpec('settings.llm_get', 'public', 'read', ('admin',)),
    ToolSpec('settings.llm_set', 'public', 'write', ('admin',)),

    ToolSpec('sources.list', 'public', 'read', ('admin',)),
    ToolSpec('sources.scan', 'public', 'read', ('admin',)),

    ToolSpec(ENABLE_KIT, 'public', 'read', exposure='always'),

    ToolSpec('ui.show', 'public', 'read', ('annotation', 'preprocess_recipe', 'regression')),

    ToolSpec('workspace.current', 'global', 'write', exposure='always'),
    ToolSpec('workspace.preflight', 'global', 'write', exposure='hidden'),
    ToolSpec('workspace.preprocess', 'global', 'write', ('preprocess_recipe',)),
    ToolSpec('workspace.recipe_edit', 'public', 'write', ('preprocess_recipe',)),
    ToolSpec('workspace.save_annotation', 'cube', 'write', ('annotation',)),
))

POLICIES = {name: spec.scope for name, spec in CATALOG.items()}
HIDDEN_NAMES = frozenset(name for name, spec in CATALOG.items() if spec.exposure == 'hidden')

CORE_TOOLS = frozenset(name for name, spec in CATALOG.items() if spec.exposure in ('core', 'always'))
FOCUSED_CORE = frozenset(name for name, spec in CATALOG.items() if spec.exposure == 'always')
# Frozen v1 session replay only. These names do not register handlers or grant access.
_LEGACY_READS = frozenset({'training_sets.list', 'training_sets.members', 'training_sets.candidates'})
READ_TOOLS = frozenset(name for name, spec in CATALOG.items() if spec.access == 'read') | _LEGACY_READS

KIT_MEMBERS = {kit: frozenset(name for name, spec in CATALOG.items()
                              if kit in spec.kits and name not in HIDDEN_NAMES)
               for kit in get_args(Kit)}
# Only these three kits can be silently enabled for a scoped, available tool.
ANALYSIS_KITS = {kit: KIT_MEMBERS[kit] for kit in ('experiment', 'results', 'inference')}
WORKSPACE_KITS = {kit: members for kit, members in KIT_MEMBERS.items() if kit not in ANALYSIS_KITS}


def tool_kits(name):
    spec = CATALOG.get(name)
    return frozenset(spec.kits) if spec else frozenset()
