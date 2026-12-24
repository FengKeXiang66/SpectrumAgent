"""Read-only admission checks shared by the assistant and the preparation worker."""
from collections import Counter

from spectrumagent.data import DataError
from spectrumagent.display.falsecolor import select_feature_bands
from . import contours, image_class, class_binding, references, review, schemes
from .automatic import StoredAutoStart, GENERATOR_VERSION
from .engines.sam import SamView


def error(reason):
    return DataError('AUTO_RISK',reason)


def eligible(auto, db, cube, *, retry=False, token=None, attempt=None):
    state = references.quick_state(auto,db,cube)
    if state in ('new','pending'):
        return state
    if retry and state=='retry':
        return state
    # A failed/empty sealed reference attempt is not a fresh quick target.
    # Only check_start can authorise continuity with the original frozen round.
    if retry and token and attempt and state=='unavailable':
        job = review.latest(db,cube)
        if (job and not job['candidates'] and job.get('retry_digest')
                and job.get('reference_attempt')==[attempt,token] and not job.get('history')
                and not job.get('image_review') and not job.get('covered_count')):
            return 'retry'
    raise error(dict(saved='已保存正式标注',draft='已有人工草稿',review='已有核查决定或风险待核查',
                     protected='参考或测试样本保护',busy='正在处理',retry='未检出或上次失败，请从任务单独重试',
                     unavailable='原轮廓不可复用或已有受保护记录').get(state,'图片不满足准备条件'))


def fingerprint(db,cube,checked=None):
    mapping = class_binding.mapping(db,cube,checked)
    if mapping and not class_binding.available(mapping):
        raise error('映射已失效' if mapping['status']=='stale' else '映射已跳过或排除')
    return references.digest([references.target_state(db,cube),mapping,schemes.revisions(db,cube),
                              image_class.samples(db,cube),
                              bool(db.execute('SELECT 1 FROM annotation_review_open WHERE cube_id=?',(cube,)).fetchone())])


def view_for(ds, profile, previous=None, cached=None):
    valid = set(profile.valid_indices)
    if previous:
        view = SamView.model_validate(previous['request']['view'])
    elif cached:
        view = SamView.model_validate(cached)
    else:
        from .spectral_quality import SelectedBands
        indices = list(profile.valid_indices)
        if len(indices)<3:
            raise error('有效波段不足，不能可靠构造 SAM 伪彩视图')
        reader = ds if len(indices)==ds.shape[2] else SelectedBands(ds,indices)
        rgb = select_feature_bands(reader,reader.shape,reader.wavelengths)[:3]
        view = SamView(bands=[indices[int(i)] for i in rgb])
    if len(set(view.bands))!=3 or not set(view.bands)<=valid:
        raise error('伪彩波段与有效波段不符，请在工作台核对显示和波段设置')
    return view


def isolation(db, cube, binary, graph=None):
    from spectrumagent.experiments import source_use
    graph = graph or source_use.Graph(db)
    image = source_use.image(cube, binary)
    graph.protect(image)
    keys = graph.group(image)
    if keys & graph.conflicts:
        raise error('实物或批次身份冲突，请先核实来源')
    return graph.association_binding(keys)


def check_isolation(db, cube, frozen, graph=None):
    if 'isolation' in frozen and isolation(db, cube, frozen['binary'], graph) != frozen['isolation']:
        raise error('实物、批次或原始数据关联已变化，请重新核对。')


def collect(preparation,db,rows,config,scheme,check,*,views=None,bindings=None,weights=None):
    """Classify every requested member once. Freeze the exact executable subset."""
    auto = preparation.automatic
    indexed = schemes.uses_index(scheme)
    strict = config['operation']=='verify'
    if not indexed and not auto.sam.status()['available']:
        raise error('本地 SAM 运行库或模型权重不可用，请检查工作台。')
    weights = None if indexed else weights or auto._weights()
    if not indexed and not weights:
        raise error('无法核实 SAM 模型权重。')
    members,skips,checked = {},Counter(),{}
    missing,unmapped,reused = 0,0,0
    attention = []
    for row in rows:
        check()
        cube = row['cube_id']
        try:
            if not row['available']:
                raise error('源文件不可用')
            if row['status']=='processing':
                raise error('正在处理')
            if db.execute('SELECT 1 FROM annotation_reference_usage WHERE cube_id=?',(cube,)).fetchone():
                raise error('参考或测试样本保护')
            if row['status'] in ('failed','canceled','skipped') and not row.get('job_ref'):
                fingerprint(db,cube,checked)
                raise error('准备失败或未尝试，请从原任务继续')
            state = eligible(auto,db,cube)
            mapping = class_binding.mapping(db,cube,checked)
            proof = fingerprint(db,cube,checked)
            if config['source'] in ('auto', 'expected') and (config['operation']!='resegment' or config.get('transfer')):
                if not mapping or not mapping.get('label_id'):
                    raise error('缺少唯一图片类别，请确认映射或明确指定整批类别')
                image_class.target_for_start(db,cube,None,mapping)
            if config['operation']=='resegment':
                image_class.target_for_start(db,cube,config.get('image_label_id'),None,resegment=True)
            if config['source']=='manual':
                image_class.target_for_start(db,cube,config.get('image_label_id'),None)
            auto.check_size(cube)
            prev = review.latest(db,cube) if state=='pending' else None
            if strict and (not prev or schemes.uses_index(prev.get('scheme'))):
                raise error('缺少可复用的原始 SAM 轮廓')
            ds,_ = auto.registry.readable(cube,raw=False,db=db)
            baseline,stamp = preparation.batch.engine.source_identity(cube,full=True)
            if bindings is not None and bindings.get(cube)!=baseline:
                raise error('图片内容与会话绑定版本不一致')
            profile = schemes.profile(db,cube,ds,baseline)
            profile_hash = schemes.digest(profile.model_dump(mode='json'))
            indices = schemes.check(scheme,profile,ds,sam_available=True,references_available=config['use_reference'])
            if prev and (prev.get('baseline')!=baseline or not prev.get('image_label_id')):
                raise error('来源已变化或存在待核查风险')
            reuse = bool(prev and not indexed and config['operation']!='resegment')
            key = (cube,baseline,profile_hash)
            view = view_for(ds,profile,prev if reuse or config.get('transfer') else None,(views or {}).get(key))
            if not reuse and views is not None and len(views)<1000:
                views[key] = view.model_dump()
            density = prev['request']['points_per_side'] if reuse else config['density']
            radius,minimum = config['radius'],config['minimum']
            if strict:
                if not config.get('radius_set'):
                    radius = prev['request']['edge_trim_radius']
                if not config.get('minimum_set'):
                    minimum = prev['request']['min_pixels']
            if reuse:
                if config.get('density_set') and density!=config['density']:
                    raise error('搜索密度已改变，需要单独确认重新分割')
                trial = StoredAutoStart(view=view,revision=0,points_per_side=density)
                key = contours.key(baseline,trial,weights,GENERATOR_VERSION)
                if not key or prev.get('search_key')!=key or schemes.uses_index(prev.get('scheme')):
                    raise error('原始轮廓依据不兼容，需要单独确认重新分割')
                raw = contours.load_bound(db,cube,prev,ds.shape[:2])
                if config.get('transfer') and (raw['density'] != prev['statistics']['density']
                        or prev['generator_version'] != schemes.generator(scheme,GENERATOR_VERSION,False)
                        or prev['segmentation_model']['weight_hash'] != weights):
                    raise error('原轮廓的密度、生成器或权重已变化')
            if config['source']=='directory':
                from .folders import spectral_hint
                image_class.target_for_start(db,cube,None,spectral_hint(db,cube,config['folder_batch'],baseline))
            members[cube] = dict(hash=baseline,stamp=[list(s) for s in stamp],view=view.model_dump(),
                proof=proof,profile=profile_hash,indices=schemes.digest(indices),
                cache=contours.bound_key(prev) if reuse else None,density=density,weights=weights,
                radius=radius,minimum=minimum,prior_single=bool((prev or {}).get('single_object')),
                generator=schemes.generator(scheme,GENERATOR_VERSION,False))
            reused += int(reuse)
            unmapped += int(not (mapping or {}).get('label_id'))
        except (DataError,ValueError,TypeError,OSError,KeyError) as exc:
            check()
            reason = exc.payload.detail if isinstance(exc,DataError) else '来源、视图或缓存不可用'
            if row['available'] and len(attention)<8 and any(w in reason for w in ('轮廓','缓存','分割','视图','伪彩','波段')):
                attention.append(cube)
            if strict and any(word in reason for word in ('轮廓','缓存','分割','视图','伪彩')):
                missing += 1
            if isinstance(exc,DataError) and exc.code=='AUTO_IMAGE_TOO_LARGE':
                reason = '超过尺寸或像素限制'
            skips[reason[:110]] += 1
    return dict(members=members,skips=dict(skips),missing=missing,reused=reused,unmapped=unmapped,attention=attention)


def check_worker(db,auto,row,request,scheme,*,weights=None):
    cube = row['cube_id']
    frozen = row['admission']
    check_isolation(db,cube,frozen)
    if 'weight_stamp' in frozen:
        from .sam_replay import weight_stamp
        if tuple(frozen['weight_stamp']) != weight_stamp(auto.sam):
            raise error('SAM 权重文件已变化，请重新预览。')
    if 'isolation' in frozen and (row['image_label_id'] != frozen['label'] or
            (frozen['operation']=='verify') != bool(frozen['cache']) or
            request.resegment != (frozen['operation']=='resegment')):
        raise error('处理方式、类别或缓存依据已变化。')
    retry = 'attempt_guard' in row
    state = eligible(auto,db,cube,retry=retry,token=request.reference_id,attempt=row.get('attempt_ref'))
    if fingerprint(db,cube)!=row.get('attempt_guard',frozen['proof']):
        raise error('草稿、候选、来源设置或映射在预览后已变化，已保留原结果。')
    if frozen['cache']:
        previous = review.latest(db,cube)
        if state!='pending' or not previous or contours.bound_key(previous)!=frozen['cache']:
            raise error('原始轮廓已变化，本次不会重新分割。')
    if schemes.generator(scheme,GENERATOR_VERSION,False)!=frozen['generator']:
        raise error('轮廓方案版本已变化')
    if frozen['weights'] and (weights or auto._weights())!=frozen['weights']:
        raise error('SAM 权重已变化，请重新预览。')
    ds,_ = auto.registry.readable(cube,raw=False,db=db)
    profile = schemes.profile(db,cube,ds,frozen['hash'])
    if schemes.digest(profile.model_dump(mode='json'))!=frozen['profile']:
        raise error('图像、波段或采集参数已变化。')
    indices = schemes.check(scheme,profile,ds,sam_available=not frozen['weights'] or auto.sam.status()['available'],
                            references_available=bool(request.reference_id))
    if schemes.digest(indices)!=frozen['indices']:
        raise error('实际提纯或指数方案波段与预览不一致。')
    if frozen['cache']:
        contours.load_bound(db,cube,previous,ds.shape[:2])
    return state
