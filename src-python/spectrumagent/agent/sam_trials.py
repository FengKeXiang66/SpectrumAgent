"""Ephemeral SAM groups. Only the request journal can publish a completed trial."""
from collections import OrderedDict
from contextlib import nullcontext
import re
import json
import sqlite3
from threading import Lock
from time import monotonic
from uuid import uuid4
import zlib

from spectrumagent.annotation import sam_replay as replay
from spectrumagent.data import DataError
from spectrumagent.experiments import source_use
from spectrumagent.annotation.band_trials import Problem
from spectrumagent.parameter_feedback import Issue, issue_summary
from . import sam_snapshot as snapshots
from .annotation_selection import _scope
from .band_trials import checker
from .execution import RequestCancelled
from .band_eligibility import previous
from .sam_intent import GENERATION
from .tools.sam_preview import TOOL

ERRORS = (DataError, ValueError, OSError, TypeError, KeyError, IndexError, MemoryError, sqlite3.Error, zlib.error)
LIMIT = 7 * 1024**2  # Reserve headroom under the desktop 8 MiB response limit.


def reason(exc):
    if isinstance(exc, DataError):
        if exc.code == 'SAM_REPLAY' or exc.payload.detail in (
                source_use.CHANGED, source_use.RESERVED, source_use.UNRECORDED):
            return exc.payload.detail
        if exc.code in ('AUTO_CACHE_MISSING', 'SCHEME_CHANGED', 'SCHEME_VERSION'):
            return replay.BROKEN
    if getattr(exc, 'code', '') == 'SOURCE_CHANGED':
        return replay.STALE
    if getattr(exc, 'code', '') == 'REFERENCE_INVALID':
        return '原图来源或已启用波段发生变化，请核对质量设置。'
    if isinstance(exc, MemoryError) or getattr(exc, 'code', '') == 'CACHE_MEMORY_BUDGET':
        return '临时内存不足，请减少图片和方案后再试。'
    return '图片来源、清单或权限无法核实，请核对后重新选择。'


def recheck(db, tools, workspace, entry, check, *, frozen_plan=False):
    snapshots.check_selection(db, tools, workspace, entry['selection'], frozen_plan=frozen_plan)
    for i, origin in enumerate(entry['origins']):
        if origin:
            snapshots.verify(db, tools, entry['selection'], i, origin, check)
    check()


class Cache:
    def __init__(self):
        self.lock = Lock()
        self.compute = Lock()
        self.groups = OrderedDict()

    def owned(self, tools):
        for key, entry in list(self.groups.items()):
            if entry['expires'] <= monotonic():
                del self.groups[key]
        return {k: v for k, v in self.groups.items() if v['owner'] == tools.session_id
                and v['epoch'] == tools.annotation_epoch}

    def latest(self, tools):
        with self.lock:
            return next((v for v in self.owned(tools).values() if v['current']), None)

    def publish(self, tools, group):
        entry = getattr(tools, 'pending_sam', None)
        if not entry or entry['group'] != group:
            return
        try:
            with snapshots.reading(tools) as db:
                if not db.execute("""SELECT 1 FROM agent_session_request r JOIN agent_session_event e
                        USING(session_id,request_id) WHERE r.session_id=? AND r.request_id=? AND r.boot_id=?
                        AND r.status='completed' AND r.events_complete=1 AND e.kind='step' AND e.origin='live'
                        AND json_extract(e.payload_json,'$.tool')=? AND json_extract(e.payload_json,'$.status')='ok'
                        AND json_extract(e.payload_json,'$.result_summary.sam_group')=?""",
                        (tools.session_id, tools.request_id, tools.service.boot_id, TOOL, group)).fetchone():
                    return
                recheck(db, tools, tools.annotation_workspace or {}, entry, entry.pop('check'))
                with self.lock:
                    owned = self.owned(tools)
                    if entry['expires'] <= monotonic() or entry['parent'] and entry['parent'] not in owned:
                        return
                    for old in owned.values():
                        old['current'] = False
                    entry['current'] = True
                    while len(self.groups) >= 12 or sum(v['size'] for v in self.groups.values()) + entry['size'] > 48*1024**2:
                        self.groups.popitem(last=False)
                    self.groups[group] = entry
        except (*ERRORS, Problem, RequestCancelled):
            return

    def read(self, tools, workspace, group, check):
        with self.lock:
            entry = self.owned(tools).get(group)
        if not entry:
            replay.fail(snapshots.EXPIRED)
        if entry['scope'] == 'current' and (workspace.get('canvas_detached') or
                workspace.get('cube_id') != entry['selection']['cubes'][0]):
            replay.fail('请回到本轮试算的原图片，再核对来源。')
        try:
            with snapshots.reading(tools) as db:
                recheck(db, tools, workspace, entry, check)
        except DataError:
            # A failed binding must never spring back to life or select an older letter.
            with self.lock:
                self.groups.pop(group, None)
            raise
        with self.lock:
            if self.owned(tools).get(group) is not entry:
                replay.fail(snapshots.EXPIRED)
        return entry

    def view(self, tools, workspace, group):
        resources = tools.annotations.resources
        budget = resources.validation_budget(80*1024**2) if resources else nullcontext()
        with tools.service.registry.recycle.coordinator.job(), budget:
            entry = self.read(tools, workspace, group, checker(tools))
            return dict(entry['view'], current=self.latest(tools) is entry,
                        expires_in=max(0, int(entry['expires']-monotonic())))


def describe(config):
    def adjacent(key, lo, hi):
        n = config[key]
        return '、'.join(str(v) for v in (n-1, n+1) if lo <= v <= hi)
    return (f"缓存可用，原始 {config['raw']} 个，内缩 {config['radius']} px（相邻 {adjacent('radius',0,10)}），"
            f"最小面积 {config['minimum']} px²（相邻 {adjacent('minimum',4,10000)}），"
            f"请求 / 实际密度 {config['density']} / {config['actual']}，上限 {config['limit']}，"
            f"单物{'开' if config['single'] else '关'}，背景过滤{'开' if config['background'] else '关'}。")


def receipt(entry, letters=(), *, text=''):
    view = entry['view']
    if not set(letters) <= set(entry['letters']):
        replay.fail('最新 SAM 组没有这个字母，请核对原卡。')
    selected = [k for k in entry['letters'] if not letters or k in letters]
    lines = []
    paired = 0
    totals = {letter: 0 for letter in selected}
    denominator = 0
    for image in view['images']:
        title = '当前图' if entry['scope'] == 'current' else f"第{image['number']}张"
        if image.get('error'):
            lines.append(title + ' · ' + image['error'])
            continue
        rows = image['rows']
        valid = all('error' not in row for row in rows)
        if valid:
            paired += 1
            denominator += rows[0]['small']
        details = []
        for row in rows:
            letter = row['letter']
            if letter not in selected:
                continue
            if 'error' in row:
                details.append(letter + ' ' + row['error'])
                continue
            if valid:
                totals[letter] += row['disappeared']
            delta = ('，A 失败，差异不可比' if 'net' not in row else
                     f"，新增 {row['added']}、消失 {row['lost']}、净 {row['net']:+} px，"
                     f"小区域消失 {row['disappeared']}/{rows[0]['small']}" if letter != 'A' else '')
            details.append(f"{letter}（{row['radius']}/{row['minimum']}）{row['count']} 区、{row['pixels']} px"
                           + delta + ('，达到上限' if row['at_limit'] else ''))
        lines.append(title + ' · ' + '。'.join(details))
    alternatives = [k for k in totals if k != 'A']
    if paired and denominator and len(alternatives) == 1:
        letter = alternatives[0]
        lines.append(f'共同可比图中，{letter} 相对 A 的同源小区域消失 {totals[letter]}/{denominator}。')
    elif paired and denominator and len(alternatives) > 1:
        least = min(totals[k] for k in alternatives)
        best = '、'.join(k for k in alternatives if totals[k] == least)
        lines.append(f'相对 A，同源小区域消失最少为 {best}（{least}/{denominator}）。')
    elif paired and not denominator:
        lines.append('A 无小区域，无法比较保留比例。')
    caption = f"缓存轮廓重放，未改画布。{snapshots.SCOPE[entry['scope']]}，共同可比 {paired}/{len(view['images'])} 张。"
    if view.get('based_on'):
        caption += f"新 A 复现原 {view['based_on']}。"
    show = bool(re.search('差异图|放大|叠加图|对比图|图层|看图|显示.*图', text))
    if not letters and not show and not re.search('明细|详细|逐图|小区域',text):
        compact = []
        for letter in selected:
            rows = [r for img in view['images'] for r in img.get('rows',[]) if r['letter']==letter and 'error' not in r]
            if not rows:
                compact.append(letter+' 试算失败')
                continue
            params = {(r['radius'],r['minimum']) for r in rows}
            values = '%d/%d'%next(iter(params)) if len(params)==1 else '逐图继承'
            delta = f"，相对 A 净 {sum(r['net'] for r in rows):+} px" if letter!='A' and all('net' in r for r in rows) else ''
            compact.append(f"{letter}（{values}）{sum(r['count'] for r in rows)} 区{delta}")
        lines = ['。'.join(compact)+'。',*(line for line in lines if ' · ' in line and '区、' not in line)]
    caption += '括号为内缩 px / 最小面积 px²。形态差异不代表准确率。'
    return dict(sam_group=entry['group'], scope=entry['scope'], schemes=entry['letters'],
                inspected=''.join(selected) if letters else '', show_image=show, paired=paired, total=len(view['images']),
                local_answer='\n'.join([caption, *lines]))


def selection_for(tools, args, workspace):
    with snapshots.reading(tools) as db:
        scope = args.scope
        if args.images and 'scope' not in args.model_fields_set:
            if not tools.work and 'intake' in tools.sam_lists['counts'] and 'session' not in tools.sam_lists['counts']:
                replay.fail('请明确编号来自会话清单还是导入清单。')
            scope = 'session'
            if not tools.work:
                try:
                    intake = _scope(db, tools.session_id, 'intake', None)[1]
                except DataError as exc:
                    if exc.code != 'SESSION_REFERENCE_INVALID':
                        raise
                else:
                    members = _scope(db, tools.session_id, 'session', None)[1]
                    if intake != members:
                        replay.fail('编号有两种来源，请说明“导入清单”或“会话清单”，并重述图号和比较要求。')
        return snapshots.select(db, tools, workspace, scope, args.images)


def compute(tools, args, check):
    workspace, cache = tools.annotation_workspace or {}, tools.service.sam_trials
    latest = cache.latest(tools)
    parent = None
    if args.based_on or args.mode == 'inspect' or args.repeat:
        if not latest:
            replay.fail(snapshots.EXPIRED)
        prior = previous(tools, TOOL)
        if prior.get('sam_group', latest['group']) != latest['group']:
            replay.fail(snapshots.EXPIRED)
        parent = cache.read(tools, workspace, latest['group'], check)
        if args.mode == 'inspect':
            return receipt(parent, args.letters, text=tools.annotation_original or '')
    plans = [p.model_dump(exclude_unset=True) for p in args.plans]
    if args.based_on:
        if args.based_on not in parent['letters']:
            replay.fail('最新 SAM 组中没有这个字母，请核对基准。')
        original = parent['plans'][ord(args.based_on)-65]
        plans = [original, original | args.changes.model_dump(exclude_unset=True)]
        selection = parent['selection']
    else:
        selection = selection_for(tools, args, workspace)
        if args.repeat:
            plans = parent['plans']
    if 'density' in args.model_fields_set or any('density' in p for p in plans):
        replay.fail(GENERATION)
    if latest and plans and selection == latest['selection'] and plans == latest['plans'] and (
            args.based_on == latest['view'].get('based_on') and not args.based_on
            and all(latest['origins']) and all(len(p) == len(plans) for p in latest['proofs'])):
        try:
            return receipt(cache.read(tools, workspace, latest['group'], check),text=tools.annotation_original or '')
        except ERRORS:
            # A new explicit comparison may use a newer ready task. A continuation cannot.
            if parent:
                raise
    images, origins, proofs, options = [], [], [], []
    binaries = set()
    for i, cube in enumerate(selection['cubes']):
        check()
        n = selection['numbers'][i]
        image, origin, proof = dict(number=n), None, {}
        try:
            if args.based_on and args.based_on not in parent['proofs'][i]:
                replay.fail('上轮此图基准不可用，未换图或补算。')
            resources = tools.annotations.resources
            with snapshots.reading(tools) as db:
                snapshots.check_selection(db, tools, workspace, selection)
                source_use.Graph(db).protect(source_use.image(cube, None))
                ds, _ = tools.service.registry.readable(cube, raw=False, db=db)
                amount = 96*min(ds.shape[0]*ds.shape[1], 2_000_000) + 80*1024**2
            with resources.validation_budget(amount) if resources else nullcontext():
                with snapshots.reading(tools) as db:
                    ds, raw, live, name = snapshots.snapshot(db, tools, selection, i, check)
                if live['binary'] in binaries:
                    replay.fail('与已列图片重复原始数据，不重复计入，请换图。')
                binaries.add(live['binary'])
                if args.mode == 'options':
                    options.append(describe(raw['config']))
                    origin = live
                else:
                    if args.based_on and any(parent['origins'][i][k] != v for k, v in live.items()):
                        replay.fail(snapshots.EXPIRED)
                    access = snapshots.exposure(tools, selection, i, live, plans, check)
                    check()
                    access.start()
                    result, proof = replay.compare(raw, ds, plans, check)
                    if args.based_on and proof.get('A') != parent['proofs'][i][args.based_on]:
                        replay.fail('原方案重放证据不一致，不能作为新基准。')
                    access.finish()
                    live['operation'] = access.operation
                    origin = live
                    image.update(result, name=name)
                del raw
        except ERRORS as exc:
            image['error'] = reason(exc)
            proof = {}
            options.append(image['error'])
        images.append(image)
        origins.append(origin)
        proofs.append(proof)
    check()
    view = dict(images=images, scope=selection['scope'], small_limit=replay.SMALL, based_on=args.based_on)
    entry = dict(group=str(uuid4()), selection=selection, origins=origins, proofs=proofs, view=view,
                 scope=selection['scope'], letters='ABCD'[:len(plans)], plans=plans,
                 parent=parent['group'] if parent else None, epoch=tools.annotation_epoch, owner=tools.session_id)
    with snapshots.reading(tools) as db:
        recheck(db, tools, workspace, entry, check)
    if args.mode == 'options':
        lines = [f'{n} · {o}' for n, o in zip(selection['numbers'], options)]
        lines.append('内缩 0–10 px，最小面积 4–10000 px²，均为整数。新建默认 1、16，相邻值仅供试算。'
                     '新建密度 8、16、24、48、64，32 仅历史。更换密度需另行重新分割。未启动。')
        return dict(scope=selection['scope'], total=len(images), available=sum(map(bool, origins)),
                    local_answer=snapshots.SCOPE[selection['scope']] + '\n' + '\n'.join(lines))
    if not any(proofs):
        replay.fail('本轮无可比较结果。' + '。'.join(f"第{x['number']}张 " + x.get('error', '轮廓过于破碎') for x in images))
    size = len(json.dumps(entry).encode())
    if size > LIMIT:
        replay.fail('试算图超过单组 7 MiB，请减少方案或图片。')
    entry.update(size=size, expires=monotonic()+1800, check=check)
    tools.pending_sam = entry
    return receipt(entry,text=tools.annotation_original or '')


def execute(tools, args):
    cache = tools.service.sam_trials
    try:
        if not cache.compute.acquire(blocking=False):
            replay.fail('另一个 SAM 试算正在进行，请稍后再试。')
        try:
            with tools.service.registry.recycle.coordinator.job():
                return compute(tools, args, checker(tools))
        finally:
            cache.compute.release()
    except (*ERRORS, Problem) as exc:
        message = str(exc) if isinstance(exc, Problem) else reason(exc)
        issue = Issue('images', 'sam_unavailable', message, next_action='recheck_sam')
        return dict(local_answer=message, **issue_summary([issue.details()]))
