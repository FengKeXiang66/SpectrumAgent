"""Frozen saved versions, raw readers, bounded snapshots and write exclusion."""
from contextlib import contextmanager,ExitStack
from pathlib import Path
import os
from zipfile import BadZipFile

from spectrumagent.exports import snapshots
from spectrumagent.exports.common import safe_path,source_dtype,digest
from spectrumagent.csv_store.store import MAX_SOURCE_BYTES,MAX_ARRAY_BYTES,bounded,safe_npz
from .kernel import Raster,MAX_PIXELS,fail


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
def frozen(sessions,selections,expected=None):
    """Lock fixed versions, never current/latest. No spectral matrix materialization."""
    total=0;rasters=[];binding=[];pixels=0
    with sessions._lock,snapshots.publication_lock(),ExitStack() as stack:
        for item in selections:
            cube=item['cube_id'];version=item['annotation_version_id']
            stored,_=sessions.registry.get(cube);source_dtype(stored)
            pixels+=stored.shape[0]*stored.shape[1]
            if pixels>MAX_PIXELS:fail('全部来源总区域图超过100万像元','EXTRACTION_RESOURCE_LIMIT')
            paths={'source/header':str(stored.header_path),'source/data':str(stored.data_path)}
            for p in paths.values():
                path=Path(p)
                if not path.is_file():fail('固定源文件不可用','EXTRACTION_SOURCE_CHANGED')
                stack.enter_context(readonly_pin(path))
                total+=path.stat().st_size
                if total>MAX_SOURCE_BYTES:fail('实际来源总量超过2GiB','EXTRACTION_RESOURCE_LIMIT')
            # Capture bounds before the existing all-parts snapshot reader.
            from backend.database import connect_database
            with connect_database(sessions.database) as db:
                row=db.execute('SELECT snapshot_ref FROM annotation_version WHERE id=? AND cube_id=?',(version,cube)).fetchone()
            if row is None:fail('指定标注版本不存在；不能自动使用最新版本','VERSION_NOT_FOUND')
            folder=safe_path(sessions.paths.snapshots,row[0])
            for name in snapshots.PARTS:
                p=safe_path(folder,name)
                maximum=(1 if name.endswith('.json') else 32)*1024*1024
                if not p.is_file() or p.stat().st_size>maximum:fail('保存快照不可用或超过JSON 1MiB/NPZ 32MiB部件上限','EXTRACTION_RESOURCE_LIMIT')
                stack.enter_context(readonly_pin(p))
                if p.stat().st_size>maximum:fail('取得输入锁前快照增长超过部件上限','EXTRACTION_RESOURCE_LIMIT')
                total+=p.stat().st_size
                paths['annotation/'+name]=str(p)
            # annotation is also independently verified as the annotation evidence.
            total+=Path(paths['annotation/annotation.json']).stat().st_size
            if total>MAX_SOURCE_BYTES:fail('来源与标注核验总量超过2GiB','EXTRACTION_RESOURCE_LIMIT')
            # Bound compressed layout and NPY allocation before legacy capture
            # opens the archive. A small compressed file can otherwise inflate.
            try:
                arrays=safe_npz(bounded(Path(paths['annotation/label_map.npz']),MAX_ARRAY_BYTES),{'label_map'})
                label=arrays['label_map']
                if label.shape!=tuple(stored.shape[:2]) or label.dtype.name!='int32':raise ValueError('label layout')
            except (ValueError,KeyError,OSError,BadZipFile):
                fail('保存标签图布局或解压资源无效','EXTRACTION_SNAPSHOT_INVALID')
            del arrays,label
            snap=snapshots.capture(sessions,cube,version)
            if snap.snapshot_ref!=row[0]:fail('捕获期间指定标注被替换','EXTRACTION_SOURCE_CHANGED')
            dataset,_=sessions.registry.readable(cube,raw=True)
            parts={k:digest(p) for k,p in paths.items()}
            if any(parts[k]!=h for k,h in snap.parts.items()):fail('标注捕获内容不一致','EXTRACTION_SOURCE_CHANGED')
            binding.append(dict(cube_id=cube,annotation_version_id=version,snapshot_ref=snap.snapshot_ref,parts=parts))
            rasters.append(Raster(cube,dataset,snap,parts,paths))
        if expected is not None and binding!=expected:fail('指定源或保存标注实际内容已变化','EXTRACTION_SOURCE_CHANGED')
        yield rasters,binding
        # Held through computation/publication. Same-process ABA generation and
        # DB version-reference checks complement mandatory file share locks.
        for raster in rasters:snapshots.check(sessions,raster.snapshot)
        if any(digest(p)!=s.parts[k] for s in rasters for k,p in s.paths.items()):
            fail('读取到发布期间输入变化','EXTRACTION_SOURCE_CHANGED')
