import {useLayoutEffect,useState,type RefObject} from 'react';
import type {WorkflowState} from './api';
import type {SendAction,UiAction} from './ui-actions';
import type {InferenceDraft} from './InferenceDraftCard';
import type {Scalars} from './sse';

type Cards={train?:Scalars;infer?:InferenceDraft;study?:Scalars;csv?:Scalars;intake?:{id:string;stage:string}};
type Dock={title:string;disabled:boolean;buttons:{label:string;action:UiAction}[]};

export function samplingDock(status?:string):Dock|null {
  return status==='review'||status==='running'
    ? {title:status==='running'?'光谱采样 · 执行中':'光谱采样 · 待确认',buttons:[],disabled:false}:null;
}

export function deriveActiveDock(s:WorkflowState|undefined,c:Cards,busy:boolean):Dock|null {
  if(!s)return null;
  const {stage,active_confirmation:auth,training_draft:t,inference:i}=s;
  const buttons:Dock['buttons']=[];
  const dock=(title:string)=>({title,buttons,disabled:busy||stage.endsWith('_running')});
  if(stage.startsWith('training_draft_')&&t?.active&&t.revision===c.train?.draft_revision){
    if(stage==='training_draft_ready'&&t.ready&&c.train.draft_ready===true&&auth?.kind==='experiment'&&
      auth.revision===t.revision&&auth.review_token&&auth.review_token===c.train.draft_review_token){
      buttons.push({label:'确认训练',action:{kind:'experiment_confirm',revision:t.revision,review_token:auth.review_token}});
      if(t.has_preprocessing)buttons.push({label:'对比预处理前后分布',action:{kind:'data_profile_run',source_kind:'active_draft'}});
    }
    return dock('训练方案 · 修订 '+t.revision+(buttons.length?'（已就绪）':'（待核对）'));
  }
  if(stage.startsWith('inference_draft_')&&i?.active&&i.revision===c.infer?.revision){
    if(stage==='inference_draft_ready'&&i.ready&&c.infer.editable&&c.infer.ready&&auth?.kind==='inference'&&
      auth.revision===i.revision&&auth.review_token&&auth.review_token===c.infer.review_token)
      buttons.push({label:'确认推理',action:{kind:'inference_confirm',revision:i.revision,review_token:auth.review_token}});
    return dock('推理方案 · '+(buttons.length?'待确认':'待核对'));
  }
  if(stage==='study_preview'&&s.study?.preview_pending&&s.study.study_id===c.study?.study_preview_id){
    if(auth?.kind==='study'&&auth.review_token===s.study.study_id&&auth.revision===t?.revision)
      buttons.push({label:s.study.exploratory?'确认探索性寻优':'确认寻优',action:{kind:'study_confirm',study_preview_id:s.study.study_id}});
    return dock('寻优方案 · 待确认');
  }
  if(s.csv_import&&c.csv?.source_ref===s.csv_import.source_ref){
    const id=s.csv_import.table_id;
    if(stage==='csv_imported'&&!s.csv_import.pending&&id&&id===c.csv.table_id&&c.csv.stage==='imported'){
      if(c.csv.has_target===true)buttons.push({label:'新建训练方案',action:{kind:'csv_start_training',table_id:id}});
      return dock('CSV 已导入');
    }
    if(stage==='csv_review'&&c.csv.stage==='review')return dock(s.csv_import.ready?'CSV · 待审阅':'CSV · 待补充');
  }
  if(stage==='data_intake'&&c.intake&&c.intake.id===s.data_intake?.intake_id&&c.intake.stage===s.data_intake.stage)
    return dock(c.intake.stage==='imported'?'数据接入 · 已登记':'数据接入 · 待补充');
  return null;
}

export default function ActiveActionDock({dock,target,root,send}:{dock:Dock|null;target:HTMLElement|null;root:RefObject<HTMLDivElement|null>;send:SendAction}){
  const [outside,setOutside]=useState<Element|null>(null);
  useLayoutEffect(()=>{
    setOutside(null);
    if(!target||!root.current||typeof IntersectionObserver==='undefined')return;
    const observer=new IntersectionObserver(entries=>setOutside(entries.at(-1)?.isIntersecting?null:target),{root:root.current});
    observer.observe(target);
    return ()=>observer.disconnect();
  },[target,root]);
  if(!dock||!target||outside!==target)return null;
  return <div className="active-action-dock">
    <strong title={dock.title}>{dock.title}</strong>
    <button onClick={()=>{
      target.scrollIntoView({behavior:'smooth',block:'center'});
      target.animate?.([{background:'#bde9fa'},{background:'transparent'}],1400);
    }}>{dock.buttons.length?'↑ 定位卡片':'↑ 去卡片处理'}</button>
    {dock.buttons.map(b=><button key={b.label} disabled={dock.disabled} onClick={()=>send(b.action)}>{b.label}</button>)}
  </div>;
}
