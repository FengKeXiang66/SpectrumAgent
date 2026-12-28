import {useEffect,useRef,useState} from 'react';
import {open} from '@tauri-apps/plugin-dialog';
import type {ExperimentResult} from './api';
import {spectralTables,type SpectralTable} from './spectral-table-api';
import {tableLabel} from './SpectralTablesPanel';
import {requestError} from './sse';
import type {SendAction,UiAction} from './ui-actions';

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
  const {tables,error,setError,mounted}=useProjectTables();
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
        filters:directory?undefined:[{name:'预测数据',extensions:['csv','npz','mat',...(envi?['hdr','spe','img','dat','raw']:[])]}]});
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
    <p>选择后先核对输入，确认方案后才开始预测。</p>
    {!tables&&!error&&<p role="status">正在读取项目光谱表…</p>}
    {tables?.length===0&&<p>暂无项目 CSV，可选择本地文件或目录。</p>}
    {error&&<p role="alert">{error}</p>}
    <div className="work-actions prediction-tables">
      {tables?.map(table=><button type="button" key={table.id} disabled={disabled||picking}
        onClick={()=>choose({kind:'inference_from_csv',model_id,table_id:table.id})}>{tableLabel(table)}</button>)}
    </div>
    <div className="work-actions">
      <button type="button" disabled={disabled||picking} onClick={()=>browse(false)}>选择文件（CSV、NPZ、MAT{envi?'、ENVI':''}）</button>
      <button type="button" disabled={disabled||picking} onClick={()=>browse(true)}>选择目录</button>
      <button type="button" onClick={onClose}>取消</button>
    </div>
  </section>;
}
