import {useState} from 'react';
import {PredictionInputs} from './PredictionPanel';
import type {AssistantSession} from './useSession';
import {guideFill,guideUndo,type GuideAction,type GuideFill,type GuideTaskStatuses} from './workflow-guide';
import {useCsvWorkflow,csvOperators,csvStepLabel,type CsvOp} from './csv-workflow';
import {extractionMethods,type ExtractionMethod} from './extraction-api';
import type {ModelingParameters,TrainingOp,TrainingStep} from './csv-modeling-api';
import {preprocessingPrompt} from './workflow-prompts';
import {csvHandoffIssue} from './pipeline-progress';
import {independentRowsReason} from './csv-workflow-state';
import {PreprocessingSearchControls,ModelingSearchControls} from './SearchControls';

export function GuideActions({items,disabled,fill}:{items:GuideAction[];disabled:boolean;fill(prompt:string):void}){
 return <div className="guide-actions">{items.map(item=><button type="button" key={item.label} disabled={disabled} onClick={()=>fill(item.prompt)}><span>{item.label}</span>{item.badge&&<small>{item.badge}</small>}</button>)}</div>;
}
type GuideProps={session:AssistantSession;tasks?:GuideTaskStatuses;onFill(prompt:string):void;onTables?():void};
export default function WorkflowGuidePanel(props:GuideProps){
 return <WorkflowGuidePanelView {...props} workflow={useCsvWorkflow()}/>;
}
export function WorkflowGuidePanelView({session,onFill,onTables,workflow:w}:GuideProps&{workflow:ReturnType<typeof useCsvWorkflow>}){
 const [lastFill,setLastFill]=useState<GuideFill|null>(null);
 const disabled=w.busy||!session.canSend||!!session.state.pending;
 const table=w.tables.find(t=>t.id===w.tableId),review=w.binding?.review;
 const fixed=!!review?.task&&!['succeeded','failed'].includes(review.task.status)||w.uncertain;
 const {steps,note,label}=w.guide;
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
 function ordered(next:typeof w.steps){w.changeSteps(next);fill(preprocessingPrompt(next.map(csvStepLabel)));}
 const p=w.modelParameters,facts=w.inputFacts;
 const independentReason=independentRowsReason(facts);
 const groupNames={sample:'按已确认实物样品分组',source:'按来源保守分组',independent:'逐行留出（需本人明确声明独立）'};
 const splitNames={holdout:'普通固定留出',batch:'跨采集批次留出'};
 const modelUnavailable=disabled||fixed||table?.storage_kind!=='csv_v3'||!w.modelMethods;
 function modelChoice(patch:ModelingParameters){fill(w.chooseModeling(patch));}
 const legacyDraft=w.binding?.mode==='modeling'&&review?.draft?.configuration_version===1;
 const trainingDisabled=modelUnavailable||legacyDraft;
 function trainingOrder(next:TrainingStep[]){fill(w.changeTrainingSteps(next));}
 function stageOperators(){
  switch(w.stage){
   case 'unknown':return <section aria-label="状态待核对"><p className="guide-note">{note}</p><button type="button" disabled={disabled} onClick={()=>void w.refresh()}>刷新项目状态</button></section>;
   case 'import':return <section aria-label="导入数据"><h3>导入影像或 CSV</h3><p className="guide-note">{session.projectId?'导入影像后继续保存标注；已有 CSV 可通过“项目 CSV”导入。':'请先在左侧创建或选择项目。'}</p><GuideActions items={[{label:'填写影像导入需求',prompt:'导入路径 ' }]} disabled={disabled||!session.projectId} fill={fill}/>{onTables&&<button type="button" disabled={disabled||!session.projectId} onClick={onTables}>导入已有 CSV</button>}</section>;
   case 'annotation':return <section aria-label="保存区域标注"><h3>确认类别并保存区域标注</h3><p className="guide-note">选择影像进入标注工作台，保存后在对话中确认继续。</p><div className="guide-actions">{w.sources.map(s=><button type="button" key={s.cube_id} disabled={disabled} onClick={()=>void session.openAnnotation([s.cube_id])}>标注 {s.display_name}{s.annotation_version_id?' · 已保存':''}</button>)}</div></section>;
   case 'extraction':return <section aria-label="提取输入与算子">
   <h3>源影像＋已保存标注</h3><button type="button" disabled={disabled} onClick={()=>void w.refresh()}>刷新输入与原配置</button>
   {!w.sources.length&&<p>请先导入 ENVI 源影像，在标注工作台保存标注 JSON。</p>}
   <div className="guide-actions"><button type="button" disabled={disabled||fixed||!w.sources.some(s=>s.annotation_version_id)} onClick={()=>w.select(w.sources.filter(s=>s.annotation_version_id).map(s=>s.cube_id))}>全选已保存标注的影像</button><button type="button" disabled={disabled||fixed||!w.selected.length} onClick={()=>w.select([])}>清空选择</button><span>已选 {w.selected.length} 张</span></div>
   <fieldset disabled={disabled||fixed}>{w.sources.map(s=><label className="extraction-source" key={s.cube_id}><input type="checkbox" disabled={!s.annotation_version_id} checked={w.selected.includes(s.cube_id)} onChange={e=>w.select(e.target.checked?[...w.selected,s.cube_id]:w.selected.filter(id=>id!==s.cube_id))}/>{s.display_name} · {s.annotation_version_id?'已保存标注'+(s.saved_at?' · '+s.saved_at:''):'未保存标注，请到标注工作台保存'}</label>)}</fieldset>
   <div className="guide-actions">{(Object.entries(extractionMethods) as [ExtractionMethod,string][]).map(([id,label])=><button type="button" key={id} aria-pressed={id===w.method} disabled={disabled||fixed||!w.selected.length} onClick={()=>fill(w.chooseMethod(id))}>{label}</button>)}</div>
   <p>可全选已保存标注的影像。缺少坐标、步长或腐蚀参数时，助手会继续询问。</p>
  </section>;
   case 'csv':return <section aria-label="CSV 产物核对"><h3>核对 CSV</h3>
    <label>本步 CSV<select aria-label="CSV 核对输入" value={w.tableId} disabled={disabled||fixed} onChange={e=>w.selectTable(e.target.value)}><option value="">请选择项目内 CSV</option>{w.tables.map(t=><option key={t.id} value={t.id} disabled={t.storage_kind!=='csv_v3'}>{t.name} · {t.n_samples} 条 × {t.n_bands} 特征</option>)}</select></label>
    {table&&facts&&<p>{table.name} · 目标：{facts.targets.kind==='classification'?'分类标签':facts.targets.kind==='regression'?'回归值':'无目标'} · 缺目标 {facts.targets.missing_count} 行 · 精度 {facts.matrix.precision}。</p>}
    <p className="guide-note">只核对产物，不计算或修改数据。</p>
    {facts&&csvHandoffIssue(facts)&&<p role="status">{csvHandoffIssue(facts)}</p>}
    <button type="button" disabled={disabled} onClick={()=>void w.refresh()}>刷新 CSV 与统计</button>
    <p>在对话中的 CSV 卡片核对后确认继续。</p>
   </section>;
   case 'preprocessing':return <section aria-label="CSV 输入与有序预处理">
   <h3>CSV 预处理</h3><p>固定输入：{table?.name??'正在读取 CSV'}</p>
   <p className="guide-note">本步确定预处理方案，完成后将固定输入和方案交给建模。</p>
   <div className="guide-actions" aria-label="预处理方式"><button type="button" aria-pressed={!w.preprocessingSearch} disabled={disabled||fixed||!!w.binding?.review.draft&&w.binding.mode==='csv'} onClick={()=>w.choosePreprocessingMode(false)}>手动配置</button>
    <button type="button" aria-pressed={!!w.preprocessingSearch} disabled={disabled||fixed||!w.modelMethods?.search||!!w.binding?.review.draft&&w.binding.mode==='csv'} onClick={()=>w.choosePreprocessingMode(true)}>自动寻优</button></div>
   {w.preprocessingSearch?<PreprocessingSearchControls workflow={w} disabled={disabled||fixed}/>:<>
   <div className="guide-actions">{(Object.entries(csvOperators) as [CsvOp,string][]).map(([op,label])=>{const why=reason(op);return <div key={op}>{op==='savgol'?[0,1,2].map(d=><button type="button" key={d} disabled={disabled||fixed||!!why||w.steps.length>=12} onClick={()=>fill(w.addStep(op,d))}>添加 {['SG 平滑','SG 一阶导数','SG 二阶导数'][d]}</button>):<button type="button" disabled={disabled||fixed||!!why||w.steps.length>=12} onClick={()=>fill(w.addStep(op))}>添加 {label}</button>}{why&&<small>{why}</small>}</div>;})}</div>
   <h4>步骤顺序</h4><ol>{w.steps.map((s,i)=><li key={i}>{csvStepLabel(s)}
    <button type="button" aria-label={'上移第'+(i+1)+'步'} disabled={disabled||fixed||i===0} onClick={()=>{const next=[...w.steps];[next[i-1],next[i]]=[next[i],next[i-1]];ordered(next);}}>↑</button>
    <button type="button" aria-label={'下移第'+(i+1)+'步'} disabled={disabled||fixed||i===w.steps.length-1} onClick={()=>{const next=[...w.steps];[next[i+1],next[i]]=[next[i],next[i+1]];ordered(next);}}>↓</button>
    <button type="button" disabled={disabled||fixed} onClick={()=>ordered(w.steps.filter((_,n)=>n!==i))}>删除</button></li>)}</ol>
   {!w.steps.length&&<p>可点击添加步骤，或在主输入框说明处理顺序，缺参后续追问。</p>}
   <button type="button" disabled={disabled||fixed||!table||table.storage_kind!=='csv_v3'} onClick={()=>fill(w.prompt())}>将当前顺序填入主输入框</button>
   <p>无需预处理时，可在对话中确认本步完成。</p>
   <p>执行时核验实际 CSV、当前轴及步骤前提。PCA、MSC、跨样本标准化、VIP／SPA 和填补尚未接入。</p>
   </>}
  </section>;
   case 'modeling':return <section aria-label="CSV 建模输入与配置">
   <h3>指定 CSV 建模</h3>
   <button type="button" disabled={disabled} onClick={()=>void w.refresh()}>刷新输入、模型能力与活动记录</button>
   <p>固定输入：{table?.name??'正在读取上一步 CSV'}</p>
   <p className="guide-note">只配置训练与评价，输入由上一步确定。</p>
   <div className="guide-actions" aria-label="建模方式"><button type="button" aria-pressed={!w.modelSearch} disabled={disabled||fixed||!!w.binding?.review.draft&&!w.binding.review.task} onClick={()=>fill(w.chooseModelingMode(false))}>手动配置</button>
    <button type="button" aria-pressed={!!w.modelSearch} disabled={disabled||fixed||!w.modelMethods?.search||!!w.binding?.review.draft&&!w.binding.review.task} onClick={()=>fill(w.chooseModelingMode(true))}>自动寻优</button></div>
   {table&&facts&&<><p>{table.name} · 目标：{facts.targets.kind==='classification'?'分类':facts.targets.kind==='regression'?'回归':'无目标'} · {facts.matrix.shape[0]} 条观测 × {facts.matrix.shape[1]} 特征 · 缺目标 {facts.targets.missing_count} 行。</p>
    <p>样品映射：{facts.rows.sample_mapping_status==='user_confirmed'?'已确认':'未知'}，{facts.rows.sample_ids.filter(v=>v!==null).length} 条观测有样品身份；{new Set(facts.rows.source_ids).size} 个声明来源；{new Set(facts.rows.batch_ids.filter(v=>v!==null)).size} 个已知采集批次，{facts.rows.batch_ids.filter(v=>v===null).length} 条批次未知。</p>
    <p>已知采集批次：{[...new Set(facts.rows.batch_ids.filter(v=>v!==null))].join('、')||'无'}。观测数和来源数不代表实物样品数。</p>
    <details><summary>实际输入统计与精度</summary><p>精度：{facts.matrix.precision}；轴：{facts.axis.axis_kind}。</p><pre>{JSON.stringify(facts.missing,null,2)}</pre></details></>}
   {!w.modelMethods&&<p>尚未取得后端模型能力，请刷新；不会用静态模型列表代替。</p>}
   <h4>任务与模型</h4><div className="guide-actions">{w.modelMethods&&(Object.keys(w.modelMethods.tasks) as NonNullable<ModelingParameters['task']>[]).map(task=><button type="button" key={task} aria-pressed={p.task===task} disabled={modelUnavailable} onClick={()=>modelChoice({task})}>{task==='classification'?'分类':'回归'}</button>)}</div>
   {!w.modelSearch&&<div className="guide-actions">{p.task&&w.modelMethods&&Object.entries(w.modelMethods.tasks[p.task]).map(([model,label])=><button type="button" key={model} disabled={modelUnavailable} aria-pressed={p.model===model} onClick={()=>modelChoice({model:model as ModelingParameters['model']})}>{label}</button>)}</div>}
   {(w.modelSearch||w.preprocessingSearch)&&<ModelingSearchControls workflow={w} disabled={modelUnavailable||!!w.binding?.review.draft&&!w.binding.review.task}/>}
   <p>缺少模型参数、比例或种子时，助手会继续询问。</p>
   <details><summary>模型内部拟合（可选）</summary>
   {legacyDraft&&<p>这是旧版直接建模草稿／任务，保持原版本。需使用训练处理链时，先明确取消未执行草稿，或保留终态结果后开始新配置；不原地升级。</p>}
   <div className="guide-actions">{w.modelMethods?.training_operators&&(Object.entries(w.modelMethods.training_operators) as [TrainingOp,{label:string}][]).filter(([op])=>['center','standard_scale','pca','msc'].includes(op)).map(([op,entry])=><button type="button" key={op} disabled={trainingDisabled||w.trainingSteps.length>=12} onClick={()=>trainingOrder([...w.trainingSteps,{op,params:{}}])}>添加 {entry.label}</button>)}</div>
   <ol>{w.trainingSteps.map((s,i)=><li key={i}>{w.modelMethods?.training_operators?.[s.op]?.label??s.op}{Object.entries(s.params).map(([k,v])=><small key={k}> · {s.op==='pca'?'PCA 分量数':k}：{String(v)}</small>)}
    <button type="button" disabled={trainingDisabled||i===0} aria-label={'上移训练链第'+(i+1)+'步'} onClick={()=>{const next=[...w.trainingSteps];[next[i-1],next[i]]=[next[i],next[i-1]];trainingOrder(next);}}>↑</button>
    <button type="button" disabled={trainingDisabled||i===w.trainingSteps.length-1} aria-label={'下移训练链第'+(i+1)+'步'} onClick={()=>{const next=[...w.trainingSteps];[next[i+1],next[i]]=[next[i],next[i+1]];trainingOrder(next);}}>↓</button>
    <button type="button" disabled={trainingDisabled} onClick={()=>trainingOrder(w.trainingSteps.filter((_,j)=>i!==j))}>删除</button></li>)}</ol>
   {!w.trainingSteps.length&&<p>未添加模型内部变换，直接使用上一步特征。</p>}
   <p>只在训练集拟合，测试集使用冻结结果；不修改上一步 CSV。PCA 分量数和 PLS 潜变量数分别确认。</p>
   </details><h4>划分方式</h4><div className="guide-actions">{w.modelMethods?.split_modes.map(split_mode=><button type="button" key={split_mode} disabled={modelUnavailable} aria-pressed={p.split_mode===split_mode} onClick={()=>modelChoice({split_mode})}>{splitNames[split_mode]}</button>)}</div>
   <div className="guide-actions">{w.modelMethods?.grouping.map(grouping=>{const why=grouping==='sample'&&(!facts||facts.rows.sample_mapping_status!=='user_confirmed'||facts.rows.sample_ids.some(v=>v===null))?'按样品分组需要完整确认的样品身份。':grouping==='independent'?independentReason:'';return <div key={grouping}><button type="button" disabled={modelUnavailable||!!why} aria-pressed={p.grouping===grouping} onClick={()=>modelChoice({grouping})}>{groupNames[grouping]}</button>{why&&<small>{why}</small>}</div>;})}</div>
   <p>按来源保守分组不证明实物独立。逐行独立声明不默认接受；不能绕过已知重复样品或影像依赖。组比例不等同实际观测比例，执行前以服务端冻结划分为准。</p>
   <button type="button" disabled={modelUnavailable} onClick={()=>fill(w.prompt())}>将当前建模意图填入主输入框</button>
   <p>点击仅填写需求。接受参数、核对划分后，再明确训练。</p>
   <details><summary>当前后端能力边界</summary><p>手动配置使用固定留出；自动寻优在训练折内比较预处理与模型参数。四项拟合步骤只用于模型内部，不导出全表拟合 CSV；VIP／SPA、填补、开放世界尚未接入。成功模型的新数据预测位于第七步。</p></details>
  </section>;
   case 'results':return <section aria-label="模型结果操作"><PredictionInputs workflow={w}/></section>;
  }
 }
 return <div className="workflow-guide" data-stage={w.stage}>
  <p className="guide-current-stage" aria-label="当前阶段">当前阶段：<strong>{label}</strong></p>
  <ol className="guide-progress" aria-label="分析流程">{steps.map(s=><li key={s.label} data-status={s.status} aria-current={s.status==='current'?'step':undefined} title={s.status==='skipped'?'从 CSV 接入，此步已跳过':undefined}><span aria-hidden="true">{s.status==='done'?'✓':s.status==='current'?'●':s.status==='skipped'?'—':'○'}</span>{s.label}</li>)}</ol>
  <section className="guide-priority"><h3>当前阶段</h3><p className="guide-note">{note}</p></section>
  {session.content===lastFill?.prompt&&<div className="guide-fill-note"><span>已填入主输入框，可编辑后发送；未自动执行。</span>{previous!==undefined&&<button type="button" disabled={disabled} onClick={()=>{onFill(previous);setLastFill(null);}}>撤销</button>}</div>}
  {w.stage!=='results'&&!!w.prediction?.models.length&&<button type="button" disabled={disabled||!!w.binding&&!['succeeded','failed'].includes(w.binding.review.task?.status??'')} onClick={()=>w.enterPrediction()}>查看项目模型并预测新数据</button>}
  {stageOperators()}
  {['extraction','preprocessing','modeling'].includes(w.stage)&&<p className="guide-note guide-stage-prompt">算子提示词：点击当前步骤的算子即可填入简短需求；缺参后续补充。</p>}
 </div>;
}
