"""Independent production intake/recovery process; no test business adapter."""
import json
import os
from pathlib import Path
import sys
import time

root,project,session,reference,token,mode,target,point,gate,ready=sys.argv[1:]
from backend.paths import AppPaths
from spectrumagent.storage.guard import bootstrap_output_root
from spectrumagent.clarification import DraftService
from spectrumagent.tasks import Caller, TaskProtocol
from spectrumagent.csv_store.intake import CsvIntake
from spectrumagent import projects

paths=AppPaths(Path(root));paths.create_directories();bootstrap_output_root(paths)
drafts=DraftService(paths.database)
protocol=TaskProtocol(paths,drafts)
def fault(stage):
    if stage==point:os._exit(73)
intake=CsvIntake(paths,protocol,fault=fault)
protocol.fault=fault
caller=Caller(project_id=project,session_id=session,principal='authenticated-desktop-user',channel='native-csv')
if ready!='-':Path(ready).write_text(str(os.getpid()))
if gate!='-':
    deadline=time.monotonic()+40
    while not Path(gate).exists():
        if time.monotonic()>deadline:raise TimeoutError('barrier')
        time.sleep(.01)
with projects.bind(project):
    if mode=='commit':value=intake.commit(caller,reference,token)
    elif mode=='reconcile':
        receipt=protocol.by_reference(caller,reference)
        value=protocol.reconcile(caller,receipt['task_id'])
    elif mode=='resume':value=intake.resume(caller,reference)
    else:value=intake.query(caller,reference)
Path(target).write_text(json.dumps(dict(pid=os.getpid(),source=__import__('spectrumagent.csv_store.store',fromlist=['x']).__file__,value=value)),encoding='utf-8')
