"""Static policy for the current main catalogue. No service bindings or I/O."""
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Iterable, Literal, get_args

from .local_admin import local_hint


Kit = Literal["annotation", "preprocess_recipe", "regression", "admin", "experiment", "results", "inference", "steps"]
ExperimentGroup = Literal["inputs", "workspace", "draft", "sampling", "study"]
EXPERIMENT_GROUPS = get_args(ExperimentGroup)
Scope = Literal["public", "global", "discovery", "cube", "batch", "nested", "run", "modeling_read", "modeling_write"]
KIT_NAMES = get_args(Kit)
EXPERIMENT_KITS = ("experiment", "results", "inference")
ENABLE_KIT = "tools.enable_kit"

# Historical registrations removed by register_current. Never grant access by prefix.
RETIRED_NAMES = frozenset({
    "sessions.create_work",
    "annotations.draft_confirm", "training_mat.export", "preprocess.run", "preprocess.compare",
    "preprocess.run_default", "preprocess.run_batch", "preprocess.recipe_version_add",
    "preprocess.draft_confirm", "preprocess.draft_execute", "modeling.preflight", "modeling.classify",
    "workspace.classify", "labels.tree_preview", "labels.tree_apply", "annotations.ensure_labels",
    "labels.create", "labels.update", "labels.delete", "labels.merge", "labels.samples",
})
RETIRED_PREFIXES = ("versions.", "training_sets.")


def is_retired(name: str) -> bool:
    if name.startswith("sa_"):
        name = name[3:].replace("__", ".")
    return name in RETIRED_NAMES or name.startswith(RETIRED_PREFIXES)


class Effect(str, Enum):
    READ = "read"
    GUIDE = "guide"
    PREVIEW = "preview"
    BROWSE = "browse"
    WRITE = "write"
    CONTROL = "control"

    @property
    def writes(self):
        return self in (Effect.WRITE, Effect.CONTROL)


Rule = Literal["planning", "browse", "read", "guide", "write", "task", "draft", "edit_recipe", "save_recipe"]


@dataclass(frozen=True, slots=True)
class DraftFact:
    # A string is a persisted id. An integer refers to an earlier call's receipt.
    target: str | int
    source: str | None


@dataclass(frozen=True, slots=True)
class ToolPolicy:
    name: str
    scope: Scope
    count_as: Rule
    kits: tuple[Kit, ...] = ()
    core: Literal["standard", "focused"] | None = None
    hidden: bool = False
    numerical: bool = False
    human_check: bool = False
    # Preserve the narrower WORKSPACE_ADDITIONS compatibility view.
    addition: bool = False
    # Experiment inputs and patches distinguish omission from explicit null.
    arguments: Literal["complete", "patch", "experiment"] = "complete"
    groups: tuple[ExperimentGroup, ...] = ()

    @property
    def experiment(self):
        return self.arguments == "experiment"

    def effect(self, arguments, current: DraftFact | None = None) -> Effect:
        """Use validated arguments only. Missing draft facts never imply reuse."""
        if self.name == 'experiments.workspace_split_preview':
            return Effect.WRITE if arguments.get('mode') == 'discard' else Effect.READ
        if self.name == 'experiments.workspace_split' and arguments.get('spatial') is not None:
            return Effect.PREVIEW
        if self.count_as == 'planning':
            if self.name == 'annotation.guide' or arguments.get('operation') == 'clarify':
                return Effect.GUIDE
            if self.name == 'automatic.plan' and arguments.get('operation') == 'capabilities':
                return Effect.READ
            if (self.name == 'labels.plan' and not arguments.get('names')
                    or self.name == 'mapping.plan' and arguments.get('operation') == 'view'):
                return Effect.BROWSE
            return Effect.PREVIEW
        if self.count_as == "task":
            return Effect.READ if arguments["action"] in ("get", "events") else Effect.CONTROL
        if self.count_as == "draft":
            source = arguments.get("source_recipe_version_id")
            if arguments.get("draft_id") or (
                not arguments.get("new_plan") and current is not None
                and (source is None or source == current.source)
            ):
                return Effect.READ
            return Effect.WRITE
        if self.count_as in ("edit_recipe", "save_recipe"):
            return Effect.WRITE
        return Effect(self.count_as)

    def repeat_key(self, arguments):
        # Do not count ignored optional fields or a provider call id as progress.
        if self.count_as == "draft" and arguments.get("draft_id"):
            return {"draft_id": arguments["draft_id"]}
        if self.count_as == "task" and arguments["action"] != "events":
            return {k: v for k, v in arguments.items() if k != "after"}
        return arguments


def index_policies(rows: Iterable[ToolPolicy]):
    """Validate before indexing so duplicate declarations cannot overwrite one another."""
    policies = {}
    for row in rows:
        name = row.name
        if name in policies:
            raise ValueError(f"duplicate tool policy: {name}")
        if not name or local_hint(name) or is_retired(name):
            raise ValueError(f"retired or invalid tool policy: {name}")
        if row.scope not in get_args(Scope):
            raise ValueError(f"invalid scope for {name}: {row.scope}")
        if row.arguments not in ("complete", "patch", "experiment"):
            raise ValueError(f"invalid argument contract for {name}")
        if row.count_as not in get_args(Rule):
            raise ValueError(f"invalid accounting rule for {name}")
        if not isinstance(row.kits, tuple) or any(kit not in KIT_NAMES for kit in row.kits):
            raise ValueError(f"invalid kit for {name}: {row.kits}")
        if len(set(row.kits)) != len(row.kits):
            raise ValueError(f"duplicate kit for {name}")
        if (bool(row.groups) != ("experiment" in row.kits)
                or not isinstance(row.groups, tuple) or len(set(row.groups)) != len(row.groups)
                or any(group not in EXPERIMENT_GROUPS for group in row.groups)
                or len(row.groups) > 1 and row.count_as != "read"):
            raise ValueError(f"invalid experiment groups for {name}")
        if any(type(flag) is not bool for flag in (row.hidden, row.numerical, row.human_check, row.addition)):
            raise ValueError(f"invalid policy flag for {name}")
        if row.core not in (None, "standard", "focused") or (row.hidden and row.core):
            raise ValueError(f"invalid core visibility for {name}")
        if not (row.hidden or row.core or row.kits):
            raise ValueError(f"visible tool has no kit or core membership: {name}")
        policies[name] = row
    return MappingProxyType(policies)


# Each declaration is independent of the lifetime of any particular app.
V2_POLICIES = index_policies((
    # Core
    ToolPolicy("datasets.describe", "cube", "read", core="focused"),
    ToolPolicy("datasets.list", "discovery", "read", ("experiment",), core="standard",
               groups=("inputs", "sampling")),
    ToolPolicy("datasets.resolve", "discovery", "read", ("experiment",), core="standard",
               groups=("inputs", "sampling")),
    ToolPolicy(ENABLE_KIT, "public", "read", core="focused", arguments="patch"),
    ToolPolicy("workspace.current", "global", "read", core="focused"),
    ToolPolicy("tasks.observe", "nested", "read", ("preprocess_recipe", "results", "regression"),
               core="standard", arguments="patch"),

    # Shared display
    ToolPolicy("ui.show", "public", "read", ("annotation", "preprocess_recipe", "regression"), addition=True),

    # admin
    ToolPolicy("datasets.delete_preview", "global", "read", ("admin",), addition=True),
    ToolPolicy("datasets.import", "global", "write", ("admin",), addition=True),
    ToolPolicy("projects.paths_get", "public", "read", ("admin",)),
    ToolPolicy("settings.llm_get", "public", "read", ("admin",)),
    ToolPolicy("sources.list", "public", "read", ("admin",), addition=True),
    ToolPolicy("sources.scan", "public", "read", ("admin",), addition=True),

    # annotation
    ToolPolicy("annotation.guide", "nested", "planning", ("annotation",), arguments="patch"),
    ToolPolicy("automatic.plan", "nested", "planning", ("annotation",), arguments="patch"),
    ToolPolicy("automatic.task", "nested", "planning", ("annotation",), arguments="patch"),
    ToolPolicy("mapping.plan", "global", "planning", ("annotation",), arguments="patch"),
    ToolPolicy("labels.plan", "nested", "planning", ("annotation",), arguments="patch"),
    ToolPolicy("references.plan", "nested", "planning", ("annotation",), arguments="patch"),
    ToolPolicy("references.round", "nested", "planning", ("annotation",), arguments="patch"),
    ToolPolicy("annotations.apply_candidate", "cube", "write", ("annotation",)),
    ToolPolicy("annotations.configure", "cube", "write", ("annotation",)),
    ToolPolicy("annotations.context", "cube", "read", ("annotation",)),
    ToolPolicy("annotations.draft_add_region", "cube", "write", ("annotation",), hidden=True),
    ToolPolicy("annotations.draft_get", "cube", "read", ("annotation",)),
    ToolPolicy("annotations.draft_select_candidates", "cube", "write", ("annotation",), hidden=True),
    ToolPolicy("annotations.edit_region", "cube", "write", ("annotation",)),
    ToolPolicy("annotations.mark_region", "cube", "write", ("annotation",)),
    ToolPolicy("annotations.open", "cube", "write", ("annotation",), addition=True),
    ToolPolicy("annotations.prepare", "cube", "write", ("annotation",)),
    ToolPolicy("annotations.prepare_batch", "batch", "write", ("annotation",)),
    ToolPolicy("annotations.propose", "cube", "write", ("annotation",)),
    ToolPolicy("annotations.reject_candidate", "cube", "write", ("annotation",)),
    ToolPolicy("annotations.review", "cube", "write", ("annotation",)),
    ToolPolicy("annotations.band_validation", "nested", "read", ("annotation",), arguments="patch"),
    ToolPolicy("annotations.band_eligibility", "nested", "read", ("annotation",), arguments="patch"),
    ToolPolicy("annotations.band_options", "nested", "read", ("annotation",), arguments="patch"),
    ToolPolicy("annotations.band_preview", "nested", "read", ("annotation",), arguments="patch"),
    ToolPolicy("annotations.sam_preview", "nested", "read", ("annotation",), arguments="patch"),
    ToolPolicy("annotations.observe", "nested", "read", ("annotation",), arguments="patch"),
    ToolPolicy("annotations.status_batch", "nested", "browse", ("annotation",)),
    ToolPolicy("annotations.task", "public", "task", ("annotation",)),
    ToolPolicy("annotations.undo", "cube", "write", ("annotation",)),
    ToolPolicy("workspace.save_annotation", "cube", "guide", ("annotation",)),

    # preprocess_recipe
    ToolPolicy("preprocess.adoption", "nested", "write", ("preprocess_recipe",), arguments="patch"),
    ToolPolicy("preprocess.preview", "nested", "read", ("preprocess_recipe",), arguments="patch"),
    ToolPolicy("preprocess.draft_get", "public", "draft", ("preprocess_recipe",)),
    ToolPolicy("preprocess.draft_save", "public", "save_recipe", ("preprocess_recipe",)),
    ToolPolicy("preprocess.draft_update", "public", "write", ("preprocess_recipe",)),
    ToolPolicy("preprocess.operators", "public", "read", ("experiment", "preprocess_recipe"),
               groups=("inputs", "draft")),
    ToolPolicy("preprocess.recipe_create", "public", "write", ("preprocess_recipe",)),
    ToolPolicy("preprocess.recipe_delete", "public", "write", ("preprocess_recipe",)),
    ToolPolicy("preprocess.recipe_ensure", "public", "write", ("preprocess_recipe",)),
    ToolPolicy("preprocess.recipe_restore", "public", "write", ("preprocess_recipe",)),
    ToolPolicy("preprocess.recipe_select", "public", "write", ("preprocess_recipe",)),
    ToolPolicy("preprocess.recipes", "public", "read", ("preprocess_recipe",)),
    ToolPolicy("preprocess.run_export", "run", "write", ("preprocess_recipe",)),
    ToolPolicy("preprocess.run_get", "run", "read", ("preprocess_recipe",)),
    ToolPolicy("preprocess.runs", "global", "read", ("preprocess_recipe",)),
    ToolPolicy("workspace.preprocess", "global", "write", ("preprocess_recipe",)),
    ToolPolicy("workspace.recipe_edit", "public", "edit_recipe", ("preprocess_recipe",)),

    # regression
    ToolPolicy("labels.continuous_create", "public", "write", ("regression",)),
    ToolPolicy("modeling.classification_infer", "modeling_write", "write", ("regression",), hidden=True, numerical=True),
    ToolPolicy("modeling.classification_result", "modeling_read", "read", ("regression",), hidden=True),
    ToolPolicy("modeling.classification_task", "modeling_write", "task", ("regression",), hidden=True),
    ToolPolicy("modeling.coefficients", "modeling_read", "read", ("regression",)),
    ToolPolicy("modeling.infer", "modeling_write", "write", ("regression",), numerical=True),
    ToolPolicy("modeling.inference", "modeling_read", "read", ("regression",)),
    ToolPolicy("modeling.metrics", "modeling_read", "read", ("regression",)),
    ToolPolicy("modeling.register", "modeling_write", "write", ("regression",)),
    ToolPolicy("modeling.registry", "modeling_read", "read", ("regression",)),
    ToolPolicy("modeling.regress", "global", "write", ("regression",), numerical=True),
    ToolPolicy("modeling.regression_plan_execute", "global", "write", ("regression",), numerical=True),
    ToolPolicy("modeling.regression_plan_get", "global", "read", ("regression",)),
    ToolPolicy("modeling.regression_plan_review", "global", "write", ("regression",)),
    ToolPolicy("modeling.regression_plan_update", "global", "write", ("regression",), arguments="patch"),
    ToolPolicy("modeling.run", "modeling_read", "read", ("regression",)),
    ToolPolicy("modeling.runs", "modeling_read", "read", ("regression",)),
    ToolPolicy("modeling.set_stage", "modeling_write", "write", ("regression",)),
    ToolPolicy("modeling.target_set", "cube", "write", ("regression",)),
    ToolPolicy("modeling.targets", "public", "read", ("regression",)),
    ToolPolicy("modeling.targets_import", "global", "write", ("regression",)),
    ToolPolicy("modeling.training_task", "modeling_read", "task", ("regression",)),

    # experiment
    ToolPolicy("experiments.session_summary", "global", "read", ("experiment", "inference", "results"), arguments="experiment",
               groups=("inputs", "workspace", "draft", "sampling", "study")),
    ToolPolicy("experiments.archive_split", "global", "write", ("experiment",), arguments="experiment",
               groups=("inputs",)),
    ToolPolicy("experiments.csv_import_draft", "global", "write", ("experiment",), arguments="experiment",
               groups=("inputs",)),
    ToolPolicy("experiments.csv_probe", "global", "read", ("experiment",), arguments="experiment",
               groups=("inputs",)),
    ToolPolicy("experiments.csv_split", "global", "write", ("experiment",), arguments="experiment",
               groups=("inputs",)),
    ToolPolicy("experiments.csv_training_prepare", "global", "write", ("experiment",), arguments="experiment",
               groups=("inputs",)),
    ToolPolicy("experiments.data_profile", "global", "read", ("experiment",), arguments="experiment",
               groups=("inputs",)),
    ToolPolicy("experiments.draft_cancel", "global", "write", ("experiment",), arguments="experiment",
               groups=("draft",)),
    ToolPolicy("experiments.draft_get", "global", "read", ("experiment",), arguments="experiment",
               groups=("workspace", "draft", "study")),
    ToolPolicy("experiments.inspect", "global", "read", ("experiment",), arguments="experiment",
               groups=("draft", "study")),
    ToolPolicy("experiments.request_run", "global", "read", ("experiment", "inference"), arguments="experiment",
               groups=("draft",)),
    ToolPolicy("experiments.draft_resume", "global", "write", ("experiment",), arguments="experiment",
               groups=("draft",)),
    ToolPolicy("experiments.draft_update", "global", "write", ("experiment",), arguments="experiment",
               groups=("draft",)),
    ToolPolicy("experiments.group_split_preview", "global", "write", ("experiment",), arguments="experiment",
               groups=("sampling",)),
    ToolPolicy("experiments.history_list", "global", "read", ("experiment", "inference", "results"), arguments="experiment",
               groups=("draft", "study")),
    ToolPolicy("experiments.input_inspect", "global", "read", ("experiment",), arguments="experiment",
               groups=("inputs", "sampling")),
    ToolPolicy("experiments.paired_training_prepare", "global", "write", ("experiment",), arguments="experiment",
               groups=("sampling",)),
    ToolPolicy("experiments.pairing_preview", "global", "write", ("experiment",), arguments="experiment",
               groups=("sampling",)),
    ToolPolicy("experiments.reuse_bands", "global", "write", ("experiment",), arguments="experiment",
               groups=("draft",)),
    ToolPolicy("experiments.sampling_draft", "global", "write", ("experiment",), arguments="experiment",
               groups=("sampling",)),
    ToolPolicy("experiments.study_adopt", "global", "write", ("experiment",), arguments="experiment",
               groups=("study",)),
    ToolPolicy("experiments.study_cancel", "global", "write", ("experiment",), arguments="experiment",
               groups=("study",)),
    ToolPolicy("experiments.study_prepare", "global", "write", ("experiment",), arguments="experiment",
               groups=("study",)),
    ToolPolicy("experiments.study_result", "global", "read", ("experiment",), arguments="experiment",
               groups=("study",)),
    ToolPolicy("experiments.tables_list", "global", "read", ("experiment", "inference"), arguments="experiment",
               groups=("inputs",)),
    ToolPolicy("experiments.workspace_split_preview", "global", "read", ("experiment",), arguments="experiment",
               groups=("workspace",)),
    ToolPolicy("experiments.workspace_split", "global", "write", ("experiment",), arguments="experiment",
               groups=("workspace",)),
    ToolPolicy("experiments.workspace_training_prepare", "global", "write", ("experiment",), arguments="experiment",
               groups=("inputs",)),

    # results
    ToolPolicy("experiments.explain_result", "global", "read", ("results",), arguments="experiment"),
    ToolPolicy("experiments.history_compare", "global", "read", ("results",), arguments="experiment"),
    ToolPolicy("experiments.history_select", "global", "read", ("results",), arguments="experiment"),
    ToolPolicy("experiments.sample_evaluation_get", "global", "read", ("results",), arguments="experiment"),
    ToolPolicy("experiments.sample_evaluation_update", "global", "write", ("results",), arguments="experiment"),

    # inference
    ToolPolicy("experiments.inference_foreground_preview", "global", "read", ("inference",), arguments="patch"),
    ToolPolicy("experiments.inference_cancel", "global", "write", ("inference",), arguments="experiment"),
    ToolPolicy("experiments.inference_get", "global", "read", ("inference",), arguments="experiment"),
    ToolPolicy("experiments.inference_inspect", "global", "read", ("inference",), arguments="experiment"),
    ToolPolicy("experiments.inference_update", "global", "write", ("inference",), arguments="experiment"),

    # Hidden compatibility
    ToolPolicy("workspace.preflight", "global", "write", hidden=True),
))

BAND_READS = frozenset({'annotations.band_validation', 'annotations.band_eligibility', 'annotations.band_options', 'annotations.band_preview'})
TRIAL_READS = BAND_READS | {'experiments.inference_foreground_preview', 'annotations.sam_preview', 'preprocess.preview'}
PLANNING = frozenset(name for name, p in V2_POLICIES.items() if p.count_as == 'planning')
SCOPES = MappingProxyType({name: p.scope for name, p in V2_POLICIES.items()})
CORE_TOOLS = frozenset(name for name, p in V2_POLICIES.items() if p.core)
FOCUSED_CORE = frozenset(name for name, p in V2_POLICIES.items() if p.core == "focused")
HIDDEN_NAMES = frozenset(name for name, p in V2_POLICIES.items() if p.hidden)
# Static queries only. Dynamic calls and UI guidance have separate rules.
READ_TOOLS = frozenset(name for name, p in V2_POLICIES.items() if p.count_as == "read")
NUMERICAL_RUNS = frozenset(name for name, p in V2_POLICIES.items() if p.numerical)


def call_effect(call) -> Effect:
    """Evaluate a raw model tool call against its dynamic ToolPolicy without static read assumptions."""
    import json

    policy = V2_POLICIES.get(call.name)
    if policy is None:
        return Effect.WRITE
    if policy.count_as == "read" and call.name != "experiments.workspace_split_preview":
        return Effect.READ
    try:
        args = json.loads(call.arguments_json) if isinstance(call.arguments_json, str) else call.arguments_json
    except ValueError:
        return Effect.WRITE
    if not isinstance(args, dict):
        return Effect.WRITE
    if policy.count_as == "task" and "action" not in args:
        return Effect.CONTROL
    return policy.effect(args)


def call_is_read_only(call, *, exclude=()) -> bool:
    """True only when the call is outside excluded reads and its dynamic effect never writes."""
    if call.name in exclude or call.name not in V2_POLICIES:
        return False
    return not call_effect(call).writes


def validated_arguments(tools, name, raw):
    """Share the wire representation across dispatch, scope checks and replay keys."""
    model = tools.validate(name, raw)
    policy = V2_POLICIES.get(name)
    return model.model_dump(mode="json", exclude_unset=bool(policy and policy.arguments != "complete"))
