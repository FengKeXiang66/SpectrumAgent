import {useEffect,useRef,useState} from 'react';
import {open,save} from '@tauri-apps/plugin-dialog';
import type {AssistantSession} from './useSession';
import {requestError} from './sse';
import {spectralTables,type CsvPreview,type SpectralTable,type TableRun,type TableStage,type TableStep} from './spectral-table-api';

const stages:Record<TableStage,string>={raw_dn:'原始 DN',reflectance:'反射率',preprocessed:'已完成预处理',unknown:'数值含义未知',absorbance:'吸光度'};
const operations:Record<string,string>={snv:'SNV',l2:'L2 归一化',savgol:'SG 平滑／导数',msc:'MSC（训练集拟合）',center:'中心化（训练集拟合）',standard_scale:'标准化（训练集拟合）',pca:'PCA（训练集拟合）'};
const metricNames:Record<string,string>={accuracy:'准确率',macro_f1:'宏平均 F1',rmse:'RMSE',mae:'MAE',r2:'R²'};

export type ImportChoices={client_request_id:string;axis_kind:string;dtype:string;target_kind:string;target_dtype:string;batch_column:string;ordinary:boolean};
export function csvImportBody(preview:CsvPreview,path:string,encoding:string,name:string,columns:string[],target:string,sample:string,stage:string,unit:string,waves:string,choices:ImportChoices) {
  if(!stage) throw Error('请声明当前数据阶段');
  if(!columns.length) throw Error('请选择特征列');
  if(!choices.axis_kind||!choices.dtype) throw Error('请明确轴语义及存储数值类型');
  if(target&&(!choices.target_kind||!choices.target_dtype)) throw Error('请明确分类／回归及目标类型');
  const axis=choices.axis_kind==='wavelength'?waves.trim().split(/[,，\s]+/).filter(Boolean).map(Number):undefined;
  if(axis&&(axis.length!==columns.length||axis.some(v=>!Number.isFinite(v)))) throw Error('波长列表须为与特征列逐一对应的数值');
  return {client_request_id:choices.client_request_id,name:name||preview.name,source:{mode:'external',path,source_sha256:preview.sha256},
    ordinary_without_complete_batches:choices.ordinary?true:null,mapping:{encoding,feature_columns:columns,storage_dtype:choices.dtype,
    precision:choices.dtype==='float32'?'float32_lossy':'preserve',target_column:target||null,target_kind:target?choices.target_kind:'none',
    target_dtype:target?choices.target_dtype:'none',target_unit:null,sample_column:sample||null,batch_column:choices.batch_column||null,source_column:null,
    grouping_basis:'unknown',grouping_scope_id:null,axis:{axis_kind:choices.axis_kind,feature_count:columns.length,
      wavelengths:axis||null,wavelength_unit:axis?unit:null,names:['feature','component'].includes(choices.axis_kind)?columns:null,
      units:['feature','component'].includes(choices.axis_kind)?columns.map(()=>'unknown'):null,fingerprint_policy:'definition_only',implementation:null,axis_sha256:null},
    values:{stage,quantity:stage==='raw_dn'?'dn':stage==='reflectance'?'reflectance':stage==='absorbance'?'absorbance':stage==='preprocessed'?'transformed':'unknown',
      unit:null,scale:null,offset:null,declaration_source:'user',warnings:[]},missing_tokens:['']}};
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
  const [axisKind,setAxisKind]=useState(''),[dtype,setDtype]=useState(''),[targetKind,setTargetKind]=useState(''),[targetDtype,setTargetDtype]=useState('');
  const [batch,setBatch]=useState(''),[ordinary,setOrdinary]=useState(false),[native,setNative]=useState(false),[metaPath,setMetaPath]=useState(''),[evidencePath,setEvidencePath]=useState('');
  const [legacyId,setLegacyId]=useState('');
  const requestId=useRef(crypto.randomUUID());
  const [newImport,setNewImport]=useState(false);
  const [pending,setPending]=useState<{operation_ref:string;draft_token?:string;review_token?:string;draft?:{question:string}}|null>(null);
  async function downloadCurrent(table_id:string,filename:string){
    const destination=await save({defaultPath:filename});
    if(destination){await spectralTables.download(table_id,filename,destination);setStatus('已保存经核验的原产物副本。');}
  }
  async function importCurrent(){
    const choices={client_request_id:requestId.current,axis_kind:axisKind,dtype,target_kind:targetKind,target_dtype:targetDtype,batch_column:batch,ordinary};
    if(!preview)throw Error('请先预览固定输入');
    const common:Record<string,unknown>=native?{client_request_id:requestId.current,name:name||preview.name,source:{mode:'canonical',path:path.trim(),source_sha256:preview.sha256,metadata_path:metaPath,evidence_path:evidencePath},mapping:null,ordinary_without_complete_batches:ordinary?true:null}
      :csvImportBody(preview,path.trim(),encoding,name,columns,target,sample,stage,unit,waves,choices);
    common.new_import_intent=newImport;
    if(legacyId)common.source={mode:'legacy',path:null,source_sha256:preview.sha256,legacy_id:legacyId};
    const session_id=await session.ensureSession();const ticket=session.currentEpoch();
    const result=await spectralTables.call<{dataset?:SpectralTable;operation_ref:string;draft_token?:string;review_token?:string;draft?:{question:string};task?:{status:string}}>('import',{...common,session_id});
    if(!mounted.current||!session.isCurrentEpoch(ticket))return;
    if(result.dataset){setTables(rows=>rows.some(r=>r.id===result.dataset!.id)?rows:[...rows,result.dataset!]);setTableId(result.dataset.id);setPreview(null);setPending(null);setNewImport(false);requestId.current=crypto.randomUUID();setStatus('已保存 CSV 权威数据集：'+result.dataset.data_relative);await session.refreshProjects();}
    else {setPending(result);setStatus(result.draft?.question||('原任务状态：'+result.task?.status+'；请查询或明确恢复原任务'));}
  }
  const mounted=useRef(true);
  useEffect(()=>{
    let active=true;
    const changed=(event:Event)=>{
      const detail=(event as CustomEvent<{projectId:string;id:string}>).detail;
      if(detail.projectId!==session.projectId)return;
      void spectralTables.call<{tables:SpectralTable[];runs:TableRun[]}>('list').then(page=>{
        if(active){setTables(page.tables);setRuns(page.runs);setTableId(detail.id);}
      }).catch(e=>{if(active)setError(requestError(e));});
    };
    window.addEventListener('spectrumagent:spectral-tables-changed',changed);
    return()=>{active=false;window.removeEventListener('spectrumagent:spectral-tables-changed',changed);};
  },[session.projectId]);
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
  return <details className="spectral-tables" open={expanded} onToggle={e=>setExpanded(e.currentTarget.open)}><summary>CSV 光谱表 · 保存、读取与历史结果（{tables.length}）</summary>
    <p>每行是观测；样品身份与批次须明确声明。支持规范 CSV＋v3 或外部字段映射，无需进入图像标注。预处理、训练及预测适配尚未交付，本轮只保存和读取。</p>
    <fieldset disabled={disabled}><legend>导入光谱表</legend>
      <label><input type="checkbox" checked={native} onChange={e=>{setNative(e.target.checked);setLegacyId('');setPending(null);requestId.current=crypto.randomUUID();}}/>原文件为 SA-CSV-3，并有完整 v3 元数据及证据</label>
      {native&&<><label>元数据 JSON 文件<input value={metaPath} onChange={e=>setMetaPath(e.target.value)}/></label><label>证据 JSON 文件<input value={evidencePath} onChange={e=>setEvidencePath(e.target.value)}/></label></>}
      <label>CSV 文件<input value={path} placeholder="选择或填写 CSV 文件路径" onChange={e=>{setPath(e.target.value);setPreview(null);}}/></label>
      <button type="button" onClick={()=>void perform(async()=>{const ticket=session.currentEpoch();const value=await open({multiple:false,filters:[{name:'CSV 光谱表',extensions:['csv']}]});if(typeof value==='string'&&mounted.current&&session.isCurrentEpoch(ticket)){setPath(value);setPreview(null);}})}>浏览 CSV…</button>
      <label>文件编码<select value={encoding} onChange={e=>{setEncoding(e.target.value);setPreview(null);}}><option value="utf-8-sig">UTF-8</option><option value="gb18030">GB18030／GBK</option></select></label>
      <button type="button" disabled={!path.trim()} onClick={()=>void perform(async()=>{const ticket=session.currentEpoch();const result=await spectralTables.call<CsvPreview>('inspect',{path:path.trim(),encoding});if(!mounted.current||!session.isCurrentEpoch(ticket))return;setPreview(result);setName(result.name);setColumns(result.suggested_spectra);setTarget(result.suggested_target);setSample(result.suggested_sample);setStage('');setWaves('');setLegacyId('');setPending(null);setOrdinary(false);requestId.current=crypto.randomUUID();})}>读取并预览</button>
      {preview&&<>
        <p>{preview.row_count} 条观测，{preview.columns.length} 列。请核对列配置后导入。</p>
        <div className="spectral-preview"><table><thead><tr>{preview.columns.map(col=><th key={col}>{col}</th>)}</tr></thead><tbody>{preview.preview.map((row,i)=><tr key={i}>{row.map((value,j)=><td key={j}>{value}</td>)}</tr>)}</tbody></table></div>
        <label>光谱表名称<input value={name} maxLength={100} onChange={e=>setName(e.target.value)}/></label>
        <label>光谱列（可多选，按原表列顺序）<select multiple size={6} value={columns} onChange={e=>setColumns(Array.from(e.target.selectedOptions,option=>option.value))}>{preview.columns.map(col=><option key={col}>{col}</option>)}</select></label>
        <label>标签／目标值列<select value={target} onChange={e=>setTarget(e.target.value)}><option value="">无目标（保留原数据）</option>{preview.columns.map(col=><option key={col}>{col}</option>)}</select></label>
        <label>样品编号／分组列<select value={sample} onChange={e=>setSample(e.target.value)}><option value="">未提供</option>{preview.columns.map(col=><option key={col}>{col}</option>)}</select></label>
        {!native&&<>
        <label>轴语义（必选）<select value={axisKind} onChange={e=>setAxisKind(e.target.value)}><option value="">请选择</option><option value="unknown">未知轴</option><option value="wavelength">明确波长轴</option><option value="feature">一般特征轴</option><option value="component">分量／PCA得分轴</option></select></label>
        <label>存储数值类型（必选）<select value={dtype} onChange={e=>setDtype(e.target.value)}><option value="">请选择</option>{['float64','float32','int64','uint64','int32','uint16'].map(v=><option key={v} value={v}>{v}{v==='float32'?'（显式有损转换）':''}</option>)}</select></label>
        {!!target&&<><label>目标类型<select value={targetKind} onChange={e=>{setTargetKind(e.target.value);setTargetDtype('');}}><option value="">请选择</option><option value="classification">分类</option><option value="regression">回归</option></select></label><label>目标值编码<select value={targetDtype} onChange={e=>setTargetDtype(e.target.value)}><option value="">请选择</option><option value="integer">整数（直接保留）</option>{targetKind==='classification'?<option value="utf8">文本类别</option>:<option value="float64">float64 回归值</option>}</select></label></>}
        <label>采集批次列<select value={batch} onChange={e=>setBatch(e.target.value)}><option value="">未知（保留空批次）</option>{preview.columns.map(col=><option key={col}>{col}</option>)}</select></label>
        </>}
        <label><input type="checkbox" checked={ordinary} onChange={e=>setOrdinary(e.target.checked)}/>批次不完整时，明确暂按普通数据保存并保留未知批次</label>
        <label>数据阶段（必选）<select value={stage} onChange={e=>setStage(e.target.value)}><option value="">请选择当前数值含义</option>{Object.entries(stages).map(([value,title])=><option key={value} value={value}>{title}</option>)}</select></label>
        <label>明确波长列表的单位<select value={unit} onChange={e=>setUnit(e.target.value)}><option value="nm">nm</option><option value="um">μm</option></select></label>
        <label>波长列表（选择波长轴时必填）<textarea rows={2} value={waves} onChange={e=>setWaves(e.target.value)} placeholder="按上述单位填写，与特征列逐一对应；不从列名推断"/></label>
        <label><input type="checkbox" checked={newImport} onChange={e=>setNewImport(e.target.checked)}/>本次明确发起另一次独立导入（不用于请求重试）</label>
        <button type="button" onClick={()=>void perform(importCurrent)}>确认配置并导入</button>
        {pending&&<><p>{pending.draft?.question}</p><button type="button" disabled={!pending.draft_token&&!pending.review_token} onClick={()=>void perform(async()=>{const session_id=await session.ensureSession();await spectralTables.call('cancel-draft',{session_id,operation_ref:pending.operation_ref,review_token:pending.draft_token||pending.review_token});setPending(null);requestId.current=crypto.randomUUID();setStatus('配置草稿已取消，原记录保留。');})}>取消当前导入草稿</button><button type="button" onClick={()=>void perform(async()=>{const session_id=await session.ensureSession();const r=await spectralTables.call<NonNullable<typeof pending>>('review',{session_id,operation_ref:pending.operation_ref});setPending(r);})}>读取当前追问草稿</button><button type="button" disabled={!pending.draft_token} onClick={()=>void perform(async()=>{const session_id=await session.ensureSession();const r=await spectralTables.call<NonNullable<typeof pending>>('accept-answer',{session_id,operation_ref:pending.operation_ref,review_token:pending.draft_token});setPending(r);setStatus('回答已记录；配置完整后可确认导入。');})}>接受已展示的回答</button><button type="button" onClick={()=>void perform(async()=>{const session_id=await session.ensureSession();const r=await spectralTables.call<{task:{status:string}}>('task',{session_id,operation_ref:pending.operation_ref});setStatus('原任务状态：'+r.task.status);})}>查询原任务</button><button type="button" onClick={()=>void perform(async()=>{const session_id=await session.ensureSession();const r=await spectralTables.call<{task:{status:string}}>('resume',{session_id,operation_ref:pending.operation_ref});setStatus('原任务恢复状态：'+r.task.status);})}>明确恢复原保存任务</button></>}

      </>}
    </fieldset>
    {!!tables.length&&<fieldset disabled={disabled}><legend>从当前数据阶段继续处理</legend>
      <label>本项目光谱表<select value={tableId} onChange={e=>{setTableId(e.target.value);setSteps([]);setRepeat(false);setIndependent(false);}}>{tables.map(item=><option key={item.id} value={item.id}>{item.name} · {item.n_samples} × {item.n_bands} · {stages[item.stage]} · {item.id.slice(0,8)}</option>)}</select></label>
      {selected&&<p>数据阶段：{stages[selected.stage]}；{selected.has_target?'已包含标签／目标值':'无标签／目标值，按声明保留'}。{selected.sample_grouped?'元数据声明按样品分组，计算时仍须核验。':'观测行不自动视为独立实物样品。'}</p>}
      {selected&&<><p>{selected.storage_kind==='legacy_readonly'?'历史 NPZ 只读；旧 sample_ids 不自动成为确认的物理样品身份。':'CSV＋v3 为权威产物；缓存可丢弃。计算入口等待后续适配。'}</p>
        <button type="button" onClick={()=>void perform(async()=>{const filename=selected.storage_kind==='legacy_readonly'?'data.npz':'data.csv';await downloadCurrent(selected.id,filename);})}>下载原数据</button>
        {selected.storage_kind==='csv_v3'&&['metadata.json','evidence.json'].map(filename=><button key={filename} type="button" onClick={()=>void perform(async()=>{await downloadCurrent(selected.id,filename);})}>下载 {filename}</button>)}
        {selected.storage_kind==='legacy_readonly'&&<button type="button" onClick={()=>{setNative(false);setLegacyId(selected.id);setPreview({name:selected.name,sha256:selected.sha256,columns:['sample_id','target',...Array.from({length:selected.n_bands},(_,i)=>'f'+String(i+1).padStart(6,'0'))],row_count:selected.n_samples,preview:[],suggested_spectra:[],suggested_sample:'',suggested_target:''});setName(selected.name+' · CSV');setColumns(Array.from({length:selected.n_bands},(_,i)=>'f'+String(i+1).padStart(6,'0')));setSample('');setTarget(selected.has_target?'target':'');setStage('');setWaves(selected.wavelengths_nm.join(','));setOrdinary(false);requestId.current=crypto.randomUUID();}}>明确另存为 CSV（保留原 NPZ）</button>}
      </>}
      <label>添加预处理<select value={op} onChange={e=>setOp(e.target.value)}>{Object.entries(operations).map(([value,title])=><option key={value} value={value}>{title}</option>)}</select></label>
      <button type="button" onClick={addStep}>添加步骤</button>
      <ol>{steps.map((step,i)=><li key={i}>{operations[step.op]}
        {Object.entries(step).filter(([key,value])=>key!=='op'&&typeof value==='number').map(([key,value])=><label key={key}>{({window:'窗口',polyorder:'多项式阶数',derivative:'导数阶数',delta_nm:'波长步长（nm）',n_components:'主成分数',ddof:'自由度'} as Record<string,string>)[key]||key}<input type="number" value={String(value)} onChange={e=>setSteps(rows=>rows.map((item,index)=>index===i?{...item,[key]:Number(e.target.value)}:item))}/></label>)}
        <button type="button" onClick={()=>setSteps(rows=>rows.filter((_,index)=>index!==i))}>移除</button></li>)}</ol>
      {!steps.length&&<p>当前未配置计算步骤；执行入口尚未开放。</p>}
      {selected?.stage==='preprocessed'&&!!steps.length&&<label><input type="checkbox" checked={repeat} onChange={e=>setRepeat(e.target.checked)}/>确认在已预处理数据上再次执行上述步骤</label>}
      <button type="button" disabled={true||!steps.length||steps.some(step=>['msc','center','standard_scale','pca'].includes(step.op))} onClick={()=>void operate('preprocess')}>仅执行预处理并保存新表</button>
      <p>以下保留历史配置；CSV 预处理及训练适配尚未交付。</p>
      <label>建模任务<select value={task} onChange={e=>setTask(e.target.value)}><option value="classification">分类（标签可以是文本或数值类别）</option><option value="regression">回归（连续数值目标）</option></select></label>
      <label>模型<select value={model} onChange={e=>setModel(e.target.value)}><option value="pls">{task==='classification'?'PLS-DA':'PLS 回归'}</option><option value="svm">{task==='classification'?'SVM':'SVR'}</option><option value="rf">随机森林</option></select></label>
      {model==='pls'&&<label>潜变量数量<input type="number" min={1} value={components} onChange={e=>setComponents(e.target.value)}/></label>}
      {model==='svm'&&<label>C<input type="number" min={0.001} step="any" value={C} onChange={e=>setC(e.target.value)}/></label>}
      {model==='rf'&&<label>树数量<input type="number" min={1} max={500} value={trees} onChange={e=>setTrees(e.target.value)}/></label>}
      <label>测试集比例<input type="number" min={0.01} max={0.59} step={0.01} value={fraction} onChange={e=>setFraction(e.target.value)}/></label>
      <label>划分随机种子<input type="number" min={0} value={seed} onChange={e=>setSeed(e.target.value)}/></label>
      {!selected?.sample_grouped&&<label><input type="checkbox" checked={independent} onChange={e=>setIndependent(e.target.checked)}/>确认每行是独立样品，不包含同一样品的重复测量</label>}
      <p>此处保留历史配置与结果视图；CSV 计算适配未交付，执行按钮停用。</p>
      <button type="button" disabled={true||!selected?.has_target||(!selected?.sample_grouped&&!independent)} onClick={()=>void operate('train')}>{busy?'正在执行…':'确认方案并建模'}</button>
      {!!runs.filter(row=>row.kind==='model').length&&<><label>本项目已训练模型<select value={modelId} onChange={e=>setModelId(e.target.value)}>{runs.filter(row=>row.kind==='model').map(row=><option key={row.id} value={row.id}>{row.name} · {row.id.slice(0,8)}</option>)}</select></label>
        <button type="button" disabled={true} onClick={()=>void operate('predict')}>使用所选模型预测当前光谱表</button></>}
    </fieldset>}
    {busy&&<p role="status">正在读取或保存，请稍候…</p>}{error&&<p role="alert">{error}</p>}{status&&<p role="status">{status}</p>}
    {!!runs.length&&<details><summary>本项目光谱表处理记录（{runs.length}）</summary>{[...runs].reverse().map(row=><section key={row.id}><strong>{row.name}</strong>
      {row.metrics&&<table><thead><tr><th>指标</th><th>训练集（{row.n_train}）</th><th>留出测试集（{row.n_test}）</th></tr></thead><tbody>{Object.keys(row.metrics.test).map(key=><tr key={key}><th>{metricNames[key]||key}</th><td>{row.metrics!.train[key]?.toFixed(4)??'未定义'}</td><td>{row.metrics!.test[key]?.toFixed(4)??'未定义'}</td></tr>)}</tbody></table>}
      <p>项目内保存位置：<code>{row.output_relative}</code></p></section>)}</details>}
  </details>;
}
