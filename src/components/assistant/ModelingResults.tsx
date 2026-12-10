import {useEffect,useRef,useState} from 'react';
import {save} from '@tauri-apps/plugin-dialog';
import {csvModeling,type ModelFile,type ModelingResult} from './csv-modeling-api';
import {useCsvWorkflow} from './csv-workflow';
import {extractionValue} from './extraction-api';
import {requestError} from './sse';
import CsvSearchResults from './CsvSearchResults';

const groupingNames:Record<string,string>={sample:'按已确认样品分组',source:'按来源保守分组',independent:'逐行留出'};
const independenceNames:Record<string,string>={sample_mapping:'依据已确认样品映射',conservative_source_not_physical_independence:'按来源保守分组，不证明实物独立',explicit_row_declaration:'用户明确声明观测独立；后端仍检查已知依赖'};
export const groupingName=(value:string)=>groupingNames[value]??value;
export const independenceName=(value:string)=>independenceNames[value]??value;

// A result fragment inside the existing shared review area, with no composer or
// execution entry. Session IDs always come from the current session controller.
export default function ModelingResults({runId,resultError}:{runId?:string;resultError?:unknown}){
 const w=useCsvWorkflow(),session=w.session;
 const [selected,setSelected]=useState(runId??''),[data,setData]=useState<ModelingResult|null>(null),[error,setError]=useState(''),[busy,setBusy]=useState(false),[notice,setNotice]=useState('');
 const [reload,setReload]=useState(0);
 const serial=useRef(0),flight=useRef<symbol|null>(null),selectedRef=useRef(selected);selectedRef.current=selected;
 const unavailable=selected===runId&&!!resultError;
 useEffect(()=>{setSelected(runId??'');},[runId,session.selectionEpoch,w.tableId,w.stage]);
 useEffect(()=>{
  const ticket=++serial.current,epoch=session.currentEpoch();flight.current=null;setBusy(false);setData(null);setError('');setNotice('');
  const current=()=>ticket===serial.current&&session.isCurrentEpoch(epoch)&&selectedRef.current===selected;
  if(selected&&!unavailable){
   setBusy(true);
   void (async()=>{try{const sid=await session.ensureSession();if(!current())return;
    const value=await csvModeling.call<ModelingResult>('result',{session_id:sid,run_id:selected});
    if(current())setData(value);
   }catch(e){if(current())setError(requestError(e));}finally{if(current())setBusy(false);}})();
  }
  return()=>{serial.current++;};
 },[selected,unavailable,session.projectId,session.selectionEpoch,w.tableId,w.stage,reload]);
 async function download(filename:ModelFile){
  if(busy||flight.current||!data||unavailable)return;
  const lock=Symbol(),ticket=serial.current,epoch=session.currentEpoch(),id=selected;flight.current=lock;setBusy(true);setError('');setNotice('');
  const current=()=>ticket===serial.current&&selectedRef.current===id&&session.isCurrentEpoch(epoch);
  try{const destination=await save({defaultPath:filename});if(!destination||!current())return;
   const sid=await session.ensureSession();if(!current())return;
   await csvModeling.download(sid,id,filename,destination);
   if(current())setNotice('已保存经后端核验的 '+filename+' 副本。');
  }catch(e){if(current()){setData(null);setError(requestError(e));}}
  finally{if(flight.current===lock)flight.current=null;if(current())setBusy(false);}
 }
 const run=data?.record,modelName=run?w.modelMethods?.tasks[run.task]?.[run.model]??run.model:'';
 return <section aria-label="CSV 模型评价与产物">
  <h4>CSV 模型结果</h4>
  <label>当前会话已登记模型<select value={selected} disabled={busy||w.busy} onChange={e=>setSelected(e.target.value)}><option value="">选择模型结果</option>{w.modelRuns.map(v=><option key={v.id} value={v.id}>{v.name} · {w.modelMethods?.tasks[v.task]?.[v.model]??v.model}</option>)}</select></label>
  <button type="button" disabled={busy||w.busy||!selected||unavailable} onClick={()=>setReload(v=>v+1)}>重新读取原结果（不训练）</button>
  <p>这里只列出服务允许当前会话读取的 CSV 模型；刷新恢复的是活动草稿／任务，不代表完整任务历史。历史影像模型仍在原入口访问。</p>
  {unavailable&&<p role="alert">原任务回执保留，结果目前不可读：{extractionValue(resultError)}。请查询／核对原任务，不重新训练。</p>}
  {data&&run&&<>
   <h4>{run.name} · {modelName}</h4><button type="button" disabled={busy||w.busy} onClick={()=>w.enterPrediction(run.id)}>使用该模型预测新数据</button>
   {data.search&&<CsvSearchResults report={data.search}/>}
   <p>输入 CSV：{w.tables.find(t=>t.id===run.table_id)?.name??run.table_id}；{run.task==='classification'?'闭集分类':'回归'}。原任务：{run.task_id}。</p>
   <p>训练 {data.split.train_row_ids.length} 条观测，测试 {data.split.test_row_ids.length} 条观测；{groupingName(data.split.grouping)}；{independenceName(data.split.independence)}。观测数不等同实物样品数。</p>
   <p>规则：{data.split.rule}；随机种子：{data.split.seed}；划分文件 SHA256：{run.split_sha256}。</p>
   {data.preprocessing&&<section aria-label="训练链冻结状态"><h4>训练集内拟合的实际冻结状态</h4><p>{data.preprocessing.input_n_features} → {data.preprocessing.output_n_features} 个特征；轴：{data.preprocessing.input_axis.axis_kind} → {data.preprocessing.output_axis.axis_kind}；拟合范围：训练集；测试集只变换。</p><p>状态摘要：{data.preprocessing.state_sha256}；变换指纹：{data.preprocessing.transform_fingerprint}；split_id：{data.preprocessing.split_id}。</p><p>完整训练统计量、PCA 均值／分量和 MSC 参考谱随模型归档，可下载 preprocessing.json；PC 名称不能替代实际状态身份。</p></section>}
   <div className="spectral-preview"><table><caption>训练／测试分别评价</caption><thead><tr><th>指标</th><th>训练</th><th>测试</th></tr></thead><tbody>{[...new Set([...Object.keys(data.evaluation.metrics.train??{}),...Object.keys(data.evaluation.metrics.test??{})])].map(k=><tr key={k}><th>{k}</th><td>{String(data.evaluation.metrics.train?.[k]??'未定义')}</td><td>{String(data.evaluation.metrics.test?.[k]??'未定义')}</td></tr>)}</tbody></table></div>
   <p>分数定义：{data.evaluation.score_definition}；{data.evaluation.score_note}</p>
   {!!data.evaluation.score_columns?.length&&<p>分数列对应训练类别编码：{data.evaluation.score_columns.map(v=>`${v.column} → ${v.class_code}${data.evaluation.class_names?.[v.class_code]?'（'+data.evaluation.class_names[v.class_code]+'）':''}`).join('；')}。</p>}
   <div className="spectral-preview"><table><caption>真实逐行结果前 {data.preview.length} 条（按原字符串展示；未知样品保持空）</caption><thead><tr>{Object.keys(data.preview[0]??{}).map(k=><th key={k}>{k}</th>)}</tr></thead><tbody>{data.preview.map((row,i)=><tr key={i}>{Object.keys(data.preview[0]??{}).map(k=><td key={k}>{row[k]}</td>)}</tr>)}</tbody></table></div>
   <details><summary>输入、有效参数及训练内部拟合记录</summary><pre>{JSON.stringify({input:run.input,parameters:run.config,implementation:run.implementation,training:data.training,grouping_scope:data.split.grouping_scope,excluded:data.split.excluded},null,2)}</pre></details>
   <details><summary>只读冻结行清单</summary><pre>{JSON.stringify({train_row_ids:data.split.train_row_ids,test_row_ids:data.split.test_row_ids},null,2)}</pre></details>
   <div className="guide-actions">{data.files.map(filename=><button type="button" key={filename} disabled={busy||w.busy} onClick={()=>void download(filename)}>下载 {filename}</button>)}</div>
   <p>下载模型用于保存产物；可在第七步使用已保存模型预测新数据；不重新训练。</p>
  </>}
  {busy&&<p role="status">正在读取／下载实际模型产物…</p>}{notice&&<p role="status">{notice}</p>}{error&&<p role="alert">结果文件不可读：{error}。原任务状态不因此改写；请查询／核对，不重新训练。</p>}
 </section>;
}
