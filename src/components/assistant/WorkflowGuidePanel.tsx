import {useState} from 'react';
import type {AssistantSession} from './useSession';
import {guideFill,guideUndo,operatorGroups,workflowGuide,currentWorkflowGuide,type GuideAction,type GuideFill,type GuideTaskStatuses} from './workflow-guide';
import {useCsvWorkflow,csvOperators,csvStepLabel,type CsvOp} from './csv-workflow';
import {extractionMethods,type ExtractionMethod} from './extraction-api';

export function GuideActions({items,disabled,fill}:{items:GuideAction[];disabled:boolean;fill(prompt:string):void}){
 return <div className="guide-actions">{items.map(item=><button type="button" key={item.label} disabled={disabled} onClick={()=>fill(item.prompt)}><span>{item.label}</span>{item.badge&&<small>{item.badge}</small>}</button>)}</div>;
}
export default function WorkflowGuidePanel({session,tasks,onFill}:{session:AssistantSession;tasks?:GuideTaskStatuses;onFill(prompt:string):void}){
 const w=useCsvWorkflow();const [lastFill,setLastFill]=useState<GuideFill|null>(null);
 const legacy=workflowGuide(session,tasks),editing=legacy.stage==='training_draft_incomplete'||legacy.stage==='training_draft_ready';
 const disabled=w.busy||!session.canSend||!!session.state.pending;
 const table=w.tables.find(t=>t.id===w.tableId),review=w.bound?.review;
 const fixed=!!review?.task&&!['succeeded','failed'].includes(review.task.status)||w.uncertain;
 const {steps,note}=currentWorkflowGuide({mode:w.mode,savedInput:w.selected.some(id=>w.sources.some(s=>s.cube_id===id&&s.annotation_version_id)),
  csvInput:table?.storage_kind==='csv_v3',taskStatus:w.bound?.mode===w.mode?review?.task?.status:undefined,ready:w.bound?.mode===w.mode&&review?.draft?.status==='ready'});
 const previous=guideUndo(session.content,lastFill);
 const fill=(prompt:string)=>{setLastFill(guideFill(session.content,prompt,lastFill));onFill(prompt);};
 function reason(op:CsvOp){
  if(!table||table.storage_kind!=='csv_v3')return '请选择规范 CSV；历史 NPZ 只读，需明确另存为 CSV';
  if(!w.inputFacts)return '正在核验实际 CSV 元数据；读取失败时请刷新原配置';
  const {axis,values}=w.inputFacts;
  if(['crop','resample','savgol'].includes(op)&&(axis.axis_kind!=='wavelength'||!['nm','um','µm','μm'].includes(axis.wavelength_unit??'')))return '需要已知的物理波长轴；未知轴或分量轴不适用';
  const waves=(axis.wavelengths??[]).map(v=>v*(axis.wavelength_unit==='nm'?1:1000));
  if(op==='savgol'&&!w.steps.some(s=>s.op==='resample')&&waves.some((v,i,a)=>i>1&&Math.abs((v-a[i-1])-(a[1]-a[0]))>Math.max(1e-10,Math.abs(a[1]-a[0])*1e-8)))return 'SG 需要等间距波长；可先添加重采样，再添加 SG，执行时逐步核验';
  if(op==='absorbance'&&(values.quantity!=='reflectance'||![null,1].includes(values.scale)||![null,0].includes(values.offset)||!['reflectance','preprocessed'].includes(values.stage)||w.steps.some(s=>['snv','l2','continuum','absorbance'].includes(s.op))))return '吸光度需要明确的当前反射率输入；已有步骤可能改变数值含义';
  return '';
 }
 function ordered(next:typeof w.steps){w.changeSteps(next);fill(`请对所选 CSV 按以下顺序处理：${next.map((s,i)=>`${i+1}. ${csvStepLabel(s)}`).join(' → ')}，缺少参数请询问我，保存为新 CSV。`);}
 if(!session.projectId)return <p>请先创建或选择项目。</p>;
 return <div className="workflow-guide" data-stage={w.mode}>
  <label>主输入框用途<select aria-label="当前工作阶段" value={w.mode} disabled={disabled} onChange={e=>w.setMode(e.target.value as typeof w.mode)}>
   <option value="chat">普通对话／历史影像实验</option><option value="extraction">光谱提取 → CSV</option><option value="csv">CSV 无拟合预处理 → 新 CSV</option></select></label>
  <ol className="guide-progress" aria-label="CSV 主流程">{steps.map(s=><li key={s.label} data-status={s.status} aria-current={s.status==='current'?'step':undefined}><span>{s.status==='done'?'✓':s.status==='current'?'●':'○'}</span>{s.label}</li>)}</ol>
  <section className="guide-priority"><h3>当前阶段</h3><p className="guide-note">{note}</p></section>
  {session.content===lastFill?.prompt&&<div className="guide-fill-note"><span>已填入主输入框，可编辑后发送；未自动执行。</span>{previous!==undefined&&<button type="button" disabled={disabled} onClick={()=>{onFill(previous);setLastFill(null);}}>撤销</button>}</div>}
  {w.mode==='extraction'&&<section aria-label="提取输入与算子">
   <h3>源影像＋已保存标注</h3><button type="button" disabled={disabled} onClick={()=>void w.refresh()}>刷新输入与原配置</button>
   {!w.sources.length&&<p>请先导入 ENVI 源影像，在标注工作台保存标注 JSON。</p>}
   <fieldset disabled={disabled||fixed}>{w.sources.map(s=><label className="extraction-source" key={s.cube_id}><input type="checkbox" disabled={!s.annotation_version_id} checked={w.selected.includes(s.cube_id)} onChange={e=>w.select(e.target.checked?[...w.selected,s.cube_id]:w.selected.filter(id=>id!==s.cube_id))}/>{s.display_name} · {s.annotation_version_id?'已保存标注'+(s.saved_at?' · '+s.saved_at:''):'未保存标注，请到标注工作台保存'}</label>)}</fieldset>
   <div className="guide-actions">{(Object.entries(extractionMethods) as [ExtractionMethod,string][]).map(([id,label])=><button type="button" key={id} aria-pressed={id===w.method} disabled={disabled||fixed||!w.selected.length} onClick={()=>fill(w.chooseMethod(id))}>{label}</button>)}</div>
   <p>坐标、步长、腐蚀等实际缺项由 N02 追问；固定协议常量无需填写。</p>
  </section>}
  {w.mode==='csv'&&<section aria-label="CSV 输入与有序预处理">
   <h3>指定 CSV</h3><select aria-label="预处理 CSV 输入" value={w.tableId} disabled={disabled||fixed} onChange={e=>w.selectTable(e.target.value)}><option value="">请选择项目内 CSV</option>{w.tables.map(t=><option key={t.id} value={t.id} disabled={t.storage_kind!=='csv_v3'}>{t.name} · {t.n_samples} 条观测 × {t.n_bands} 特征{t.storage_kind==='legacy_readonly'?' · 历史 NPZ 只读':''}</option>)}</select>
   <p>外部 CSV 请从数据集列表导入并确认映射；历史 NPZ 沿用“明确另存为 CSV”。无需影像标注或 B01。</p>
   <div className="guide-actions">{(Object.entries(csvOperators) as [CsvOp,string][]).map(([op,label])=>{const why=reason(op);return <div key={op}>{op==='savgol'?[0,1,2].map(d=><button type="button" key={d} disabled={disabled||fixed||!!why||w.steps.length>=12} onClick={()=>fill(w.addStep(op,d))}>添加 {['SG 平滑','SG 一阶导数','SG 二阶导数'][d]}</button>):<button type="button" disabled={disabled||fixed||!!why||w.steps.length>=12} onClick={()=>fill(w.addStep(op))}>添加 {label}</button>}{why&&<small>{why}</small>}</div>;})}</div>
   <h4>步骤顺序</h4><ol>{w.steps.map((s,i)=><li key={i}>{csvStepLabel(s)}
    <button type="button" aria-label={'上移第'+(i+1)+'步'} disabled={disabled||fixed||i===0} onClick={()=>{const next=[...w.steps];[next[i-1],next[i]]=[next[i],next[i-1]];ordered(next);}}>↑</button>
    <button type="button" aria-label={'下移第'+(i+1)+'步'} disabled={disabled||fixed||i===w.steps.length-1} onClick={()=>{const next=[...w.steps];[next[i+1],next[i]]=[next[i],next[i+1]];ordered(next);}}>↓</button>
    <button type="button" disabled={disabled||fixed} onClick={()=>ordered(w.steps.filter((_,n)=>n!==i))}>删除</button></li>)}</ol>
   {!w.steps.length&&<p>可点击添加步骤，或在主输入框说明处理顺序，缺参后续追问。</p>}
   <button type="button" disabled={disabled||fixed||!table||table.storage_kind!=='csv_v3'} onClick={()=>fill(w.prompt())}>将当前顺序填入主输入框</button>
   <p>执行时核验实际 CSV、当前轴及步骤前提。PCA、MSC、跨样本标准化、VIP／SPA、填补和 CSV 建模尚未接入。</p>
  </section>}
  {w.mode==='chat'&&<details><summary>历史影像实验兼容操作</summary><p>以下为既有影像实验，不代表新 CSV 建模已适配。当前草稿和未决任务保留，可切回原阶段继续查询。</p>
   <p>{legacy.note}</p><GuideActions items={legacy.actions} disabled={disabled} fill={fill}/>
   {editing&&operatorGroups.map(g=><section className="guide-group" key={g.title}><h4>{g.title}</h4><GuideActions items={g.actions} disabled={disabled} fill={fill}/></section>)}
  </details>}
 </div>;
}
