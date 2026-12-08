"""Actual independent-process admission/claim/crash harness, never a public API."""
import json
import os
from pathlib import Path
import sys
import time

root,project,session,mode,payload,result,gate,ready,crash=sys.argv[1:]
from backend.paths import AppPaths
from spectrumagent.storage.guard import bootstrap_output_root
from spectrumagent.api.registry import DatasetRegistry
from spectrumagent.annotation.session import SessionStore
from spectrumagent.preprocess.run import RunEngine
from spectrumagent.actions.service import OperatorActions
from spectrumagent import projects

paths=AppPaths(Path(root))
paths.create_directories()
bootstrap_output_root(paths)
registry=DatasetRegistry(paths.database)
runner=RunEngine(registry,paths)
sessions=SessionStore(registry,paths)
runner.export_sessions=sessions
def fault(stage):
    if stage==crash:
        os._exit(73)
service=OperatorActions(runner,sessions,clock=lambda:100000,fault=fault)
if ready!='-':
    Path(ready).write_text(str(os.getpid()),encoding='utf-8')
if gate!='-':
    deadline=time.monotonic()+30
    while not Path(gate).is_file():
        if time.monotonic()>deadline:
            raise TimeoutError('process barrier timed out')
        time.sleep(.01)
with projects.bind(project):
    if mode=='submit':
        value=service.submit(session,json.loads(Path(payload).read_text('utf-8')))
    elif mode=='dispatch':
        service.dispatch(payload)
        value=service.query(session,payload)
    else:
        queued=service.recover()
        value=dict(queued=queued,receipt=service.query(session,payload))
Path(result).write_text(json.dumps(dict(pid=os.getpid(),value=value),ensure_ascii=False),encoding='utf-8')
