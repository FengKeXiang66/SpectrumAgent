"""Negative permission boundary and local selectors. No action can be authorized here."""
import re

from .authorization import QUESTION, QUERY
from .observations import Inquiry, CHANGED, LIMIT, recent
from .step_plan import number

DOMAINS = {'training':'训练|分类建模', 'study':'study|寻优|调优', 'inference':'推理|预测',
           'annotation':'自动标注|sam|自动分割', 'operator':'算子|批处理',
           'preprocess':'预处理', 'operation':'业务操作|光谱提取|导入任务|csv建模'}
ORDINAL = re.compile(r'第\s*([一二三四五六七八九十]|\d{1,3})\s*(?:个|项|条)(?:任务|操作)?')
STATUS = re.compile(r'进度|跑到|做到哪|处理到|断线|断流|断了|掉线|重连|剩下|还剩|未处理|没处理|没有处理|刚才确认的那次|'
                    r'停(?:止|下[来]?)?(?:成功|了|没|完)|取消(?:成功|了|没)|待对账|完成了|成功了|'
                    r'跑(?:了|完|没)|执行(?:了|完|没)|提交(?:了|成功|没)|受理|哪些.*失败|失败原因|哪些.*没.*检出')
ACTION = re.compile(r'(?:再|并|然后|顺便|同时|接着|帮我|，|,|。|和)\s*(?:请|帮我)?(?:重试|重跑|重新跑|重新执行|再跑|执行|提交|确认|停止|停掉|取消|保存|采用|应用|改为|设为|打开)')
ASK = re.compile(QUESTION+'|'+QUERY+r'|查一下|看看|哪些|几张|了没|呢$|了吗|哪了|谁|[没了]$')


def domain_hint(text):
    if '独立预测' in text:
        return 'operation'
    if '批量准备' in text or '超像素' in text:
        return 'annotation'
    positive = re.split(r'不是.+?[，,]\s*(?:而?是)?', text)[-1]
    found = [key for key, pattern in DOMAINS.items() if re.search(pattern, positive, re.I)]
    if 'preprocess' in found and '算子' not in text and 'operator' in found:
        found.remove('operator')
    if 'study' in found and '训练草稿' in positive and 'training' in found:
        found.remove('training')
    return found[0] if len(found)==1 else ''


def hint(text, machine=None):
    """Take precedence only for task questions. Bare controls still belong to their owner."""
    from spectrumagent.experiments.language import PATHS
    from .step_plan import MARKER
    if not text or MARKER.search(text):
        return None
    text = text.removeprefix('切换到普通对话：').strip()
    plain = text.strip(' 。？！!?')
    if plain.startswith(('打开','请打开','切换到')) or re.search('参考区域|参考轮次|验证资格|待办|哪些任务.*待确认', plain):
        return None
    if re.search(r'写进去了|写入了|写好了吗|生效了|采用了吗|采用结果|写入结果', plain) and not re.search('执行|跑了|任务',plain):
        return None
    if PATHS.search(text):
        return Inquiry('natural','task',blocked=LIMIT) if STATUS.search(text) else None
    domain = domain_hint(plain)
    ordinal = ORDINAL.search(plain)
    page = re.fullmatch(r'(?:任务|查询)?(下一页|上一页|第\s*\d{1,5}\s*页)', plain)
    earlier = bool(re.search('早一?点|更早|前一个|再上一次', plain))
    pick = bool(domain and (re.fullmatch(r'(?:就是|是|查|看)?(?:'+DOMAINS[domain]+r')(?:那个|那项|任务|呢)?',plain,re.I)
                            or plain.startswith('不是')))
    prior = recent(machine) if machine and (page or ordinal or pick or earlier or ASK.search(text)
                                           or STATUS.search(text) or '批次' in text or '重试' in text) else {}
    bound = prior.get('task_window')
    if page:
        if not bound:
            return None
        n = re.search(r'\d+',plain)
        p = int(n[0]) if n else prior.get('page',1)+(1 if '下一' in plain else -1)
        if not 1 <= p <= prior.get('pages',1):
            return Inquiry('followup','task',blocked='页码超出范围，请重新查询该任务。')
        return Inquiry('followup','task',previous=prior, basis='prior', page=p,
                       detail=prior.get('detail','progress'),generic=True)
    if re.search(r'查一下|查询|进度|查查|看看|核对|了吗|了没',plain) and ACTION.search(plain):
        return Inquiry('natural','task',blocked=LIMIT)
    if re.search(r'没让你|没有让你|没叫你|并非要求|不要替我',plain) and re.search('重试|重跑|停止|取消|执行',plain):
        return Inquiry('natural','task',blocked='未执行操作。要核对哪项任务？')
    if (not ASK.search(text) and not re.search('上次重试|上一次重试|重试那次|断线|断流|重连|进度',plain)
            and re.search(r'重试|重跑|重新执行|停掉|停止|取消|继续运行|继续执行',plain)):
        return None
    asking = bool(ASK.search(text) or STATUS.search(plain))
    if not asking and re.search('重试|重跑|重新|停止|停掉|取消|继续|确认|采用|应用|保存|执行|启动',plain) and not (
            '上次重试' in plain or '上一次重试' in plain):
        return None
    if re.search(r'预览|试算|草稿|参数|设置|建议',plain) and not STATUS.search(plain) and not (
            '任务' in plain or '采用' in plain and '执行' in plain):
        return None
    letter = re.search(r'(?<![a-z])([ABC])(?![a-z])',plain,re.I)
    adoption = bool((letter or re.search('采用|写入|带入|方案',plain)) and
                    re.search('跑了|跑没|执行|启动了|提交了|受理',plain))
    detail = ('stop' if re.search('停|取消',plain) else 'retry' if re.search('能.*重试|可以.*重跑',plain)
              else 'empty' if re.search('未检出|没.*检出|没.*检测到目标',plain)
              else 'errors' if '失败' in plain else 'results' if '结果' in plain else 'progress')
    if ordinal and not ('任务' in plain or '操作' in plain or (bound or prior.get('expired')) and ORDINAL.fullmatch(plain.removesuffix('呢'))):
        ordinal = None
    if ordinal and not bound:
        return Inquiry('followup','task',blocked=CHANGED)
    if ordinal and machine and prior.get('choices') and '任务' not in plain and '操作' not in plain:
        from .task_query import competing_choice
        from .task_index import INVALID
        try:
            if competing_choice(machine.tools):
                return Inquiry('followup','task',previous=prior,basis='clarify',page=prior['page'],
                               detail=prior.get('detail','progress'))
        except INVALID:
            return Inquiry('followup','task',blocked=CHANGED)
    if pick and not bound and not asking and not plain.startswith('不是'):
        return None
    revision = re.search(r'(?:第|修订|版本)\s*(\d{1,8})\s*(?:版|次)?',plain) if '版' in plain or '修订' in plain else None
    relevant = (adoption or ordinal or earlier and bound or pick and bound or STATUS.search(plain)
                or asking and (detail in ('stop','retry') or (domain or bound or '任务' in plain) and
                    re.search('任务|状态|结果|完成|成功|失败|(?<!预)处理|结束|跑|执行|提交|重试|剩|检出|进展|用时|多久|还要|怎么样|如何了|呢$',plain))
                or bound and re.search('原批次|上次重试|未检出|失败|进展|还有几张|多少张|再查|刷新',plain)
                or re.search('历史任务|任务列表|上次重试|查.*原批次|查.*任务|查.*失败',plain))
    if not relevant:
        return None
    # Study scores and rankings belong to study_result. Keep explicit task
    # status and pinned task follow-ups in the terminal observation flow.
    if (domain == 'study' and detail == 'results' and not (bound or ordinal or revision or adoption
            or STATUS.search(plain) or '任务' in plain or '状态' in plain)):
        from .annotation_planner import offline_reason
        if machine is None or not offline_reason(getattr(machine, 'llm', None)):
            return None
    if ACTION.search(plain) and not re.search(r'停止成功|取消成功|提交成功|执行了',plain):
        return Inquiry('natural','task',blocked=LIMIT)
    if adoption:
        domain = 'adoption'
    basis = ('ordinal' if ordinal else 'revision' if revision else 'earlier' if earlier
             else 'original' if '原批次' in plain else 'retry' if re.search('上.*重试|重试那次',plain)
             else 'history' if re.search('历史|列表|所有任务|全部任务',plain)
             else 'current' if re.search('本次|当前|这次',plain)
             else 'request' if re.search('刚才.*(?:确认|提交)|断线|断了|掉线|重连|断流',plain)
             else 'latest' if re.search('最近|最新|上一次|上次|刚才那次',plain)
             else 'adoption' if adoption else 'domain' if domain else 'active')
    follow = bool(bound and (basis in ('ordinal','earlier','original') or
                  basis=='retry' and not prior.get('choices') and (not domain or domain==prior['query_domain']) or
                  basis in ('active','domain') and (not domain or domain == prior.get('query_domain')
                  or prior.get('choices'))))
    if not bound and not domain and basis=='active' and detail=='stop':
        basis='request'
    if prior.get('expired') and not domain and basis=='active':
        return Inquiry('followup','task',blocked=CHANGED)
    requested_page = re.search(r'第\s*(\d{1,5})\s*页',plain)
    if follow and prior.get('choices') and detail=='progress' and not STATUS.search(plain):
        detail = prior.get('detail','progress')
    return Inquiry('followup' if follow else 'natural', 'task', domain, generic=True,
                   previous=prior if follow else {}, basis=basis, detail=detail,
                   ordinal=number(ordinal[1]) if ordinal else None, revision=int(revision[1]) if revision else None,
                   letter=letter[1].upper() if adoption and letter else '',
                   source_hint='prediction' if '独立预测' in plain and not adoption else
                               'batch' if '批量准备' in plain and not adoption else
                               'classification' if '分类训练' in plain and not adoption else
                               'training' if '实验训练' in plain and not adoption else
                               'foreground' if adoption and re.search('前景|推理',plain) else
                               'adoption' if adoption and '预处理' in plain else '',
                   page=int(requested_page[1]) if requested_page else 1)
