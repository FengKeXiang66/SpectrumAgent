"""Causal Windows creation schedule plus resolved-path security boundaries."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from test_export_v2 import image, read_result
from test_experiments import workspace
from test_operator_actions import actions, accepted
from fixtures.export_path_probe import PathTrace
from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.api.project_paths import set_project_paths
from spectrumagent.annotation.export import export_annotation
from spectrumagent.data import DataError
from spectrumagent.exports.common import _containment_path, safe_path


def concurrent_exports(app, cube, monkeypatch, diagnostics):
    trace = PathTrace(app.state.annotation_sessions.paths, create_parent=True)
    assert not trace.parent.exists()
    try:
        with trace.active(monkeypatch):
            with ThreadPoolExecutor(max_workers=2) as pool:
                jobs = [pool.submit(export_annotation,app.state.annotation_sessions,cube,'npz') for _ in range(2)]
                results = [job.result() for job in jobs]
    finally:
        trace.write(diagnostics)
    assert len({result['export_id'] for result in results}) == 2
    for result in results:
        read_result(app,result)
    if os.name == 'nt':
        held = next(e for e in trace.events if e['event']=='hold_initial_path_error')
        path,thread = held['path'],held['tid']
        errors = [e['winerror'] for e in trace.events if e['event']=='native_error' and e['path']==path and e['tid']==thread]
        assert errors[0]==3 and 2 in errors[1:]
        resolved = next(e for e in trace.events if e['event']=='resolve' and e['raw']==path and e['tid']==thread)
        assert resolved['resolved'].startswith('\\\\?\\')
        assert trace.created.is_set()
    assert not [e for e in trace.events if e['event']=='safe_error']
    return results


def test_parent_creation_schedule(image,monkeypatch,tmp_path):
    app,cube,*_=image
    concurrent_exports(app,cube,monkeypatch,tmp_path/'path-trace.json')


def test_action_workspace_schedule(actions,monkeypatch,tmp_path):
    service,sid,draft,cube,version,app,*_=actions
    _,receipt=accepted(actions)
    service.dispatch(receipt['receipt_id'])
    assert service.query(sid,receipt['receipt_id'])['status']=='succeeded'
    with connect_database(service.database) as db:
        project=projects.current(db)
    set_project_paths(service.paths,project,'',str(tmp_path/'m'))
    assert service.query(sid,receipt['receipt_id'])['status']=='succeeded'
    results=concurrent_exports(app,cube,monkeypatch,tmp_path/'path-trace.json')
    assert all(Path(r['directory']).is_relative_to(service.paths.product_root) for r in results)


@pytest.mark.parametrize('root,target,inside',[
    (r'E:\p\one',r'\\?\E:\p\one\exports\x',True),
    (r'\\?\E:\p\one',r'E:\p\one\exports\x',True),
    (r'E:\p\one',r'\\?\E:\p\other\exports\x',False),
    (r'E:\p\one',r'\\?\F:\p\one\exports\x',False),
    (r'\\server\share\one',r'\\?\UNC\server\share\one\exports\x',True),
    (r'\\?\UNC\server\share\one',r'\\server\share\one\exports\x',True),
    (r'\\server\share\one',r'\\?\UNC\other\share\one\exports\x',False),
    (r'E:\p\one',r'\\.\E:\p\one\exports\x',False),
    (r'E:\p\one',r'\\?\Volume{00000000-0000-0000-0000-000000000000}\p\one',False),
])
def test_resolved_namespace_comparison(root,target,inside):
    assert _containment_path(PureWindowsPath(target)).is_relative_to(_containment_path(PureWindowsPath(root))) is inside
    posix=PurePosixPath('/project/a')
    assert _containment_path(posix) is posix


@pytest.mark.parametrize('prefixed',[False,True])
def test_resolved_link_cannot_cross_project(tmp_path,prefixed):
    root=tmp_path/'p';other=tmp_path/'other';root.mkdir();other.mkdir()
    (other/'data.npz').write_bytes(b'test data')
    link=root/'link'
    if os.name=='nt':
        import _winapi
        _winapi.CreateJunction(str(other),str(link))
    else:
        link.symlink_to(other,target_is_directory=True)
    supplied=Path('\\\\?\\'+str(root)) if prefixed and os.name=='nt' else root
    for relative in ('link/data.npz','link/missing/data.npz','../other/data.npz'):
        with pytest.raises(DataError) as error:
            safe_path(supplied,relative)
        assert error.value.code=='INVALID_EXPORT_REF'


@pytest.mark.parametrize('prefixed',[False,True])
def test_root_namespace_and_in_project_links(tmp_path,prefixed):
    root=tmp_path/'p';inside=root/'inside';inside.mkdir(parents=True)
    link=root/'link'
    if os.name=='nt':
        import _winapi
        _winapi.CreateJunction(str(inside),str(link))
    else:
        link.symlink_to(inside,target_is_directory=True)
    supplied=Path('\\\\?\\'+str(root)) if prefixed and os.name=='nt' else root
    result=safe_path(supplied,'link/data.npz')
    assert result==supplied/'inside'/'data.npz'
    assert str(result).startswith('\\\\?\\') is (prefixed and os.name=='nt')
