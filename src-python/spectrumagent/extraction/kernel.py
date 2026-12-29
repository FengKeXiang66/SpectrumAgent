"""Bounded raw reads and deterministic selection over the final RegionMap."""
from dataclasses import dataclass
from contextlib import contextmanager
import math
from pathlib import Path
import tempfile

import numpy as np
from pydantic import TypeAdapter

from spectrumagent.contracts import schema_v3 as v3
from spectrumagent.contracts.schema_v2 import OperationIdentity
from spectrumagent.data import DataError
from spectrumagent.csv_store.progress import counted
from spectrumagent.exports import region_map
from . import patches
from spectrumagent.annotation.raster import rasterize

METHODS=('specified_pixels','region_center','stride','region_mean','region_median','eroded_mean','patch_mean','region_cluster')
BLOCK_BYTES=8*1024*1024
MEDIAN_MEMORY_BYTES=64*1024*1024  # Spill threshold, never an input-size limit.


def fail(detail,code='EXTRACTION_INVALID'):
    raise DataError(code,detail)


def versions(method):
    return (1, 2) if method=='patch_mean' else (1,)


def identity(method, version=None):
    if method not in METHODS:fail('未知提取方法')
    available=versions(method)
    if version is None:
        version=str(available[-1])
    if version not in {str(v) for v in available}:fail('未知提取算法版本')
    return OperationIdentity(canonical_id='spectral.extract.'+method,adapter='extraction.image',implementation_version=version)


def declaration(method, values, *, version=None):
    """Fill frozen constants, never invent missing scientific parameters."""
    if method in ('patch_mean','region_cluster'):
        schema=v3.PatchParams if method=='patch_mean' else v3.ClusterParams
        defaults=dict(max_per_class=None,max_per_region=None,seed=42,finite_spectrum=False,metric='cosine',representative='mean')
        params=schema.model_validate({k:v for k,v in {**defaults,**values}.items() if k in schema.model_fields})
        return TypeAdapter(v3.Extraction).validate_python(dict(definition_version=1,method=method,params=params,
            row_semantics='region_aggregate',implementation=identity(method, version).model_dump()))
    fixed={
        'specified_pixels':dict(duplicate_policy='reject',invalid_policy='reject'),
        'region_center':dict(distance='squared_euclidean_to_geometric_centroid',tie_break='row_then_col',selection_domain='final_valid_region'),
        'stride':dict(origin_row=0,origin_col=0,grid_scope='original_image'),
        'region_mean':dict(accumulation_dtype='float64',nonfinite_policy='propagate'),
        'region_median':dict(statistic='exact_global_median',even_count='mean_of_middle_two',nonfinite_policy='propagate'),
        'eroded_mean':dict(accumulation_dtype='float64',nonfinite_policy='propagate',structure='square',iterations=1,
            outside_image='invalid',region_policy='separate_final_regions_preserve_holes',insufficient_policy='fail_region_no_fallback'),
    }
    names={'specified_pixels':['coordinates'],'region_center':[],'stride':['step'],'region_mean':[],'region_median':[],
           'eroded_mean':['radius','minimum_retained_pixels','quality_filter']}
    params={**fixed[method],**{k:values[k] for k in names[method]}}
    return TypeAdapter(v3.Extraction).validate_python(dict(definition_version=1,method=method,params=params,
        row_semantics='region_aggregate' if method in ('region_mean','region_median','eroded_mean','patch_mean','region_cluster') else 'pixel',
        implementation=identity(method).model_dump()))


@dataclass
class Raster:
    source_id:str
    dataset:object
    snapshot:object
    parts:dict
    paths:dict
    ownership:tuple|None=None


@dataclass
class Selection:
    raster:Raster
    region_id:str
    class_index:int
    original:int
    pixels:list
    aggregate:bool
    cluster_id:int=0
    zero_removed:int=0


def erode_region(mask, radius):
    from scipy.ndimage import minimum_filter
    return minimum_filter(mask, size=2*radius+1, mode='constant', cval=0) > 0


def check_axes(rasters):
    expected=None
    for source in rasters:
        ds=source.dataset
        key=(np.dtype(ds.dtype).name,ds.wavelengths,ds.shape[2])
        if expected is not None and key!=expected:
            fail('多源 dtype、特征数量和轴必须完全相同，不能隐式对齐或转换')
        expected=key


def selections(rasters, extraction):
    """Select exact final-region support without reading source spectral values."""
    method=extraction.method;params=extraction.params;groups=[];lookup={}
    check_axes(rasters)
    for source in rasters:
        ds=source.dataset;h,w,b=ds.shape
        snap=source.snapshot
        regions=snap.document['regions']
        if source.ownership is not None:
            owner,index=source.ownership
        else:
            actual=rasterize(snap.document,ds.shape)
            if not np.array_equal(actual,snap.label_map):fail('保存JSON与保存标签图不一致','EXTRACTION_SNAPSHOT_INVALID')
            owner,index=region_map.replay(snap.document,source.source_id,ds.shape)
        valid=(snap.label_map>=0)&(owner>=0)
        if method=='patch_mean' and extraction.implementation and extraction.implementation.implementation_version=='2':
            for region in patches.regions(source, owner, index, valid):
                groups.extend(region.tiles(params.patch_size))
            continue
        if method=='specified_pixels':lookup[source.source_id]=(owner,valid,index)
        by_id={r['region_id']:r for r in snap.document['regions'] if r['op']=='add'}
        supports=region_map.supports(owner,len(index),valid)
        for i,(item,coords) in enumerate(zip(index,supports)):
            pixels=coords.tolist()
            if not pixels:continue  # overwritten/erased regions have no final ownership
            region=by_id[item['region_id']]
            if np.any(snap.label_map[tuple(coords.T)]!=region['class_index']):fail('最终区域类别与标签图不一致')
            selected=pixels
            if method=='region_center':
                n=len(pixels);sr=sum(p[0] for p in pixels);sc=sum(p[1] for p in pixels)
                selected=[min(pixels,key=lambda p:((p[0]*n-sr)**2+(p[1]*n-sc)**2,p[0],p[1]))]
            elif method=='stride':selected=[p for p in pixels if p[0]%params.step==0 and p[1]%params.step==0]
            elif method=='eroded_mean':
                if min(h,w)<2*params.radius+1:fail('腐蚀结构元大于来源，不能回退均值','EXTRACTION_INSUFFICIENT')
                if params.quality_filter.mode=='enabled':
                    if any(r.kind=='band_range' and r.band_index>=b for r in params.quality_filter.rules):fail('质量过滤波段越界')
                selected=np.argwhere(erode_region(valid & (owner==i), params.radius)).tolist()
                if len(selected)<params.minimum_retained_pixels:fail('腐蚀后保留像元不足，不能回退均值','EXTRACTION_INSUFFICIENT')
            selection=Selection(source,item['region_id'],region['class_index'],len(pixels),selected,
                extraction.row_semantics=='region_aggregate')
            if method=='patch_mean':
                k=params.patch_size
                mask=valid & (owner==i)
                rr,cc=np.nonzero(mask)
                for row in range(int(rr.min()),int(rr.max())+2-k,k):
                    for col in range(int(cc.min()),int(cc.max())+2-k,k):
                        if mask[row:row+k,col:col+k].all():
                            block=[[r,c] for r in range(row,row+k) for c in range(col,col+k)]
                            groups.append(Selection(source,item['region_id'],region['class_index'],len(pixels),block,True))
            else:
                groups.append(selection)
    if method=='specified_pixels':
        ordered=[]
        regions={(g.raster.source_id,g.region_id):g for g in groups}
        for p in params.coordinates:
            context=lookup.get(p.source_id)
            if context is None:fail('指定坐标来源不在固定输入内','EXTRACTION_PIXEL_INVALID')
            owner,valid,index=context
            if p.row>=valid.shape[0] or p.col>=valid.shape[1] or not valid[p.row,p.col]:
                fail('指定坐标越界或不在最终有效区域，不能替换','EXTRACTION_PIXEL_INVALID')
            found=regions[p.source_id,index[int(owner[p.row,p.col])]['region_id']]
            ordered.append(Selection(found.raster,found.region_id,found.class_index,found.original,[[p.row,p.col]],False))
        groups=ordered
    elif extraction.row_semantics=='pixel':
        groups=[Selection(g.raster,g.region_id,g.class_index,g.original,[p],False) for g in groups for p in g.pixels]
        # Explicit coordinate order is preserved above; other pixel methods use source, row, col.
        order={s.source_id:i for i,s in enumerate(rasters)}
        groups.sort(key=lambda g:(order[g.raster.source_id],*g.pixels[0]))
    if not groups or not any(g.pixels for g in groups):fail('已保存标注或最终采样没有有效输出','EXTRACTION_EMPTY')
    return groups


def blocks(selection, *, block_bytes=BLOCK_BYTES):
    """Bounded raw rectangles or row spans, without scaling or float casts."""
    ds=selection.raster.dataset;pixels=selection.pixels
    width=max(1,block_bytes//(np.dtype(ds.dtype).itemsize*ds.shape[2]))
    if isinstance(selection, patches.Tile) and len(pixels)<=width:
        y,x,k=selection.row,selection.col,selection.size
        array=ds.read_region(y,y+k,x,x+k)
        if array.shape!=(k,k,ds.shape[2]) or array.dtype.name!=np.dtype(ds.dtype).name:
            fail('原始分块布局/dtype变化','EXTRACTION_SOURCE_CHANGED')
        yield pixels,array.reshape(-1,ds.shape[2])
        return
    start=0
    while start<len(pixels):
        row,col=pixels[start];stop=start+1
        while stop<len(pixels) and stop-start<width and pixels[stop]==[row,col+stop-start]:stop+=1
        array=ds.read_region(row,row+1,col,col+stop-start)[0]
        if array.shape!=(stop-start,ds.shape[2]) or array.dtype.name!=np.dtype(ds.dtype).name:fail('原始分块布局/dtype变化','EXTRACTION_SOURCE_CHANGED')
        yield pixels[start:stop],array
        start=stop


def exact_median(array):
    array.sort(axis=0);n=len(array);result=[]
    for band in range(array.shape[1]):
        column=array[:,band]
        if column.dtype.kind=='f' and np.isnan(column).any():result.append(math.nan);continue
        if n%2:result.append(float(column[n//2]));continue
        a,b=column[n//2-1].item(),column[n//2].item()
        if column.dtype.kind in 'iu':value=(a+b)/2  # Python integers, no premature float cast
        elif not math.isfinite(a) or not math.isfinite(b):
            with np.errstate(invalid='ignore'):value=float(np.add(a,b)/2)
        elif (a>=0)==(b>=0):value=a+(b-a)/2
        else:value=a/2+b/2
        result.append(value)
    return result


@contextmanager
def median_workspace(shape,dtype,*,memory_bytes,temporary_root):
    """Large exact medians use disk-backed columns, without approximation."""
    dtype=np.dtype(dtype)
    if math.prod(shape)*dtype.itemsize<=memory_bytes:
        yield np.empty(shape,dtype=dtype)
        return
    from spectrumagent.storage import guard as storage
    if temporary_root is not None:
        storage.mkdir(temporary_root,parents=True,exist_ok=True)
        directory=storage.temporary_directory(prefix='median-',dir=temporary_root)
    else:
        directory=tempfile.TemporaryDirectory(prefix='spectrum-median-')
    with directory as folder:
        path=Path(folder)/'spectra.dat'
        if temporary_root is not None:path=storage.resolve_write(path,kind='EXTRACTION_TEMPORARY')
        matrix=np.memmap(path,mode='w+',dtype=dtype,shape=shape,order='F')
        try:yield matrix
        finally:
            matrix._mmap.close()


def sampled_groups(groups, extraction, block_bytes=BLOCK_BYTES, *, allow_empty=False):
    from collections import defaultdict
    from dataclasses import replace
    p=extraction.params
    if extraction.method=='patch_mean':
        rng=np.random.default_rng(p.seed)
        if p.finite_spectrum:
            groups=[g for g in groups if all(np.isfinite(a).all() for _,a in blocks(g,block_bytes=block_bytes))]
        if not groups and not allow_empty:fail('质量过滤后没有完整有效块','EXTRACTION_EMPTY')
        for cap,key in ((p.max_per_region,lambda g:(g.raster.source_id,g.region_id)),
                        (p.max_per_class,lambda g:g.raster.snapshot.document['classes'][g.class_index]['code'])):
            if cap is None:continue
            indices=defaultdict(list)
            for i,g in enumerate(groups):indices[key(g)].append(i)
            kept=set()
            for ids in indices.values():
                kept.update(rng.choice(ids,cap,replace=False) if len(ids)>cap else ids)
            groups=[g for i,g in enumerate(groups) if i in kept]
        return groups
    if extraction.method!='region_cluster':return groups
    from sklearn.cluster import KMeans
    from threadpoolctl import threadpool_limits
    result=[]
    for g in counted(groups,'区域聚类','个区域'):
        values=np.concatenate([a for _,a in blocks(g,block_bytes=block_bytes)]).astype(np.float64)
        keep=np.isfinite(values).all(axis=1)
        if not p.finite_spectrum and not keep.all():fail('区域 '+g.region_id+' 存在非有限光谱，请启用有限值筛选')
        zeros=0
        if p.metric=='cosine':
            norm=np.linalg.norm(values,axis=1)
            zeros=int(np.sum(keep & (norm==0)))
            keep &= norm>0
            features=values[keep]/norm[keep,None]
        else:
            features=values[keep]
        if len(features)<p.n_clusters:
            fail(f'区域 {g.region_id} 有效像元 {len(features)} 个（剔除零范数 {zeros} 个），不足 {p.n_clusters} 簇','EXTRACTION_INSUFFICIENT')
        with threadpool_limits(limits=1):
            labels=KMeans(n_clusters=p.n_clusters,random_state=p.seed,n_init=10).fit_predict(features)
        points=np.asarray(g.pixels)[keep]
        for i in range(p.n_clusters):
            pixels=points[labels==i].tolist()
            if not pixels:fail(f'区域 {g.region_id} 有效像元 {len(points)} 个，不同光谱不足 {p.n_clusters} 簇')
            result.append(replace(g,pixels=pixels,cluster_id=i+1,zero_removed=zeros))
    return result


def add_spectrum(acc, value):
    with np.errstate(invalid='ignore',over='ignore'):
        np.add(acc,value,out=acc,casting='unsafe')


def compute(groups, extraction, *, expanded=None,block_bytes=BLOCK_BYTES,median_memory_bytes=MEDIAN_MEMORY_BYTES,temporary_root=None):
    groups=sampled_groups(groups,extraction,block_bytes)
    if expanded is not None:expanded.extend(groups)
    X=[];supports=[]
    for group in counted(groups,'计算光谱','条'):
        selected=[];n=0;acc=np.zeros(group.raster.dataset.shape[2],dtype=np.float64);matrix=[]
        if extraction.method=='region_median' or (extraction.method=='region_cluster' and extraction.params.representative=='median'):
            with median_workspace((len(group.pixels),len(acc)),group.raster.dataset.dtype,
                                  memory_bytes=median_memory_bytes,temporary_root=temporary_root) as values:
                offset=0
                for points,chunk in blocks(group,block_bytes=block_bytes):
                    values[offset:offset+len(points)]=chunk;offset+=len(points)
                # One contiguous band at a time also bounds sorting scratch memory.
                row=[]
                for band in range(values.shape[1]):row.extend(exact_median(values[:,band:band+1]))
            X.append(row);supports.append(group.pixels)
            continue
        for pixels,values in blocks(group,block_bytes=block_bytes):
            if isinstance(group, patches.Tile):
                selected.extend(pixels)
                n+=len(pixels)
                # Accumulate in row-major order even across bounded read chunks.
                with np.errstate(invalid='ignore',over='ignore'):
                    for value in values:
                        np.add(acc,value,out=acc,casting='unsafe')
                continue
            for point,value in zip(pixels,values):
                if extraction.method=='eroded_mean' and extraction.params.quality_filter.mode=='enabled':
                    keep=True
                    for rule in extraction.params.quality_filter.rules:
                        if rule.kind=='finite_spectrum':keep=keep and bool(np.isfinite(value).all())
                        else:
                            v=value[rule.band_index].item()
                            keep=keep and not (isinstance(v,float) and math.isnan(v)) and (rule.minimum is None or v>=rule.minimum) and (rule.maximum is None or v<=rule.maximum)
                    if not keep:continue
                selected.append(point);n+=1
                if not group.aggregate:matrix.append(value.tolist())
                else:
                    add_spectrum(acc, value)
        if extraction.method=='eroded_mean' and n<extraction.params.minimum_retained_pixels:
            fail('实际质量过滤后像元不足，不能回退均值','EXTRACTION_INSUFFICIENT')
        if not n:fail('没有有效参与像元','EXTRACTION_EMPTY')
        if not group.aggregate:row=matrix[0]
        else:row=(acc/n).tolist()
        X.append(row);supports.append(selected)
    return X,supports
