import type {ChatEntry,Scalars} from './sse';

export type AnalysisGuide={
  profileId:string;revision:number;variant:'SNV'|'当前预处理';folds:number;
  profileIndex:number;replyIndex:number;hasAdviceReply:boolean;
};

// Advice can move the controls, but it cannot make a superseded report actionable.
export function analysisGuide(entries:readonly ChatEntry[],draftIndex:number,revision:unknown):AnalysisGuide|undefined{
  if(draftIndex<0||typeof revision!=='number')return;
  let advice: {id:string;index:number}|undefined;
  for(let i=entries.length-1;i>=0;i--){
    const e=entries[i];
    if(e.event!=='step'||e.data.status!=='ok'||e.data.tool!=='experiments.data_profile_presentation')continue;
    const s=e.data.result_summary;
    if(s.analysis_revision!==revision||typeof s.profile_id!=='string')continue;
    if(s.advice_only===true){advice??={id:s.profile_id,index:i};continue;}
    if(typeof s.analysis_folds!=='number'||![0,2,3].includes(s.analysis_folds)||
        (s.analysis_variant!=='SNV'&&s.analysis_variant!=='当前预处理'))return;
    const lastAdvice=advice?.id===s.profile_id?advice.index:-1;
    for(let j=Math.max(i,lastAdvice,draftIndex)+1;j<entries.length;j++){
      const event=entries[j].event;
      if(event==='user'||event==='error')break;
      if(event==='done'||event==='clarify')return {profileId:s.profile_id,revision,variant:s.analysis_variant,
        folds:s.analysis_folds,profileIndex:i,replyIndex:j,hasAdviceReply:lastAdvice>=0};
    }
    return;
  }
}

export function analysisCommand(text:string,guide:AnalysisGuide){
  const input=text.trim().replace(/\s+/g,'').replace(/[。！？?!]+$/,'');
  if(/^(?:下一步|下一步做什么|接下来怎么做|怎么建模|该怎么建模|按建议继续)$/.test(input))return 'guide';
  if(/^(?:请|帮我)?(?:调整|修改|编辑)预处理(?:参数|方案)?$/.test(input))return 'edit';
  if(/^(?:查看|核对)(?:当前)?训练方案$/.test(input))return 'review';
  if(/^(?:请|让)?AI解读(?:A报告|报告)?$/i.test(input))return 'advice';
  if(/^(?:请|帮我|请帮我)?(?:开始|准备|预览|比较|推荐)?(?:建模与寻优|建模和寻优|建模寻优|模型寻优|多模型寻优|建模|寻优|多种模型|不同模型)(?:方案)?$/.test(input)||
    /^(?:比较模型|预览建模方案|扩大寻优范围|多模型对比|对比模型)$/.test(input))return 'models';
  if(/^(?:帮我|请)?(?:预览对比方案|预览预处理对比|只对比预处理|比较预处理方案|对比预处理方案)$/.test(input))return 'compare';
  if(guide.variant==='SNV'&&/^(?:帮我|请)?(?:比较|对比)(?:原谱|原始光谱)(?:和|与|跟)SNV$/i.test(input))return 'compare';
}

export function reportPreview(study:Scalars|undefined){
  return typeof study?.analysis_profile_id==='string'&&[2,3].includes(Number(study.analysis_folds))&&
    (study.analysis_variant==='SNV'||study.analysis_variant==='当前预处理');
}

export function previewDecision(text:string,search:boolean,canConfirm:boolean){
  const task=text.trim().replace(/[。！!]+$/,'');
  if(task==='返回训练方案'||task===(search?'取消寻优':'取消对比'))return 'study_cancel';
  if(canConfirm&&(search?['确认寻优','确认运行寻优','确认开始寻优']:['确认运行对比']).includes(task))return 'study_confirm';
}

export function adoptRequest(text:string){
  return /^(?:采用推荐方案|采用推荐模型|采用并核对训练方案|采用推荐并核对训练方案)[。！!]*$/.test(text.trim());
}
