"""Local import suggestions and shared mapping text validation."""
from collections import Counter
import json
import re
from uuid import uuid4

from backend.database import connect_database
from spectrumagent.annotation.labels import LabelStore
from spectrumagent.annotation.mapping import MappingPlan
from spectrumagent.annotation.mapping_store import Scope
from spectrumagent.annotation.mapping_tables import role
from spectrumagent.data import DataError
from .llm import ABSOLUTE_FRAGMENT


INTENT = re.compile(r'^材质$|材质.{0,8}(?:分类|归类|合并|标签)|按.{0,24}(?:分类|归类|分组|品类|材质|目录名|文件夹名|文件名)|'
                    r'(?:依据|根据|改成|改为|换成|换为|切换到?|切到|切回|换回).{0,12}(?:材质|品类)|对应表|类别映射|标签映射|'
                    r'排除.*文件夹|只保留|合并.{0,12}(?:类|标签)|(?:目录|文件夹).*(?:对应|排除|改为|归入|应该是)|'
                    r'(?:跳过|排除).*(?:不确定|未知|目录)|(?:不确定|无法确定|未匹配).*跳过|'
                    r'映射规则|分类依据|分类方式|品类名称|按品类|按照品类', re.I)


def encode(value):
    return json.dumps(value,ensure_ascii=False,separators=(',',':'))


def clean(value):
    # Treat all local names and cells as untrusted data even in open-access mode.
    if not isinstance(value,str):
        return value
    if (ABSOLUTE_FRAGMENT.search(value) or re.search(r'\[\s*\[|\blabel_map\b',value,re.I) or re.search(
            r'[:\\]|(?:\d+[.,\s]+){4}|\.(?:hdr|img|raw|mat|npz)\b|[\x00-\x1f]|'
            r'^\s*[+-]?\d+(?:\.\d+|[Ee][+-]?\d+)\s*$',value,re.I)):
        return '已隐藏'
    return value.replace('/','／').replace('"','”')[:80]


def _directory_targets(items, intent):
    """Resolve only explicit directory names, suffixes or local references."""
    text = intent.replace('／','/').replace('\\','/').casefold()
    groups = {item.group:item.directory for item in items}
    counts = Counter(item.group for item in items)
    by_leaf = {}
    for ref, name in groups.items():
        parts = name.casefold().split('/')
        if ref.casefold() in text:
            by_leaf.setdefault(parts[-1],{})[ref] = len(parts)+1
            continue
        for start in range(len(parts)):
            suffix = '/'.join(parts[start:])
            if re.search(r'(?<![a-z0-9_])'+re.escape(suffix)+r'(?![a-z0-9_])',text):
                by_leaf.setdefault(parts[-1],{})[ref] = len(parts)-start
                break
    allowed = set()
    for candidates in by_leaf.values():
        best = max(candidates.values())
        matches = [ref for ref,n in candidates.items() if n==best]
        if len(matches)>1 and (not re.search(r'(?:全部|所有)(?:的)?同名|同名(?:目录|文件夹)?(?:都|全部)',text)
                               or re.search(r'不要|不选|不是|(?<!类)别|取消|是否|吗|[?？]', text)):
            options = '、'.join(f'{clean(groups[ref])}（{counts[ref]} 张，{ref}）' for ref in matches[:5])
            return set(), f'有 {len(matches)} 个同名目录。请在指令中指定相对路径、目录引用或“全部同名目录”。{options}。原设置保留。'
        allowed.update(matches)
    return allowed, ''


def propose(machine,state,intent,check):
    """Import alone can only seed the local intake form. Subsequent edits use mapping.plan."""
    try:
        store = LabelStore(machine.tools.data_intake.database)
        with connect_database(store.database) as db:
            scope = Scope(db,store,state['label_project_id'],machine.session_id,state['id'],check)
        if not scope.tables and not intent:
            return ''
        goals = re.findall(r'(?:按(?:照)?|换成|换为|改为|改成|切换到|切到|切回|换回|依据)\s*(材质|品类|品名|产品名称)',intent)
        target = goals[-1] if goals else intent
        goal = ('directory' if re.search(r'按(?:照)?文件夹名|按(?:照)?目录名',intent) else
                'category' if re.search('品类|品名|产品名称',target) and '材质' not in target else
                'material' if '材质' in target else '')
        prior = state.get('mapping_plan')
        pending_review = state.get('mapping_review',False)
        if scope.latest and scope.latest[1] and json.loads(scope.latest[3]).get('proposal') == state.get('mapping_revision'):
            prior = None
            pending_review = False
        if scope.latest and not scope.latest[1]:
            config = json.loads(scope.latest[3])
            if config.get('proposal') == state.get('mapping_revision'):
                prior = config['plan']
                pending_review = False
        plan = MappingPlan.model_validate(prior) if prior and not goal else scope.suggest(goal=goal)
        # A deictic correction is safe only if the user identified a unique
        # directory. The model cannot choose an arbitrary example on their behalf.
        if re.search('这个目录|该目录|这个文件夹',intent) and len({i.group for i in scope.items})>1:
            return '请在映射详情中指定该目录的类别，或在对话中写明目录名称。其余设置保留。'
        if goal == 'material' and not plan.table and not re.search('文件名|目录名|文件夹名|不用表',intent):
            return '未找到可核实的材质字段，请选择对应表或手工指定标签。'
        if goal in ('material','category') and plan.table:
            fields = scope.table(plan.table,plan.sheet).columns(plan.header,plan.height)
            preferred = [i for i,f in enumerate(fields,1) if role(f)==goal and i!=plan.key]
            if not preferred or len(preferred)>1 and plan.target not in preferred:
                return '无法唯一确定分类字段，请在接入卡核对分类依据。原设置保留。'
            if len(preferred)==1 and plan.target!=preferred[0]:
                plan = plan.model_copy(update=dict(target=preferred[0],basis='',overrides=[],
                                                   merge=[],keep=[],unresolved='review'))
        if '只保留' in intent:
            names = [s.strip() for s in re.split(r'[,，、和及\s]+',intent.partition('只保留')[2].strip('。！! '))
                     if s.strip()]
            if names and len(names)<=256 and all(len(n)<=100 for n in names):
                plan = plan.model_copy(update={'keep':names})
        negative = re.search(r'不要|不用|不再|不跳过|别跳过|别排除|不排除|取消跳过|保留未知|未知.*保留|[?？]',intent)
        if negative:
            # Reattach only the actual prior overrides below, with matching basis.
            plan = plan.model_copy(update={'unresolved':'review','overrides':[]})
        elif '跳过' in intent:
            plan = plan.model_copy(update={'unresolved':'skip'})
        elif plan.unresolved=='skip' and (not prior or prior.get('unresolved')!='skip'
                                          or prior.get('basis')!=scope.basis(plan)):
            plan = plan.model_copy(update={'unresolved':'review'})
        # Preserve overrides only when the source basis still matches.
        if prior and prior.get('overrides') and prior.get('basis') == scope.basis(plan):
            old = MappingPlan.model_validate(prior)
            merged = {o.ref:o for o in old.overrides if o.basis == old.basis}
            merged.update((o.ref,o) for o in plan.overrides)
            plan = MappingPlan.model_validate({**plan.model_dump(), 'overrides':list(merged.values())})
        config,_,stats,_ = scope.run(plan)
        dropped = bool(pending_review or stats['detached'] or stats['basis_changed'] or prior and (
            any(o not in config['plan']['overrides'] for o in prior.get('overrides',[]))
            or prior.get('basis') != config['plan']['basis'] and
            (prior.get('keep') or prior.get('merge') or prior.get('unresolved') == 'skip')))
        state.update(mapping_plan=config['plan'],mapping_revision=uuid4().hex,mapping_review=dropped,
                     mapping_origin='local',label_form_open=False)
        basis = config['fields'][plan.target-1] if plan.table else ('文件名' if plan.rule.source=='file' else '目录名')
        message = '使用本地推荐，请核对分类依据和自定义规则。'
        if dropped or stats['corrections']:
            message += '旧人工设置未全部沿用，请核对改类及排除项。'
        return (message+f"按{clean(basis)}，{stats['matched']} 张有单一预期，{stats['pending']} 张待核对。"
                '请在接入卡确认标签，再开始自动标注。')
    except (DataError,ValueError,OSError,RuntimeError,TypeError,KeyError):
        check()
        return '暂时无法生成分类方案，请在接入卡选择对应表或调整规则。已登记图片保留。'
