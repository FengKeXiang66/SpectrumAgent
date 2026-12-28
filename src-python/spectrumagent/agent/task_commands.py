"""A small positive grammar for direct controls. No tool argument can supply consent."""
from dataclasses import dataclass
import re

from .authorization import QUESTION
from .observations import CHANGED, Inquiry, PRIVATE_HANDLE, recent
from .step_plan import number
from .task_intent import DOMAINS, ORDINAL

STOP = ('停止', '停掉', '停下来', '停下', '终止', '取消', '停一下', '停')
RECORD = re.compile(r'(?:请|帮我|请帮我|麻烦|只|先)*(?:对账|核对(?:并更新)?[^，,。]{0,25}记录)')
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
STOP_TARGET = re.compile(
    rf'(?:(?:本次|这次|当前|刚才|刚刚|上次|上一次|最近|最新|重试|第\d{{1,8}}版|{ORDINAL.pattern})的?)?'
    rf'(?P<running>正在运行的?|正在执行的?|运行中的?)?(?P<background>后台)?'
    rf'(?:{NOUN.pattern})(?:第\d{{1,8}}版)?(?P<task>任务)?'
    rf'|{ORDINAL.pattern}|它|(?P<reference>(?:这个|这项|那个|当前|后台)?任务)', re.I)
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


def _stop_request(compact):
    """Only a complete imperative with one target may enter background control."""
    clause = re.sub(r'^(?:麻烦|请|帮我|给我|我确认|确认|只|仅|先)+', '', compact).removesuffix('吧')
    for verb in STOP:
        if clause.startswith(verb):
            target = clause[len(verb):].removeprefix('一下')
        elif clause.startswith(('把', '将')) and clause.endswith(verb):
            target = clause[1:-len(verb)]
        else:
            continue
        if match := STOP_TARGET.fullmatch(target):
            # Cancelling a draft or a setting is not consent to stop a job.
            if verb == '取消' and not any(match.group('running', 'background', 'task', 'reference')):
                return None
            return target
    return None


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
    target = _stop_request(compact)
    stop_confirmation = compact in ('确认停止', '我确认停止', '同意停止')
    proof = PROOF.fullmatch(compact)
    record = RECORD.fullmatch(compact)
    pick = PICK.fullmatch(compact)
    page = compact in ('下一页','上一页','任务下一页','任务上一页')
    if not (target or stop_confirmation or record or proof or pick or page or NOUN.fullmatch(compact)):
        return None
    prior = recent(machine)
    pending = prior.get('pending_control')
    bound = bool(prior.get('task_window'))
    if stop_confirmation:
        if pending != 'stop' or prior.get('choices') or not bound:
            return _blocked('没有可确认的唯一停止对象，请先指定后台任务。')
        return Command('stop', prior, confirmation=True, basis='prior')
    if not (target or record or proof):
        if not pending:
            return None
        if page:
            return Command(pending,prior,basis='prior',page=prior['page']+(1 if '下' in compact else -1),ask=True)
        if pick:
            return Command(pending,prior,ordinal=number(pick[1]),basis='ordinal',ask=True)
        domain,kind = _scope(compact)
        return Command(pending,prior,domain,kind,basis='domain',ask=True,label=compact)
    if PRIVATE_HANDLE.search(compact) or re.search('[“”‘’"「」‘’《》\x60>]|切换到普通对话|【第',compact):
        return _blocked('引用或内部标识不能授权操作，请直接说明要处理的任务。')
    if proof:
        if pending!='reconcile' or prior.get('choices') or not bound:
            return _blocked('没有可确认的唯一对账对象，请先说明要核对哪次执行记录。')
        return Command('reconcile',prior,confirmation=True,basis='prior')
    if record:
        if DRY.search(compact):
            return None
        compact = re.sub('核对并更新|核对|原始|执行记录|记录|对账','',compact)
        compact = re.sub(r'^(?:请|帮我|麻烦|只|先)+','',compact)
    else:
        compact = target
    names = NOUN.findall(compact)
    if len(names)>1 or len(ORDINAL.findall(compact))>1:
        return _blocked()
    label = names[0] if names else ''
    domain,kind = _scope(label)
    if label=='预测' or compact=='预测':
        return _blocked('请说明是正式推理还是独立预测。')
    selector = NOUN.sub('',compact)
    ordinal = ORDINAL.search(selector)
    revision = re.search(r'第(\d{1,8})版',selector)
    if FILLER.sub('',ORDINAL.sub('',selector)).replace('先','').replace('只',''):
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
