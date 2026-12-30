import {useEffect,useRef,useState} from 'react';
import {open} from '@tauri-apps/plugin-dialog';
import type {PredictionOptions} from './prediction-guide';
import './prediction.css';
import type {ExperimentResult} from './api';
import {spectralTables,type SpectralTable} from './spectral-table-api';
import {tableLabel} from './SpectralTablesPanel';
import {requestError} from './sse';
import type {SendAction,UiAction} from './ui-actions';

export function PredictionChoices({card,send,disabled}:{card:PredictionOptions;send:SendAction;disabled:boolean}){
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState('');
  const current=useRef(false);
  useEffect(()=>{current.current=true;return ()=>{current.current=false;};},[card.model_id]);
  async function chooseFile(){
    setBusy(true);setError('');
    try{
      const picked=await open({multiple:true,title:'选择同一采样方式的光谱表',filters:[{name:'光谱表',extensions:['csv']}]});
      if(!current.current||!picked?.length)return;
      if(picked.length>20){setError('一次最多选择 20 个文件。');return;}
      await send({kind:'inference_from_files',model_id:card.model_id,paths:picked});
    }catch(e){if(current.current)setError(requestError(e));}
    finally{if(current.current)setBusy(false);}
  }
  return <section className="draft-group prediction-choices" aria-label="选择预测输入">
    <h3>用哪份数据预测？</h3>
    <p>{card.requirements}</p>
    <div className="work-actions prediction-tables">
      {card.choices.map(t=><button key={t.id} type="button" disabled={disabled||busy}
        onClick={()=>send({kind:'inference_from_csv',model_id:card.model_id,table_id:t.id})}>
        <strong>{t.name} · {t.label}</strong>{t.note&&<small>{t.note}</small>}
      </button>)}
      <button type="button" disabled={disabled||busy} onClick={chooseFile}>选择新 CSV</button>
    </div>
    {card.rejected.length>0&&<details className="draft-details"><summary>为什么有 {card.rejected.length} 张表不能选？</summary>
      <ul>{card.rejected.map((reason,i)=><li key={i}>{reason}</li>)}</ul></details>}
    {error&&<p role="alert">{error}</p>}
  </section>;
}

function useProjectTables(){
  const [tables,setTables]=useState<SpectralTable[]>();
  const [error,setError]=useState('');
  const mounted=useRef(false);
  useEffect(()=>{
    mounted.current=true;
    void spectralTables.call<{tables:SpectralTable[]}>('list').then(page=>{
      if(mounted.current)setTables(page.tables.filter(table=>table.storage_kind==='csv_v3'));
    }).catch(e=>{if(mounted.current)setError(requestError(e));});
    return ()=>{mounted.current=false;};
  },[]);
  return {tables,error,setError,mounted};
}

export function ChangeTable({disabled,exclude,training,onSelect}:{
  disabled:boolean;exclude:string[];training?:boolean;onSelect:(id:string)=>void;
}){
  const [open,setOpen]=useState(false);
  return <div className="work-actions">
    <button type="button" disabled={disabled} aria-expanded={open} onClick={()=>setOpen(!open)}>
      {open?'收起光谱表':training?'更换测试表':'更换输入'}
    </button>
    {open&&<TableOptions disabled={disabled} exclude={exclude} training={training}
      onSelect={id=>{setOpen(false);onSelect(id);}}/>}
  </div>;
}

function TableOptions({disabled,exclude,training,onSelect}:{
  disabled:boolean;exclude:string[];training?:boolean;onSelect:(id:string)=>void;
}){
  const {tables,error}=useProjectTables();
  const options=tables?.filter(t=>!exclude.includes(t.id)&&(!training||t.has_target));
  if(error)return <p role="alert">{error}</p>;
  if(!options)return <p role="status">正在读取项目光谱表…</p>;
  if(!options.length)return <p>暂无其他项目表，请先导入{training?'带目标的':''}光谱表。</p>;
  return <div className="work-actions prediction-tables">{options.map(t=>
    <button type="button" key={t.id} disabled={disabled} onClick={()=>onSelect(t.id)}>{tableLabel(t)}</button>)}</div>;
}

export default function PredictionPicker({result,disabled,send,onClose}:{
  result:ExperimentResult;disabled:boolean;send:SendAction;onClose():void;
}){
  const {model_id,wavelengths_nm:axis,preprocessing}=result.model;
  const steps=preprocessing?.map(step=>step.op.toUpperCase()).join(' → ')??'未记录';
  const envi=result.task_type!=='regression'&&(result.model.evaluation_unit==='center_pixel'||
    result.model.input_stage==='roi_images'&&result.model.evaluation_unit==='region');
  const csvOnly=['pixel','region_center','region_aggregate'].includes(result.model.input_stage);
  const partition=result.model.csv_partition;
  const sourceTables=new Set([partition?.train_source_table_id,partition?.independent_test_source_table_id,
    partition?.development_regression_source_table_id].filter(Boolean));
  const {tables,error,setError,mounted}=useProjectTables();
  const fresh=tables?.filter(t=>!sourceTables.has(t.id));
  const sampling=result.model.spectrum_label?.split('来源取谱 ')[1];
  const [picking,setPicking]=useState(false);
  function choose(action:UiAction){
    if(!mounted.current||disabled)return;
    mounted.current=false;
    onClose();
    void send(action);
  }
  async function browse(directory:boolean){
    setPicking(true);
    try{
      const selected=await open({directory,multiple:!directory,title:directory?'选择预测数据目录':'选择同一种格式的预测文件',
        filters:directory?undefined:[{name:'预测数据',extensions:csvOnly?['csv']:['csv','npz','mat',...(envi?['hdr','spe','img','dat','raw']:[])]}]});
      if(!selected||!selected.length)return;
      const paths=Array.isArray(selected)?selected:[selected];
      if(paths.length>20){setError('一次最多选择 20 个文件，也可以直接选择目录。');return;}
      choose({kind:'inference_from_files',model_id,paths});
    }catch(e){if(mounted.current)setError(requestError(e));}
    finally{if(mounted.current)setPicking(false);}
  }
  return <section className="draft-group" aria-label="选择预测数据">
    <h4>选择预测数据 · 模型 {model_id.slice(0,8)}</h4>
    <p>沿用预处理：{steps||'无附加步骤'} · {axis.length} 个波段（{axis[0]}–{axis.at(-1)} nm）</p>
    {sampling&&<p>采样方式 · {sampling}</p>}
    <p>先核对输入，回复“确认预测”才会运行。</p>
    {!tables&&!error&&<p role="status">正在读取项目光谱表…</p>}
    {fresh?.length===0&&<p>暂无新表，可选择本地光谱表。</p>}
    {!!tables?.some(t=>sourceTables.has(t.id))&&<p>已排除本模型的建模和评价来源表。</p>}
    {error&&<p role="alert">{error}</p>}
    <div className="work-actions prediction-tables">
      {fresh?.map(table=><button type="button" key={table.id} disabled={disabled||picking}
        onClick={()=>choose({kind:'inference_from_csv',model_id,table_id:table.id})}>{tableLabel(table)}</button>)}
    </div>
    <div className="work-actions">
      <button type="button" disabled={disabled||picking} onClick={()=>browse(false)}>选择文件（{csvOnly?'CSV':envi?'CSV、NPZ、MAT、ENVI':'CSV、NPZ、MAT'}）</button>
      <button type="button" disabled={disabled||picking} onClick={()=>browse(true)}>选择目录</button>
      <button type="button" onClick={onClose}>取消</button>
    </div>
  </section>;
}
