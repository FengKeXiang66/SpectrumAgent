"""Model artifacts in the existing spectral_table_run registry and task event stream."""
from uuid import UUID
from contextlib import contextmanager,ExitStack
from backend.database import connect_database
from spectrumagent.actions.evidence import output_root
from spectrumagent.exports.common import safe_path
from spectrumagent.storage import guard
from spectrumagent.tasks import Result,Output,Resolution,Caller
from spectrumagent.tasks import ledger
from spectrumagent.preprocess import submissions
from spectrumagent.csv_store.store import json_bytes,json_value,sha,bounded,fail
from .models import FILES
from spectrumagent.extraction.inputs import readonly_pin

class Artifacts:
    files=FILES
    def __init__(self,service):self.service=service;self.database=service.database

    def folder(self,context):
        caller=Caller.model_validate(context['intent']['caller']);root=output_root(self.service.paths,caller.project_id)
        # Completed migrations may move files; an unfinished original task may not.
        if str(root)!=context['intent']['output_root']:
            with connect_database(self.database) as db:status=self.service.protocol._record(db,caller,context['task_id'])['status']
            if status not in ('succeeded','failed'):fail('未决训练任务保存根改变，请核对原位置','CSV_MODEL_OUTPUT_CHANGED')
        return safe_path(root,f'spectra/runs/{str(UUID(context["task_id"]))}')

    def planned(self,context):
        caller=Caller.model_validate(context['intent']['caller'])
        with connect_database(self.database) as db:
            record=self.service.protocol._record(db,caller,context['task_id'])
            if record['intent_sha256']!=context['intent_sha256']:fail('原模型任务意图不符','CSV_MODEL_RESULT_CHANGED')
            rows=[e['detail']['plan'] for e in ledger.events(db,context['task_id']) if e['stage']=='csv_model_artifact_plan']
        if len(rows)!=1:fail('缺少唯一的原模型产物凭据，不能凭目录存在认定成功','CSV_MODEL_RESULT_UNCONFIRMED')
        return rows[0]

    def publish(self,context,data,files,evaluation,training):
        identifier=context['task_id'];intent=context['intent'];caller=Caller.model_validate(intent['caller']);p=intent['parameters']
        hashes={name:dict(sha256=sha(raw),bytes=len(raw)) for name,raw in files.items()}
        record=dict(id=identifier,kind='model',protocol=self.service.record_protocol,project_id=caller.project_id,session_id=caller.session_id,
            task_id=identifier,intent_sha256=context['intent_sha256'],table_id=data.record['id'],name=p['name'],task=p['task'],model=p.get('model'),
            config={k:v for k,v in p.items() if k!='frozen_split'},input=p['frozen_split']['input'],input_stage=data.metadata.values.stage,
            input_history=data.metadata.processing.model_dump(mode='json'),input_fitting=data.metadata.fitting.model_dump(mode='json'),
            n_train=len(p['frozen_split']['train_row_ids']),n_test=len(p['frozen_split']['test_row_ids']),
            metrics=evaluation['metrics'],classes=evaluation['classes'],score_definition=evaluation['score_definition'],
            evaluation=p['frozen_split']['evaluation'],grouping=p['grouping'],independence=p['frozen_split']['independence'],
            split_sha256=hashes['split.json']['sha256'],model_relative=f'spectra/runs/{identifier}/model.joblib',
            model_sha256=hashes['model.joblib']['sha256'],output_relative=f'spectra/runs/{identifier}',
            files=hashes,implementation=intent['operation'],environment=training['environment'],created_at=submissions.now())
        if self.service.field_version>=2:
            record['preprocessing']=training['preprocessing']
            record['preprocessing_sha256']=hashes['preprocessing.json']['sha256']
        if self.service.field_version==3:
            record['search']=training['search']
            record['model']=training['search']['model_parameters']['model']
        files={**files,'result.json':json_bytes(record)}
        if set(files)!=set(self.files):fail('模型与冻结处理状态必须共同发布','CSV_MODEL_RESULT_CHANGED')
        plan=dict(record=record,files={name:dict(sha256=sha(raw),bytes=len(raw)) for name,raw in files.items()})
        with connect_database(self.database,timeout=30) as db:
            db.execute('BEGIN IMMEDIATE');task=self.service.protocol._record(db,caller,identifier,writing=True)
            if task['status']!='running' or task['intent_sha256']!=context['intent_sha256']:fail('模型任务已失去执行状态','CSV_MODEL_TASK_CHANGED')
            if any(e['stage']=='csv_model_artifact_plan' for e in ledger.events(db,identifier)):
                fail('原任务已有产物凭据，只能核对，不能重新训练/发布','CSV_MODEL_RESULT_UNCONFIRMED')
            ledger.event(db,identifier,'csv_model_artifact_plan',plan=plan)
        self.service.fault('after_artifact_plan')
        folder=self.folder(context);guard.mkdir(folder.parent,parents=True,exist_ok=True)
        if folder.exists():fail('原产物目录已存在，请核对原任务，不覆盖','CSV_MODEL_RESULT_UNCONFIRMED')
        with guard.temporary_directory(dir=folder.parent,prefix='.csv-model-') as container:
            from pathlib import Path
            import os
            temporary=Path(container)/'bundle';guard.mkdir(temporary)
            for name,raw in files.items():
                with guard.resolve_write(safe_path(temporary,name),kind='CSV_MODEL_ARTIFACT').open('xb') as stream:
                    stream.write(raw);stream.flush();os.fsync(stream.fileno())
            self.service.fault('before_artifact_publish')
            guard.replace(temporary,folder)
        self.service.fault('after_artifact_publish')
        result=self.verify(context,register=True)
        self.service.fault('after_model_registration')
        return result

    def verify(self,context,*,register=False):
        with self.locked(context):return self._verify(context,register=register)

    @contextmanager
    def locked(self,context):
        folder=self.folder(context)
        with ExitStack() as stack:
            for name in self.files:stack.enter_context(readonly_pin(safe_path(folder,name)))
            yield

    def _verify(self,context,*,register=False):
        plan=self.planned(context);record=plan['record'];folder=self.folder(context)
        if set(plan['files'])!=set(self.files):fail('模型凭据文件清单不完整','CSV_MODEL_RESULT_CHANGED')
        for name,entry in plan['files'].items():
            raw=bounded(safe_path(folder,name))
            if len(raw)!=entry['bytes'] or sha(raw)!=entry['sha256']:fail('模型或结果实际字节与原任务凭据不符','CSV_MODEL_RESULT_CHANGED',filename=name)
        if json_value(bounded(folder/'result.json'))!=record:fail('模型记录与原凭据不符','CSV_MODEL_RESULT_CHANGED')
        caller=Caller.model_validate(context['intent']['caller'])
        if (record['id'],record['project_id'],record['session_id'],record['intent_sha256'])!=(context['task_id'],caller.project_id,caller.session_id,context['intent_sha256']):
            fail('模型产物作用域或原意图不符','CSV_MODEL_RESULT_CHANGED')
        # Recheck actual parent/input identity; a modified source is not repaired by model files.
        self.service.verify_inputs(context['intent'])
        self.verify_state(context,record,folder)
        with connect_database(self.database,timeout=30) as db:
            # Read verification also runs inside admission's write transaction.
            # Only registration needs a second writer; requesting it for a read
            # deadlocks the original task transaction on SQLite.
            if register:db.execute('BEGIN IMMEDIATE')
            self.service.protocol._record(db,caller,context['task_id'])
            old=db.execute('SELECT project_id,session_id,table_id,document FROM spectral_table_run WHERE id=?',(record['id'],)).fetchone()
            if old and (tuple(old[:3])!=(caller.project_id,caller.session_id,record['table_id']) or json_value(old[3].encode())!=record):
                fail('已有模型登记与原任务凭据冲突','CSV_MODEL_RESULT_CHANGED')
            if register and not old:
                db.execute('INSERT INTO spectral_table_run VALUES(?,?,?,?,?,?)',(record['id'],caller.project_id,caller.session_id,record['table_id'],submissions.encode(record),record['created_at']))
            if not register and not old:fail('模型尚未登记，需核对原任务','CSV_MODEL_RESULT_UNCONFIRMED')
        return Result(outputs=[Output(reference_id=record['id'],kind='csv-supervised-model',content_sha256=plan['files']['result.json']['sha256'],
            size_bytes=sum(e['bytes'] for e in plan['files'].values()),parents=[record['table_id']])],
            summary=dict(run_id=record['id'],table_id=record['table_id'],model_sha256=record['model_sha256'],metrics=record['metrics']))

    def reconcile(self,context):
        from spectrumagent.data import DataError
        try:result=self.verify(context,register=True)
        except (DataError,OSError,ValueError) as error:
            return Resolution(state='unknown',evidence='原模型/划分/结果或登记不能完整确认；不自动训练：'+str(error)[:500])
        return Resolution(state='succeeded',evidence='原任务不可变产物凭据、全部实际字节、输入身份及登记一致；未重新训练',result=result)

    def context(self,caller,run_id):
        with connect_database(self.database) as db:
            record=self.service.protocol._record(db,caller,run_id)
            if record['status']!='succeeded':fail('原模型尚未确认成功，请查询或核对原任务','CSV_MODEL_RESULT_UNCONFIRMED')
            intent,adapter=self.service.protocol._fixed(record)
            if intent['operation']!=self.service.operation.model_dump(mode='json'):fail('不是 CSV 建模任务','CSV_MODEL_SCOPE')
            return self.service.protocol._context(record,intent)

    def read(self,caller,run_id):
        context=self.context(caller,run_id)
        with self.locked(context):return self._read(context)

    def _read(self,context):
        self._verify(context)
        folder=self.folder(context);plan=self.planned(context)
        import csv
        from io import StringIO
        from itertools import islice
        preview=list(islice(csv.DictReader(StringIO(bounded(folder/'predictions.csv').decode('utf-8-sig'))),5))
        return dict(record=plan['record'],evaluation=json_value(bounded(folder/'evaluation.json')),
            training=json_value(bounded(folder/'training.json')),split=json_value(bounded(folder/'split.json')),preview=preview,files=list(self.files),**self.state_projection(folder))

    def download(self,caller,run_id,filename):
        if filename not in self.files:fail('不是已登记的模型产物文件','CSV_MODEL_FILE')
        context=self.context(caller,run_id)
        with self.locked(context):
            self._verify(context)
            raw=bounded(safe_path(self.folder(context),filename))
            if sha(raw)!=self.planned(context)['files'][filename]['sha256']:fail('下载前产物已变化','CSV_MODEL_RESULT_CHANGED')
            return raw

    def verify_state(self,context,record,folder):pass
    def state_projection(self,folder):return {}

class ArtifactsV2(Artifacts):
    from .training_models import FILES_V2 as files

    def verify_state(self,context,record,folder):
        from .training_state import restore
        from .training_models import compile_steps
        from spectrumagent.tasks.service import digest
        value=json_value(bounded(folder/'preprocessing.json'));plan=context['intent']['parameters']['frozen_split']
        pipeline=restore(value)  # Reconstruct attributes only. No fit or transform.
        if (value['task_id']!=context['task_id'] or value['input']!=plan['input'] or value['split_id']!=plan['split_id'] or
            value['split_sha256']!=digest(plan) or value['train_row_ids']!=plan['train_row_ids'] or
            [v.model_dump(mode='json') for v in pipeline.steps]!=[v.model_dump(mode='json') for v in compile_steps(context['intent']['parameters'])]):
            fail('冻结处理状态与原训练范围、输入或有序配置不符','CSV_MODEL_STATE')
        training=json_value(bounded(folder/'training.json'))
        if record.get('preprocessing')!=training.get('preprocessing') or any(training['preprocessing'].get(k)!=value[k] for k in
            ('profile','fit_scope','input_n_features','output_n_features','input_axis','output_axis','train_row_ids_sha256','split_id','state_sha256','transform_fingerprint')):
            fail('模型登记/训练记录未绑定完整冻结状态','CSV_MODEL_STATE')
        if record.get('preprocessing_sha256')!=sha(bounded(folder/'preprocessing.json')):
            fail('模型登记的处理状态文件身份不符','CSV_MODEL_STATE')

    def state_projection(self,folder):
        value=json_value(bounded(folder/'preprocessing.json'))
        return dict(preprocessing={k:value[k] for k in ('profile','fit_scope','input_n_features','output_n_features','input_axis','output_axis','split_id','state_sha256','transform_fingerprint')})
