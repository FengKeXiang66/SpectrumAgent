import {useEffect,useRef,useState} from 'react';
import {save} from '@tauri-apps/plugin-dialog';
import type {AssistantSession} from './useSession';
import {useCsvWorkflow} from './csv-workflow';
import {extractionValue} from './extraction-api';
import {spectralTables} from './spectral-table-api';
import {requestError} from './sse';
import ModelingResults,{groupingName,independenceName} from './ModelingResults';
import type {TrainingOp} from './csv-modeling-api';

type DatasetView={metadata:{matrix:{shape:number[];precision:string};axis:{axis_kind:string;feature_count:number};missing:unknown;targets:{kind:string;missing_count:number};rows:{sample_mapping_status:string;batch_ids:(string|null)[]};csv:{feature_columns:string[]}};
 preview:{info:Record<string,string|number|null>;features:string[]}[]};
const statuses:Record<string,string>={registered:'已受理，尚未开始',running:'执行中',needs_reconciliation:'结果待核对',succeeded:'已完成',failed:'执行失败'};

// Shared review/results only. Selection and operators live in the existing sidebar;
// natural language and follow-up answers use the single main composer.
export default function ExtractionPanel({session}:{session:AssistantSession}){
 const w=useCsvWorkflow(),r=w.bound?.review;
 const [data,setData]=useState<DatasetView|null>(null),[error,setError]=useState(''),[loading,setLoading]=useState(false);
 const [declaration,setDeclaration]=useState<string|null>(null);
 const modeling=w.bound?.mode==='modeling',declarationKey=r?.operation_ref+':'+r?.draft?.revision;
 const declarationRequired=modeling&&!!(r?.draft?.proposal.some(p=>p.field==='independent_rows_confirmed'&&p.value===true&&p.action!=='clear')||r?.draft?.fields.some(f=>f.field==='independent_rows_confirmed'&&f.value===true&&f.verification==='proposed'));
 const modelTask=r?.draft?.fields.find(f=>f.field==='task')?.value;
 const proposedTask=r?.draft?.proposal.find(p=>p.field==='task'&&p.action!=='clear')?.value??modelTask;
 function fieldValue(field:string,value:unknown,task:unknown=modelTask){
  if(modeling&&field==='model'&&(task==='classification'||task==='regression')&&typeof value==='string')return w.modelMethods?.tasks[task]?.[value as 'pls'|'svm'|'rf']??extractionValue(value);
  if(modeling&&field==='grouping'&&typeof value==='string')return groupingName(value);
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
  <h3>{modeling?'CSV 分类／回归建模':w.bound?.mode==='csv'?'CSV 预处理':w.bound?'光谱提取':w.mode==='modeling'?'CSV 分类／回归建模':'CSV 主流程'} · 参数与原任务</h3>
  {!r&&<p>在右侧“引导与算子”选择输入和方法，编辑主输入框后发送。缺少参数可继续在主输入框回答。</p>}
  {r?.draft&&!r.task&&<section aria-label="当前参数核对">
   <p>固定输入：{r.inputs?.map(i=>i.display_name+'（已保存标注 '+i.annotation_version_id?.slice(0,8)+'）').join('、')||w.tables.find(t=>t.id===r.input?.table_id)?.name||'指定 CSV'}</p>
   {r.input&&<details><summary>固定 CSV 内容身份</summary><pre>{extractionValue(r.input)}</pre></details>}
   <dl>{r.draft.fields.filter(f=>f.field!=='frozen_split').map(f=><div key={f.field}><dt>{f.label}</dt><dd>{fieldValue(f.field,f.value)}{f.verification==='stale'?'（已失效，不会执行）':f.verification==='proposed'?'（建议未接受）':''}{f.source&&<small> · 参数来源：{f.source}</small>}</dd></div>)}</dl>
   {modeling&&r.draft.fit_note&&<p>拟合范围：仅训练集。{r.draft.fit_note}</p>}
   {modeling&&r.draft.split_summary&&<section aria-label="服务端冻结划分审阅"><h4>{r.review_token&&r.draft.status==='ready'&&!w.dirty&&!w.textDirty?'实际冻结划分（只读）':'原修订冻结划分（待重新核验，不可执行）'}</h4><p>训练 {r.draft.split_summary.train_rows} 条观测；测试 {r.draft.split_summary.test_rows} 条观测；{groupingName(r.draft.split_summary.grouping)}；{independenceName(r.draft.split_summary.independence)}。</p><p>划分摘要 SHA256：{r.draft.split_summary.sha256}。</p><p>排除记录：{r.draft.split_summary.excluded.length?extractionValue(r.draft.split_summary.excluded):'无'}。按组比例不等于最终观测比例，执行使用服务端冻结行清单，前端不重新划分。</p></section>}
   <p style={{whiteSpace:'pre-wrap'}}>{r.draft.question}</p>
   {!!r.input_error&&<p role="alert">实际输入／{modeling?'建模或划分':'步骤'}核验失败：{extractionValue(r.input_error)}。原原因保留，不作为普通缺参或提供强制继续；可修改参数或取消草稿，不会执行。</p>}
   {!!r.draft.proposal.length&&<><h4>本轮待接受更新</h4><ul>{r.draft.proposal.map(p=><li key={p.field}>{p.label}：{p.action==='clear'?'清除':fieldValue(p.field,p.value,proposedTask)}</li>)}</ul></>}
   {declarationRequired&&<label><input type="checkbox" disabled={disabled||w.dirty||w.textDirty} checked={declaration===declarationKey} onChange={e=>setDeclaration(e.target.checked?declarationKey:null)}/>本人明确声明此适用表格的观测独立；不是接受 AI 代为确认，也不能绕过已知重复实物或影像依赖。</label>}
   {(!!r.draft.proposal.length||r.draft.fields.some(f=>f.verification==='proposed'))&&<button type="button" disabled={disabled||w.dirty||w.textDirty||!!session.content.trim()||!r.draft_token||w.mode!==w.bound?.mode||(declarationRequired&&declaration!==declarationKey)} onClick={()=>void w.action('accept-answer')}>接受以上回答与建议</button>}
   <p>主输入框有未发送修改时执行按钮停用。补参或改参请使用下方主输入框。ready 只表示参数完整；建议和回答不会自动执行。</p>
   {w.textDirty&&<p role="status">主输入文字已修改，旧执行绑定停用。请发送修改并接受更新；若清除了文字，请重新核验当前配置。</p>}
   <button type="button" disabled={disabled||w.dirty||w.uncertain||w.mode!==w.bound?.mode||!!session.content.trim()} onClick={()=>void w.action('review')}>重新核验当前配置</button>
   <button type="button" disabled={disabled||w.dirty||w.textDirty||w.uncertain||w.mode!==w.bound?.mode||!!session.content.trim()||!r.review_token||!!r.input_error||r.draft.status!=='ready'||(modeling&&!r.draft.split_summary)} onClick={()=>void w.action('commit')}>{modeling?'明确训练并保存模型与评价':'明确执行并保存新 CSV'}</button>
   <button type="button" disabled={disabled||w.uncertain} onClick={()=>void w.action('cancel-draft')}>取消原未执行草稿</button>
  </section>}
  {w.dirty&&r&&<p role="status">输入、方法、步骤或建模配置已编辑，原执行绑定已停用。请先明确取消原未执行草稿，重新发送核验新配置；已受理任务保留原引用。</p>}
  {(r?.task||w.uncertain)&&<section><h4>{w.uncertain?'执行响应尚未确认':statuses[r?.task?.status??'']??r?.task?.status}</h4>
   <p>保留原任务身份；查询／核对不重新计算。</p>
   <button type="button" disabled={disabled} onClick={()=>void w.action('task')}>查询原任务</button>
   <button type="button" disabled={disabled} onClick={()=>void w.action('reconcile')}>核对原任务结果</button>
   {r?.task?.error&&<p role="alert">{extractionValue(r.task.error)}</p>}
   {!!r?.task?.result&&<details><summary>原任务结果与失败原因</summary><p>{extractionValue(r.task.result)}</p></details>}
  </section>}
  {modeling&&!!r?.result_error&&<p role="alert">原任务回执保留；结果文件不可读：{extractionValue(r.result_error)}。请查询／核对原任务，不重新训练。</p>}
  {r?.dataset&&<section><h4>{r.dataset.name}</h4><p>{r.dataset.n_samples} 条观测 · {r.dataset.n_bands} 个特征；观测数不代表真实样品数。</p>
   {r.input&&<p>特征数变化：{w.tables.find(t=>t.id===r.input?.table_id)?.n_bands??'见父元数据'} → {r.dataset.n_bands}。实际轴及缺失统计可在“查看数据集与统计”核对。</p>}
   <button type="button" disabled={disabled} onClick={()=>w.useCsv(r.dataset!.id)}>使用该 CSV 进行预处理</button>
   <button type="button" disabled={disabled} onClick={()=>w.useModeling(r.dataset!.id)}>使用该 CSV 建模（无需预处理）</button>
   <button type="button" disabled={disabled} onClick={()=>void resultAction()}>查看数据集与统计</button>
   <button type="button" disabled={disabled} onClick={()=>void resultAction('data.csv')}>下载 CSV</button>
   <button type="button" disabled={disabled} onClick={()=>void resultAction('metadata.json')}>下载元数据</button>
   {data&&<><p>轴：{data.metadata.axis.axis_kind} · {data.metadata.axis.feature_count} 特征；精度：{data.metadata.matrix.precision}；目标：{data.metadata.targets.kind}，缺目标 {data.metadata.targets.missing_count} 行；采集批次{data.metadata.rows.batch_ids.some(v=>v===null)?'含未知':'已声明'}；样品映射：{data.metadata.rows.sample_mapping_status}。</p>
    <p>缺失及无穷统计：{extractionValue(data.metadata.missing)}</p>
    <div className="spectral-preview"><table><caption>实际重读前 {data.preview.length} 条观测（保留数值字符串）</caption>
     <thead><tr>{['观测','来源','区域','样品','批次','分组','行','列','目标',...data.metadata.csv.feature_columns].map(k=><th key={k}>{k}</th>)}</tr></thead>
     <tbody>{data.preview.map((v,i)=><tr key={i}>{['row_id','source_id','region_id','sample_id','batch_id','group_id','row','col','y'].map(k=><td key={k}>{v.info[k]??'未知／空'}</td>)}{v.features.map((n,j)=><td key={j}>{n}</td>)}</tr>)}</tbody></table></div></>}
  </section>}
  {(modeling||w.mode==='modeling')&&<ModelingResults key={session.projectId+':'+session.selectionEpoch} runId={modeling?r?.run?.id:undefined} resultError={modeling?r?.result_error:undefined}/>}
  {r?.task&&['succeeded','failed'].includes(r.task.status)&&<button type="button" disabled={disabled} onClick={w.fresh}>保留原结果，开始新的配置</button>}
  <button type="button" disabled={disabled} onClick={()=>void w.refresh()}>刷新原配置／任务</button>
  {w.busy&&<p role="status">正在核验或处理…</p>}{w.notice&&<p role="status">{w.notice}</p>}{w.error&&<p role="alert">{w.error}</p>}{error&&<p role="alert">{error}</p>}
 </section>;
}
