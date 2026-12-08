"""Independent process, barriers and hard process exits for the N07a tests only."""
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from backend.paths import AppPaths
from spectrumagent.storage.guard import bootstrap_output_root
from spectrumagent import projects
from spectrumagent.tasks import Caller
from task_protocol_support import make_service

root,project,session,mode,payload,target,gate,ready,crash = sys.argv[1:]
paths = AppPaths(Path(root)); paths.create_directories(); bootstrap_output_root(paths)
def fault(stage):
    if stage==crash:
        os._exit(73)
service = make_service(paths,fault=fault)
caller = Caller(project_id=project,session_id=session,principal='test-user',channel='test-ui')
if ready!='-':
    Path(ready).write_text(str(os.getpid()))
if gate!='-':
    deadline = time.monotonic()+30
    while not Path(gate).is_file():
        if time.monotonic()>deadline:
            raise TimeoutError('barrier timeout')
        time.sleep(.01)
with projects.bind(project):
    if mode=='admit':
        value = service.admit(caller,json.loads(Path(payload).read_text('utf-8')))
    elif mode=='dispatch':
        value = service.dispatch(caller,payload)
    elif mode=='recover':
        value = dict(recovered=service.recover(),receipt=service.query(caller,payload))
    else:
        value = service.query(caller,payload)
Path(target).write_text(json.dumps(dict(pid=os.getpid(),source=__import__('spectrumagent.tasks.service',fromlist=['x']).__file__,value=value)),encoding='utf-8')
