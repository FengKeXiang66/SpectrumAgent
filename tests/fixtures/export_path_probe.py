"""Test-only tracing/scheduling of real Windows calls; never fabricate paths/errors."""
from contextlib import contextmanager
import json
import os
from pathlib import Path, PurePosixPath
from threading import Event, Lock, current_thread, get_ident
from time import time_ns
from uuid import UUID

import pytest


class PathTrace:
    def __init__(self, paths, *, create_parent=False):
        from spectrumagent import projects
        from spectrumagent.storage import guard
        self.root = paths.product_root
        self.parent = self.root / 'exports' / 'instances'
        self.workspace = str(paths.root)
        self.context = dict(initial_project_context=projects._identity.get(),
            project_outputs={k:str(v) for k,v in guard.for_database(paths.database).project_outputs.items()})
        self.create_parent = create_parent
        self.events = []
        self.lock = Lock()
        self.blocked = Event()
        self.created = Event()
        self.chosen = None
        self.resolutions = {}

    def relevant(self, path):
        value = str(path)
        if value.startswith('\\\\?\\'):
            value = value[4:]
        return value.casefold() == str(self.root).casefold() or value.casefold().startswith(str(self.root / 'exports').casefold())

    def record(self, event, **data):
        from spectrumagent import projects
        row = dict(event=event, time_ns=time_ns(), pid=os.getpid(), tid=get_ident(),
            thread=current_thread().name, cwd=os.getcwd(), workspace=self.workspace,
            project_context=projects._identity.get(), **data)
        with self.lock:
            self.events.append(row)

    @staticmethod
    def state(path):
        path = Path(path)
        return dict(path=str(path), exists=path.exists(), is_dir=path.is_dir(),
                    is_symlink=path.is_symlink(), is_junction=path.is_junction())

    @contextmanager
    def active(self, monkeypatch):
        import ntpath
        from spectrumagent.exports import common
        from spectrumagent.storage import guard
        resolve, safe, mkdir = Path.resolve, common.safe_path, guard.mkdir
        native = getattr(ntpath, '_getfinalpathname', None)
        self.record('context', raw_project_root=str(self.root), root_state=self.state(self.root),
                    parent_state=self.state(self.parent), **self.context)

        def traced_resolve(path, *args, **kwargs):
            relevant = self.relevant(path)
            before = self.state(path) if relevant else None
            result = resolve(path, *args, **kwargs)
            if relevant:
                with self.lock:
                    self.resolutions[(get_ident(),str(path))] = str(result)
                self.record('resolve', raw=str(path), resolved=str(result), before=before, after=self.state(result))
            return result

        def traced_safe(root, relative):
            raw_target = Path(root).joinpath(*PurePosixPath(relative).parts)
            relevant = self.relevant(root)
            if relevant:
                self.record('safe_enter', raw_root=str(root), relative=relative, raw_target=str(raw_target),
                            root_state=self.state(root), target_state=self.state(raw_target))
            try:
                result = safe(root, relative)
            except Exception as error:
                if relevant:
                    with self.lock:
                        resolved_root=self.resolutions.get((get_ident(),str(root)))
                        resolved_target=self.resolutions.get((get_ident(),str(raw_target)))
                    self.record('safe_error', raw_root=str(root), raw_target=str(raw_target),
                        resolved_root=resolved_root, resolved_target=resolved_target,
                        code=getattr(error,'code',type(error).__name__), parent_state=self.state(raw_target.parent))
                raise
            if relevant:
                self.record('safe_return', target=str(result))
            return result

        def traced_native(path):
            relevant = self.relevant(path)
            try:
                result = native(path)
            except OSError as error:
                if relevant:
                    self.record('native_error', path=str(path), winerror=error.winerror,
                                parent_state=self.state(Path(path).parent))
                # Hold only the first full UUID target's real ERROR_PATH_NOT_FOUND.
                # Its sibling export creates the actual parent through normal staging.
                full_target = False
                if relevant and Path(path).parent == self.parent:
                    try:
                        UUID(Path(path).name)
                        full_target = True
                    except ValueError:
                        pass
                chosen = False
                if self.create_parent and full_target and error.winerror == 3:
                    with self.lock:
                        if self.chosen is None:
                            self.chosen = get_ident()
                            chosen = True
                if chosen:
                    self.record('hold_initial_path_error', path=str(path), winerror=error.winerror)
                    self.blocked.set()
                    if not self.created.wait(15):
                        raise AssertionError('Sibling export did not create the shared parent')
                    self.record('resume_initial_path_error', path=str(path), parent_state=self.state(self.parent))
                raise
            if relevant:
                self.record('native_return', path=str(path), resolved=result)
            return result

        def traced_mkdir(path, *args, **kwargs):
            result = mkdir(path, *args, **kwargs)
            if self.relevant(path):
                self.record('mkdir', path=str(path), state=self.state(path))
            if Path(path) == self.parent and self.blocked.is_set():
                self.created.set()
            return result

        with monkeypatch.context() as patch:
            patch.setattr(Path, 'resolve', traced_resolve)
            patch.setattr(common, 'safe_path', traced_safe)
            patch.setattr(guard, 'mkdir', traced_mkdir)
            if native is not None:
                patch.setattr(ntpath, '_getfinalpathname', traced_native)
            yield self

    def write(self, target):
        Path(target).write_text(json.dumps(dict(root=str(self.root),workspace=self.workspace,
            controlled=self.create_parent,context=self.context,events=self.events),ensure_ascii=False,indent=2),encoding='utf-8')


@pytest.fixture(autouse=True)
def trace_concurrent_export(request, monkeypatch):
    target = os.environ.get('SA_EXPORT_PATH_TRACE')
    if not target or request.node.name != 'test_concurrent_annotation_exports_publish_independent_instances':
        yield
        return
    app, *_ = request.getfixturevalue('image')
    trace = PathTrace(app.state.annotation_sessions.paths,
                      create_parent=os.environ.get('SA_EXPORT_PATH_SCHEDULE')=='create-parent')
    if os.environ.get('SA_EXPORT_PATH_SCHEDULE')=='precreated':
        from spectrumagent.storage import guard
        guard.mkdir(trace.parent,parents=True,exist_ok=True)
    try:
        with trace.active(monkeypatch):
            yield
    finally:
        trace.write(target)
