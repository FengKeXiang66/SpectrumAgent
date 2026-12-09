import {useEffect,useRef,useState} from 'react';
import {save} from '@tauri-apps/plugin-dialog';
import type {AssistantSession} from './useSession';
import {useCsvWorkflow} from './csv-workflow';
import {extractionValue} from './extraction-api';
import {spectralTables} from './spectral-table-api';
import {requestError} from './sse';

type DatasetView={metadata:{matrix:{shape:number[];precision:string};axis:{axis_kind:string;feature_count:number};missing:unknown;targets:{kind:string;missing_count:number};rows:{sample_mapping_status:string;batch_ids:(string|null)[]};csv:{feature_columns:string[]}};
 preview:{info:Record<string,string|number|null>;features:string[]}[]};
const statuses:Record<string,string>={registered:'已受理，尚未开始',running:'执行中',needs_reconciliation:'结果待核对',succeeded:'已完成',failed:'执行失败'};

// Shared review/results only. Selection and operators live in the existing sidebar;
// natural language and follow-up answers use the single main composer.
export default function ExtractionPanel({session}:{session:AssistantSession}){
 const w=useCsvWorkflow(),r=w.bound?.review;
 const [data,setData]=useState<DatasetView|null>(null),[error,setError]=useState(''),[loading,setLoading]=useState(false);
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
  <h3>{w.bound?.mode==='csv'?'CSV 预处理':'光谱提取'} · 参数与原任务</h3>
  {!r&&<p>在右侧“引导与算子”选择输入和方法，编辑主输入框后发送。缺少参数可继续在主输入框回答。</p>}
  {r?.draft&&!r.task&&<section aria-label="当前参数核对">
   <p>固定输入：{r.inputs?.map(i=>i.display_name+'（已保存标注 '+i.annotation_version_id?.slice(0,8)+'）').join('、')||w.tables.find(t=>t.id===r.input?.table_id)?.name||'指定 CSV'}</p>
   {r.input&&<details><summary>固定 CSV 内容身份</summary><pre>{extractionValue(r.input)}</pre></details>}
   <dl>{r.draft.fields.map(f=><div key={f.field}><dt>{f.label}</dt><dd>{extractionValue(f.value)}{f.verification==='stale'?'（已失效，不会执行）':f.verification==='proposed'?'（建议未接受）':''}{f.source&&<small> · 参数来源：{f.source}</small>}</dd></div>)}</dl>
   <p style={{whiteSpace:'pre-wrap'}}>{r.draft.question}</p>
   {!!r.input_error&&<p role="alert">实际输入／步骤核验失败：{extractionValue(r.input_error)}。原原因保留；可修改参数或取消草稿，不会执行。</p>}
   {!!r.draft.proposal.length&&<><h4>本轮待接受更新</h4><ul>{r.draft.proposal.map(p=><li key={p.field}>{p.label}：{p.action==='clear'?'清除':extractionValue(p.value)}</li>)}</ul>
    <button type="button" disabled={disabled||w.dirty||!r.draft_token||w.mode!==w.bound?.mode} onClick={()=>void w.action('accept-answer')}>接受以上回答与建议</button></>}
   <p>主输入框有未发送修改时执行按钮停用。补参或改参请使用下方主输入框。ready 只表示参数完整；建议和回答不会自动执行。</p>
   <button type="button" disabled={disabled||w.dirty||w.uncertain||w.mode!==w.bound?.mode||!!session.content.trim()||!r.review_token||r.draft.status!=='ready'} onClick={()=>void w.action('commit')}>明确执行并保存新 CSV</button>
   <button type="button" disabled={disabled||w.uncertain} onClick={()=>void w.action('cancel-draft')}>取消原未执行草稿</button>
  </section>}
  {w.dirty&&r&&<p role="status">输入、方法或步骤已编辑，原执行绑定已停用。请先明确取消原未执行草稿，重新发送核验新配置。</p>}
  {(r?.task||w.uncertain)&&<section><h4>{w.uncertain?'执行响应尚未确认':statuses[r?.task?.status??'']??r?.task?.status}</h4>
   <p>保留原任务身份；查询／核对不重新计算。</p>
   <button type="button" disabled={disabled} onClick={()=>void w.action('task')}>查询原任务</button>
   <button type="button" disabled={disabled} onClick={()=>void w.action('reconcile')}>核对原任务结果</button>
   {r?.task?.error&&<p role="alert">{extractionValue(r.task.error)}</p>}
   {!!r?.task?.result&&<details><summary>原任务结果与失败原因</summary><p>{extractionValue(r.task.result)}</p></details>}
  </section>}
  {r?.dataset&&<section><h4>{r.dataset.name}</h4><p>{r.dataset.n_samples} 条观测 · {r.dataset.n_bands} 个特征；观测数不代表真实样品数。</p>
   {r.input&&<p>特征数变化：{w.tables.find(t=>t.id===r.input?.table_id)?.n_bands??'见父元数据'} → {r.dataset.n_bands}。实际轴及缺失统计可在“查看数据集与统计”核对。</p>}
   <button type="button" disabled={disabled} onClick={()=>w.useCsv(r.dataset!.id)}>使用该 CSV 进行预处理</button>
   <button type="button" disabled={disabled} onClick={()=>void resultAction()}>查看数据集与统计</button>
   <button type="button" disabled={disabled} onClick={()=>void resultAction('data.csv')}>下载 CSV</button>
   <button type="button" disabled={disabled} onClick={()=>void resultAction('metadata.json')}>下载元数据</button>
   {data&&<><p>轴：{data.metadata.axis.axis_kind} · {data.metadata.axis.feature_count} 特征；精度：{data.metadata.matrix.precision}；目标：{data.metadata.targets.kind}，缺目标 {data.metadata.targets.missing_count} 行；采集批次{data.metadata.rows.batch_ids.some(v=>v===null)?'含未知':'已声明'}；样品映射：{data.metadata.rows.sample_mapping_status}。</p>
    <p>缺失及无穷统计：{extractionValue(data.metadata.missing)}</p>
    <div className="spectral-preview"><table><caption>实际重读前 {data.preview.length} 条观测（保留数值字符串）</caption>
     <thead><tr>{['观测','来源','区域','样品','批次','分组','行','列','目标',...data.metadata.csv.feature_columns].map(k=><th key={k}>{k}</th>)}</tr></thead>
     <tbody>{data.preview.map((v,i)=><tr key={i}>{['row_id','source_id','region_id','sample_id','batch_id','group_id','row','col','y'].map(k=><td key={k}>{v.info[k]??'未知／空'}</td>)}{v.features.map((n,j)=><td key={j}>{n}</td>)}</tr>)}</tbody></table></div></>}
  </section>}
  {r?.task&&['succeeded','failed'].includes(r.task.status)&&<button type="button" disabled={disabled} onClick={w.fresh}>保留原结果，开始新的配置</button>}
  <button type="button" disabled={disabled} onClick={()=>void w.refresh()}>刷新原配置／任务</button>
  {w.busy&&<p role="status">正在核验或处理…</p>}{w.notice&&<p role="status">{w.notice}</p>}{w.error&&<p role="alert">{w.error}</p>}{error&&<p role="alert">{error}</p>}
 </section>;
}
