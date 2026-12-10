"""Immutable prediction publications evidenced by the existing task ledger."""
import csv
import html
import os
from contextlib import ExitStack, contextmanager
from pathlib import Path
from uuid import UUID
from backend.database import connect_database
from spectrumagent.actions.evidence import output_root
from spectrumagent.csv_store.store import fail, json_bytes, json_value, bounded
from spectrumagent.exports.common import digest as file_sha, safe_path
from spectrumagent.extraction.inputs import readonly_pin
from spectrumagent.storage import guard
from spectrumagent.tasks import Caller, Result, Output, Resolution
from spectrumagent.tasks import ledger

FILES=('predictions.csv','report.html','maps.zip','result.json')


def report(record):
    # No truth is requested by this protocol; training metrics are not inference metrics.
    escape=lambda value:html.escape(str(value))
    parts=['<!doctype html><html lang="zh"><meta charset="utf-8"><title>新数据预测报告</title>',
        '<style>body{font-family:system-ui;margin:2rem;max-width:1100px}table{border-collapse:collapse}th,td{border:1px solid #ccc;padding:.4rem}img{max-width:100%}pre{white-space:pre-wrap;overflow-wrap:anywhere}</style>',
        '<h1>新数据预测报告</h1><p>未提供真值，不计算评价指标。未分类或排除不代表识别未知材料。</p>',
        '<p>模型：'+escape(record['model']['name'])+'；任务：'+escape(record['task'])+'；观测数：'+escape(record['observations'])+'</p>',
        '<p>分数定义：'+escape(record['score_definition'])+'；'+escape(record['score_note'])+'</p>']
    preview=record['preview'];columns=list(preview[0]) if preview else []
    parts.append('<h2>预测观测预览</h2><table><tr>'+''.join('<th>'+escape(c)+'</th>' for c in columns)+'</tr>')
    for row in preview:parts.append('<tr>'+''.join('<td>'+escape(row.get(c) if row.get(c) is not None else '')+'</td>' for c in columns)+'</tr>')
    parts.append('</table>')
    if record['display_mapping']:
        parts.append('<h2>类别显示映射</h2><ul>')
        for item in record['display_mapping']:
            parts.append('<li>'+escape(item['image_value'])+' → '+escape(item['class_code'])+'（'+escape(item['name'])+'）</li>')
        parts.append('</ul>')
    for visual in record['visuals']:
        parts.append('<figure><img alt="预测图" src="'+escape(visual['png'])+'"><figcaption>'+escape(visual['source_id']))
        if visual['scale']:parts.append('；连续数值颜色范围：'+escape(visual['scale']))
        parts.append('</figcaption></figure>')
    evidence={**record,'visuals':[{k:v for k,v in visual.items() if k!='png'} for visual in record['visuals']]}
    parts.append('<details><summary>完整处理与身份记录</summary><pre>'+escape(json_bytes(evidence).decode('utf-8'))+'</pre></details></html>')
    return ''.join(parts).encode('utf-8')


class Artifacts:
    def __init__(self,service):self.service=service

    def folder(self,context):
        caller=Caller.model_validate(context['intent']['caller'])
        root=output_root(self.service.paths,caller.project_id)
        if str(root)!=context['intent']['output_root']:
            with connect_database(self.service.database) as db:
                status=self.service.protocol._record(db,caller,context['task_id'])['status']
            if status not in ('succeeded','failed'):
                fail('未决预测任务保存位置改变，请核对原任务及原位置','PREDICTION_OUTPUT_CHANGED')
        return safe_path(root,f"predictions/{str(UUID(context['task_id']))}")

    def plan(self,context):
        caller=Caller.model_validate(context['intent']['caller'])
        with connect_database(self.service.database) as db:
            task=self.service.protocol._record(db,caller,context['task_id'])
            if task['intent_sha256']!=context['intent_sha256']:
                fail('原预测任务意图不符','PREDICTION_RESULT_CHANGED')
            plans=[e['detail']['plan'] for e in ledger.events(db,context['task_id']) if e['stage']=='prediction_artifact_plan']
        if len(plans)!=1:fail('原预测缺少唯一产物凭据，请核对原任务','PREDICTION_UNCONFIRMED')
        return plans[0]

    def publish(self,context,temporary,record):
        for name,raw in [('result.json',json_bytes(record)),('report.html',report(record))]:
            with (temporary/name).open('xb') as stream:stream.write(raw);stream.flush();os.fsync(stream.fileno())
        plan=dict(record=record,files={name:dict(sha256=file_sha(temporary/name),bytes=(temporary/name).stat().st_size) for name in FILES})
        with connect_database(self.service.database) as db:
            caller=Caller.model_validate(context['intent']['caller']);self.service.protocol._record(db,caller,context['task_id'])
            self.service.check(context,db=db)
            if any(e['stage']=='prediction_artifact_plan' for e in ledger.events(db,context['task_id'])):
                fail('原任务已有发布凭据，不能重复预测','PREDICTION_UNCONFIRMED')
            ledger.event(db,context['task_id'],'prediction_artifact_plan',plan=plan)
        folder=self.folder(context);guard.mkdir(folder.parent,parents=True,exist_ok=True)
        if folder.exists():fail('原预测目录已存在，不覆盖','PREDICTION_UNCONFIRMED')
        guard.replace(temporary,folder)
        return self.verify(context)

    def verify(self,context):
        plan=self.plan(context);folder=self.folder(context)
        record=plan['record'];caller=Caller.model_validate(context['intent']['caller'])
        if (record['id'],record['project_id'],record['session_id'],record['intent_sha256'])!=(context['task_id'],caller.project_id,caller.session_id,context['intent_sha256']):
            fail('预测产物作用域或原意图不符','PREDICTION_RESULT_CHANGED')
        if set(plan['files'])!=set(FILES):fail('预测凭据文件清单不符','PREDICTION_RESULT_CHANGED')
        with ExitStack() as stack:
            for name in FILES:stack.enter_context(readonly_pin(folder/name))
            for name,entry in plan['files'].items():
                if (folder/name).stat().st_size!=entry['bytes'] or file_sha(folder/name)!=entry['sha256']:
                    fail('预测结果实际字节与原任务凭据不同','PREDICTION_RESULT_CHANGED')
            if json_value(bounded(folder/'result.json'))!=plan['record']:fail('结果记录与原凭据不同','PREDICTION_RESULT_CHANGED')
        return Result(outputs=[Output(reference_id=context['task_id'],kind='saved-model-prediction',content_sha256=plan['files']['result.json']['sha256'],
            size_bytes=sum(e['bytes'] for e in plan['files'].values()),parents=[plan['record']['model']['id']])],summary=dict(run_id=context['task_id']))

    def context(self,caller,run_id):
        with connect_database(self.service.database) as db:
            row=self.service.protocol._record(db,caller,run_id)
            intent,_=self.service.protocol._fixed(row)
            if intent['operation']!=self.service.operation.model_dump(mode='json') or row['status']!='succeeded':
                fail('当前会话没有此已确认预测结果','PREDICTION_SCOPE')
        return self.service.protocol._context(row,intent)

    def read(self,caller,run_id):
        context=self.context(caller,run_id);folder=self.folder(context)
        from itertools import islice
        with ExitStack() as stack:
            for name in FILES:stack.enter_context(readonly_pin(folder/name))
            self.verify(context)
            with (folder/'predictions.csv').open(encoding='utf-8-sig',newline='') as stream:
                preview=list(islice(csv.DictReader(stream),10))
            return dict(record=self.plan(context)['record'],preview=preview,files=list(FILES))

    @contextmanager
    def download(self,caller,run_id,filename):
        if filename not in FILES:fail('不是预测产物文件','PREDICTION_FILE')
        context=self.context(caller,run_id);path=self.folder(context)/filename
        with readonly_pin(path):
            self.verify(context)
            yield path,self.plan(context)['files'][filename]['sha256']

    def reconcile(self,context):
        with connect_database(self.service.database) as db:
            stopped=[e for e in ledger.events(db,context['task_id']) if e['stage']=='prediction_stopped']
        if stopped:
            return Resolution(state='failed',evidence='执行者已确认停止；没有发布结果，不重新计算',failure=stopped[-1]['detail'])
        from spectrumagent.data import DataError
        try:result=self.verify(context)
        except (DataError,OSError,ValueError) as error:
            return Resolution(state='unknown',evidence='原预测产物不能完整确认，不重新计算：'+str(error)[:500])
        return Resolution(state='succeeded',evidence='原预测发布凭据及全部文件摘要一致；未重新执行',result=result)
