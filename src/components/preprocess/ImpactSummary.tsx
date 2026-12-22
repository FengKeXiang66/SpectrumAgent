import {useEffect,useRef,useState} from 'react';
import {currentWorkspace,type ImpactSummary as Summary} from './current';
import {statusNames} from '../project-results/api';

export function ImpactSummary({data,preview=false}:{data:Summary;preview?:boolean}){
  return <section aria-label={preview?'变更影响预览':'当前工作区对照'} style={{maxHeight:280,overflow:'auto',overflowWrap:'anywhere'}}>
    <strong>{preview?'已知涉及 '+data.count+' 条记录':'当前工作区对照'}</strong>
    {data.notes.map(note=><p key={note}>{note}</p>)}
    {data.items.map((item,index)=><details key={index} open={!preview}>
      <summary>{item.name} · {item.label}{item.status && ' · 历史状态 '+(statusNames[item.status]??'待核对')}</summary>
      {item.causes.map((cause,i)=><p key={i}>{cause.direct?'直接':'间接'} · {cause.reason}<br/>{cause.next_step}</p>)}
      {item.more_reasons && <p>还有其他相关原因，仅展示前 10 条。</p>}
    </details>)}
    <p>{data.guidance}</p>
  </section>;
}

export function AnnotationImpact({projectId,sessionId,id,revision,projected}:{
  projectId:string;sessionId?:string;id:string;revision:number;projected:boolean;
}){
  const [data,setData]=useState<Summary|null>(null);
  const [busy,setBusy]=useState(false),[error,setError]=useState(false);
  const generation=useRef(0);
  useEffect(()=>()=>{generation.current++;},[]);
  async function load(){
    const request=++generation.current;
    setBusy(true);setError(false);setData(null);
    try{
      const result=await currentWorkspace.impact({kind:'annotation',project_id:projectId,session_id:sessionId,id,revision,projected});
      if(generation.current===request)setData(result);
    }catch{
      if(generation.current===request)setError(true);
    }finally{
      if(generation.current===request)setBusy(false);
    }
  }
  return <div>
    <button type="button" disabled={busy} onClick={()=>void load()}>{busy?'正在读取影响…':data?'刷新影响预览':'查看本图变更影响'}</button>
    {error && <p role="alert">未能确认影响范围，请核对项目、会话和标注修订后重新查看。</p>}
    {data && <ImpactSummary data={data} preview/>}
  </div>;
}
