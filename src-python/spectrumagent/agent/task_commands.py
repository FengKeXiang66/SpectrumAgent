"""A small positive grammar for direct controls. No tool argument can supply consent."""
from dataclasses import dataclass
import re

from .authorization import QUESTION
from .observations import CHANGED, Inquiry, PRIVATE_HANDLE, recent
from .step_plan import number
from .task_intent import DOMAINS, ORDINAL

STOP = re.compile('停止|停掉|停下(?:来)?|终止|取消|暂停|停一下|停')
RECORD = re.compile('对账|核对.{0,18}(?:执行记录|任务记录|任务的记录|原记录|原始记录)|核对并更新')
DRY = re.compile(QUESTION + r'|没让|没叫|不要|禁止|不许|不想|不会|不准|不用|别|不[停取消]|假设|例如|示例|说过|建议|能停|可以停|停了|停没|停完|停止成功|取消成功|取消了|停下来了吗')
CAUTION = '未执行操作。请单独指定一项要停止的后台任务，或只核对原执行记录。停止后不能保证可续跑。'
# A selector has to consume the whole clause, including any other action words.
KINDS = {
    'classification':'分类训练|分类建模', 'training':'实验训练|正式训练',
    'batch':'批量准备|批量超像素准备|批量分割|批量准备分割',
    'prediction':'独立预测', 'sam':'SAM自动标注|SAM|自动标注|自动分割',
    'superpixels':'超像素准备|超像素分割|超像素',
}
LABELS = {**DOMAINS, **KINDS}
LABELS['inference'] = '实验推理|正式推理|模型推理|推理'
LABELS['operator'] = '算子批处理|算子批量处理|算子|批处理'
LABELS['preprocess'] = '光谱预处理|预处理'
LABELS['study'] = '模型寻优|寻优|Study|调优'
LABELS['operation'] = '通用业务操作|业务操作|光谱提取|CSV导入|CSV建模'
LABELS['training'] = '实验训练|正式训练|模型训练|训练'
NOUN = re.compile('|'.join(sorted({p for pattern in LABELS.values() for p in pattern.split('|')},key=len,reverse=True)),re.I)
FILLER = re.compile(r'刚才那[两二三四五]个|刚才|刚刚|最近|最新|上一次|上次|重试|这次|本次|那次|这批|那批|'
                    r'正在运行|正在执行|运行中|运行|当前|这个|那个|原来|上面|后台|任务|那一项|这项|那项|这一个|它|的|那|这|项|个|批|次|第\d+版')
CLOSE = re.compile('草稿|候选|预览|待确认|待采用|方案|试算|取消标注|取消选择|取消操作|取消确认|取消保存|取消应用|取消采纳')
PROOF = re.compile(r'(?:我)?(?:确认|同意)(?:只)?(?:对账|核对(?:并更新)?(?:这次|这个|这项|该|原来|原|本次|这批)?(?:任务|操作)?的?(?:原始|原)?(?:执行)?记录|核对并更新|核对)')
PICK = re.compile(r'(?:选|是|就|看)?第\s*([一二三四五六七八九十]|\d{1,3})\s*(?:个|项|条)(?:任务|操作)?(?:呢)?')


@dataclass(frozen=True)
class Command:
    action: str
    previous: dict
    domain: str = ''
    kind: str = ''
    ordinal: int | None = None
    basis: str = 'active'
    ask: bool = False
    confirmation: bool = False
    page: int = 1
    revision: int | None = None
    label: str = ''
    origin: str = 'explicit'
    topic: str = 'task'
    pinned: tuple = ()
    scope: str = ''


def _blocked(text=CAUTION):
    return Inquiry('explicit','task',blocked=text)


def _scope(label):
    if not label:
        return '', ''
    for kind, pattern in KINDS.items():
        if re.fullmatch(pattern,label,re.I):
            return dict(classification='training',training='training',batch='annotation',
                        sam='annotation',superpixels='annotation',prediction='operation')[kind],kind
    for domain, pattern in LABELS.items():
        if re.fullmatch(pattern,label,re.I):
            return domain, ''
    return '', ''


def command(text, machine):
    raw = text.strip().rstrip('。！! ')
    compact = re.sub(r'\s+', '', raw)
    # Original UI controls and draft/adoption flows retain their own exact guards.
    if not compact:
        return None
    if '#' in compact:
        from .automatic_dialogue import STOP as original_stop
        if original_stop.fullmatch(text.strip()):
            return None
    if compact in ('好','好的','行','是','可以','同意','确认','就这样','没问题','对'):
        if recent(machine).get('pending_control'):
            return _blocked('尚未执行。请重新明确要停止的任务或要核对的原执行记录。')
        return None
    verb = STOP.search(compact)
    proof = PROOF.fullmatch(compact)
    record = RECORD.search(compact)
    pick = PICK.fullmatch(compact)
    page = compact in ('下一页','上一页','任务下一页','任务上一页')
    if not (verb or record or proof or pick or page or NOUN.fullmatch(compact)):
        return None
    prior = recent(machine)
    pending = prior.get('pending_control')
    bound = bool(prior.get('task_window'))
    if not (verb or record or proof):
        if not pending:
            return None
        if page:
            return Command(pending,prior,basis='prior',page=prior['page']+(1 if '下' in compact else -1),ask=True)
        if pick:
            return Command(pending,prior,ordinal=number(pick[1]),basis='ordinal',ask=True)
        domain,kind = _scope(compact)
        return Command(pending,prior,domain,kind,basis='domain',ask=True,label=compact)
    if re.search('回复|停止生成|前台请求|停止回答|对话生成|取消请求$',compact,re.I) and not NOUN.search(compact):
        if re.search('了吗|成功|没停|收到',compact):
            return None
        return _blocked('停止回复只中断当前前台请求。后台任务状态需要单独核实。')
    if verb and CLOSE.search(compact) and not record:
        if len(STOP.findall(compact))>1 or re.search('并|然后|再跑|重跑|重试|同时',compact):
            return _blocked()
        return None
    if compact in ('取消寻优','取消推理','取消训练','取消','取消当前寻优') or (
            compact.startswith('取消') and not (NOUN.search(compact) or record or
            re.search('任务|后台|那个|这个|刚才|上次|它|停止|第|运行|执行|成功|了|吗|全部',compact))):
        return None
    if PRIVATE_HANDLE.search(compact) or re.search('[“”‘’"「」‘’《》\x60>]|切换到普通对话|【第',compact):
        return _blocked('引用或内部标识不能授权操作，请直接说明要处理的任务。')
    if proof:
        if pending!='reconcile' or prior.get('choices') or not bound:
            return _blocked('没有可确认的唯一对账对象，请先说明要核对哪次执行记录。')
        return Command('reconcile',prior,confirmation=True,basis='prior')
    if record:
        compact = re.sub(r'[，,]?(?:别|不要)(?:重新运行|重新执行|重新跑|重跑|重算)$','',compact)
        if verb or re.search('重跑|重算|重新|提交|派发|重试|放弃|恢复|执行一次|删除',compact):
            return _blocked()
        if DRY.search(compact) or re.search('只查|只读|不要更新',compact):
            return Inquiry('natural','task',previous=prior if bound else {},generic=True)
        if not re.fullmatch(r'(?:请|帮我|请帮我|麻烦|只|先)*(?:对账|核对(?:并更新)?[^，,。]{0,25}记录)',compact):
            return _blocked()
    elif DRY.search(compact) or re.search(r'了[吗没]?|查看|查一下|查询',compact):
        if re.search('查一下并|查询并|查完|然后|重跑|重新执行',compact):
            return _blocked()
        if re.search('别停|不要停|不要取消|没让|不取消|不停止|不准|禁止',compact):
            return _blocked('未发出停止请求。')
        return None if not re.search('能停|可以停|如果停|能否停|能不能停',compact) else Inquiry(
            'natural','task',_scope((NOUN.search(compact) or [''])[0])[0],detail='stop',generic=True,
            previous=prior if bound and not NOUN.search(compact) else {})
    retained = []
    if not record:
        # Retaining another task is not a second command.
        retained = re.findall(r'('+NOUN.pattern+r')(?:任务)?继续',compact,re.I)
        compact = re.sub(r'^(?:'+NOUN.pattern+r'|其他)(?:任务)?继续[，,]', '',compact,flags=re.I)
        compact = re.sub(r'[，,](?:其他|其余|(?:'+NOUN.pattern+r'))(?:任务)?继续$', '',compact,flags=re.I)
        if '暂停' in compact or len(STOP.findall(compact))!=1 or re.search('全部|都停|全停|重跑|重新|然后|续跑|恢复|再跑|提交|确认执行|重试失败',compact):
            return _blocked()
        compact = STOP.sub('',compact)
    else:
        compact = re.sub('核对并更新|核对|原始|执行记录|记录|对账','',compact)
    compact = re.sub(r'^(?:我确认|确认|请|帮我|麻烦|只|仅|把|先|将|给我)+','',compact)
    compact = re.sub(r'(?:一下|吧|先)$','',compact)
    compact = compact.replace('，','').replace(',','')
    names = NOUN.findall(compact)
    if len(names)>1 or len(ORDINAL.findall(compact))>1:
        return _blocked()
    label = names[0] if names else ''
    domain,kind = _scope(label)
    if retained and (len(retained)>1 or not domain or any(_scope(other)[0]==domain for other in retained)):
        return _blocked()
    if label=='预测' or compact=='预测':
        return _blocked('请说明是正式推理还是独立预测。')
    selector = NOUN.sub('',compact)
    ordinal = ORDINAL.search(selector)
    revision = re.search(r'第(\d{1,8})版',selector)
    if FILLER.sub('',ORDINAL.sub('',selector)).replace('先','').replace('只',''):
        # Incomplete background selectors are never authority. Without a task
        # reference or a pending choice an ordinary online turn belongs to the planner.
        if not (record or pending or bound or domain or ordinal or revision or retained or FILLER.search(selector)):
            from .annotation_planner import enabled
            if enabled(getattr(machine, 'llm', None)):
                return None
        return _blocked()
    if (ordinal and not bound) or len(re.findall(r'第\d+版',selector))>1:
        return _blocked(CHANGED)
    if prior.get('expired') and (not domain or re.search('刚才|那|这|原来',selector)):
        return _blocked(CHANGED)
    basis = ('ordinal' if ordinal else 'revision' if revision else 'retry' if '重试' in selector
             else 'current' if re.search('本次|这次|当前',selector) and domain in ('inference','training','study') and kind!='classification'
             else 'latest' if re.search('刚才|刚刚|上次|上一次|最近|最新',selector) else 'domain' if domain else 'active')
    use = bound and (ordinal or (basis not in ('revision','retry') and '当前' not in selector and
                 (not domain or prior.get('choices') or prior.get('query_domain')==domain)
                 and '最新' not in selector))
    confirm = bool(pending=='stop' and bound and not prior.get('choices') and re.search('确认|就停|停掉它',raw))
    ask = not (label or ordinal or confirm or use and re.search('它|这个任务|这项任务',raw))
    if ask and not bound and re.search('它|那个|那项',raw):
        return _blocked('请说明要处理的任务类型，未执行操作。')
    return Command('reconcile' if record else 'stop',prior if use else {},domain,kind,
                   number(ordinal[1]) if ordinal else None,basis,ask=ask,confirmation=confirm,
                   revision=int(revision[1]) if revision else None,label=label)
