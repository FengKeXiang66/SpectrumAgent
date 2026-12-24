"""Unlabelled observations; bounded image reads and exact region statistics."""
import csv
from contextlib import contextmanager, ExitStack
from pathlib import Path
import numpy as np
from spectrumagent.contracts.schema_v2 import Axis
from spectrumagent.csv_preprocessing.service import content
from spectrumagent.csv_store.store import fail, json_value, bounded
from spectrumagent.exports.common import digest as file_sha
from spectrumagent.extraction.inputs import readonly_pin
from spectrumagent.extraction.kernel import median_workspace, exact_median, BLOCK_BYTES
from spectrumagent.data.readers import open_envi
from spectrumagent.data.readers.header import DATA_EXTENSIONS, find_header
from .adapter import same_axis
from .models import Mapping

IDENTITIES=('row_id','source_id','region_id','sample_id','batch_id','group_id')


def wavelength_unit(dataset,declared=None):
    raw=next((v for k,v in dataset.metadata.items() if k.lower().replace(' ','_')=='wavelength_units'),None)
    aliases={'nm':'nm','nanometers':'nm','nanometres':'nm','um':'um','µm':'um','μm':'um',
             'micrometers':'um','micrometres':'um'}
    header=aliases.get(str(raw).strip().lower()) if raw is not None else None
    explicit=aliases.get(declared) if declared is not None else None
    if header and explicit and header!=explicit:
        fail('补充单位与 ENVI 头文件的明确声明矛盾，不能覆盖原声明','PREDICTION_AXIS_MISMATCH')
    unit=header or explicit
    if unit is None:fail('影像缺少明确波长单位，请补充 wavelength_unit','PREDICTION_AXIS_UNKNOWN')
    return unit


def capture(source, store):
    s=source.model_dump(mode='json')
    paths=[]
    if s['kind']=='table':
        if not s['table_id']:fail('请选择规范 CSV', 'PREDICTION_INPUT')
        s['table']=content(store.read(s['table_id'],cache=False))
    elif s['kind']=='csv':
        if not s['path'] or not Path(s['path']).is_absolute() or Path(s['path']).suffix.lower()!='.csv':fail('请选择绝对路径 CSV 文件','PREDICTION_INPUT')
        paths.append(s['path'])
    else:
        if not s['paths']:fail('请选择至少一个 ENVI 头文件','PREDICTION_INPUT')
        if any(not Path(p).is_absolute() for p in s['paths']) or s['regions_path'] and not Path(s['regions_path']).is_absolute():
            fail('影像及区域文件必须使用绝对路径','PREDICTION_INPUT')
        resolved_headers=[]
        for p in s['paths']:
            item=Path(p)
            if item.suffix.lower() in DATA_EXTENSIONS:
                hdr=find_header(item)
                if hdr is None:fail('高光谱数据文件缺少同目录伴随 .hdr 头文件','PREDICTION_INPUT')
                item=hdr
            resolved_headers.append(str(item.resolve()))
        if len(set(p.casefold() for p in resolved_headers))!=len(resolved_headers):fail('影像输入重复','PREDICTION_INPUT')
        s['paths']=resolved_headers
        for p in s['paths']:
            ds=open_envi(p,raw=True)
            if np.dtype(ds.dtype).kind=='c':fail('不支持复数源','PREDICTION_DTYPE')
            paths.extend([ds.header_path,ds.data_path])
        if s['regions_path']:paths.append(s['regions_path'])
    s['files']=[dict(path=str(Path(p).resolve()),sha256=file_sha(p),bytes=Path(p).stat().st_size) for p in dict.fromkeys(paths)]
    return s


@contextmanager
def locked(source,store):
    with ExitStack() as stack:
        for item in source['files']:stack.enter_context(readonly_pin(item['path']))
        def check():
            for item in source['files']:
                if Path(item['path']).stat().st_size!=item['bytes'] or file_sha(item['path'])!=item['sha256']:
                    fail('原预测输入文件已改变；请处理原草稿，不自动改取新文件','PREDICTION_INPUT_CHANGED')
            if source['kind']=='table' and content(store.read(source['table_id'],cache=False))!=source['table']:
                fail('原预测 CSV 内容已改变','PREDICTION_INPUT_CHANGED')
        if source['kind']=='table':
            from spectrumagent.exports.common import safe_path
            for name in store.plan(source['table_id'])['files']:
                stack.enter_context(readonly_pin(safe_path(store.root(),f"spectra/{source['table_id']}/{name}")))
        check();yield;check()


def check_semantics(axis,values,transform,level,descriptor):
    expected=Axis.model_validate(descriptor['raw_axis' if level=='raw' else 'input_axis'])
    same_axis(axis,expected)
    old=descriptor['raw_values' if level=='raw' else 'input_values']
    actual=values.model_dump(mode='json')
    if any(actual[k]!=old[k] for k in ('stage','quantity','unit','scale','offset')):
        fail('数值阶段、物理量或缩放与模型入口不一致','PREDICTION_VALUES_MISMATCH')
    if transform!=descriptor['raw_transform' if level=='raw' else 'input_transform']:
        fail('输入变换历史与模型入口不同，不能重复或省略处理','PREDICTION_TRANSFORM_MISMATCH')


def table_batches(source, parameters, descriptor, store,check):
    if source['kind']=='table':
        data=store.read(source['table_id'],cache=False)
        check_semantics(data.metadata.axis,data.metadata.values,data.metadata.processing.transform_fingerprint,'model_entry',descriptor)
        rows=data.metadata.rows
        for start in range(0,len(data.X),512):
            check();stop=min(len(data.X),start+512)
            ids=[{name:getattr(rows,name+'s')[i] for name in IDENTITIES} for i in range(start,stop)]
            yield data.X[start:stop],ids,'model_entry',None
        return
    mapping=Mapping.model_validate(parameters['mapping'])
    check_semantics(mapping.axis,mapping.values,mapping.transform_fingerprint,mapping.input_level,descriptor)
    if len(mapping.feature_columns)!=mapping.axis.feature_count or len(set(mapping.feature_columns))!=len(mapping.feature_columns):
        fail('特征列映射数量或唯一性不符','PREDICTION_COLUMNS')
    with Path(source['path']).open(encoding=mapping.encoding,newline='') as stream:
        reader=csv.DictReader(stream)
        if (reader.fieldnames is None or len(set(reader.fieldnames))!=len(reader.fieldnames)
                or any(k not in reader.fieldnames for k in mapping.feature_columns)):
            fail('CSV 缺少映射特征列或表头重复','PREDICTION_COLUMNS')
        X=[];ids=[];n=0
        for row in reader:
            if None in row or any(v is None for v in row.values()):fail('CSV 行列数不一致','PREDICTION_COLUMNS')
            try:
                tokens=[row[k] for k in mapping.feature_columns]
                values=[float(token) for token in tokens]
            except ValueError:fail('预测特征必须是有限数值；不自动填补','PREDICTION_NONFINITE')
            for token,value in zip(tokens,values):
                integer=token.strip().lstrip('+-')
                if integer.isascii() and integer.isdigit() and np.isfinite(value) and int(value)!=int(token):
                    fail('CSV 整数不能精确保留为模型 float64，不能静默截断','PREDICTION_PRECISION')
            X.append(values);ids.append({k:row.get(k) or None for k in IDENTITIES});n+=1
            if len(X)==512:
                check();yield np.asarray(X,dtype=np.float64),ids,mapping.input_level,None;X=[];ids=[]
        if X:check();yield np.asarray(X,dtype=np.float64),ids,mapping.input_level,None
        if not n:fail('没有可预测观测','PREDICTION_EMPTY')


def tiles(shape,bands,itemsize):
    h,w=shape;cols=max(1,min(w,BLOCK_BYTES//max(1,bands*itemsize)))
    for r in range(h):
        for c in range(0,w,cols):yield r,c,min(w,c+cols)


def region_document(source,path,shape):
    if not source['regions_path']:fail('此模型需要无标签区域几何文件，不能改为像元推理','PREDICTION_REGIONS_REQUIRED')
    raw=json_value(bounded(source['regions_path']))
    if set(raw)!={'protocol','images'} or raw['protocol']!='prediction-regions/1':fail('区域文件协议不符','PREDICTION_REGIONS')
    matches=[s for s in raw['images'] if str(Path(s['header_path']).resolve()).casefold()==str(Path(path).resolve()).casefold()]
    if len(matches)!=1 or matches[0]['shape']!=list(shape):fail('区域文件缺少此影像或形状不符','PREDICTION_REGIONS')
    doc=matches[0]
    if set(doc)!={'header_path','shape','regions'}:fail('区域来源字段无效','PREDICTION_REGIONS')
    seen=set()
    for region in doc['regions']:
        if set(region)!={'region_id','op','geometry'} or region['op'] not in ('add','erase','uncertain'):
            fail('区域只需身份、操作及几何，不接受类别或样品声明','PREDICTION_REGIONS')
        if not isinstance(region['region_id'],str) or not region['region_id'] or region['region_id'] in seen:fail('区域身份重复或为空','PREDICTION_REGIONS')
        seen.add(region['region_id']);g=region['geometry']
        if g.get('type')=='polygon':
            if set(g)!={'type','points'} or len(g['points'])<3 or not np.isfinite(np.asarray(g['points'],dtype=float)).all():fail('多边形无效','PREDICTION_REGIONS')
        elif g.get('type')=='rle':
            if set(g)!={'type','rows'}:fail('RLE 字段无效','PREDICTION_REGIONS')
            for r,c,n in g['rows']:
                if any(type(v)is not int for v in (r,c,n)) or r<0 or c<0 or n<=0 or r>=shape[0] or c+n>shape[1]:fail('RLE 越界','PREDICTION_REGIONS')
        else:fail('未知区域几何','PREDICTION_REGIONS')
    return doc


def owner_map(document,shape,temporary):
    from spectrumagent.annotation.raster import polygon_mask
    owner=np.memmap(temporary,mode='w+',dtype=np.int32,shape=shape);owner[:]=-1;index=[]
    for region in document['regions']:
        value=-1
        if region['op']=='add':
            if len(index)>=np.iinfo(np.int32).max:fail('区域索引超过 int32 表示范围','PREDICTION_REGIONS')
            index.append(region['region_id']);value=len(index)-1
        g=region['geometry']
        if g['type']=='rle':
            for r,c,n in g['rows']:owner[r,c:c+n]=value
        else:
            # Tiles also bound polygon scratch memory; centres retain image coordinates.
            for r,c,stop in tiles(shape,1,64):
                points=[[a-r,b-c] for a,b in g['points']]
                mask=polygon_mask((1,stop-c),points)[0];view=owner[r,c:stop];view[mask]=value
    return owner,index


def image_batches(source,parameters,descriptor,temporary,check,image_state):
    if not descriptor['capabilities']['envi']:fail(descriptor['capabilities']['envi_reason'],'PREDICTION_ENVI_UNAVAILABLE')
    from spectrumagent.contracts.schema_v3 import Extraction
    from pydantic import TypeAdapter
    extraction=TypeAdapter(Extraction).validate_python(descriptor['extraction']);method=extraction.method
    for image,path in enumerate(source['paths']):
        check();ds=open_envi(path,raw=True);h,w,b=ds.shape
        unit=wavelength_unit(ds,parameters.get('wavelength_unit'))
        axis=Axis(axis_kind='wavelength',feature_count=b,wavelengths=ds.wavelengths,wavelength_unit=unit,names=None,units=None,
                  fingerprint_policy='definition_only',implementation=None,axis_sha256=None)
        same_axis(axis,Axis.model_validate(descriptor['raw_axis']))
        if np.dtype(ds.dtype).name!=descriptor['source_dtype']:fail('新影像原始 dtype 与训练读取证据不符','PREDICTION_DTYPE')
        source_id='input-'+str(image);state=dict(index=image,source_id=source_id,path=str(Path(path).resolve()),shape=[h,w],
            read_mode='raw',scale_factor_applied=False,method=method,foreground='none',geometry=None,owner=None,region_index=[])
        image_state.append(state)
        if method in ('specified_pixels','stride'):
            step=extraction.params.step if method=='stride' else 1
            for r,c,stop in tiles((h,w),b,np.dtype(ds.dtype).itemsize):
                check()
                if r%step:continue
                cols=np.arange(c,stop);cols=cols[cols%step==0]
                if not len(cols):continue
                X=ds.read_region(r,r+1,c,stop)[0][cols-c]
                ids=[dict(row_id=None,source_id=source_id,region_id=None,sample_id=None,batch_id=None,group_id=None,row=r,col=int(col)) for col in cols]
                yield X,ids,'raw',image
            continue
        document=region_document(source,path,(h,w));state['geometry']=document
        owner,index=owner_map(document,(h,w),temporary/f'owner-{image}.bin');state['owner']=owner;state['region_index']=index
        emitted=False
        for j,region_id in enumerate(index):
            check();count=0;sr=0;sc=0
            # Erosion is against the final region support, outside image invalid.
            support=owner
            if method=='eroded_mean':
                from scipy.ndimage import minimum_filter
                radius=extraction.params.radius
                support=np.memmap(temporary/f'eroded-{image}-{j}.bin',mode='w+',dtype=np.int32,shape=(h,w));support[:]=-1
                for r,c,stop in tiles((h,w),1,16):
                    a,z=max(0,r-radius),min(h,r+radius+1);l,t=max(0,c-radius),min(w,stop+radius)
                    mask=np.asarray(owner[a:z,l:t]==j,dtype=np.uint8)
                    valid=minimum_filter(mask,size=2*radius+1,mode='constant',cval=0)[r-a,c-l:stop-l]>0
                    support[r,c:stop][valid]=j
            try:
                for r,c,stop in tiles((h,w),b,np.dtype(ds.dtype).itemsize):
                    columns=np.flatnonzero(support[r,c:stop]==j)+c
                    count+=len(columns);sr+=r*len(columns);sc+=sum(map(int,columns))
                if not count:
                    original=method=='eroded_mean' and any(np.any(owner[r,c:stop]==j) for r,c,stop in tiles((h,w),1,16))
                    if original:
                        fail('腐蚀后区域像元不足，不能回退均值','PREDICTION_REGIONS')
                    continue  # completely erased add is retained in region_index
                identity=dict(row_id=None,source_id=source_id,region_id=region_id,sample_id=None,batch_id=None,group_id=None,row=None,col=None)
                if method=='region_center':
                    best=None
                    for r,c,stop in tiles((h,w),1,16):
                        for col in np.flatnonzero(support[r,c:stop]==j)+c:
                            candidate=((r*count-sr)**2+(int(col)*count-sc)**2,r,int(col))
                            if best is None or candidate<best:best=candidate
                    _,r,c=best;X=ds.read_region(r,r+1,c,c+1).reshape(1,b);identity.update(row=r,col=c)
                else:
                    retained=0;acc=np.zeros(b,dtype=np.float64)
                    with median_workspace((count,b),ds.dtype,memory_bytes=64*1024*1024 if method=='region_median' else 0,temporary_root=temporary) if method=='region_median' else _no_workspace() as matrix:
                        for r,c,stop in tiles((h,w),b,np.dtype(ds.dtype).itemsize):
                            check();columns=np.flatnonzero(support[r,c:stop]==j)
                            if not len(columns):continue
                            chunk=ds.read_region(r,r+1,c,stop)[0][columns]
                            for value in chunk:
                                if method=='eroded_mean' and extraction.params.quality_filter.mode=='enabled':
                                    keep=True
                                    for rule in extraction.params.quality_filter.rules:
                                        if rule.kind=='finite_spectrum':keep=keep and bool(np.isfinite(value).all())
                                        else:
                                            if rule.band_index>=b:fail('质量过滤波段越界','PREDICTION_REGIONS')
                                            v=value[rule.band_index];keep=keep and not np.isnan(v) and (rule.minimum is None or v>=rule.minimum) and (rule.maximum is None or v<=rule.maximum)
                                    if not keep:continue
                                if matrix is not None:matrix[retained]=value
                                else:np.add(acc,value,out=acc,casting='unsafe')
                                retained+=1
                        if not retained or method=='eroded_mean' and retained<extraction.params.minimum_retained_pixels:
                            fail('区域参与像元不足，不能回退其他统计方法','PREDICTION_REGIONS')
                        X=np.asarray([[v for band in range(b) for v in exact_median(matrix[:retained,band:band+1])]]) if matrix is not None else (acc/retained).reshape(1,b)
                    identity['participating_pixels']=retained
                emitted=True
                yield X,[identity],'raw',image
            finally:
                if support is not owner:support._mmap.close()
        if not emitted:fail('所选影像没有有效区域观测，不能静默跳过该影像','PREDICTION_EMPTY')


@contextmanager
def _no_workspace():yield None
