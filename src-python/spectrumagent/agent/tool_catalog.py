"""Visibility views of the live v2 policies. Authorization stays with the scoped registry."""
from copy import deepcopy
from types import MappingProxyType

from spectrumagent.data import DataError
from .tool_policy import (CORE_TOOLS, ENABLE_KIT, EXPERIMENT_GROUPS, EXPERIMENT_KITS,
                          FOCUSED_CORE, KIT_NAMES, V2_POLICIES)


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
    'experiment': '分类与回归训练，按 group 展开',
    'results': '查会话待办和下一步、上次实验、比较归档、解释指标或推理结果、实物评价',
    'inference': '只读查推理进度或结果摘要、用已归档模型检查输入、编辑推理草稿',
    'annotation': '工作台标注、自动任务进度与结果、参考区域和轮次',
    'preprocess_recipe': '工作台影像配方和旧处理记录',
    'regression': '旧版样品回归和已注册模型',
    'admin': '数据源、导入、删除预览与设置查询',
}
GROUP_HELP = {
    'inputs': '检查输入、体检、导入或划分 CSV、切分 NPZ/MAT、从表或工作台标注建草稿',
    'workspace': '已有工作台清单的划分、实物映射、隔离审计与组合预检',
    'draft': '创建、读取、恢复或编辑训练方案、算子、模型参数与波段复用',
    'sampling': '提取轻数据、外部原图与标注配对、按实物分组划分、从配对建方案',
    'study': '准备或取消寻优预览、查排名、采用候选',
}


def tool_kits(name):
    policy = V2_POLICIES.get(name)
    return frozenset(policy.kits) if policy else frozenset()


def unavailable_analysis_kits(available_names):
    # Shared reads (dataset discovery, operator catalogue) never unlock a kit.
    return {kit for kit, members in ANALYSIS_KITS.items()
            if not any(V2_POLICIES[name].experiment for name in members & available_names)}


class ToolOffer:
    """One immutable-in-use request view. Never add authority to the scoped snapshot."""

    def __init__(self, tools, active_kits, groups=(), *, blocked=(), only=None, observation=False):
        self.observation = observation
        self.tools = {t['function']['name']: t for t in tools
                      if (p := V2_POLICIES.get(t['function']['name'])) and not p.hidden}
        self.eligible = self.tools.keys() - set(blocked)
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
            self.kits = {'experiment'} if self.eligible and not observation else set()
            self.groups = {'workspace'} if self.eligible and not observation else set()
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
        self.names = self.eligible & names
        if not self.allowed:
            self.names.discard(ENABLE_KIT)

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

    def snapshot(self):
        result = []
        for name, tool in self.tools.items():
            if name not in self.names:
                continue
            if self.observation and name == 'experiments.inference_get':
                tool = deepcopy(tool)
                fn = tool['function']
                fn['description'] = '只读查推理进度或结果摘要。current 查本次，latest 查上次提交。'
                fn['parameters']['properties']['query'] = {'type': 'string', 'enum': ['current', 'latest']}
                fn['parameters']['required'] = ['query']
            if name == ENABLE_KIT:
                # Narrow only the wire copy. Validation still checks the live policy.
                tool = deepcopy(tool)
                fn = tool['function']
                props = fn['parameters']['properties']
                props['kit']['enum'] = sorted(self.allowed)
                props['kit']['description'] = '。'.join(f'{k} {KIT_HELP[k]}' for k in KIT_NAMES if k in self.allowed)
                if 'experiment' in self.allowed:
                    props['group'] = {'type': 'string', 'enum': sorted(self.options),
                                      'description': '仅 experiment。' + '。'.join(
                                          f'{g} {GROUP_HELP[g]}' for g in EXPERIMENT_GROUPS if g in self.options)}
                    fn['description'] += ' 当前实验组 ' + ('、'.join(sorted(self.groups)) or '无')
                else:
                    props.pop('group', None)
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
