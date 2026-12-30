"""Visibility views of the live v2 policies. Authorization stays with the scoped registry."""
from copy import deepcopy
from types import MappingProxyType

from spectrumagent.data import DataError
from .tool_policy import (CORE_TOOLS, ENABLE_KIT, EXPERIMENT_GROUPS, EXPERIMENT_KITS,
                          FOCUSED_CORE, KIT_NAMES, PLANNING, V2_POLICIES)


KIT_MEMBERS = MappingProxyType({
    kit: frozenset(p.name for p in V2_POLICIES.values() if not p.hidden and kit in p.kits)
    for kit in KIT_NAMES
})
ANALYSIS_KITS = MappingProxyType({kit: KIT_MEMBERS[kit] for kit in EXPERIMENT_KITS})
WORKSPACE_KITS = MappingProxyType({kit: members for kit, members in KIT_MEMBERS.items()
                                   if kit not in EXPERIMENT_KITS})
GROUP_MEMBERS = MappingProxyType({
    group: frozenset(name for name in KIT_MEMBERS['experiment'] if group in V2_POLICIES[name].groups)
    for group in EXPERIMENT_GROUPS
})

KIT_HELP = {
    'steps': '保存分次讲解或操作计划',
    'experiment': '分类、回归与体检，指定 group',
    'results': '历史比较、归档模型与实物评价',
    'inference': '推理建稿、验输入、前景试算与结果',
    'annotation': '对话标注画布、SAM、波段验证、自动标注与参考方案',
    'preprocess_recipe': '预处理试算、算子校验、曲线、配方和记录',
    'regression': '旧版样品回归和已注册模型',
    'admin': '数据源、导入、删除预览与设置查询',
}
GROUP_HELP = {
    'inputs': '导入、划分、建稿、体检',
    'workspace': '图片划分、映射审计、参数与预览',
    'draft': '编辑恢复、波段复用',
    'sampling': '取谱、配对、实物分组',
    'study': '寻优、排名、采纳',
}

# Common work is directly callable. Discovery adds the larger specialist schemas.
ORCHESTRATION = frozenset({
    'workspace.current', 'datasets.list', 'datasets.describe', 'tasks.observe',
    'experiments.tables_list', 'experiments.input_inspect', 'experiments.csv_training_prepare',
    'experiments.csv_split', 'experiments.draft_get', 'experiments.draft_update',
    'experiments.data_profile', 'experiments.workspace_training_prepare',
    'experiments.study_prepare', 'experiments.study_result', 'experiments.history_list',
    'experiments.explain_result', 'experiments.inference_get', 'experiments.inference_inspect',
    'experiments.inspect', 'experiments.request_run', 'preprocess.operators', 'preprocess.preview',
})


def tool_kits(name):
    policy = V2_POLICIES.get(name)
    return frozenset(policy.kits) if policy else frozenset()


def unavailable_analysis_kits(available_names):
    # Shared reads (dataset discovery, operator catalogue) never unlock a kit.
    return {kit for kit, members in ANALYSIS_KITS.items()
            if not any(V2_POLICIES[name].experiment for name in members & available_names)}


def compact_schema(node):
    """Project generated schemas without touching validation adapters or property names."""
    if isinstance(node, list):
        return [compact_schema(child) for child in node]
    if not isinstance(node, dict):
        return node
    result = {}
    for key, value in node.items():
        if key in ('title', 'examples') or key == 'default' and value is None:
            continue
        if key == 'properties':
            result[key] = {field: compact_schema(sub) for field, sub in value.items()}
        elif key in ('items', 'anyOf', 'oneOf', 'allOf', 'additionalProperties'):
            result[key] = compact_schema(value)
        else:
            result[key] = value
    # A literal already specifies its type. Keep enum values, including
    # nullable choices, rather than repeating anyOf wrappers per field.
    if result.get('type') == 'string' and (isinstance(result.get('const'), str)
            or result.get('enum') and all(isinstance(v, str) for v in result['enum'])):
        result.pop('type')
    # JSON Schema type arrays preserve explicit null as well as omission.
    options = result.get('anyOf', [])
    if options and all(set(option) == {'type'} and isinstance(option['type'], str) for option in options):
        if 'type' not in result:
            result['type'] = [option['type'] for option in result.pop('anyOf')]
        return result
    if len(options) == 2 and options[1] == {'type': 'null'}:
        first = options[0]
        if (set(first) in ({'enum'}, {'const'})
                and not result.keys() & {'enum', 'const', 'type'}):
            result.pop('anyOf')
            values = first['enum'] if 'enum' in first else [first['const']]
            result['enum'] = list(values) if None in values else [*values, None]
            return result
        if (isinstance(first.get('type'), str) and not (first.keys() & result.keys())
                and first.keys() <= {'type','description','minimum','maximum','exclusiveMinimum',
                                     'exclusiveMaximum','minLength','maxLength','pattern','items',
                                     'minItems','maxItems','properties','additionalProperties','required'}):
            result.pop('anyOf')
            result.update(first, type=[first['type'], 'null'])
    return result


class ToolOffer:
    """One immutable-in-use request view. Never add authority to the scoped snapshot."""

    def __init__(self, tools, active_kits, groups=(), *, blocked=(), only=None, observation=False,
                 planning=(), preferred=(), expanded=False):
        self.observation = observation
        self.sample_preset = False
        self.tools = {t['function']['name']: t for t in tools
                      if (p := V2_POLICIES.get(t['function']['name'])) and not p.hidden and p.name != 'goals.intent'}
        self.eligible = self.tools.keys() - set(blocked)
        # A generic client or restored approval has no live planning request.
        self.eligible -= PLANNING - set(planning)
        if only is not None:
            self.eligible &= only
        self.allowed = {kit for kit, members in KIT_MEMBERS.items() if members & self.eligible}
        self.allowed -= unavailable_analysis_kits(self.eligible)
        # A shared summary alone is not a workspace or Study capability.
        self.options = {g for g, members in GROUP_MEMBERS.items()
                        if any(V2_POLICIES[n].experiment and len(V2_POLICIES[n].groups) == 1
                               for n in members & self.eligible)}
        if not self.options:
            self.allowed.discard('experiment')
        self.kits = set(active_kits) & self.allowed
        self.groups = set(groups) & self.options if 'experiment' in self.kits else set()
        if only is not None:
            plan_only = bool(self.eligible) and self.eligible <= PLANNING
            self.kits = ({'annotation'} if plan_only else {'experiment'}) if self.eligible and not observation else set()
            self.groups = {'workspace'} if 'experiment' in self.kits else set()
            self.allowed.clear()
            self.options.clear()
            self.names = self.eligible
            return
        if 'experiment' in self.kits and not self.groups:
            if groups:
                self.kits.remove('experiment')
            else:
                self.groups.add(self.default_group())
        focused = self.kits & ANALYSIS_KITS.keys() and not self.kits & WORKSPACE_KITS.keys()
        names = set(FOCUSED_CORE if focused else CORE_TOOLS)
        for kit in self.kits - {'experiment'}:
            names.update(KIT_MEMBERS[kit])
        for group in self.groups:
            names.update(GROUP_MEMBERS[group])
        if not expanded:
            names -= PLANNING
        names.update(preferred)
        self.names = self.eligible & names
        if not self.allowed:
            self.names.discard(ENABLE_KIT)

    @classmethod
    def for_turn(cls, tools, kits, enabled_groups, context, workflow, reads, *,
                 catalogues, adoption, **options):
        """Project the same scoped capabilities for discovery, retries and model requests."""
        from . import observations
        from .experiment_arguments import IMAGE_READS
        from .tools.preprocess_preview import ADOPT, TOOL

        blocked = set(context.blocked) if context else set()
        if not adoption:
            blocked.add(ADOPT)
        groups = set(enabled_groups)
        active = set(kits)
        only = None
        if context:
            active.update(context.kits)
            groups.update(context.groups)
            if context.image_read_only:
                only = IMAGE_READS
            if reads.answers or reads.issues:
                blocked.update({'experiments.draft_cancel', 'experiments.study_cancel', 'experiments.inference_cancel'})
            available = catalogues | {name for name, *_ in reads.answers}
            if 'experiments.tables_list' in available:
                active.add('experiment')
                groups.add('inputs')
            # Either catalogue can supply a verified reference. Expose input
            # binding without selecting a model or a table on the user's behalf.
            if 'experiments.history_list' in available or ('experiments.tables_list' in available
                    and (workflow.focus or (workflow.training and workflow.training.experiment_id))):
                active.add('inference')
        offer = cls(tools, active, groups, blocked=blocked, only=only, **options)
        binding = getattr(context, 'sampling_binding', None)
        offer.sample_preset = bool(binding and binding.get('table') and workflow.sampled_table
                                   and binding['table'] == workflow.sampled_table['table_id']
                                   and workflow.sampling_review == binding['token'])
        extra = set()
        if not context or not context.image_read_only:
            extra.update(observations.READS)
            if context:
                extra.update(ORCHESTRATION)
                if not reads.issues and any(type(row.get(k)) is int and row[k] > 0
                        for row in reads.cache.values() for k in ('saved', 'annotated_count')):
                    extra.add('experiments.sampling_draft')
        if ADOPT in offer.eligible:
            extra.update((ADOPT, TOOL))
        offer.names.update(offer.eligible & extra)
        return offer

    def steps(self, definition):
        """A request-local control, never a registry capability or resumable approval."""
        from .step_plan import TOOL
        name = definition['function']['name']
        if name != TOOL or name in self.tools:
            raise ValueError('invalid dynamic step binding')
        self.tools[name] = definition
        self.names.add(name)

    def default_group(self):
        return next(g for g in EXPERIMENT_GROUPS if g in self.options)

    def expansion(self, arguments):
        kit, group = arguments['kit'], arguments.get('group')
        if kit not in self.allowed:
            raise DataError('SESSION_SCOPE_MISMATCH', '当前会话不提供该套件，请核对会话范围。')
        if group is not None and (kit != 'experiment' or group not in self.options):
            raise DataError('TOOL_GROUP_UNAVAILABLE', '当前业务状态不提供该工具组，请先核对数据来源与草稿。')
        if kit == 'experiment' and not group:
            group = next(g for g in EXPERIMENT_GROUPS if g in (self.groups or self.options))
        return kit, group

    def discovery_hint(self, target):
        kit, group = target
        members = GROUP_MEMBERS[group] if group else KIT_MEMBERS[kit]
        visible = '、'.join(sorted(members & self.names))
        label = f'{kit} / {group}' if group else kit
        hint = f'{label} 已展开。请从当前工具中选择下一步，勿重复展开。可用工具有 {visible}。'
        other = self.options - self.groups
        if group and other:
            hint += '如需其他实验组，请显式指定 group，可选 ' + '、'.join(sorted(other)) + '。'
        return hint

    def snapshot(self, *, workspace_parameters=True, table_task=None, empty_training=False,
                 active_grid=False, fixed_images=False):
        result = []
        for name, tool in self.tools.items():
            if name not in self.names:
                continue
            if name == 'experiments.draft_get' and not workspace_parameters:
                # ParameterQuery depends on a saved image selection. Do not
                # advertise that branch or its definitions for table drafts.
                tool = deepcopy(tool)
                fn = tool['function']
                fn['description'] = '空参数读取当前训练方案摘要。已有修订和参数可直接用于修改。'
                fn['parameters'] = {'type': 'object', 'properties': {}, 'additionalProperties': False}
            elif name == ENABLE_KIT:
                # Narrow only the wire copy. Validation still checks the live policy.
                tool = deepcopy(tool)
                fn = tool['function']
                props = fn['parameters']['properties']
                props['kit']['enum'] = sorted(self.allowed)
                props['kit']['description'] = '。'.join(f'{k} {KIT_HELP[k]}' for k in KIT_NAMES if k in self.allowed)
                fn['description'] += ' 当前已展开套件 ' + ('、'.join(sorted(self.kits)) or '无')
                if 'experiment' in self.allowed:
                    props['group'] = {'type': 'string', 'enum': sorted(self.options),
                                      'description': '仅 experiment。' + '。'.join(
                                          f'{g} {GROUP_HELP[g]}' for g in EXPERIMENT_GROUPS if g in self.options)}
                    fn['description'] += '；当前实验组 ' + ('、'.join(sorted(self.groups)) or '无')
                else:
                    props.pop('group', None)
            fn = tool['function']
            schema = compact_schema(fn['parameters'])
            if name.startswith('experiments.'):
                props = schema.get('properties', {})
                if name == 'experiments.sampling_draft' and not self.sample_preset:
                    props.pop('preset', None)
                if 'advice' in props:
                    props['advice']['description'] = '可选补充答复，不含路径。'
                if name in ('experiments.draft_update', 'experiments.inference_update'):
                    # The loop injects the bound revision before strict validation.
                    required = [key for key in schema.pop('required', ()) if key != 'expected_revision']
                    if required:
                        schema['required'] = required
                if name == 'experiments.csv_training_prepare':
                    props.pop('continue_planning', None)
                if name == 'experiments.draft_update':
                    if active_grid:
                        grid = props['comparison']
                        shape = grid.get('anyOf', [grid])[0]
                        shape.pop('required', None)
                        shape['anyOf'] = [{'required': ['preprocessing']}, {'required': ['models']}]
                        grid['description'] = '修改现有候选的一个或两个维度，省略的维度沿用当前修订。单独调用。'
                    if 'preprocess.adoption' in self.names:
                        fn = dict(fn, description='保存用户直接指定的参数。来源是试算候选（包括只取其一个参数）时用候选采纳工具保留来源，不能手抄数值。')
                    if empty_training and 'draft' not in self.groups:
                        # Saved annotations have their own creation tool until bound to a draft.
                        props = {k: props[k] for k in ('expected_revision', 'name', 'comparison', 'test_usage',
                                                       'preprocessing', 'model')}
                        schema['properties'] = props
                        hint = '已标注图片先用 workspace_training_prepare。' if 'experiments.workspace_training_prepare' in self.names else ''
                        fn = dict(fn, description=hint+'项目表先用 csv_training_prepare。建稿或展开 draft 后提供完整编辑字段。')
                    if fixed_images and 'train' in props:
                        # apply_draft_patch fixes membership and shares extraction across both sides.
                        for side in ('train', 'test'):
                            variants = props[side]['anyOf'][0]['oneOf']
                            roi = next(v for v in variants if v['properties']['kind']['const']=='roi_images')
                            roi['properties'].pop('members', None)
                            if side == 'test':
                                for key in ('max_per_class', 'sampling_seed'):
                                    roi['properties'].pop(key, None)
                            props[side] = roi
                    if 'preprocessing_edits' in props:
                        # Full replacement and edits share the same operator objects.
                        steps = props['preprocessing']['items']['anyOf'][0]['oneOf']
                        operators = [step['properties']['op']['const'] for step in steps]
                        props['preprocessing_edits']['items']['properties']['step'] = {
                            'type': 'object', 'required': ['op'], 'properties': {'op': {'enum': operators}}}
                        props['preprocessing_edits']['description'] += ' step 的字段同 preprocessing 中对应 op。'
                    if table_task:
                        # The table owns its target and partitions. Operator schemas
                        # remain identical for empty and populated pipelines.
                        for field in ('train', 'test', 'test_numbers', 'inference_numbers', 'isolation_goal',
                                      'classes', 'task_type', 'sample_evaluation'):
                            props.pop(field, None)
                        options = props['axis']['anyOf'][0]['oneOf']
                        options[:] = [branch for branch in options
                                      if branch['properties']['kind']['const'] != 'archive']
                        if table_task == 'regression':
                            props.pop('additional_metrics', None)
                        else:
                            props.pop('target_name', None)
                            props.pop('target_unit', None)
            if name in ORCHESTRATION:
                # A nested parameter name already describes its role. Keep every
                # constraint and alternative, but avoid repeating help paragraphs.
                def concise(node, depth=0):
                    if isinstance(node, list):
                        for value in node:
                            concise(value, depth)
                    elif isinstance(node, dict):
                        if depth > 1 and 'description' in node and isinstance(node['description'], str):
                            node.pop('description')
                        for key, value in node.items():
                            concise(value, depth + int(key == 'properties'))
                concise(schema)
                if name == 'preprocess.operators':
                    description = '分类与回归用 experiments.pipeline，工作台用 preprocess.image_run。查询算子和参数约束。'
                    if 'preprocess_recipe' not in self.kits:
                        # The catalogue needs only adapter/op/version. Advanced
                        # validation inputs remain available through discovery.
                        schema['properties'].pop('params', None)
                        schema['properties'].pop('context', None)
                        description += '校验 params/context 展开 preprocess_recipe。'
                    fn = dict(fn, description=description)
                elif name == 'preprocess.preview':
                    fn = dict(fn, description='在当前数据源试算预处理效果，不写入训练方案。')
            tool = {**tool, 'function': {**fn, 'parameters': schema}}
            result.append(tool)
        return result


def request_tools(tools, active_kits, groups=(), **limits):
    return ToolOffer(tools, active_kits, groups, **limits).snapshot()


def missing_kit(name, offer):
    """Return the smallest legal expansion, never permission to execute the call."""
    if name not in offer.tools:
        raise DataError("TOOL_NOT_FOUND", "工具未在当前会话中提供")
    if name not in offer.eligible:
        raise DataError('TOOL_GROUP_UNAVAILABLE', '当前操作缺少所需来源、有效草稿或预览，或任务正在运行。')
    kits = tool_kits(name) & offer.allowed
    if ENABLE_KIT not in offer.names or not kits:
        raise DataError('TOOL_NOT_FOUND', '当前没有可展开的工具套件。')
    if 'results' in kits:
        return 'results', None
    if 'experiment' in kits:
        for group in V2_POLICIES[name].groups:
            if group in offer.options:
                return 'experiment', group
        kits.remove('experiment')
    if not kits:
        raise DataError('TOOL_GROUP_UNAVAILABLE', '当前没有可展开的工具组。')
    return min(kits), None
