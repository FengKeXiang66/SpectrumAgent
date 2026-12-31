import {ExploreButton} from '../exploration/Exploration';
import {useEffect,useRef,useState} from 'react';
import {open,save} from '@tauri-apps/plugin-dialog';
import type {AssistantSession} from './useSession';
import type {SendAction} from './ui-actions';
import {requestError} from './sse';
import {spectralTables,type CsvPreview,type SpectralTable,type TableStage} from './spectral-table-api';
import {CsvDatasetPreview,type DatasetView} from './CsvDatasetPreview';
import {displayName} from '../datasets/types';
import {canPrepareCsv} from './workflow-actions';

const stages:Record<TableStage,string>={raw_dn:'原始光强 / DN',reflectance:'反射率',preprocessed:'已完成预处理',unknown:'数值含义未知',absorbance:'吸光度'};

export const tableLabel=(item:SpectralTable)=>
  `${item.name} · ${item.n_samples} 行光谱 × ${item.n_bands} 波段 · ${stages[item.stage]} · ${item.id.slice(0,8)}`;

export type ImportChoices={client_request_id:string;axis_kind:string;dtype:string;target_kind:string;target_dtype:string;batch_column:string;ordinary:boolean};
export function CsvTableActions({table,disabled,send,onConversation,onPreview,canTrain=true}:{
  canTrain?:boolean;
  table:SpectralTable;disabled:boolean;send:SendAction;onConversation?():void;onPreview():void;
}){
  return <div className="work-actions">
    <button type="button" className="draft-primary" disabled={disabled||!table.has_target||!canTrain}
      onClick={()=>{onConversation?.();void send({kind:'csv_start_training',table_id:table.id});}}>用此表新建训练方案</button>
    <button type="button" disabled={disabled}
      onClick={()=>{onConversation?.();void send({kind:'inference_from_csv',table_id:table.id});}}>用已归档模型预测此表</button>
    <button type="button" onClick={onPreview}>查看数据集与统计</button>
    <button type="button" disabled={disabled}
      onClick={()=>{onConversation?.();void send({kind:'data_profile_run',source_kind:'project_csv',table_id:table.id});}}>查看数据分布</button>
  </div>;
}
export function parseWavelengthHeaders(columns: string[]) {
  if (columns.length < 2) throw Error('请至少选择两列光谱。');
  const values = columns.map(column => {
    const value = Number(column);
    if (column !== column.trim() || !/^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$/.test(column)
        || !Number.isFinite(value) || value <= 0) {
      throw Error(`列名 ${JSON.stringify(column)} 须为有限的正数波长，请核对列名或手动填写。`);
    }
    return value;
  });
  if (values.some((value, i) => i > 0 && value <= values[i - 1])) {
    throw Error('所选光谱列的波长须严格递增，请核对列顺序或手动填写。');
  }
  return values;
}

export function csvImportBody(preview:CsvPreview,path:string,encoding:string,name:string,columns:string[],target:string,sample:string,stage:string,unit:string,waves:string,choices:ImportChoices) {
  if(!stage) throw Error('请声明当前数据阶段');
  if(!columns.length) throw Error('请选择特征列');
  if(!choices.axis_kind||!choices.dtype) throw Error('请明确轴语义及存储数值类型');
  if(target&&(!choices.target_kind||!choices.target_dtype)) throw Error('请明确目标类型（分类／回归）及目标值编码');
  const axis=choices.axis_kind==='wavelength'?waves.trim().split(/[,，\s]+/).filter(Boolean).map(Number):undefined;
  if(axis&&!['nm','um'].includes(unit)) throw Error('请明确选择波长单位。');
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

export default function SpectralTablesPanel({session,samplingStatus,onSampling,onConversation,onViewTable}:{session:AssistantSession;onViewTable?:(id:string,name:string)=>void;
  samplingStatus?:import('./SamplingCard').SamplingState['status'];onSampling?(mode?:'new'|'resume'):void;onConversation?():void}) {
  const [tables,setTables]=useState<SpectralTable[]>([]);
  const [path,setPath]=useState(''),[encoding,setEncoding]=useState('utf-8-sig'),[preview,setPreview]=useState<CsvPreview|null>(null);
  const [name,setName]=useState(''),[columns,setColumns]=useState<string[]>([]),[target,setTarget]=useState(''),[sample,setSample]=useState('');
  const [stage,setStage]=useState(''),[unit,setUnit]=useState(''),[waves,setWaves]=useState('');
  const [tableId,setTableId]=useState('');
  const [busy,setBusy]=useState(false),[error,setError]=useState(''),[status,setStatus]=useState('');
  const [manual,setManual]=useState(false);
  const [datasetPreview,setDatasetPreview]=useState<{id:string;data:DatasetView}|null>(null);
  const [axisKind,setAxisKind]=useState(''),[dtype,setDtype]=useState(''),[targetKind,setTargetKind]=useState(''),[targetDtype,setTargetDtype]=useState('');
  const [batch,setBatch]=useState(''),[ordinary,setOrdinary]=useState(false),[native,setNative]=useState(false),[metaPath,setMetaPath]=useState(''),[evidencePath,setEvidencePath]=useState('');
  const [legacyId,setLegacyId]=useState('');
  const requestId=useRef(crypto.randomUUID());
  const [newImport,setNewImport]=useState(false);
  const [pending,setPending]=useState<{operation_ref:string;draft_token?:string;review_token?:string;draft?:{question:string}}|null>(null);
  async function downloadCurrent(table_id:string,filename:string,defaultPath=filename){
    const destination=await save({defaultPath});
    if(destination){
      await spectralTables.download(table_id,filename,destination);
      setStatus(filename==='readable.csv'?'已保存通用 CSV。':'已保存经核验的原产物副本。');
    }
  }
  function fillWavelengthsFromHeaders(){
    setError('');
    setStatus('');
    try {
      setWaves(parseWavelengthHeaders(columns).join(', '));
      if (!axisKind) setAxisKind('wavelength');
      setStatus('已填入所选列名中的波长，请核对波长单位和数值。');
    } catch (e) {
      setError(requestError(e));
    }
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
    if(result.dataset){setTables(rows=>rows.some(r=>r.id===result.dataset!.id)?rows:[...rows,result.dataset!]);setTableId(result.dataset.id);setPreview(null);setPending(null);setNewImport(false);requestId.current=crypto.randomUUID();setStatus('已保存 CSV 权威数据集：'+result.dataset.data_relative);
      session.tableSaved(result.dataset.id);}
    else {setPending(result);setStatus(result.draft?.question||('原任务状态：'+result.task?.status+'；请查询或明确恢复原任务'));}
  }
  const mounted=useRef(true);
  useEffect(()=>{
    let active=true;
    const changed=(event:Event)=>{
      const detail=(event as CustomEvent<{projectId:string;id:string}>).detail;
      if(detail.projectId!==session.projectId)return;
      void spectralTables.call<{tables:SpectralTable[]}>('list').then(page=>{
        if(active){setTables(page.tables);setTableId(detail.id);}
      }).catch(e=>{if(active)setError(requestError(e));});
    };
    window.addEventListener('spectrumagent:spectral-tables-changed',changed);
    return()=>{active=false;window.removeEventListener('spectrumagent:spectral-tables-changed',changed);};
  },[session.projectId]);
  const selected=tables.find(item=>item.id===tableId);
  const disabled=busy||!session.enabled||session.state.busy||session.loading;
  const canTrain=canPrepareCsv(session.active?.workflow_actions);
  useEffect(()=>{mounted.current=true;return()=>{mounted.current=false;};},[]);
  useEffect(()=>{
    const entry=[...session.state.entries].reverse().find(row=>row.event==='user');
    if(entry?.event!=='user')return;
    const match=entry.data.content.match(/["“]([^"”\n]+\.csv)["”]|([A-Za-z]:[\\/][^\s"“”]+\.csv)/i);
    if(match){setManual(true);setPath(match[1]||match[2]);setPreview(null);}
  },[session.state.entries]);
  useEffect(()=>{
    if(!session.enabled)return;
    let active=true;
    void spectralTables.call<{tables:SpectralTable[]}>('list').then(page=>{if(active){setTables(page.tables);setTableId(id=>id||page.tables.at(-1)?.id||'');}}).catch(e=>{if(active)setError(requestError(e));});
    return()=>{active=false;};
  },[session.enabled]);
  async function perform(action:()=>Promise<void>){
    const ticket=session.currentEpoch();setBusy(true);setError('');setStatus('');
    try{await action();}catch(e){if(mounted.current&&session.isCurrentEpoch(ticket))setError(requestError(e));}
    finally{if(mounted.current)setBusy(false);}
  }
  return <><button type="button" className="draft-primary" disabled={disabled||!onSampling}
    onClick={()=>onSampling?.(samplingStatus?'resume':undefined)}>{samplingStatus?
      {review:'继续核对采样方案',running:'查看采样进度',failed:'查看采样失败原因',succeeded:'查看本对话采样结果'}[samplingStatus]:'从已标注 ENVI 采样提取新表'}</button>
  {samplingStatus&&samplingStatus!=='running'&&<button type="button" disabled={disabled||!onSampling}
    onClick={()=>onSampling?.('new')}>{samplingStatus==='review'?'从项目全部已保存标注新建并替换当前方案':'从项目全部已保存标注新建采样方案'}</button>}
  <section className="spectral-tables"><h3>项目光谱表（{tables.length}）</h3>
    <p>导入、查看或下载光谱表。每行是一条观测，监督训练需要明确的分类或回归目标与物理波长轴。</p>
    <ExploreButton key={session.projectId+':'+selected?.id} tableId={selected?.has_target&&selected.storage_kind==='csv_v3'?selected.id:undefined}
      tableName={selected?.name}/>
    {!tables.length&&!busy&&<p>当前项目暂无光谱表，可直接拖入 CSV 到对话区导入。</p>}
    {!!tables.length&&<fieldset disabled={disabled}><legend>本项目光谱表（只读）</legend>
      <label>本项目光谱表<select value={tableId} onChange={e=>{setTableId(e.target.value);}}>{tables.map(item=><option key={item.id} value={item.id}>{tableLabel(item)}</option>)}</select></label>
      {selected&&<p>数据阶段：{stages[selected.stage]}；{selected.has_target?'已包含标签／目标值':'无标签／目标值，按声明保留'}。{selected.sample_grouped?'元数据声明按样品分组，计算时仍须核验。':'观测行不自动视为独立实物样品。'}</p>}
      {selected&&<>
        {selected.storage_kind==='legacy_readonly'?<p>历史 NPZ 只读，旧 sample_ids 不自动成为确认的物理样品身份。</p>
          :!selected.has_target?<p>可查看分布或用归档模型预测。训练请选择带目标值的表。</p>
          :!canTrain?<p>请先查看当前训练或寻优任务的进度。</p>
          :session.active?.workflow_state?.training_draft&&<p>新方案将在本项目的新对话中打开。</p>}
        {onViewTable&&<button type="button" onClick={()=>onViewTable(selected.id,selected.name)}>在查看器中浏览</button>}
        <button type="button" onClick={()=>void perform(async()=>{const filename=selected.storage_kind==='legacy_readonly'?'data.npz':'data.csv';await downloadCurrent(selected.id,filename);})}>下载原数据</button>
        {selected.storage_kind==='csv_v3'&&<button type="button" onClick={()=>void perform(
          ()=>downloadCurrent(selected.id,'readable.csv',`${selected.name}-wavelengths.csv`))}>下载通用 CSV（波长表头）</button>}
        {selected.storage_kind==='csv_v3'&&<button type="button" onClick={()=>void perform(
          ()=>downloadCurrent(selected.id,'data.npz',selected.name+'.npz'))}>下载标准 NPZ</button>}
        {selected.storage_kind==='csv_v3'&&<CsvTableActions table={selected} canTrain={canTrain} disabled={!session.canSend||!!session.state.pending}
          send={session.sendAction} onConversation={onConversation} onPreview={()=>void perform(async()=>{
            const epoch=session.currentEpoch();
            const data=await spectralTables.call<DatasetView>('read',{table_id:selected.id});
            if(mounted.current&&session.isCurrentEpoch(epoch))setDatasetPreview({id:selected.id,data});
          })}/>}
        {datasetPreview?.id===selected.id&&<CsvDatasetPreview data={datasetPreview.data}
          sourceNames={new Map(session.records.map(record=>[record.id,displayName(record)]))}/>}
        {selected.storage_kind==='csv_v3'&&['metadata.json','evidence.json'].map(filename=><button key={filename} type="button" onClick={()=>void perform(async()=>{await downloadCurrent(selected.id,filename);})}>下载 {filename}</button>)}
        {selected.storage_kind==='legacy_readonly'&&<button type="button" onClick={()=>{setManual(true);setNative(false);setLegacyId(selected.id);setPreview({name:selected.name,sha256:selected.sha256,columns:['sample_id','target',...Array.from({length:selected.n_bands},(_,i)=>'f'+String(i+1).padStart(6,'0'))],row_count:selected.n_samples,preview:[],suggested_spectra:[],suggested_sample:'',suggested_target:''});setName(selected.name+' · CSV');setColumns(Array.from({length:selected.n_bands},(_,i)=>'f'+String(i+1).padStart(6,'0')));setSample('');setTarget(selected.has_target?'target':'');setStage('');setUnit('nm');setWaves(selected.wavelengths_nm.join(','));setOrdinary(false);requestId.current=crypto.randomUUID();}}>明确另存为 CSV（保留原 NPZ）</button>}
      </>}
    </fieldset>}
    {busy&&<p role="status">正在读取或保存，请稍候…</p>}{error&&<p role="alert">{error}</p>}{status&&<p role="status">{status}</p>}
    <details open={manual} onToggle={e=>setManual(e.currentTarget.open)}>
    <summary>高级／离线手动导入 CSV</summary>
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
        <label>明确波长列表的单位<select value={unit} onChange={e=>setUnit(e.target.value)}><option value="">请选择单位</option><option value="nm">nm</option><option value="um">μm</option></select></label>
        <label>波长列表（选择波长轴时必填）<textarea rows={2} value={waves} onChange={e=>setWaves(e.target.value)} placeholder="按上述单位填写，与特征列逐一对应"/></label>
        {!native&&<button type="button" onClick={fillWavelengthsFromHeaders}>按所选光谱列名一键填入</button>}
        <label><input type="checkbox" checked={newImport} onChange={e=>setNewImport(e.target.checked)}/>本次明确发起另一次独立导入（不用于请求重试）</label>
        <button type="button" onClick={()=>void perform(importCurrent)}>确认配置并导入</button>
        {pending&&<><p>{pending.draft?.question}</p><button type="button" disabled={!pending.draft_token&&!pending.review_token} onClick={()=>void perform(async()=>{const session_id=await session.ensureSession();await spectralTables.call('cancel-draft',{session_id,operation_ref:pending.operation_ref,review_token:pending.draft_token||pending.review_token});setPending(null);requestId.current=crypto.randomUUID();setStatus('配置草稿已取消，原记录保留。');})}>取消当前导入草稿</button><button type="button" onClick={()=>void perform(async()=>{const session_id=await session.ensureSession();const r=await spectralTables.call<NonNullable<typeof pending>>('review',{session_id,operation_ref:pending.operation_ref});setPending(r);})}>读取当前追问草稿</button><button type="button" disabled={!pending.draft_token} onClick={()=>void perform(async()=>{const session_id=await session.ensureSession();const r=await spectralTables.call<NonNullable<typeof pending>>('accept-answer',{session_id,operation_ref:pending.operation_ref,review_token:pending.draft_token});setPending(r);setStatus('回答已记录；配置完整后可确认导入。');})}>接受已展示的回答</button><button type="button" onClick={()=>void perform(async()=>{const session_id=await session.ensureSession();const r=await spectralTables.call<{task:{status:string}}>('task',{session_id,operation_ref:pending.operation_ref});setStatus('原任务状态：'+r.task.status);})}>查询原任务</button><button type="button" onClick={()=>void perform(async()=>{const session_id=await session.ensureSession();const r=await spectralTables.call<{task:{status:string}}>('resume',{session_id,operation_ref:pending.operation_ref});setStatus('原任务恢复状态：'+r.task.status);})}>明确恢复原保存任务</button></>}

      </>}
    </fieldset>
    </details>
  </section></>;
}
