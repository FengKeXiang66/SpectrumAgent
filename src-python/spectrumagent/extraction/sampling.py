"""Native sampling reviews. The model only receives a count-only acknowledgement."""
from collections import Counter
from hashlib import sha256
import json
from threading import RLock, Thread
from typing import Annotated, Literal
from uuid import uuid4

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
from .inputs import inputs_for
from . import scope
from . import patches
from .kernel import check_axes, fail, declaration, sampled_groups
from .models import Prepare
from spectrumagent.experiments.sampling_preset import Preset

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


Purpose = Literal['classify','inspect','export']


class SamplingDraft(Closed):
    purpose: Purpose | None = Field(default=None, description='按标注区域分类、了解光谱差异或仅导出。整图染色请使用原图训练。')
    current_batch: bool | None = Field(default=None, description='新建默认本批已确认标注。仅明确要求项目全部时传 false。续改省略范围。')
    target_kind: Literal['classification','regression'] = Field(default='classification',
        description='工作台连续目标用 regression，由用户在本地确认卡按区域填写实测值。分类使用已保存的类别。')
    cube_ids: list[str] | None = None
    image_refs: list[Ref] | None = None
    annotation_refs: list[Ref] | None = None
    name: str = Field(default='标注光谱', min_length=1, max_length=100)
    method: Literal['stride','patch_mean','region_mean','region_median','eroded_mean','region_cluster']='stride'
    export_npz: bool = Field(default=False, description='始终保存 CSV。明确需要 NPZ 时再额外导出。')
    step: int = Field(default=1,ge=1)
    patch_size: int | None = Field(default=None,ge=3,
        description='无重叠块均值。省略或传 null 按标注推荐边长，用户指定时传奇数，例如 13。')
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
        if (self.patch_size is not None and self.patch_size%2==0) or not self.name.strip():
            raise ValueError('请填写表名并使用奇数块边长')
        if self.current_batch is not None and (self.cube_ids is not None or self.image_refs):
            raise ValueError('批次或项目范围与指定来源不能同时使用')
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


class SamplingProposal(SamplingDraft):
    preset: Preset | None = Field(default=None,description='单独传此字段，在当前已完成采样表选择预设，不试算、不建稿。')

    @model_validator(mode='after')
    def exclusive(self):
        if 'preset' in self.model_fields_set and (not self.preset or self.model_fields_set!={'preset'}):
            raise ValueError('选择预设时只能提供一个有效的 preset')
        return self


class SelectPreset(Closed):
    kind: Literal['sampling_preset']
    review_token: str
    table_id: str
    preset: Preset
    revision: int = Field(ge=0)


class Open(Closed):
    kind: Literal['sampling_open']
    all_saved: bool = False


class StartSampling(Closed):
    # A goal chosen in chat is a request for a preview, never a confirmation.
    kind: Literal['sampling_start']
    purpose: Purpose
    method: Literal['region_mean','patch_mean'] = 'region_mean'
    patch_size: int | None = Field(default=None, ge=3)
    images: int = Field(ge=1)
    intake_id: str | None = None
    sampling_stamp: Annotated[str,Field(pattern=r'^[a-f0-9]{64}$')] | None = None
    cube_ids: list[str] | None = None

    @model_validator(mode='after')
    def scoped(self):
        if self.patch_size is not None and (self.method != 'patch_mean' or self.patch_size%2 == 0):
            raise ValueError('分块采样的边长须为不小于 3 的奇数')
        if bool(self.intake_id) == (self.cube_ids is not None):
            raise ValueError('请指定本批或所选图片')
        if self.cube_ids is not None and (not self.cube_ids or len(set(self.cube_ids)) != len(self.cube_ids)):
            raise ValueError('图片不能重复')
        return self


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
    ui_action: Annotated[Open | StartSampling | Update | Confirm | Cancel | SelectPreset,Field(discriminator='kind')]


class SamplingQuery(Closed):
    session_id: str
    sampling: Literal[True]


class SpectrumPreviewQuery(Closed):
    session_id: str
    review_token: str
    table_id: str
    preset: Literal['snv', 'l2']
    acknowledge_development: Literal[True]


class PatchQuery(Closed):
    session_id: str
    review_token: str
    image_index: int = Field(ge=0)


def patch_plan(rasters, items, spec):
    check_axes(rasters)
    advice = patches.recommendation(items)
    size = spec.patch_size or advice['recommended']
    method = declaration('patch_mean', dict(spec.params(), patch_size=size))
    tiles = [tile for item in items for tile in item.tiles(size)]
    groups = sampled_groups(tiles, method, allow_empty=True)
    return patches.summarize(items, rasters, groups, size, advice)


QUESTIONS = {
    'method': '请选择取谱方式。单像元可指定步长（默认 1），无重叠块均值可自动推荐边长或指定 5×5 等尺寸，每区域一条可选均值、中位数或腐蚀后均值，聚类请说明每区域 K 条（K ≥ 2）。默认保存 CSV，可加存 NPZ。',
    'patch_size': '请说明无重叠块的边长，例如 3×3 或 5×5（奇数且至少 3）。可选每类或每区域上限，默认不限。',
    'n_clusters': '每个标注区域要聚为几簇？请指定整数 K ≥ 2。距离可选余弦或欧氏，代表谱可选均值或中位数，默认余弦和均值。',
}


def missing_parameter(spec, supplied):
    if 'method' not in supplied:
        return 'method'
    required = {'region_cluster': 'n_clusters'}.get(spec.method)
    return required if required not in supplied else None


def intake_scope(doc):
    if doc and doc.get('stage')=='imported':
        return doc.get('id'), tuple(doc.get('imported_ids') or ())


def batch_stamp(batch,saved):
    return sha256(json.dumps([batch[0],[(i,saved.get(i)) for i in batch[1]]]).encode()).hexdigest()


def confirmed_versions(db,project):
    # Unconfirmed edits and open reviews invalidate even an existing export.
    return dict(db.execute("""SELECT c.cube_id,c.annotation_version_id
        FROM annotation_confirmation_state c JOIN dataset_registry r ON r.id=c.cube_id
        JOIN annotation_draft d ON d.cube_id=c.cube_id AND d.revision=c.draft_revision
        JOIN annotation_version v ON v.id=c.annotation_version_id AND v.cube_id=c.cube_id
        WHERE r.project_id=? AND v.labeled_pixels>0 AND NOT EXISTS
        (SELECT 1 FROM annotation_review_open o WHERE o.cube_id=c.cube_id) ORDER BY r.rowid""",(project,)))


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

    def preview_spectrum(self, caller, query):
        from spectrumagent.experiments import csv_usage, sampling_preset
        store = self.service.store
        with self.lock:
            state = self.read(caller)
            card = state.get('card', {})
            if (card.get('status') != 'succeeded' or card.get('review_token') != query.review_token
                    or card.get('table_id') != query.table_id):
                fail('采样结果已变化，请重新打开本次结果。', 'CSV_REVIEW_STALE')
            with connect_database(self.database) as db:
                db.execute('BEGIN IMMEDIATE')
                self.service.protocol._scope(db, caller)
                if state.get('selected'):
                    scope.check(store,caller.project_id,state,db)
                csv_usage.guard_parent(db, store, query.table_id)
                meta = csv_usage.metadata(store, query.table_id)
                csv_usage.require(meta[1].identity.project_id == caller.project_id and meta[0]['n_samples'] > 0)
                # Check the whole carrier before reading it. Only the first
                # observation (including its original source) informs the preview.
                accessed = csv_usage.scope(meta)
                scope.protect(db, store, caller.project_id, accessed['images'])
                csv_usage.protect(db, store, accessed)
                first = np.arange(meta[0]['n_samples']) == 0
                csv_usage.record_development(db, csv_usage.scope(meta, first))
        data = store.read(query.table_id, cache=False)
        csv_usage.require(data.record['metadata_sha256'] == meta[0]['metadata_sha256'])
        return sampling_preset.compare(data.X[0], query.preset)

    def current_card(self,caller):
        state=self.read(caller)
        card=state.get('card')
        if card and card['status'] in ('review','running'):
            scope.check(self.service.store,caller.project_id,state)
        if card and card['status'] in ('review','running'):
            progress=self.progress.get((caller.session_id,card['review_token']))
            if progress:
                return dict(card,progress=progress)
        return card

    def choose_preset(self,caller,state,action,*,request_id=None):
        card=state.get('card',{})
        if (card.get('status')!='succeeded' or card.get('review_token')!=action.review_token
                or card.get('table_id')!=action.table_id or card.get('spec',{}).get('purpose')=='export'
                or card.get('preset_revision',0)!=action.revision):
            fail('采样结果已变化，请核对本次结果。','CSV_REVIEW_STALE')
        card.update(preset=action.preset,preset_revision=action.revision+1)
        self.save(caller,state,request_id=request_id,preset=action)
        return card

    def save(self,caller,state,*,request_id=None,preset=None,batch_basis=None):
        with connect_database(self.database) as db:
            db.execute('BEGIN IMMEDIATE')
            self.service.protocol._scope(db,caller)
            if batch_basis and self.batch(db,caller)!=batch_basis:
                fail('导入批次已变化，请重新核对采样范围。','CSV_REVIEW_STALE')
            if preset:
                row=db.execute("""SELECT json_extract(t.document,'$.metadata_sha256') FROM spectral_table t
                    JOIN sampling_review s USING(session_id)
                    WHERE t.project_id=? AND t.session_id=? AND t.id=?
                    AND json_extract(s.state_json,'$.card.table_id')=t.id
                    AND json_extract(s.state_json,'$.card.status')='succeeded'
                    AND json_extract(s.state_json,'$.card.review_token')=?
                    AND COALESCE(json_extract(s.state_json,'$.card.preset_revision'),0)=?""",
                    (caller.project_id,caller.session_id,preset.table_id,preset.review_token,preset.revision)).fetchone()
                if not row or not row[0] or state.get('metadata_sha256',row[0])!=row[0]:
                    fail('采样表版本已变化，请重新核对。','CSV_REVIEW_STALE')
                state['metadata_sha256']=row[0]
                scope.check(self.service.store,caller.project_id,state,db)
            if state.get('card',{}).get('status') in ('running','review'):
                self.validate_bound(caller,state,db)
            if state.get('card',{}).get('status') == 'running':
                from spectrumagent.agent.goals import enqueue
                enqueue(db, state['card']['review_token'], 'sampling')
            if request_id:
                from spectrumagent.agent.observations import digest
                stamp=(digest(['preset',preset.review_token,preset.table_id,preset.revision+1,preset.preset])
                       if preset else digest(['sampling',state['card']['review_token']]))
                if not db.execute("""UPDATE agent_request_progress SET phase='sampling',stamp=?
                    WHERE session_id=? AND request_id=? AND stopped=0 AND phase='acting'""",
                    (stamp,caller.session_id,request_id)).rowcount:
                    fail('当前请求已变更，请重新核对采样方案。')
            db.execute("""INSERT INTO sampling_review VALUES(?,?) ON CONFLICT(session_id)
                DO UPDATE SET state_json=excluded.state_json""",(caller.session_id,json.dumps(state,ensure_ascii=False)))

    def select(self,caller,spec,*,intake_id=None,expected=None,stamp=None):
        if spec.image_refs:
            from spectrumagent.experiments.pairing import inventory
            record=self.dialogue._read(caller.session_id)
            def resolve(refs):
                return [self.dialogue._source(record,ref) for ref in refs]
            report=inventory({'采样原图':resolve(spec.image_refs),'采样标注':resolve(spec.annotation_refs)},roles=('采样',),
                             check_images=lambda headers: scope.companions(self.service.store,caller.project_id,headers))
            pairs=report['pairs']
            missing, _ = check_inputs('sampling', 'external', paired_annotations=bool(pairs and not report['issues']))
            if missing:fail(f"外部配对失败，异常 {len(report['issues'])} 条，请先核对原图与 JSON")
            for pair in pairs:
                pair['source_id']=scope.external_id(caller.project_id,pair['hdr'])
            selected=[dict(cube_id=p['source_id'],annotation_version_id=p['annotation_sha256']) for p in pairs]
            return selected,pairs
        with connect_database(self.database) as db:
            db.execute('BEGIN')
            self.service.protocol._scope(db,caller)
            saved=confirmed_versions(db,caller.project_id)
            batch=self.batch(db,caller)
            ids=spec.cube_ids
            if ids is None:
                if spec.current_batch or (spec.current_batch is None and batch is not None):
                    ids=self.batch_ids(db,caller,batch,saved,intake_id)
                else:
                    ids=list(saved)
            if stamp and (not batch or batch_stamp(batch,saved)!=stamp):
                fail('本批标注已变化，请刷新后重新选择。','CSV_REVIEW_STALE')
            if expected is not None:
                default_batch=not spec.cube_ids and spec.current_batch is not False
                if default_batch and batch!=expected['batch']:
                    fail('本批已变化，请重新核对采样范围。','CSV_REVIEW_STALE')
                if not spec.cube_ids:
                    old=expected['saved']
                    wanted=[i for i in batch[1] if i in old] if default_batch and batch else list(old)
                    if wanted!=ids:
                        fail('可采样的图片已变化，请重新核对。','CSV_REVIEW_STALE')
                if any(expected['saved'].get(i)!=saved.get(i) for i in ids):
                    fail('标注已变化，请重新核对采样范围。','CSV_REVIEW_STALE')
        missing, _ = check_inputs('sampling', 'workspace', images=bool(ids), annotation_version=set(ids)<=saved.keys())
        if missing:fail('请先在本项目保存所选图像的标注')
        return [dict(cube_id=i,annotation_version_id=saved[i]) for i in ids],None

    def confirmed(self,caller):
        with connect_database(self.database) as db:
            self.service.protocol._scope(db,caller)
            return confirmed_versions(db,caller.project_id)

    @staticmethod
    def batch(db,caller):
        from spectrumagent.experiments.session_state import _intake_document
        return intake_scope(_intake_document(db,caller.session_id))

    @staticmethod
    def batch_ids(db,caller,batch,saved,intake_id=None):
        if not batch or not batch[0] or (intake_id and batch[0]!=intake_id):
            fail('导入批次已变化，请刷新后重新选择本批。')
        members=batch[1]
        found=db.execute("""SELECT count(*) FROM dataset_registry WHERE project_id=?
            AND id IN (SELECT value FROM json_each(?))""",(caller.project_id,json.dumps(members))).fetchone()[0]
        if found!=len(members):
            fail('本批图片缺失或重复，请重新核对导入范围。')
        ids=[i for i in members if i in saved]
        if not ids:fail('本批还没有可采样的已保存标注，请先核对并保存。')
        return ids

    def validate_bound(self,caller,state,db=None):
        if db is None:
            with connect_database(self.database) as conn:
                conn.execute('BEGIN')
                return self.validate_bound(caller,state,conn)
        self.service.protocol._scope(db,caller)
        if not state.get('selected') or not state.get('fixed') or len(state['fixed'])!=len(state['selected']):
            fail('采样卡缺少固定来源，请重新选图。','CSV_REVIEW_STALE')
        if not state.get('external'):
            saved=confirmed_versions(db,caller.project_id)
            if any(saved.get(i['cube_id'])!=i['annotation_version_id'] for i in state['selected']):
                fail('标注已变化，请核对并保存后重新预览采样方案。','CSV_REVIEW_STALE')
        scope.check(self.service.store,caller.project_id,state,db)

    def propose(self,owner,proposal,*,expected,request_id):
        if expected is None:
            fail('缺少本轮采样依据，请重新核对。','CSV_REVIEW_STALE')
        if not proposal.preset:
            args=SamplingDraft.model_validate(proposal.model_dump(exclude_unset=True))
            return self.draft(owner,args,request_id=request_id,expected=expected)
        caller=self.caller(owner)
        with self.lock:
            state=self.read(caller)
            if not expected.get('table') or expected['canvas'] is not None:
                fail('请先核对当前采样表。训练方案请单独改参。','CSV_REVIEW_STALE')
            action=SelectPreset(kind='sampling_preset',review_token=expected['token'],table_id=expected['table'],
                                revision=expected['revision'],preset=proposal.preset)
            card=self.choose_preset(caller,state,action,request_id=request_id)
            return dict(status='saved',preset=card['preset'],revision=card['preset_revision'])

    def draft(self,owner,args,*,request_id=None,expected=None):
        caller=self.caller(owner)
        with self.lock:
            state=self.read(caller)
            old=state.get('card',{})
            if expected is not None and expected['token']!=old.get('review_token'):
                fail('当前采样卡已变化，请重新核对。','CSV_REVIEW_STALE')
            bound=None
            if 'patch_size' in args.model_fields_set and 'method' not in args.model_fields_set:
                args=args.model_copy(update={'method':'patch_mean'})
            # Only inherit explicitly supplied fields. Schema defaults must not
            # turn an unanswered question into a confirmed sampling method.
            if old.get('status')=='review':
                if expected is not None and expected.get('canvas') is not None and (
                        state['external'] or [i['cube_id'] for i in state['selected']]!=expected['canvas']):
                    fail('画布和采样卡的选图不同，请先核对。','CSV_REVIEW_STALE')
                bound=state
                args=self.edit_spec(caller,state,args)
            elif expected is not None and expected.get('canvas') is not None:
                canvas=expected['canvas']
                if not canvas or args.image_refs or args.current_batch is not None or (
                        args.cube_ids and args.cube_ids!=canvas):
                    fail('请核对画布选图，改选请先关闭画布。','CSV_REVIEW_STALE')
                args=args.model_copy(update={'cube_ids':canvas})
            if args.purpose and 'method' not in args.model_fields_set and not (
                    args.model_fields_set & {'step','patch_size','max_per_class','max_per_region','n_clusters','radius'}):
                args=args.model_copy(update={'method':'region_mean'})
            supplied=args.model_fields_set
            missing=missing_parameter(args,supplied)
            card=self.prepare(caller,args,request_id=request_id,missing=missing,bound=bound,expected=expected)
            summary=dict(status='review',images=card['images'],regions=card['regions'])
            if missing:
                summary['missing']=missing
            else:
                summary['method']=args.method
                if preview:=card.get('patch_preview'):
                    summary.update(patch_size=preview['size'], covered=preview['covered'],
                                   auto_size='patch_size' not in card['supplied'],meets_goal=preview['meets_goal'],
                                   estimated_rows=preview['rows'], recommended=preview['recommended'])
            if args.target_kind=='regression':
                summary['target_kind']='regression'
            return summary

    def edit_spec(self,caller,state,args):
        old=state['card']
        patch=args.model_dump(exclude_unset=True)
        previous=old['spec']
        inherited={k:previous[k] for k in old.get('supplied',previous) if k in previous}
        # A proposal cannot replace an existing binding, including a legacy
        # all-project card whose spec has no explicit cube_ids.
        self.check_source_patch(caller,state,args)
        for key in ('current_batch','cube_ids','image_refs','annotation_refs'):
            patch.pop(key,None)
            inherited.pop(key,None)
        if state['external']:
            inherited.update(image_refs=previous['image_refs'],annotation_refs=previous['annotation_refs'])
        else:
            inherited['cube_ids']=[i['cube_id'] for i in state['selected']]
        if 'method' in patch and patch['method']!=previous['method'] and old.get('missing')!='method':
            from .service import PARAMS
            for key in PARAMS[previous['method']]:
                inherited.pop(key,None)
            inherited.pop('finite_spectrum',None)
        return SamplingDraft.model_validate({**inherited,**patch})

    def check_source_patch(self,caller,state,spec):
        previous=state['card']['spec']
        ids=[i['cube_id'] for i in state['selected']]
        if spec.current_batch is not None:
            selected,_=self.select(caller,spec)
            same=not state['external'] and selected==state['selected']
        elif spec.cube_ids:
            same=not state['external'] and spec.cube_ids==ids
        elif spec.image_refs:
            same=(spec.image_refs==previous.get('image_refs') and spec.annotation_refs==previous.get('annotation_refs'))
        else:
            return
        if not same:
            fail('不能替换已绑定的采样范围，请先取消旧卡再重新选图。','CSV_REVIEW_STALE')

    @pinned_source_digests()
    def prepare(self,caller,spec,*,request_id=None,missing=None,bound=None,expected=None,start=None):
        if self.read(caller).get('card',{}).get('status')=='running':fail('采样正在运行，请等待完成')
        if not missing and spec.method!='patch_mean' and (spec.max_per_class or spec.max_per_region):
            fail('每类或每区域上限仅适用于无重叠块均值，请调整采样方式或取消上限。')
        from backend.database import write_guard
        if guard:=write_guard.get():
            guard.check()
        batch_basis=None
        if bound:
            selection_scope=bound['card'].get('selection_scope','selected')
            self.validate_bound(caller,bound)
            selected,pairs=bound['selected'],bound['external']
        else:
            with connect_database(self.database) as db:
                origin=self.batch(db,caller)
            selection_scope='external' if spec.image_refs else 'selected' if spec.cube_ids else 'project'
            if selection_scope=='project' and spec.current_batch is not False and origin:
                selection_scope='batch'
                batch_basis=origin
            stamp=start.sampling_stamp if start else None
            if expected and not spec.cube_ids and not spec.image_refs and spec.current_batch is not False:
                stamp=expected.get('stamp')
            selected,pairs=self.select(caller,spec,intake_id=start and start.intake_id,expected=expected,stamp=stamp)
            if selection_scope in ('batch','project') and spec.current_batch is not False:
                with connect_database(self.database) as db:
                    if self.batch(db,caller)!=origin:
                        fail('导入批次已变化，请刷新后重试。','CSV_REVIEW_STALE')
            if start and len(selected)!=start.images:
                fail('可采样的图片已变化，请重新核对保存状态。')
        if not pairs:
            spec=spec.model_copy(update={'cube_ids':[i['cube_id'] for i in selected]})
            spec.current_batch=None
            spec.model_fields_set.discard('current_batch')
        targets=[]
        patch_items=[]
        preview=None
        positions=None
        supplied=spec.model_fields_set.copy()
        names={}
        if spec.target_kind=='regression':
            if pairs:
                from pathlib import Path
                names={p['source_id']:f"配对 {i} · {Path(p['hdr']).name}" for i,p in enumerate(pairs,1)}
            else:
                names=self.service.sessions.registry.display_names()
        binding=bound or dict(selected=selected,external=pairs)
        if guard:=write_guard.get():
            guard.check()
        with inputs_for(self.service.sessions,binding,self.service.store,caller.project_id) as (rasters,fixed):
            class_sources=Counter()
            regions=pixels=0
            for r in rasters:
                doc=r.snapshot.document
                owner,index=r.ownership if r.ownership is not None else region_map.replay(doc,r.source_id,r.dataset.shape)
                refs = measurement_refs(r, owner, index, bool(pairs)) if spec.target_kind=='regression' else {}
                image_classes=set()
                valid=(owner>=0)&(r.snapshot.label_map>=0)
                if spec.method=='patch_mean' and not missing:
                    patch_items.extend(patches.regions(r,owner,index,valid))
                if spec.method=='stride' and missing!='method':
                    pixels+=int(np.count_nonzero(valid[::spec.step,::spec.step]))
                visible={index[i]['region_id'] for i in np.unique(owner[valid])}
                for region in doc['regions']:
                    if region['op']=='add' and region['region_id'] in visible:
                        regions+=1
                        image_classes.add(doc['classes'][region['class_index']]['name'])
                        if spec.target_kind=='regression':
                            targets.append(dict(key=r.source_id+':'+region['region_id'],
                                measurement_ref=refs[region['region_id']],
                                name=names[r.source_id],region=region['region_id'],source_id=r.source_id))
                class_sources.update(image_classes)
            if not regions:fail('没有已标注区域')
            if patch_items:
                preview,positions,participating=patch_plan(rasters,patch_items,spec)
                if spec.patch_size is None:
                    supplied.discard('patch_size')
                spec=spec.model_copy(update={'patch_size':preview['size']})
                targets=[row for row in targets if row['key'] in participating]
                class_sources={row['name']:row['sources'] for row in preview['classes']}
        card=dict(status='review',selection_scope=selection_scope,review_token=str(uuid4()),spec=spec.model_dump(),images=len(selected),
                  regions=regions,classes=sorted(class_sources),class_sources=dict(class_sources),external=bool(pairs))
        if not missing:
            if spec.method in ('region_mean','region_median','eroded_mean'):
                card['estimated_rows']=regions
            elif spec.method=='stride':
                card['estimated_rows']=pixels
            elif spec.method=='region_cluster':
                card['estimated_rows']=regions*spec.n_clusters
        if preview:
            card.update(patch_preview=preview,estimated_rows=preview['rows'])
        card['supplied']=sorted(supplied)
        if missing:
            card.update(missing=missing,question=QUESTIONS[missing])
        if targets:
            if len({row['key'] for row in targets}) != (preview['covered'] if preview else regions):
                fail('区域标识重复，请先核对原图和标注配对。')
            card['target_rows']=targets
        if bound:
            if 'intake_origin' in bound['card']:
                card['intake_origin']=bound['card']['intake_origin']
        elif not pairs and origin:
            card['intake_origin']=dict(id=origin[0],count=len(origin[1]))
        state=dict(card=card,selected=selected,external=pairs,fixed=fixed)
        if positions is not None:
            state['patch_positions']=positions
        self.save(caller,state,request_id=request_id,batch_basis=batch_basis)
        return card

    @pinned_source_digests()
    def preview_image(self, caller, query):
        state=self.read(caller)
        card=state.get('card',{})
        i=query.image_index
        if (review_issue(query.review_token,card.get('review_token'),active=card.get('status')=='review')
                or not card.get('patch_preview') or i>=len(state.get('patch_positions',[]))):
            fail('采样方案已变化，请重新预览','CSV_REVIEW_STALE')
        self.validate_bound(caller,state)
        with inputs_for(self.service.sessions,state,self.service.store,caller.project_id,index=i) as (rasters,_):
            r=rasters[0]
            owner,_=r.ownership if r.ownership is not None else region_map.replay(
                r.snapshot.document,r.source_id,r.dataset.shape)
            return patches.render(r,owner,state['patch_positions'][i],card['patch_preview']['size'])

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
            if isinstance(action,SelectPreset):
                return self.choose_preset(caller,state,action)
            if isinstance(action,Open):
                spec=SamplingDraft(current_batch=False) if action.all_saved else SamplingDraft()
                return self.prepare(caller,spec,missing='method')
            card=state.get('card',{})
            if isinstance(action,StartSampling):
                if card.get('status') in ('review','running'):
                    fail('当前对话已有采样方案，请先继续或取消原方案。','CSV_REVIEW_STALE')
                params = dict(patch_size=action.patch_size) if action.patch_size is not None else {}
                source=dict(current_batch=True) if action.intake_id else dict(cube_ids=action.cube_ids)
                return self.prepare(caller,SamplingDraft(**source,purpose=action.purpose,method=action.method,**params),
                                    start=action)
            if review_issue(action.review_token, card.get('review_token'), active=card.get('status')=='review'):
                fail('采样方案已变更，请刷新后重新核对','CSV_REVIEW_STALE')
            if isinstance(action,Cancel):
                self.save(caller,{})
                return {'status':'cancelled'}
            if isinstance(action,Update):
                spec=action.spec
                ids=[i['cube_id'] for i in state['selected']]
                if spec.cube_ids and spec.cube_ids!=ids and not state['external'] and set(spec.cube_ids)<=set(ids):
                    # Native selection may narrow the card, preserving pinned versions.
                    state['card']['selection_scope']='selected'
                    positions=[ids.index(key) for key in spec.cube_ids]
                    state={**state,**{k:[state[k][i] for i in positions] for k in ('selected','fixed')}}
                spec=self.edit_spec(caller,state,spec)
                return self.prepare(caller,spec,bound=state,missing=missing_parameter(spec,spec.model_fields_set))
            self.validate_bound(caller,state)
            if not isinstance(action,Confirm) or action.ordinary_without_complete_batches is not True:fail('须明确确认普通表声明')
            if card.get('missing'):fail(QUESTIONS[card['missing']])
            spec=SamplingDraft.model_validate({**card['spec'],'current_batch':None})
            if spec.method=='patch_mean':
                if not card.get('patch_preview'):
                    fail('划块规则已更新，请重新预览后确认。','CSV_REVIEW_STALE')
                if not card['estimated_rows']:
                    fail('没有可采样的完整块，请减小边长或改用区域均值。','EXTRACTION_EMPTY')
            from spectrumagent.actions.evidence import output_root
            try:
                output_root(self.service.paths,caller.project_id)
            except DataError as error:
                if error.code!='ACTION_OUTPUT_UNAVAILABLE':
                    raise
                fail('请先在左侧「保存位置」选择可用的项目输出目录，再确认采样。','ACTION_OUTPUT_UNAVAILABLE')
            target=dict(target_kind=spec.target_kind)
            if spec.target_kind=='regression':
                keys={row['key'] for row in card.get('target_rows',())}
                if not keys or len(keys)!=card.get('patch_preview',{}).get('covered',card['regions']) or keys!=set(action.regression_targets or {}):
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
            state.pop('patch_positions',None)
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
            scope.check(self.service.store,caller.project_id,state)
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
                scope.check(self.service.store,caller.project_id,state)
                data=self.service.store.read(table_id,cache=False)
                state['metadata_sha256']=data.record['metadata_sha256']
                doc=data.metadata
                waves=doc.axis.wavelengths
                zeros={(s,r):v.zero_norm_removed for s,r,v in zip(doc.rows.source_ids,doc.rows.region_ids,doc.support)
                       if getattr(v,'zero_norm_removed',0)}
                card.update(status='succeeded',table_id=table_id,shape=list(data.X.shape),
                    counts=Counter(doc.targets.classes.get(y,y) for y in data.table.y) if doc.targets.kind=='classification' else {},
                    target_unit=doc.targets.unit,
                    measurement_pending=doc.values.stage=='unknown' or doc.values.quantity=='unknown',
                    zero_removed=sum(zeros.values()),wavelengths=[min(waves),max(waves)] if waves else None)
                from spectrumagent.experiments.profile_analysis import intake_check
                card['quality_check'] = intake_check(data)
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
