import {useState} from 'react';
import {open,save} from '@tauri-apps/plugin-dialog';
import {useCsvWorkflow} from './csv-workflow';
import {predictionApi,type PredictionFile} from './prediction-api';
import {requestError} from './sse';
import {extractionValue} from './extraction-api';

function PredictionError({error,fallback}:{error:unknown;fallback:string}){
 const detail=error&&typeof error==='object'&&'detail' in error&&typeof error.detail==='string'?error.detail:'';
 return <><p role="alert">{detail||fallback}</p>
  <details className="csv-missing-detail"><summary>查看原始错误详情</summary><pre>{JSON.stringify(error,null,2)}</pre></details></>;
}

export function PredictionInputs({workflow:w}:{workflow:ReturnType<typeof useCsvWorkflow>}){
 const p=w.prediction;
 const [error,setError]=useState('');
 if(!p)return null;
 const disabled=p.fixed||p.busy;
 async function pick(kind:'csv'|'envi'|'regions'){
  const epoch=w.session.currentEpoch();setError('');
  try{const value=await open({multiple:kind==='envi',filters:[{name:kind,extensions:[kind==='csv'?'csv':kind==='envi'?'hdr':'json']}]});
   if(!value||!w.session.isCurrentEpoch(epoch))return;
   if(kind==='envi')p.setPaths(Array.isArray(value)?value:[value]);else if(kind==='csv')p.setPath(String(value));else p.setRegionsPath(String(value));
  }catch(e){setError(requestError(e));}
 }
 function template(level:'raw'|'model_entry'){
  const m=p.model;if(!m)return;const axis=level==='raw'?m.raw_axis:m.input_axis;
  p.setMapping(JSON.stringify({feature_columns:Array.isArray(axis.names)?axis.names:Array.from({length:Number(axis.feature_count)},(_,i)=>'x_'+i),
   axis,values:level==='raw'?m.raw_values:m.input_values,input_level:level,
   transform_fingerprint:level==='raw'?m.raw_transform:m.input_transform},null,2));
 }
 return <section aria-label="新数据预测输入"><h3>已保存模型预测</h3>
  <button type="button" disabled={p.busy} onClick={()=>void p.refresh()}>刷新项目模型与原预测</button>
  <label>项目内成功模型<select value={p.modelId} disabled={disabled} onChange={e=>p.choose(e.target.value)}><option value="">选择模型</option>{p.models.map(m=><option value={m.id} key={m.id}>{m.name} · {m.task==='classification'?'分类':'回归'} · {m.model}</option>)}</select></label>
  {!!p.unavailable.length&&<details><summary>不可用的模型及原因</summary>{p.unavailable.map(m=><p key={m.id}>{m.id}：{m.reason}</p>)}</details>}
  {p.model&&<><p>来自原训练对话的模型只读复用；新任务归当前对话。</p>
  <fieldset disabled={disabled}><legend>新输入</legend><label>输入类型<select value={p.kind} onChange={e=>p.setKind(e.target.value as typeof p.kind)}>
   <option value="csv" disabled={!p.model.capabilities.csv}>外部无标签 CSV</option><option value="table" disabled={!p.model.capabilities.csv}>项目规范 CSV</option><option value="envi" disabled={!p.model.capabilities.envi}>未标注 ENVI</option></select></label>
   {!p.model.capabilities.csv&&<p>{p.model.capabilities.csv_reason}</p>}
   {!p.model.capabilities.envi&&<p>{p.model.capabilities.envi_reason}</p>}
   {p.kind==='csv'&&<><label>CSV 路径<input value={p.path} onChange={e=>p.setPath(e.target.value)}/></label><button type="button" onClick={()=>void pick('csv')}>选择预测 CSV</button>
    <p>不需要目标、批次或样品列。请核对有序特征列、数值语义与处理入口；模板只复制模型要求，不证明新输入已满足。</p>
    <button type="button" onClick={()=>template('raw')}>填写原始入口映射模板</button><button type="button" onClick={()=>template('model_entry')}>填写模型入口映射模板</button>
    <label>输入映射 JSON<textarea rows={6} value={p.mapping} onChange={e=>p.setMapping(e.target.value)} placeholder="可填写映射，或发送后向助手补充缺少信息"/></label></>}
   {p.kind==='table'&&<label>规范 CSV<select value={p.tableId} onChange={e=>p.setTableId(e.target.value)}><option value="">请选择</option>{w.tables.filter(t=>t.storage_kind==='csv_v3').map(t=><option key={t.id} value={t.id}>{t.name}</option>)}</select></label>}
   {p.kind==='envi'&&<><button type="button" onClick={()=>void pick('envi')}>选择 ENVI 头文件（可多选）</button><p>{p.paths.join('\n')||'尚未选择'}</p>
    <p>按训练定义 {p.model.extraction?.method} 生成观测；原始读取，不自动除以 scale_factor。</p>
    <label>头文件未声明时的波长单位<select value={p.unit} onChange={e=>p.setUnit(e.target.value)}><option value="">使用头文件声明</option><option value="nm">nm</option><option value="um">μm</option></select></label>
    {!['specified_pixels','stride'].includes(p.model.extraction?.method??'')&&<><label>无标签区域文件<input value={p.regionsPath} onChange={e=>p.setRegionsPath(e.target.value)}/></label><button type="button" onClick={()=>void pick('regions')}>选择区域 JSON</button><p>prediction-regions/1：每影像的 header_path、shape 和有序 regions；区域只含 region_id、op、geometry，不含类别。</p></>}
   </>}
  </fieldset>
  <button type="button" disabled={disabled} onClick={()=>w.session.setContent('请使用已选择的保存模型预测新输入，核对特征和处理方式；缺少信息请询问。')}>将预测需求填入主输入框</button></>}
  {error&&<p role="alert">{error}</p>}
 </section>;
}

export default function PredictionPanel({workflow:w}:{workflow:ReturnType<typeof useCsvWorkflow>}){
 const p=w.prediction;const [downloadError,setDownloadError]=useState(''),[downloading,setDownloading]=useState(false);
 if(!p)return null;
 const r=p.binding,d=r?.draft,result=r?.prediction;
 const pending=!!d?.proposal.length||!!d?.fields.some(f=>f.verification==='proposed');
 const editBlocked=p.busy||!w.session.canSend||!!w.session.state.pending;
 async function download(filename:PredictionFile){
  if(!result)return;const epoch=w.session.currentEpoch();setDownloading(true);setDownloadError('');
  try{const destination=await save({defaultPath:filename});if(!destination||!w.session.isCurrentEpoch(epoch))return;
   const sid=await w.session.ensureSession();await predictionApi.download(sid,result.record.id,filename,destination);
  }catch(e){if(w.session.isCurrentEpoch(epoch))setDownloadError(requestError(e));}finally{if(w.session.isCurrentEpoch(epoch))setDownloading(false);}
 }
 return <section aria-label="新数据预测核对与结果"><h4>使用保存模型预测新数据</h4>
  {!r&&<p>在右侧选择项目模型和新输入，将需求填入主输入框发送；预测不会重新训练。</p>}
  {r&&<><p>{r.model.name} · {r.model.task==='classification'?'闭集分类':'连续回归'} · {r.model.protocol}；输入：{r.source.kind}。</p>
   <details><summary>完整特征生成与冻结处理证据</summary><pre>{JSON.stringify({input:r.source,model:r.model},null,2)}</pre></details>
   {d&&!r.task&&<><p>{d.question}</p>{d.proposal.length>0&&<section aria-label="本轮待接受更新">
    <h4>本轮待接受更新</h4><ul>{d.proposal.map(p=><li key={p.field}><strong>{p.label}</strong>：{p.action==='clear'?'清除':extractionValue(p.value)}</li>)}</ul>
   </section>}
    <details><summary>当前参数</summary><pre>{JSON.stringify(d.fields,null,2)}</pre></details>
    {r.input_error&&<PredictionError error={r.input_error} fallback="无法核验预测输入，请检查当前配置。"/>}
    {p.textDirty&&<p>输入框修改尚未核验。请发送修改，或清空后重新核验；不会执行旧配置。</p>}
    <button type="button" disabled={editBlocked||!!w.session.content.trim()||p.textDirty||!pending||!r.draft_token} onClick={()=>void p.action('accept-answer')}>接受预测参数回答</button>
    <button type="button" disabled={editBlocked||!!w.session.content.trim()||p.textDirty||pending||!r.review_token||p.uncertain} onClick={()=>void p.action('commit')}>明确执行新数据预测</button>
    <button type="button" disabled={editBlocked||p.uncertain} onClick={()=>void p.action('review')}>重新核验预测配置</button>
    <button type="button" disabled={editBlocked||p.uncertain} onClick={()=>void p.action('cancel-draft')}>取消未执行预测草稿</button>
   </>}
   {(r.task||p.uncertain||p.busy)&&<section aria-label="原预测任务"><p>原预测状态：{r.task?.status??'提交中或响应未确认'}；{r.task?.task_id??r.operation_ref}</p>
    <button type="button" disabled={p.busy} onClick={()=>void p.action('task')}>查询原预测任务</button><button type="button" disabled={p.busy} onClick={()=>void p.action('reconcile')}>核对原预测证据</button>
    {(p.busy||r.task?.status==='running')&&<button type="button" onClick={()=>void p.cancel()}>请求停止原预测</button>}
    {r.task?.status==='needs_reconciliation'&&<button type="button" disabled={p.busy} onClick={()=>void p.action('abandon')}>确认放弃无法核对的原预测</button>}
   </section>}
   {r.result_error&&<><PredictionError error={r.result_error} fallback="无法读取预测结果。"/><p>原回执保留，请核对，不自动重算。</p></>}
  </>}
  {result&&<><h4>预测完成：{result.record.observations} 条观测</h4><p>未提供真值，不计算评价指标。分数定义：{result.record.score_definition}；{result.record.score_note}</p>
   <div className="spectral-preview"><table><thead><tr>{Object.keys(result.preview[0]??{}).map(k=><th key={k}>{k}</th>)}</tr></thead><tbody>{result.preview.map((row,i)=><tr key={i}>{Object.entries(row).map(([k,v])=><td key={k}>{v||'未知／空'}</td>)}</tr>)}</tbody></table></div>
   {result.record.visuals.map(v=><figure key={v.image}><img src={v.png} alt={result.record.task==='regression'?'连续回归数值图':'类别显示编码图'}/><figcaption>{v.source_id}{v.scale&&`；数值颜色范围 ${v.scale.minimum}–${v.scale.maximum} ${v.scale.unit??''}`}</figcaption></figure>)}
   {result.record.display_mapping.length>0&&<p>图像编码：{result.record.display_mapping.map(c=>`${c.image_value} → ${c.class_code}（${c.name}）`).join('；')}；空白不代表未知材料。</p>}
   <div className="guide-actions">{result.files.map(file=><button type="button" key={file} disabled={downloading} onClick={()=>void download(file)}>下载预测 {file}</button>)}</div>
  </>}
  {r?.task&&['succeeded','failed'].includes(r.task.status)&&<button type="button" disabled={p.busy||p.uncertain} onClick={p.newPrediction}>新建独立预测（保留原结果）</button>}
  {!!p.history.length&&<details><summary>当前对话的独立预测任务</summary>{p.history.map(t=><button type="button" key={t.task_id} disabled={p.busy||p.uncertain||!!r&&!r.task} onClick={()=>void p.view(t.operation_ref)}>{t.task_id} · {t.status}</button>)}</details>}
  {p.error&&<p role="alert">{p.error}</p>}{downloadError&&<p role="alert">{downloadError}</p>}
 </section>;
}
