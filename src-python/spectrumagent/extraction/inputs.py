"""Frozen saved versions, raw readers and write exclusion."""
from contextlib import contextmanager,ExitStack
from pathlib import Path
import os
from zipfile import BadZipFile

from spectrumagent.exports import snapshots
from spectrumagent.exports.common import safe_path,source_dtype,digest
from spectrumagent.csv_store.store import safe_npz
from spectrumagent.csv_store.progress import inputs
from .kernel import Raster,fail


@contextmanager
def readonly_pin(path):
    # Windows mandatory share mode excludes writes, truncation and replacement
    # while allowing the existing raw memmap and evidence reader to read.
    if os.name!='nt':fail('本版实际输入锁仅支持Windows；不能在无强制写排除的平台声称一致快照','EXTRACTION_LOCK_UNAVAILABLE')
    import ctypes
    from ctypes import wintypes
    api=ctypes.WinDLL('kernel32',use_last_error=True)
    api.CreateFileW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,ctypes.c_void_p,wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
    api.CreateFileW.restype=wintypes.HANDLE
    api.CloseHandle.argtypes=[wintypes.HANDLE];api.CloseHandle.restype=wintypes.BOOL
    handle=api.CreateFileW(str(Path(path).resolve()),0x80000000,1,None,3,0x10000000,None)
    if handle==ctypes.c_void_p(-1).value:
        fail('原文件不可读或正被写入，请在原输入稳定后重核验','EXTRACTION_INPUT_BUSY')
    try:yield
    finally:api.CloseHandle(handle)


@contextmanager
def frozen(sessions,selections,expected=None,*,commit_checks=None):
    """Lock fixed versions, never current/latest. No spectral matrix materialization."""
    rasters=[];binding=[]
    with sessions._lock,snapshots.publication_lock(),ExitStack() as stack:
        for item in inputs(selections,'张'):
            cube=item['cube_id'];version=item['annotation_version_id']
            from spectrumagent.experiments.managed import guard_images
            guard_images(sessions.paths, cube=cube)
            stored,_=sessions.registry.get(cube);source_dtype(stored)
            paths={'source/header':str(stored.header_path),'source/data':str(stored.data_path)}
            for p in paths.values():
                path=Path(p)
                if not path.is_file():fail('固定源文件不可用','EXTRACTION_SOURCE_CHANGED')
                stack.enter_context(readonly_pin(path))
            from backend.database import connect_database
            with connect_database(sessions.database) as db:
                if db.execute('SELECT 1 FROM annotation_review_open WHERE cube_id=?',(cube,)).fetchone():
                    fail('标注尚待人工核查，请确认保存后重新采样','ANNOTATION_REQUIRED')
                row=db.execute('SELECT snapshot_ref FROM annotation_version WHERE id=? AND cube_id=?',(version,cube)).fetchone()
            if row is None:fail('指定标注版本不存在；不能自动使用最新版本','VERSION_NOT_FOUND')
            folder=safe_path(sessions.paths.snapshots,row[0])
            for name in snapshots.PARTS:
                p=safe_path(folder,name)
                if not p.is_file():fail('保存快照不可用','EXTRACTION_SNAPSHOT_INVALID')
                stack.enter_context(readonly_pin(p))
                paths['annotation/'+name]=str(p)
            # Verify real NPY payload and the trusted image layout before loading.
            try:
                arrays=safe_npz(Path(paths['annotation/label_map.npz']),{'label_map'},
                                layouts={'label_map':(tuple(stored.shape[:2]),'int32')})
                label=arrays['label_map']
            except (ValueError,KeyError,OSError,BadZipFile):
                fail('保存标签图布局或完整性无效','EXTRACTION_SNAPSHOT_INVALID')
            snap=snapshots.capture(sessions,cube,version,label_map=label)
            if snap.snapshot_ref!=row[0]:fail('捕获期间指定标注被替换','EXTRACTION_SOURCE_CHANGED')
            dataset,_=sessions.registry.readable(cube,raw=True)
            parts={k:digest(p, pin=readonly_pin) if k=='source/data' else digest(p) for k,p in paths.items()}
            if any(parts[k]!=h for k,h in snap.parts.items()):fail('标注捕获内容不一致','EXTRACTION_SOURCE_CHANGED')
            binding.append(dict(cube_id=cube,annotation_version_id=version,snapshot_ref=snap.snapshot_ref,parts=parts))
            rasters.append(Raster(cube,dataset,snap,parts,paths))
        if expected is not None and binding!=expected:fail('指定源或保存标注实际内容已变化','EXTRACTION_SOURCE_CHANGED')
        def verify():
            for raster in rasters:
                snapshots.check(sessions, raster.snapshot)
            if any(digest(p) != s.parts[k] for s in rasters for k,p in s.paths.items()):
                fail('读取到发布期间输入变化','EXTRACTION_SOURCE_CHANGED')

        # A reservation publisher must validate inside its transaction, while
        # pins are still held. Never rehash a reserved image after publication.
        if commit_checks is not None:
            commit_checks.append(verify)
        yield rasters,binding
        if commit_checks is None:
            verify()


@contextmanager
def external_frozen(pairs, expected=None):
    from types import SimpleNamespace
    import json
    from spectrumagent.experiments.inputs import roi_maps
    from spectrumagent.experiments.pairing import open_envi

    rasters=[]; fixed=[]
    with ExitStack() as stack:
        for pair in inputs(pairs,'对'):
            paths={'source/header':pair['hdr'],'source/data':pair['img'],'annotation/annotation.json':pair['annotation']}
            for path in paths.values():stack.enter_context(readonly_pin(path))
            parts={k:digest(p, pin=readonly_pin) if k=='source/data' else digest(p) for k,p in paths.items()}
            if parts['source/header']!=pair['hdr_sha256'] or parts['annotation/annotation.json']!=pair['annotation_sha256']:
                fail('外部配对已变化，请重新核验','EXTRACTION_SOURCE_CHANGED')
            ds=open_envi(Path(pair['hdr']),Path(pair['img']),raw=True)
            labels=pair['labels']
            regions,classes=roi_maps(Path(pair['annotation']),ds.shape[:2],dict(enumerate(labels,1)),pair['hdr_sha256'])
            shapes=json.loads(Path(pair['annotation']).read_text('utf-8-sig'))['shapes']
            entries=[dict(region_id=str(i),op='add',class_index=labels.index(shape['label']))
                     for i,shape in enumerate(shapes,1)]
            snap=SimpleNamespace(version_id=pair['annotation_sha256'],label_map=classes-1,
                document=dict(classes=[dict(code=name,name=name) for name in labels],regions=entries))
            sid=pair['source_id']
            fixed.append(dict(cube_id=sid,annotation_version_id=snap.version_id,parts=parts))
            rasters.append(Raster(sid,ds,snap,parts,paths,(regions-1,entries)))
        if expected is not None and fixed!=expected:fail('外部原图或标注内容已变化，请重新审阅','EXTRACTION_SOURCE_CHANGED')
        yield rasters,fixed


@contextmanager
def inputs_for(sessions, binding, store, project, *, index=None):
    """Check the entire request before opening a subset, then bind measured hashes."""
    from .scope import check
    check(store, project, binding)
    def subset(items):
        return items if index is None or items is None else [items[index]]
    fixed = subset(binding.get('fixed'))
    pairs = binding.get('external')
    selected = binding.get('selected') or binding.get('selections')
    source = (external_frozen(subset(pairs), fixed) if pairs else frozen(sessions, subset(selected), fixed))
    with source as (rasters, measured):
        actual = binding if index is not None else dict(binding, fixed=measured)
        check(store, project, actual)
        yield rasters, measured
        check(store, project, actual)
