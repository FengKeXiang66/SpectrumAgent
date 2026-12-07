import {useEffect,useRef,useState} from 'react';
import {open} from '@tauri-apps/plugin-dialog';
import type {AssistantSession} from './useSession';
import {requestError} from './sse';
import {spectralTables,type CsvPreview,type SpectralTable,type TableRun,type TableStage,type TableStep} from './spectral-table-api';

const stages:Record<TableStage,string>={raw_dn:'原始 DN',reflectance:'反射率',preprocessed:'已完成预处理'};
const operations:Record<string,string>={snv:'SNV',l2:'L2 归一化',savgol:'SG 平滑／导数',msc:'MSC（训练集拟合）',center:'中心化（训练集拟合）',standard_scale:'标准化（训练集拟合）',pca:'PCA（训练集拟合）'};
const metricNames:Record<string,string>={accuracy:'准确率',macro_f1:'宏平均 F1',rmse:'RMSE',mae:'MAE',r2:'R²'};

export function csvImportBody(preview:CsvPreview,path:string,encoding:string,name:string,columns:string[],target:string,sample:string,stage:string,unit:string,waves:string) {
  if(!stage) throw Error('请声明当前数据阶段');
  if(columns.length<2) throw Error('请选择至少两个光谱列');
  const axis=waves.trim()?waves.trim().split(/[,，\s]+/).map(Number):undefined;
  if(axis && (axis.length!==columns.length || axis.some(value=>!Number.isFinite(value)))) throw Error('波长列表须为与光谱列逐一对应的数值');
  return {path,encoding,name,source_sha256:preview.sha256,spectral_columns:columns,target_column:target||null,sample_column:sample||null,
    stage,wavelength_unit:unit,...(axis?{wavelengths_nm:axis}:{})};
}

export default function SpectralTablesPanel({session}:{session:AssistantSession}) {
  const [tables,setTables]=useState<SpectralTable[]>([]),[runs,setRuns]=useState<TableRun[]>([]);
  const [path,setPath]=useState(''),[encoding,setEncoding]=useState('utf-8-sig'),[preview,setPreview]=useState<CsvPreview|null>(null);
  const [name,setName]=useState(''),[columns,setColumns]=useState<string[]>([]),[target,setTarget]=useState(''),[sample,setSample]=useState('');
  const [stage,setStage]=useState(''),[unit,setUnit]=useState('nm'),[waves,setWaves]=useState('');
  const [tableId,setTableId]=useState(''),[modelId,setModelId]=useState('');
  const [steps,setSteps]=useState<TableStep[]>([]),[op,setOp]=useState('snv');
  const [task,setTask]=useState('classification'),[model,setModel]=useState('pls');
  const [fraction,setFraction]=useState('0.2'),[seed,setSeed]=useState('42'),[components,setComponents]=useState('2');
  const [C,setC]=useState('1'),[trees,setTrees]=useState('100');
  const [independent,setIndependent]=useState(false),[repeat,setRepeat]=useState(false);
  const [busy,setBusy]=useState(false),[error,setError]=useState(''),[status,setStatus]=useState('');
  const [expanded,setExpanded]=useState(false);
  const mounted=useRef(true);
  const selected=tables.find(item=>item.id===tableId);
  const disabled=busy||!session.enabled||session.state.busy||session.loading;
  useEffect(()=>{mounted.current=true;return()=>{mounted.current=false;};},[]);
  useEffect(()=>{
    const entry=[...session.state.entries].reverse().find(row=>row.event==='user');
    if(entry?.event!=='user')return;
    const match=entry.data.content.match(/["“]([^"”\n]+\.csv)["”]|([A-Za-z]:[\\/][^\s"“”]+\.csv)/i);
    if(match){setExpanded(true);setPath(match[1]||match[2]);setPreview(null);}
  },[session.state.entries]);
  useEffect(()=>{
    if(!session.enabled)return;
    let active=true;
    void spectralTables.call<{tables:SpectralTable[];runs:TableRun[]}>('list').then(page=>{if(active){setTables(page.tables);setRuns(page.runs);setTableId(id=>id||page.tables.at(-1)?.id||'');setModelId(id=>id||page.runs.filter(row=>row.kind==='model').at(-1)?.id||'');}}).catch(e=>{if(active)setError(requestError(e));});
    return()=>{active=false;};
  },[session.enabled]);
  async function perform(action:()=>Promise<void>){
    const ticket=session.currentEpoch();setBusy(true);setError('');setStatus('');
    try{await action();}catch(e){if(mounted.current&&session.isCurrentEpoch(ticket))setError(requestError(e));}
    finally{if(mounted.current)setBusy(false);}
  }
  async function operate(action:'preprocess'|'train'|'predict'){
    await perform(async()=>{
      const session_id=await session.ensureSession();const ticket=session.currentEpoch();
      const common={session_id,table_id:tableId,steps,allow_reprocess:repeat};
      if(action==='preprocess'){
        const result=await spectralTables.call<SpectralTable>(action,common);
        if(!mounted.current||!session.isCurrentEpoch(ticket))return;
        setTables(rows=>[...rows,result]);setTableId(result.id);setSteps([]);setRepeat(false);
        setStatus('已保存预处理后的独立光谱表：'+result.data_relative);
      }else{
        const body=action==='train'?{...common,task,model,test_fraction:Number(fraction),seed:Number(seed),n_components:Number(components),C:Number(C),n_estimators:Number(trees),independent_rows:independent}
          :{session_id,table_id:tableId,run_id:modelId};
        const result=await spectralTables.call<TableRun>(action,body);
        if(!mounted.current||!session.isCurrentEpoch(ticket))return;
        setRuns(rows=>[...rows,result]);if(result.kind==='model')setModelId(result.id);
        setStatus('已保存'+(result.kind==='model'?'模型、评价与逐样本预测':'预测结果')+'：'+result.output_relative);
      }
      await session.refreshProjects();
    });
  }
  function addStep(){
    const delta=selected&&selected.wavelengths_nm.length>1?selected.wavelengths_nm[1]-selected.wavelengths_nm[0]:1;
    setSteps(rows=>[...rows,op==='savgol'?{op,window:5,polyorder:2,derivative:0,delta_nm:delta,mode:'interp'}:op==='pca'?{op,n_components:2}:op==='snv'?{op,ddof:1}: {op}]);
  }
  return <details className="spectral-tables" open={expanded} onToggle={e=>setExpanded(e.currentTarget.open)}><summary>CSV 光谱表 · 导入、预处理、分类／回归建模（{tables.length}）</summary>
    <p>每行一个样本，每列一个波长。已有标签或目标值可直接建模，无需进入图像标注。</p>
    <fieldset disabled={disabled}><legend>导入光谱表</legend>
      <label>CSV 文件<input value={path} placeholder="选择或填写 CSV 文件路径" onChange={e=>{setPath(e.target.value);setPreview(null);}}/></label>
      <button type="button" onClick={()=>void perform(async()=>{const ticket=session.currentEpoch();const value=await open({multiple:false,filters:[{name:'CSV 光谱表',extensions:['csv']}]});if(typeof value==='string'&&mounted.current&&session.isCurrentEpoch(ticket)){setPath(value);setPreview(null);}})}>浏览 CSV…</button>
      <label>文件编码<select value={encoding} onChange={e=>{setEncoding(e.target.value);setPreview(null);}}><option value="utf-8-sig">UTF-8</option><option value="gb18030">GB18030／GBK</option></select></label>
      <button type="button" disabled={!path.trim()} onClick={()=>void perform(async()=>{const ticket=session.currentEpoch();const result=await spectralTables.call<CsvPreview>('inspect',{path:path.trim(),encoding});if(!mounted.current||!session.isCurrentEpoch(ticket))return;setPreview(result);setName(result.name);setColumns(result.suggested_spectra);setTarget(result.suggested_target);setSample(result.suggested_sample);setStage('');setWaves('');})}>读取并预览</button>
      {preview&&<>
        <p>{preview.row_count} 条样本，{preview.columns.length} 列。请核对列配置后导入。</p>
        <div className="spectral-preview"><table><thead><tr>{preview.columns.map(col=><th key={col}>{col}</th>)}</tr></thead><tbody>{preview.preview.map((row,i)=><tr key={i}>{row.map((value,j)=><td key={j}>{value}</td>)}</tr>)}</tbody></table></div>
        <label>光谱表名称<input value={name} maxLength={100} onChange={e=>setName(e.target.value)}/></label>
        <label>光谱列（可多选，按原表列顺序）<select multiple size={6} value={columns} onChange={e=>setColumns(Array.from(e.target.selectedOptions,option=>option.value))}>{preview.columns.map(col=><option key={col}>{col}</option>)}</select></label>
        <label>标签／目标值列<select value={target} onChange={e=>setTarget(e.target.value)}><option value="">无（仅预处理或预测）</option>{preview.columns.map(col=><option key={col}>{col}</option>)}</select></label>
        <label>样品编号／分组列<select value={sample} onChange={e=>setSample(e.target.value)}><option value="">未提供</option>{preview.columns.map(col=><option key={col}>{col}</option>)}</select></label>
        <label>数据阶段（必选）<select value={stage} onChange={e=>setStage(e.target.value)}><option value="">请选择当前数值含义</option>{Object.entries(stages).map(([value,title])=><option key={value} value={value}>{title}</option>)}</select></label>
        <label>列名中的波长单位<select value={unit} onChange={e=>setUnit(e.target.value)}><option value="nm">nm</option><option value="um">μm</option></select></label>
        <label>自定义波长列表（nm，可选）<textarea rows={2} value={waves} onChange={e=>setWaves(e.target.value)} placeholder="列名不是波长时填写，逗号分隔，与所选光谱列逐一对应"/></label>
        <button type="button" disabled={!stage||columns.length<2} onClick={()=>void perform(async()=>{const body=csvImportBody(preview,path.trim(),encoding,name,columns,target,sample,stage,unit,waves);const session_id=await session.ensureSession();const ticket=session.currentEpoch();const result=await spectralTables.call<SpectralTable>('import',{...body,session_id});if(!mounted.current||!session.isCurrentEpoch(ticket))return;setTables(rows=>[...rows,result]);setTableId(result.id);setPreview(null);setStatus('已将光谱及目标值保存到项目：'+result.data_relative);await session.refreshProjects();})}>确认配置并导入</button>
      </>}
    </fieldset>
    {!!tables.length&&<fieldset disabled={disabled}><legend>从当前数据阶段继续处理</legend>
      <label>本项目光谱表<select value={tableId} onChange={e=>{setTableId(e.target.value);setSteps([]);setRepeat(false);setIndependent(false);}}>{tables.map(item=><option key={item.id} value={item.id}>{item.name} · {item.n_samples} × {item.n_bands} · {stages[item.stage]} · {item.id.slice(0,8)}</option>)}</select></label>
      {selected&&<p>数据阶段：{stages[selected.stage]}；{selected.has_target?'已包含标签／目标值':'无标签／目标值，可预处理或用已有模型预测'}。{selected.sample_grouped?'留出评价按样品编号分组，重复测量保持在同一侧。':'建模前须确认每行是否独立样品。'}</p>}
      <label>添加预处理<select value={op} onChange={e=>setOp(e.target.value)}>{Object.entries(operations).map(([value,title])=><option key={value} value={value}>{title}</option>)}</select></label>
      <button type="button" onClick={addStep}>添加步骤</button>
      <ol>{steps.map((step,i)=><li key={i}>{operations[step.op]}
        {Object.entries(step).filter(([key,value])=>key!=='op'&&typeof value==='number').map(([key,value])=><label key={key}>{({window:'窗口',polyorder:'多项式阶数',derivative:'导数阶数',delta_nm:'波长步长（nm）',n_components:'主成分数',ddof:'自由度'} as Record<string,string>)[key]||key}<input type="number" value={String(value)} onChange={e=>setSteps(rows=>rows.map((item,index)=>index===i?{...item,[key]:Number(e.target.value)}:item))}/></label>)}
        <button type="button" onClick={()=>setSteps(rows=>rows.filter((_,index)=>index!==i))}>移除</button></li>)}</ol>
      {!steps.length&&<p>未配置预处理步骤，可直接建模。</p>}
      {selected?.stage==='preprocessed'&&!!steps.length&&<label><input type="checkbox" checked={repeat} onChange={e=>setRepeat(e.target.checked)}/>确认在已预处理数据上再次执行上述步骤</label>}
      <button type="button" disabled={!steps.length||steps.some(step=>['msc','center','standard_scale','pca'].includes(step.op))} onClick={()=>void operate('preprocess')}>仅执行预处理并保存新表</button>
      <p>独立预处理支持 SNV、L2 和 SG。MSC、中心化、标准化、PCA 随建模执行，仅在训练集拟合。</p>
      <label>建模任务<select value={task} onChange={e=>setTask(e.target.value)}><option value="classification">分类（标签可以是文本或数值类别）</option><option value="regression">回归（连续数值目标）</option></select></label>
      <label>模型<select value={model} onChange={e=>setModel(e.target.value)}><option value="pls">{task==='classification'?'PLS-DA':'PLS 回归'}</option><option value="svm">{task==='classification'?'SVM':'SVR'}</option><option value="rf">随机森林</option></select></label>
      {model==='pls'&&<label>潜变量数量<input type="number" min={1} value={components} onChange={e=>setComponents(e.target.value)}/></label>}
      {model==='svm'&&<label>C<input type="number" min={0.001} step="any" value={C} onChange={e=>setC(e.target.value)}/></label>}
      {model==='rf'&&<label>树数量<input type="number" min={1} max={500} value={trees} onChange={e=>setTrees(e.target.value)}/></label>}
      <label>测试集比例<input type="number" min={0.01} max={0.59} step={0.01} value={fraction} onChange={e=>setFraction(e.target.value)}/></label>
      <label>划分随机种子<input type="number" min={0} value={seed} onChange={e=>setSeed(e.target.value)}/></label>
      {!selected?.sample_grouped&&<label><input type="checkbox" checked={independent} onChange={e=>setIndependent(e.target.checked)}/>确认每行是独立样品，不包含同一样品的重复测量</label>}
      <p>本次执行一次固定留出评价，不自动寻优；模型、参数、划分名单、评价和预测结果均保存到本项目。</p>
      <button type="button" disabled={!selected?.has_target||(!selected.sample_grouped&&!independent)} onClick={()=>void operate('train')}>{busy?'正在执行…':'确认方案并建模'}</button>
      {!!runs.filter(row=>row.kind==='model').length&&<><label>本项目已训练模型<select value={modelId} onChange={e=>setModelId(e.target.value)}>{runs.filter(row=>row.kind==='model').map(row=><option key={row.id} value={row.id}>{row.name} · {row.id.slice(0,8)}</option>)}</select></label>
        <button type="button" disabled={!modelId} onClick={()=>void operate('predict')}>使用所选模型预测当前光谱表</button></>}
    </fieldset>}
    {busy&&<p role="status">正在读取或计算，请稍候…</p>}{error&&<p role="alert">{error}</p>}{status&&<p role="status">{status}</p>}
    {!!runs.length&&<details><summary>本项目光谱表处理记录（{runs.length}）</summary>{[...runs].reverse().map(row=><section key={row.id}><strong>{row.name}</strong>
      {row.metrics&&<table><thead><tr><th>指标</th><th>训练集（{row.n_train}）</th><th>留出测试集（{row.n_test}）</th></tr></thead><tbody>{Object.keys(row.metrics.test).map(key=><tr key={key}><th>{metricNames[key]||key}</th><td>{row.metrics!.train[key]?.toFixed(4)??'未定义'}</td><td>{row.metrics!.test[key]?.toFixed(4)??'未定义'}</td></tr>)}</tbody></table>}
      <p>项目内保存位置：<code>{row.output_relative}</code></p></section>)}</details>}
  </details>;
}
