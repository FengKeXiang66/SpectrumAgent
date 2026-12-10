import {useEffect,useRef,useState} from 'react';
import {save} from '@tauri-apps/plugin-dialog';
import type {AssistantSession} from './useSession';
import {useCsvWorkflow} from './csv-workflow';
import {extractionValue} from './extraction-api';
import {spectralTables} from './spectral-table-api';
import {requestError} from './sse';
import ModelingResults,{groupingName,independenceName} from './ModelingResults';
import type {TrainingOp} from './csv-modeling-api';
import {independentRowsReason,workflowNames} from './csv-workflow-state';
import {csvHandoffIssue} from './pipeline-progress';
import {chainLabel} from './csv-search';
import PredictionPanel from './PredictionPanel';
import {displayName} from '../datasets/types';

export type DatasetView={metadata:{matrix:{shape:number[];precision:string};axis:{axis_kind:string;feature_count:number};missing:unknown;targets:{kind:string;missing_count:number};rows:{sample_mapping_status:string;batch_ids:(string|null)[]};csv:{feature_columns:string[]}};
 preview:{info:Record<string,string|number|null>;features:string[]}[]};
const statuses:Record<string,string>={registered:'已受理，尚未开始',running:'执行中',needs_reconciliation:'结果待核对',succeeded:'已完成',failed:'执行失败'};

export function csvMissingSummary(missing:unknown):string {
 if(!missing||typeof missing!=='object')return '缺失与异常统计：待核对。';
 const stats=missing as {rows_with_missing?:number|null;all_missing_columns?:unknown[]|null;infinity_count?:number|null};
 const rows=stats.rows_with_missing, columns=Array.isArray(stats.all_missing_columns)?stats.all_missing_columns.length:null;
 const infinity=stats.infinity_count;
 if(rows===0&&columns===0&&infinity===0)return '缺失与异常统计：无缺失值（0 行缺失，0 列全缺失）';
 const count=(value:number|null|undefined)=>typeof value==='number'?value:'未知';
 return `缺失与异常统计：${count(rows)} 行缺失，${count(columns)} 列全缺失，${count(infinity)} 个无穷值`;
}

const primaryColumns=[['source_id','来源'],['y','目标（y）'],['region_id','区域']] as const;
const otherColumns=[['row_id','观测'],['sample_id','样品'],['batch_id','批次'],['group_id','分组'],['row','行'],['col','列']] as const;
export function CsvDatasetPreview({data,sourceNames}:{data:DatasetView;sourceNames:ReadonlyMap<string,string>}){
 function cell(info:DatasetView['preview'][number]['info'],key:string){
  const value=info[key];
  const identifier=typeof value==='string'&&(key==='source_id'||key==='row_id');
  const shown=identifier?(key==='source_id'?sourceNames.get(value)??value:value.length>10?value.slice(0,10)+'…':value):value;
  return <td key={key} title={identifier?value:undefined}>{shown??'未知／空'}</td>;
 }
 return <>
  <p>{csvMissingSummary(data.metadata.missing)}</p>
  <details className="csv-missing-detail"><summary>查看原始缺失统计明细</summary><pre>{JSON.stringify(data.metadata.missing,null,2)}</pre></details>
  <div className="spectral-preview"><table><caption>实际重读前 {data.preview.length} 条观测（保留数值字符串）</caption>
   <thead><tr>{primaryColumns.map(([key,label])=><th key={key}>{label}</th>)}
    {data.metadata.csv.feature_columns.map((name,i)=><th key={i}>{name}</th>)}
    {otherColumns.map(([key,label])=><th key={key}>{label}</th>)}</tr></thead>
   <tbody>{data.preview.map((row,i)=><tr key={i}>{primaryColumns.map(([key])=>cell(row.info,key))}
    {row.features.map((value,j)=><td key={j}>{value}</td>)}
    {otherColumns.map(([key])=>cell(row.info,key))}</tr>)}</tbody>
  </table></div>
 </>;
}

// Confirmations, reviews and results live in the conversation. Operator choices
// stay in the sidebar; follow-up answers use the single main composer.
export default function ExtractionPanel({session}:{session:AssistantSession}){
 return <ExtractionPanelView session={session} workflow={useCsvWorkflow()}/>;
}
export function ExtractionPanelView({session,workflow:w}:{session:AssistantSession;workflow:ReturnType<typeof useCsvWorkflow>}){
 const r=w.binding?.review;
 const ownsStage=w.stage===(w.binding?.mode==='csv'?'preprocessing':w.binding?.mode);
 const [data,setData]=useState<DatasetView|null>(null),[error,setError]=useState(''),[loading,setLoading]=useState(false);
 const [declaration,setDeclaration]=useState<string|null>(null);
 const modeling=w.binding?.mode==='modeling',declarationKey=r?.operation_ref+':'+r?.draft?.revision;
 const declarationRequired=modeling&&!!(r?.draft?.proposal.some(p=>p.field==='independent_rows_confirmed'&&p.value===true&&p.action!=='clear')||r?.draft?.fields.some(f=>f.field==='independent_rows_confirmed'&&f.value===true&&f.verification==='proposed'));
 const modelTask=r?.draft?.fields.find(f=>f.field==='task')?.value;
 const proposedTask=r?.draft?.proposal.find(p=>p.field==='task'&&p.action!=='clear')?.value??modelTask;
 const grouping=r?.draft?.proposal.find(p=>p.field==='grouping'&&p.action!=='clear')?.value??r?.draft?.fields.find(f=>f.field==='grouping')?.value;
 const independentReason=modeling&&grouping==='independent'?independentRowsReason(w.inputFacts):'';
 const next=w.nextStep;
 const pendingUpdates=!!r?.draft?.proposal.length||!!r?.draft?.fields.some(f=>f.verification==='proposed');
 function fieldValue(field:string,value:unknown,task:unknown=modelTask){
  if(modeling&&field==='model'&&(task==='classification'||task==='regression')&&typeof value==='string')return w.modelMethods?.tasks[task]?.[value as 'pls'|'svm'|'rf']??extractionValue(value);
  if(modeling&&field==='grouping'&&typeof value==='string')return groupingName(value);
  if(modeling&&field==='search_preprocessing'&&Array.isArray(value))return value.map(chain=>chainLabel(chain)).join('；');
  if(modeling&&field==='search_model_mode')return value==='manual'?'手动固定模型参数':'自动搜索模型参数';
  if(modeling&&field==='split_mode')return value==='batch'?'跨采集批次留出':value==='holdout'?'普通固定留出':extractionValue(value);
  if(modeling&&field==='training_order'&&Array.isArray(value))return value.length?value.map((op,i)=>`${i+1}. ${w.modelMethods?.training_operators?.[op as TrainingOp]?.label??String(op)}`).join(' → '):'空处理链，直接建模';
  return extractionValue(value);
 }
 const resultId=useRef(r?.dataset?.id);resultId.current=r?.dataset?.id;
 const disabled=w.busy||loading||!session.canSend||!!session.state.pending;
 useEffect(()=>{setData(null);setError('');setLoading(false);},[r?.operation_ref,r?.dataset?.id,session.selectionEpoch]);
 async function resultAction(filename?:string){
  if(!r?.dataset||loading)return;const id=r.dataset.id,ticket=session.currentEpoch();setLoading(true);setError('');
  try{if(filename){const destination=await save({defaultPath:filename});if(!(session.isCurrentEpoch(ticket)&&resultId.current===id)||!destination)return;await spectralTables.download(id,filename,destination);}
   else{const value=await spectralTables.call<DatasetView>('read',{table_id:id});if((session.isCurrentEpoch(ticket)&&resultId.current===id))setData(value);}}
  catch(e){if((session.isCurrentEpoch(ticket)&&resultId.current===id))setError(requestError(e));}
  finally{if((session.isCurrentEpoch(ticket)&&resultId.current===id))setLoading(false);}
 }
 return <section className="extraction-panel" aria-label="当前 CSV 流程配置与结果">
  <h3>{w.guide.label} · 当前步骤</h3>
  {r&&<section className="workflow-next-step" aria-label="下一步操作"><strong>{next.title}</strong><p>{next.note}</p>
   {next.resume&&w.binding&&<button type="button" disabled={disabled} onClick={w.resume}>返回当前{workflowNames[w.binding.mode]}配置</button>}
  </section>}
  {!r&&<p>{w.guide.note}</p>}
  {w.stage==='annotation'&&<section aria-label="标注完成确认">
   <p>已保存 {w.sources.filter(s=>s.annotation_version_id).length} 张标注。准备好后确认进入光谱提取。</p>
   <button type="button" disabled={disabled||!w.sources.some(s=>s.annotation_version_id)||!!session.content.trim()} onClick={()=>void w.completeAnnotation()}>标注已准备好，进入光谱提取</button>
  </section>}
  {w.stage==='csv'&&<section aria-label="CSV 交接确认">
   <p>核对当前 CSV 的目标、轴及缺失统计后，再进入预处理。</p>
   {csvHandoffIssue(w.inputFacts)&&<p role="status">{csvHandoffIssue(w.inputFacts)}</p>}
   <button type="button" disabled={disabled||w.uncertain||!!r?.task&&!['succeeded','failed'].includes(r.task.status)||!!csvHandoffIssue(w.inputFacts)||w.tables.find(t=>t.id===w.tableId)?.storage_kind!=='csv_v3'||!!session.content.trim()} onClick={()=>void w.confirmCsv()}>确认 CSV，进入预处理</button>
  </section>}
  {w.stage==='preprocessing'&&w.binding?.mode!=='csv'&&<section aria-label="预处理完成确认">
   {w.preprocessingSearch?<><p>候选预处理链：{w.preprocessingCandidates.map(chainLabel).join('；')||'尚未选择'}。</p><p>本步只固定候选方案，下一步在训练折内比较。输入 CSV 保留原值，不生成全表拟合 CSV。</p></>:<p>可从右侧选择预处理算子；无需处理时直接确认本步完成。</p>}
   <button type="button" disabled={disabled||w.uncertain||!!r?.task&&!['succeeded','failed'].includes(r.task.status)||(w.preprocessingSearch?!w.preprocessingCandidates.length:w.steps.length>0)||w.tables.find(t=>t.id===w.tableId)?.storage_kind!=='csv_v3'||!w.inputFacts||!!session.content.trim()} onClick={()=>void w.completePreprocessing()}>{w.preprocessingSearch?'确认候选预处理链，进入建模':'不添加处理，确认本步完成'}</button>
  </section>}
  {r?.draft&&!r.task&&ownsStage&&<section aria-label="当前参数核对">
   <p>固定输入：{r.inputs?.map(i=>i.display_name+'（已保存标注 '+i.annotation_version_id?.slice(0,8)+'）').join('、')||w.tables.find(t=>t.id===r.input?.table_id)?.name||'指定 CSV'}</p>
   {r.input&&<details><summary>固定 CSV 内容身份</summary><pre>{extractionValue(r.input)}</pre></details>}
   <details className="workflow-current-config"><summary>查看当前参数（{r.draft.fields.filter(f=>f.field!=='frozen_split').length} 项）</summary>
   <dl>{r.draft.fields.filter(f=>f.field!=='frozen_split').map(f=><div key={f.field}><dt>{f.label}</dt><dd>{fieldValue(f.field,f.value)}{f.verification==='stale'?'（已失效，不会执行）':f.verification==='proposed'?'（建议未接受）':''}</dd></div>)}</dl>
   {modeling&&r.draft.fit_note&&<p>拟合范围：仅训练集。{r.draft.fit_note}</p>}
   </details>
   {modeling&&r.draft.split_summary&&<section aria-label="服务端冻结划分审阅"><h4>{r.review_token&&r.draft.status==='ready'&&!pendingUpdates&&!w.dirty&&!w.textDirty?'实际冻结划分（只读）':'原修订冻结划分（待重新核验，不可执行）'}</h4><p>训练 {r.draft.split_summary.train_rows} 条观测；测试 {r.draft.split_summary.test_rows} 条观测；{groupingName(r.draft.split_summary.grouping)}；{independenceName(r.draft.split_summary.independence)}。</p><p>划分摘要 SHA256：{r.draft.split_summary.sha256}。</p><p>排除记录：{r.draft.split_summary.excluded.length?extractionValue(r.draft.split_summary.excluded):'无'}。按组比例不等于最终观测比例，执行使用服务端冻结行清单，前端不重新划分。</p></section>}
   <p style={{whiteSpace:'pre-wrap'}}>{r.draft.question}</p>
   {r.draft.search_summary&&<p>将比较 {r.draft.search_summary.candidate_count} 个候选 × {r.draft.search_summary.folds??'待确认'} 折；选定后训练最佳组合并进行一次留出测试评价。点击下方执行按钮后才会开始。</p>}
   {!!r.draft.split_summary?.folds?.length&&<p>实际训练折：{r.draft.split_summary.folds.map((f,i)=>`第${i+1}折 ${f.train_rows} 条训练／${f.validation_rows} 条验证`).join('；')}。测试行不进入任何验证折。</p>}
   {!!r.input_error&&<p role="alert">实际输入／{modeling?'建模或划分':'步骤'}核验失败：{extractionValue(r.input_error)}。原原因保留，不作为普通缺参或提供强制继续；可修改参数或取消草稿，不会执行。</p>}
   {!!r.draft.proposal.length&&<><h4>本轮待接受更新</h4><ul>{r.draft.proposal.map(p=><li key={p.field}>{p.label}：{p.action==='clear'?'清除':fieldValue(p.field,p.value,proposedTask)}</li>)}</ul></>}
   {independentReason&&<div className="workflow-grouping-help" role="status"><p>{independentReason}</p>
    {w.inputFacts&&<button type="button" disabled={disabled} onClick={()=>{w.resume();session.setContent('分组方式改为按来源保守分组（source），保留其他建模参数。');}}>填写按来源分组的修改</button>}
   </div>}
   {declarationRequired&&!independentReason&&<label><input type="checkbox" disabled={disabled||w.dirty||w.textDirty} checked={declaration===declarationKey} onChange={e=>setDeclaration(e.target.checked?declarationKey:null)}/>本人明确声明此表每条观测独立，不存在重复实物、重复测量或影像依赖。</label>}
   {(!!r.draft.proposal.length||r.draft.fields.some(f=>f.verification==='proposed'))&&<button type="button" className="workflow-primary" disabled={disabled||w.dirty||w.textDirty||!!session.content.trim()||!r.draft_token||!w.bindingMatches||!!independentReason||(declarationRequired&&declaration!==declarationKey)} onClick={()=>void w.action('accept-answer')}>接受以上回答与建议</button>}
   <button type="button" disabled={disabled||w.dirty||w.uncertain||!w.bindingMatches||!!session.content.trim()} onClick={()=>void w.action('review')}>重新核验当前配置</button>
   <button type="button" className="workflow-primary" disabled={disabled||w.dirty||w.textDirty||w.uncertain||!w.bindingMatches||!!session.content.trim()||!r.review_token||!!r.input_error||r.draft.status!=='ready'||pendingUpdates||!!independentReason||(modeling&&!r.draft.split_summary)} onClick={()=>void w.action('commit')}>{modeling?(r.draft.configuration_version===3?'明确寻优并训练，保存模型与评价':'明确训练并保存模型与评价'):'明确执行并保存新 CSV'}</button>
   <details className="workflow-other-actions"><summary>放弃当前未执行配置</summary><p>只取消当前未执行的配置，保留已有 CSV、模型和对话。修改参数可直接在输入框说明，无需放弃。</p>
    <button type="button" disabled={disabled||w.uncertain} onClick={()=>void w.action('cancel-draft')}>放弃此配置，保留已有结果</button>
   </details>
  </section>}
  {(r?.task||w.uncertain)&&ownsStage&&<section><h4>{w.uncertain?'执行响应尚未确认':statuses[r?.task?.status??'']??r?.task?.status}</h4>
   <p>保留原任务身份；查询／核对不重新计算。</p>
   <button type="button" disabled={disabled} onClick={()=>void w.action('task')}>查询原任务</button>
   <button type="button" disabled={disabled} onClick={()=>void w.action('reconcile')}>核对原任务结果</button>
   {r?.task?.status==='needs_reconciliation'&&(w.binding?.mode==='modeling'||w.binding?.mode==='csv')&&
    <details className="workflow-other-actions"><summary>原任务已无法核对</summary>
     <p>仅当执行进程已停止、产物证据无法验证时使用。确认后原任务标记为失败，不重算、不补训练；之后可以移除本会话或删除项目。原始数据、已保存的 CSV 和模型不受影响。</p>
     <button type="button" disabled={disabled} onClick={()=>void w.action('abandon')}>确认放弃原任务（不重算）</button>
    </details>}
   {r?.task?.error&&<p role="alert">{extractionValue(r.task.error)}</p>}
   {!!r?.task?.result&&<details><summary>原任务结果与失败原因</summary><p>{extractionValue(r.task.result)}</p></details>}
  </section>}
  {modeling&&!!r?.result_error&&<p role="alert">原任务回执保留；结果文件不可读：{extractionValue(r.result_error)}。请查询／核对原任务，不重新训练。</p>}
  {r?.dataset&&w.stage==='csv'&&<section><h4>{r.dataset.name}</h4><p>{r.dataset.n_samples} 条观测 · {r.dataset.n_bands} 个特征；观测数不代表真实样品数。</p>
   {r.input&&<p>特征数变化：{w.tables.find(t=>t.id===r.input?.table_id)?.n_bands??'见父元数据'} → {r.dataset.n_bands}。实际轴及缺失统计可在“查看数据集与统计”核对。</p>}
   <button type="button" disabled={disabled} onClick={()=>void resultAction()}>查看数据集与统计</button>
   <button type="button" disabled={disabled} onClick={()=>void resultAction('data.csv')}>下载 CSV</button>
   <button type="button" disabled={disabled} onClick={()=>void resultAction('metadata.json')}>下载元数据</button>
   {data&&<><p>轴：{data.metadata.axis.axis_kind} · {data.metadata.axis.feature_count} 特征；精度：{data.metadata.matrix.precision}；目标：{data.metadata.targets.kind}，缺目标 {data.metadata.targets.missing_count} 行；采集批次{data.metadata.rows.batch_ids.some(v=>v===null)?'含未知':'已声明'}；样品映射：{data.metadata.rows.sample_mapping_status}。</p>
    <CsvDatasetPreview data={data} sourceNames={new Map([...session.records.map(record=>[record.id,displayName(record)] as const),
      ...w.sources.map(source=>[source.cube_id,source.display_name] as const)])}/></>}
  </section>}
  {w.stage==='results'&&(w.modelRuns.length>0||r?.run||r?.task)&&<ModelingResults key={session.projectId+':'+session.selectionEpoch} runId={modeling?r?.run?.id:undefined} resultError={modeling?r?.result_error:undefined}/>}
  {w.stage==='results'&&<PredictionPanel workflow={w}/>}
  {r?.task?.status==='failed'&&ownsStage&&<button type="button" disabled={disabled} onClick={w.retryStep}>重新配置本步</button>}
  <button type="button" disabled={disabled} onClick={()=>void w.refresh()}>刷新原配置／任务</button>
  {w.busy&&<p role="status">正在核验或处理…</p>}{w.notice&&<p role="status">{w.notice}</p>}{w.error&&<p role="alert">{w.error}</p>}{error&&<p role="alert">{error}</p>}
 </section>;
}
