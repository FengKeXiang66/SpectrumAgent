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

export function reportPreview(study:Scalars|undefined){
  return typeof study?.analysis_profile_id==='string'&&[2,3].includes(Number(study.analysis_folds))&&
    (study.analysis_variant==='SNV'||study.analysis_variant==='当前预处理');
}
