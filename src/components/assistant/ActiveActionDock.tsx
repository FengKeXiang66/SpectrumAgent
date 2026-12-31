import {useLayoutEffect,useState,type RefObject} from 'react';
import type {WorkflowActions, WorkflowState} from './api';
import {canPrepareCsv,objectFor,showInteraction} from './workflow-actions';
import type {SendAction,UiAction} from './ui-actions';
import type {InferenceDraft} from './InferenceDraftCard';
import type {Scalars} from './sse';

type Cards={train?:Scalars;rolesPending?:boolean;infer?:InferenceDraft;study?:Scalars;csv?:Scalars;intake?:{id:string;stage:string}};
type Dock={title:string;disabled:boolean;buttons:{label:string;action:UiAction}[]};

// The message timeline locates a card. Only a current receipt may authorize it.
export function draftAccess(s:WorkflowState|undefined, c:Cards, view?:WorkflowActions|null) {
  if (s && !s.training_draft && !c.infer && !c.study && c.train && c.train.draft_active!==false
      && s.training_reset_revision && s.training_reset_revision===c.train.draft_revision)
    return {reset:true,current:false,visible:false,confirm:false,row:undefined};
  const review = c.train?.draft_ready === true || c.infer?.ready === true || !!c.study;
  if (!s || (!view && s.stage === 'empty')) return {current:false, visible:false, confirm:false, row:undefined};
  const auth = s.active_confirmation;
  if (c.study) {
    const id = c.study.study_preview_id;
    const row = objectFor(view,'study','draft',s.training_draft?.revision);
    const current = !!s.study?.preview_pending && typeof id === 'string' && s.study.study_id === id
      && (!view || !!row) && (c.study.training_revision === undefined || c.study.training_revision === s.training_draft?.revision);
    return {row, current, visible:current, confirm:current && (!view || showInteraction(row,'confirm')) && auth?.kind === 'study' && auth.review_token === id
      && auth.revision === s.training_draft?.revision
      && (c.study.training_revision === undefined || c.study.training_revision === auth.revision)};
  }
  const kind = c.infer ? 'inference' : 'experiment';
  const draft = c.infer ? s.inference : s.training_draft;
  const revision = c.infer ? c.infer.revision : c.train?.draft_revision;
  const token = c.infer ? c.infer.review_token : c.train?.draft_review_token;
  const row = objectFor(view, c.infer?'inference':'training','draft', draft?.revision);
  const current = !!draft?.active && draft.revision === revision && (!c.infer || c.infer.editable === true)
    && (!c.train || c.train.draft_active !== false)
    && (view ? !!row && showInteraction(row,'edit') : draft.run_status === 'idle' && (!c.train || !s.study?.preview_pending));
  // Older snapshots only identify the primary confirmation. Never borrow it for a different flow.
  const primary = auth?.kind === kind ? auth : undefined;
  const expected = draft?.review_token === undefined ? primary?.review_token : draft.review_token;
  const incomplete = s.stage === (c.infer ? 'inference_draft_incomplete' : 'training_draft_incomplete');
  const confirm = current && review && !c.infer?.probe_id && draft.ready && (view ? showInteraction(row,'confirm') : !incomplete) && !!expected && expected === token
    && (!primary || (primary.revision === revision && primary.review_token === expected));
  const editable = current && (!review || !!expected && expected===token);
  const archived = !!c.infer && !c.infer.editable && s.inference?.revision === c.infer.revision;
  return {row:draft?.revision===revision?row:undefined, current:editable, visible:editable || archived, confirm};
}

export function samplingDock(status?:string,missing=false):Dock|null {
  return status==='review'||status==='running'
    ? {title:status==='running'?'光谱采样 · 执行中':missing?'光谱采样 · 待补充':'光谱采样 · 待确认',buttons:[],disabled:false}:null;
}

export function deriveActiveDock(s:WorkflowState|undefined,c:Cards,busy:boolean,view?:WorkflowActions|null,access=draftAccess(s,c,view)):Dock|null {
  if(!s)return null;
  const {stage,training_draft:t,inference:i}=s;
  const buttons:Dock['buttons']=[];
  const dock=(title:string)=>({title,buttons,disabled:busy});
  if(!view&&stage.endsWith('_running'))return null;
  if(!view && c.train && t?.active && t.run_status==='idle' && stage==='training_draft_ready'
     && t.revision===c.train.draft_revision && !access.current)
    return dock('训练方案 · 请重新核对');
  if(c.train&&t&&access.current){
    if(c.rolesPending)return dock('训练方案 · 图片用途待应用或重置');
    if(c.train.csv_group_guide&&c.train.needs_test===true&&!s.study?.preview_pending)
      return dock('训练方案 · 预览测试分组');
    if(c.train.analysis_profile_id)return dock('A 报告 · 选择下一步');
    if(access.confirm){
      buttons.push({label:'开始训练',action:{kind:'experiment_confirm',revision:t.revision,review_token:String(c.train.draft_review_token)}});
      if(t.has_preprocessing)buttons.push({label:'对比预处理前后分布',action:{kind:'data_profile_run',source_kind:'active_draft'}});
    }
    return dock('训练方案 · '+(access.row?.note??(buttons.length?'待确认':'待核对')));
  }
  if(c.infer&&i&&access.current){
    if(access.confirm)
      buttons.push({label:c.infer.csv_summary?'确认预测':'确认推理',action:{kind:'inference_confirm',revision:i.revision,review_token:c.infer.review_token!}});
    return dock('推理方案 · 修订 '+i.revision+' · '+(c.infer.probe_id?'待选择前景':access.row?.note??(buttons.length?'待确认':'待核对')));
  }
  if(c.study&&s.study&&access.current){
    if(c.rolesPending)return dock('寻优方案 · 图片用途待应用或重置');
    if(access.confirm)
      buttons.push({label:c.study.analysis_search?'确认寻优':c.study.analysis_profile_id?'确认运行对比':s.study.exploratory?'确认探索性寻优':'确认寻优',action:{kind:'study_confirm',study_preview_id:s.study.study_id}});
    return dock('寻优方案 · '+(access.row?.note??'待确认'));
  }
  if(s.csv_import&&c.csv?.source_ref===s.csv_import.source_ref){
    const id=s.csv_import.table_id;
    if(stage==='csv_imported'&&!s.csv_import.pending&&id&&id===c.csv.table_id&&c.csv.stage==='imported'){
      if(c.csv.has_target===true&&canPrepareCsv(view))
        buttons.push({label:'新建训练方案',action:{kind:'csv_start_training',table_id:id}});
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
