"""Native sampling reviews. The model only receives a count-only acknowledgement."""
from collections import Counter
from hashlib import sha256
import json
from threading import RLock, Thread
from typing import Annotated, Literal
from uuid import uuid4, uuid5, NAMESPACE_URL

import numpy as np

from pydantic import Field, model_validator

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.agent.workflow_rules import check_inputs, review_issue
from spectrumagent.csv_store.models import Closed
from spectrumagent.csv_store.progress import stage, tracking
from spectrumagent.csv_store.store import sampling_publication
from spectrumagent.data import DataError
from spectrumagent.tasks import Caller
from spectrumagent.exports import region_map
from spectrumagent.exports.common import pinned_source_digests
from .inputs import frozen, external_frozen
from .kernel import fail
from .models import Prepare

Ref = Annotated[str, Field(pattern=r'^S[1-9][0-9]*$')]


def measurement_refs(raster, owner, index, external):
    """Identify effective regions independently of sampling settings and display order."""
    source = [raster.source_id, raster.parts['source/header'], raster.parts['source/data'],
              owner.shape, raster.paths['source/header'], raster.paths['source/data']]
    if external:
        source.append(raster.paths['annotation/annotation.json'])
    # Stream bounded strips. Erasure and overlapping regions affect only the
    # pixels still owned by each region, including when an ID is reused.
    labels = {r['region_id']: raster.snapshot.document['classes'][r['class_index']]['name']
              for r in raster.snapshot.document['regions'] if r['op']=='add'}
    hashes = {}
    flat = owner.ravel()
    for start in range(0, flat.size, 262144):
        block = flat[start:start+262144]
        pixels = np.flatnonzero(block >= 0)
        if not len(pixels):
            continue
        pixels = pixels[np.argsort(block[pixels], kind='stable')]
        ids = block[pixels]
        for group in np.split(pixels, np.flatnonzero(ids[1:] != ids[:-1])+1):
            number = int(block[group[0]])
            if number not in hashes:
                region = index[number]
                # External ROI IDs are ordinal. Only effective shape and source
                # can link them after a reorder.
                identity = [source, labels[region['region_id']], None if external else region['region_id']]
                hashes[number] = sha256(json.dumps(identity, sort_keys=True).encode())
            hashes[number].update((group + start).astype('<i8', copy=False).tobytes())
    return {index[i]['region_id']: h.hexdigest() for i, h in hashes.items()}


class SamplingDraft(Closed):
    target_kind: Literal['classification','regression'] = Field(default='classification',
        description='工作台连续目标用 regression，由用户在本地确认卡按区域填写实测值。分类使用已保存的类别。')
    cube_ids: list[str] | None = None
    image_refs: list[Ref] | None = None
    annotation_refs: list[Ref] | None = None
    name: str = Field(default='标注光谱', min_length=1, max_length=100)
    method: Literal['stride','patch_mean','region_mean','region_median','eroded_mean','region_cluster']='stride'
    export_npz: bool = Field(default=False, description='始终保存 CSV。明确需要 NPZ 时再额外导出。')
    step: int = Field(default=1,ge=1)
    patch_size: int = Field(default=3,ge=3)
    max_per_class: int | None = Field(default=None,ge=1)
    max_per_region: int | None = Field(default=None,ge=1)
    seed: int = Field(default=42,ge=0,le=2**32-1)
    finite_spectrum: bool = False
    radius: int = Field(default=1,ge=1)
    minimum_retained_pixels: int = Field(default=1,ge=1)
    n_clusters: int = Field(default=2,ge=2)
    metric: Literal['cosine','euclidean']='cosine'
    representative: Literal['mean','median']='mean'

    @model_validator(mode='after')
    def valid(self):
        if self.patch_size%2==0 or not self.name.strip():
            raise ValueError('请填写表名并使用奇数块边长')
        if bool(self.image_refs)!=bool(self.annotation_refs) or (self.image_refs and self.cube_ids is not None):
            raise ValueError('请选择工作台样品或同时提供外部原图和标注引用')
        if any(v==[] or v and len(set(v))!=len(v) for v in (self.cube_ids,self.image_refs,self.annotation_refs)):
            raise ValueError('选择不能为空或重复')
        return self

    def params(self):
        from .service import PARAMS
        values=self.model_dump()
        values['quality_filter']=dict(mode='enabled',rules=[dict(kind='finite_spectrum')],combination='all') if self.finite_spectrum else dict(mode='disabled')
        return {key:values[key] for key in PARAMS[self.method]}


class Open(Closed):
    kind: Literal['sampling_open']


class Update(Closed):
    kind: Literal['sampling_update']
    review_token: str
    spec: SamplingDraft


class Cancel(Closed):
    kind: Literal['sampling_cancel']
    review_token: str


class Confirm(Closed):
    kind: Literal['sampling_confirm']
    review_token: str
    ordinary_without_complete_batches: Literal[True]
    # Values belong to the local review, never to the model's SamplingDraft.
    regression_targets: dict[str, Annotated[float, Field(strict=True, allow_inf_nan=False,
        ge=-(2**53-1), le=2**53-1)]] | None = None
    target_unit: Annotated[str, Field(min_length=1,max_length=40)] | None = None


class SamplingAction(Closed):
    session_id: str
    ui_action: Annotated[Open | Update | Confirm | Cancel,Field(discriminator='kind')]


class SamplingQuery(Closed):
    session_id: str
    sampling: Literal[True]


QUESTIONS = {
    'method': '请选择取谱方式。单像元可指定步长（默认 1），无重叠块均值请说明奇数边长（如 5×5，可限制每类或每区域条数），每区域一条可选均值、中位数或腐蚀后均值，聚类请说明每区域 K 条（K ≥ 2）。默认保存 CSV，可加存 NPZ。',
    'patch_size': '请说明无重叠块的边长，例如 3×3 或 5×5（奇数且至少 3）。可选每类或每区域上限，默认不限。',
    'n_clusters': '每个标注区域要聚为几簇？请指定整数 K ≥ 2。距离可选余弦或欧氏，代表谱可选均值或中位数，默认余弦和均值。',
}


def missing_parameter(spec, supplied):
    if 'method' not in supplied:
        return 'method'
    required = {'patch_mean': 'patch_size', 'region_cluster': 'n_clusters'}.get(spec.method)
    return required if required not in supplied else None


class Sampling:
    def __init__(self,dialogue,service):
        self.dialogue=dialogue
        self.service=service
        self.database=service.database
        self.lock=RLock()
        self.progress={}
        with connect_database(self.database) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS sampling_review(
                session_id TEXT PRIMARY KEY REFERENCES agent_session(id), state_json TEXT NOT NULL)""")
            db.execute("""UPDATE sampling_review SET state_json=json_set(state_json,'$.card.status','failed',
                '$.card.error','引擎已重启，请先核对项目光谱表。') WHERE json_extract(state_json,'$.card.status')='running'""")

    def caller(self,owner):
        return Caller(project_id=projects.session_project(self.database,owner),session_id=owner,
                      principal='authenticated-desktop-user',channel='native-extraction')

    def read(self,caller):
        with connect_database(self.database) as db:
            self.service.protocol._scope(db,caller)
            if not db.execute("SELECT 1 FROM agent_session_scope WHERE session_id=? AND scope_kind='global'",(caller.session_id,)).fetchone():
                fail('仅项目全局对话支持采样')
            row=db.execute('SELECT state_json FROM sampling_review WHERE session_id=?',(caller.session_id,)).fetchone()
        return json.loads(row[0]) if row else {}

    def prepare_training(self, caller, table, review, *, request_id, test_fraction=None, seed=42):
        """Desktop-only declaration. No model-facing fields or execution ticket."""
        from spectrumagent.experiments.saved_spectra import LocalReview, prepare_saved
        if caller.channel != 'native-extraction' or not request_id:
            fail('请在本机采样卡确认已保存取谱版本。')
        self.read(caller)
        return prepare_saved(self.dialogue, self.service.sessions, caller.session_id, table,
                             LocalReview.model_validate(review), request_id=request_id,
                             verify=lambda db: self.service.protocol._scope(db, caller),
                             test_fraction=test_fraction, seed=seed)

    def current_card(self,caller):
        card=self.read(caller).get('card')
        if card and card['status'] in ('review','running'):
            progress=self.progress.get((caller.session_id,card['review_token']))
            if progress:
                return dict(card,progress=progress)
        return card

    def save(self,caller,state,*,request_id=None):
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            self.service.protocol._scope(db,caller)
            if state.get('card',{}).get('status') == 'running':
                from spectrumagent.agent.goals import enqueue
                enqueue(db, state['card']['review_token'], 'sampling')
            if request_id:
                from spectrumagent.agent.observations import digest
                stamp=digest(['sampling',state['card']['review_token']])
                if not db.execute("""UPDATE agent_request_progress SET phase='sampling',stamp=?
                    WHERE session_id=? AND request_id=? AND stopped=0 AND phase='acting'""",
                    (stamp,caller.session_id,request_id)).rowcount:
                    fail('当前请求已变更，请重新核对采样方案。')
            db.execute("""INSERT INTO sampling_review VALUES(?,?) ON CONFLICT(session_id)
                DO UPDATE SET state_json=excluded.state_json""",(caller.session_id,json.dumps(state,ensure_ascii=False)))

    def select(self,caller,spec):
        if spec.image_refs:
            from spectrumagent.experiments.pairing import inventory
            record=self.dialogue._read(caller.session_id)
            def resolve(refs):
                return [self.dialogue._source(record,ref) for ref in refs]
            report=inventory({'采样原图':resolve(spec.image_refs),'采样标注':resolve(spec.annotation_refs)},roles=('采样',))
            pairs=report['pairs']
            missing, _ = check_inputs('sampling', 'external', paired_annotations=bool(pairs and not report['issues']))
            if missing:fail(f"外部配对失败，异常 {len(report['issues'])} 条，请先核对原图与 JSON")
            for pair in pairs:
                pair['source_id']=str(uuid5(NAMESPACE_URL,caller.project_id+':'+pair['hdr']))
            selected=[dict(cube_id=p['source_id'],annotation_version_id=p['annotation_sha256']) for p in pairs]
            return selected,pairs
        saved={r['cube_id']:r['annotation_version_id'] for r in self.service.inputs(caller)['inputs'] if r['annotation_version_id']}
        ids=spec.cube_ids or list(saved)
        missing, _ = check_inputs('sampling', 'workspace', images=bool(ids), annotation_version=set(ids)<=saved.keys())
        if missing:fail('请先在本项目保存所选图像的标注')
        return [dict(cube_id=i,annotation_version_id=saved[i]) for i in ids],None

    def draft(self,owner,args,*,request_id=None):
        caller=self.caller(owner)
        with self.lock:
            old=self.read(caller).get('card',{})
            patch=args.model_dump(exclude_unset=True)
            # Only inherit explicitly supplied fields. Schema defaults must not
            # turn an unanswered question into a confirmed sampling method.
            if old.get('status')=='review':
                previous=old['spec']
                inherited={k:previous[k] for k in old.get('supplied',previous) if k in previous}
                if patch.keys() & {'cube_ids','image_refs','annotation_refs'}:
                    for key in ('cube_ids','image_refs','annotation_refs'):
                        inherited.pop(key,None)
                if 'method' in patch and patch['method']!=previous['method'] and old.get('missing')!='method':
                    from .service import PARAMS
                    for key in PARAMS[previous['method']]:
                        inherited.pop(key,None)
                    inherited.pop('finite_spectrum',None)
                args=SamplingDraft.model_validate({**inherited,**patch})
            supplied=args.model_fields_set
            missing=missing_parameter(args,supplied)
            if not missing and args.method!='patch_mean' and (args.max_per_class or args.max_per_region):
                fail('每类或每区域上限仅适用于无重叠块均值，请调整采样方式或取消上限。')
            card=self.prepare(caller,args,request_id=request_id,missing=missing)
            summary=dict(status='review',images=card['images'],regions=card['regions'])
            if missing:
                summary['missing']=missing
            else:
                summary['method']=args.method
            if args.target_kind=='regression':
                summary['target_kind']='regression'
            return summary

    @pinned_source_digests()
    def prepare(self,caller,spec,*,request_id=None,missing=None):
        if self.read(caller).get('card',{}).get('status')=='running':fail('采样正在运行，请等待完成')
        selected,pairs=self.select(caller,spec)
        targets=[]
        names={}
        if spec.target_kind=='regression':
            if pairs:
                from pathlib import Path
                names={p['source_id']:f"配对 {i} · {Path(p['hdr']).name}" for i,p in enumerate(pairs,1)}
            else:
                names=self.service.sessions.registry.display_names()
        with (external_frozen(pairs) if pairs else frozen(self.service.sessions,selected)) as (rasters,fixed):
            classes=set()
            regions=0
            for r in rasters:
                doc=r.snapshot.document
                owner,index=r.ownership if r.ownership is not None else region_map.replay(doc,r.source_id,r.dataset.shape)
                refs = measurement_refs(r, owner, index, bool(pairs)) if spec.target_kind=='regression' else {}
                visible={index[i]['region_id'] for i in np.unique(owner[owner>=0])}
                for region in doc['regions']:
                    if region['op']=='add' and region['region_id'] in visible:
                        regions+=1
                        classes.add(doc['classes'][region['class_index']]['name'])
                        if spec.target_kind=='regression':
                            targets.append(dict(key=r.source_id+':'+region['region_id'],
                                measurement_ref=refs[region['region_id']],
                                name=names[r.source_id],region=region['region_id'],source_id=r.source_id))
            if not regions:fail('没有已标注区域')
        card=dict(status='review',review_token=str(uuid4()),spec=spec.model_dump(),images=len(selected),
                  regions=regions,classes=sorted(classes),external=bool(pairs))
        card['supplied']=sorted(spec.model_fields_set)
        if missing:
            card.update(missing=missing,question=QUESTIONS[missing])
        if targets:
            if len({row['key'] for row in targets}) != regions:
                fail('区域标识重复，请先核对原图和标注配对。')
            card['target_rows']=targets
        self.save(caller,dict(card=card,selected=selected,external=pairs,fixed=fixed),request_id=request_id)
        return card

    def action(self,caller,action):
        from backend.database import guarded_by
        from spectrumagent.agent import goals
        from uuid import uuid4
        with connect_database(self.database) as db:
            gid, version, _ = goals.latest(db, caller.session_id)
        binding = goals.Binding(self.database, caller.session_id, caller.project_id, gid, version, str(uuid4()))
        try:
            with guarded_by(binding):
                return self._action(caller,action)
        except goals.Obsolete:
            fail('目标已变化或插话待处理，请重新核对采样方案','CSV_REVIEW_STALE')

    def _action(self,caller,action):
        with self.lock:
            state=self.read(caller)
            if isinstance(action,Open):return self.prepare(caller,SamplingDraft(),missing='method')
            card=state.get('card',{})
            if review_issue(action.review_token, card.get('review_token'), active=card.get('status')=='review'):
                fail('采样方案已变更，请刷新后重新核对','CSV_REVIEW_STALE')
            if isinstance(action,Cancel):
                self.save(caller,{})
                return {'status':'cancelled'}
            if isinstance(action,Update):return self.prepare(caller,action.spec)
            if not isinstance(action,Confirm) or action.ordinary_without_complete_batches is not True:fail('须明确确认普通表声明')
            if card.get('missing'):fail(QUESTIONS[card['missing']])
            spec=SamplingDraft.model_validate(card['spec'])
            target=dict(target_kind=spec.target_kind)
            if spec.target_kind=='regression':
                keys={row['key'] for row in card.get('target_rows',())}
                if not keys or len(keys)!=card['regions'] or keys!=set(action.regression_targets or {}):
                    fail('请逐一填写当前卡片全部区域的实测值，不能沿用其他图片或区域。')
                if action.target_unit is not None and not action.target_unit.strip():
                    fail('请填写有效单位或明确留空。')
                target.update(regression_targets=action.regression_targets,target_unit=action.target_unit)
            elif action.regression_targets is not None or action.target_unit is not None:
                fail('分类采样不能附带回归实测值或单位。')
            body=Prepare(session_id=caller.session_id,client_request_id=action.review_token,
                inputs=state['selected'],name=spec.name,method=spec.method,standalone=True,new_import_intent=True,
                ordinary_without_complete_batches=True,parameters=dict(**target,grouping_basis='source',
                    grouping_scope_id=caller.project_id,**spec.params()))
            with (tracking(self.progress,(caller.session_id,action.review_token),'检查采样方案',
                           input_label='核对确认时的原图与标注'), pinned_source_digests()):
                review=self.service.prepare(caller,body,external=state['external'],expected=state['fixed'])
            if not review.get('review_token'):fail('采样参数未齐备，请重新核对方案')
            card.update(status='running')
            self.save(caller,state)
            response=dict(card)
            Thread(target=projects.worker(self.run),args=(caller,state,review),daemon=True).start()
            return response

    def run(self,caller,state,review):
        from backend.database import write_guard, guarded_by
        binding = write_guard.get()
        with guarded_by(None):
            self._run(caller, state, review, binding)

    def _run(self,caller,state,review,binding):
        from spectrumagent.agent.goals import start_task
        card=state['card']
        try:
            start_task(binding, card['review_token'], claim=True)
            start_task(binding, card['review_token'])
            with (tracking(self.progress,(caller.session_id,card['review_token']),'核对任务与输入',
                           input_label='锁定本次采样输入'),
                  projects.activity(self.database,caller.project_id), pinned_source_digests(), sampling_publication()):
                result=self.service.commit(caller,review['operation_ref'],review['review_token'])
                if not result['dataset']:
                    task=self.service.query(caller,review['operation_ref'])['task']
                    fail((task.get('error') or {}).get('detail','采样失败，请核对区域与参数'))
                table_id=result['task']['task_id']
                data=self.service.store.read(table_id,cache=False)
                doc=data.metadata
                waves=doc.axis.wavelengths
                zeros={(s,r):v.zero_norm_removed for s,r,v in zip(doc.rows.source_ids,doc.rows.region_ids,doc.support)
                       if getattr(v,'zero_norm_removed',0)}
                card.update(status='succeeded',table_id=table_id,shape=list(data.X.shape),
                    counts=Counter(doc.targets.classes.get(y,y) for y in data.table.y) if doc.targets.kind=='classification' else {},
                    target_unit=doc.targets.unit,
                    zero_removed=sum(zeros.values()),wavelengths=[min(waves),max(waves)] if waves else None)
                self.export(card,data)
        except Exception as error:
            card.update(status='failed',error=error.payload.detail if isinstance(error,DataError) else '采样失败，请检查来源与参数')
        with self.lock:self.save(caller,state)

    def export(self,card,data):
        """A failed file export must never invalidate an already published table."""
        import re
        from spectrumagent.storage import guard

        table=card['table_id']
        stem=re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_',card['spec']['name']).strip(' .')[:60] or '标注光谱'
        stem=f'{stem}-{table[:8]}'
        formats=['csv','npz'] if card['spec'].get('export_npz') else ['csv']
        card['exports']={}
        for fmt in formats:
            try:
                root=self.service.store.root()
                directory=root/'exports'/'光谱采样'
                if directory.resolve()!=directory:
                    raise ValueError('导出目录已被重定向')
                guard.mkdir(directory,parents=True,exist_ok=True)
                stage('export','写入 '+fmt.upper()+' 文件')
                path=directory/f'{stem}.{fmt}'
                options={'encoding':'utf-8-sig','newline':''} if fmt=='csv' else {}
                with guard.atomic_output(path,kind='SAMPLING_EXPORT',exclusive=True,**options) as stream:
                    if fmt=='csv':
                        self.service.store.write_readable_csv(data,stream)
                    else:
                        self.service.store.write_npz(data,stream)
                card['exports'][fmt]=str(path)
            except Exception:
                card.setdefault('export_failed',[]).append(fmt.upper())
