"""DB-first outbox projection. UUID paths and every mutation use WriteGuard."""
import json
from pathlib import Path
from uuid import UUID, uuid4

from backend.database import connect_database
from spectrumagent.data import DataError
from spectrumagent.storage import guard as storage
from spectrumagent.storage.workspaces import atomic_json

from . import ledger
from .image import reject


def output_root(paths, project):
    guard=storage.for_database(paths.database)
    with connect_database(paths.database) as db:
        setting=db.execute('SELECT output_root FROM project_path_settings WHERE project_id=?',(project,)).fetchone()
    root=guard.project_outputs.get(project)
    if not setting or not setting[0] or root is None or not root.is_dir() or not guard.ready:
        reject('指定项目保存位置不可用；未回退应用默认目录','ACTION_OUTPUT_UNAVAILABLE')
    # Keep the persisted setting and effective guard target in agreement.
    expected=Path(setting[0]).resolve()/str(UUID(project))
    if expected!=root.resolve():
        reject('项目保存位置与当前写守卫不一致','ACTION_OUTPUT_UNAVAILABLE')
    return root.resolve()


def atomic_text(path, text):
    storage.mkdir(path.parent,parents=True,exist_ok=True)
    temporary=path.with_name('.'+path.name+'.'+uuid4().hex+'.tmp')
    try:
        storage.resolve_write(temporary,kind='ACTION_EVIDENCE').write_text(text,encoding='utf-8')
        storage.replace(temporary,path)
    finally:
        if temporary.exists():
            storage.unlink(temporary)


def probe(root):
    target=root/('.action-probe-'+uuid4().hex+'.tmp')
    try:
        storage.resolve_write(target,kind='ACTION_OUTPUT_PROBE').write_bytes(b'')
    except (OSError,DataError) as error:
        # DataError from the guard must also retain the action output boundary.
        reject('指定项目位置不可写：'+type(error).__name__,'ACTION_OUTPUT_UNAVAILABLE')
    finally:
        if target.exists():
            storage.unlink(target)


def publish(paths, identifier):
    try:
        # Serializes projection across processes, including old readers. There is
        # no SQL mutation here; connect_database won't recursively publish chats.
        with connect_database(paths.database,timeout=30) as db:
            db.execute('BEGIN IMMEDIATE')
            record=ledger.row(db,identifier)
            root=output_root(paths,record['project_id'])
            if str(root)!=record['output_root']:
                # Completed project migrations copy the whole actions directory.
                # Execution still refuses root changes; read-only reconstruction
                # uses only the explicitly configured current project location.
                if record['status'] not in ('succeeded','failed'):
                    reject('已受理动作的输出根改变，须核对原任务','ACTION_OUTPUT_UNAVAILABLE')
            folder=(root/'actions'/str(UUID(identifier))).resolve()
            if not folder.is_relative_to(root):
                reject('动作证据目录越界','ACTION_OUTPUT_UNAVAILABLE')
            intent=json.loads(record['intent_json'])
            atomic_json(folder/'intent.json',intent)
            receipt=ledger.receipt(db,record)
            atomic_json(folder/'receipt.json',receipt)
            events=[dict(seq=seq,stage=stage,detail=json.loads(detail),created_at=created)
                for seq,stage,detail,created in db.execute('SELECT seq,stage,detail_json,created_at FROM operator_action_event WHERE action_id=? ORDER BY seq',(identifier,))]
            atomic_text(folder/'events.jsonl',''.join(json.dumps(e,ensure_ascii=False,allow_nan=False)+'\n' for e in events))
            return receipt
    except (OSError,ValueError,DataError) as error:
        if isinstance(error,DataError) and error.code=='ACTION_OUTPUT_UNAVAILABLE':
            raise
        reject('动作已保留在数据库，但文件证据暂不可发布：'+type(error).__name__,'ACTION_OUTPUT_UNAVAILABLE')
