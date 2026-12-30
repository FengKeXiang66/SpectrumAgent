import type {ChatEntry} from './sse';
import type {InferenceDraft} from './InferenceDraftCard';

export type PredictionOptions={
  model_id:string;requirements:string;
  choices:{id:string;name:string;label:string;note:string}[];
  rejected:string[];
};

export function currentPredictionOptions(entries:readonly ChatEntry[]){
  // Inline choices are tied to one archived model. Do not reactivate an old
  // picker when a draft is closed, the user changes model or a job starts.
  for(let i=entries.length-1;i>=0;i--){
    const e=entries[i];
    if(e.event!=='step'||e.data.status!=='ok')continue;
    if(e.data.tool==='experiments.prediction_options'){
      try{
        const card:PredictionOptions=JSON.parse(String(e.data.result_summary.prediction_options_json));
        if(typeof card.model_id==='string'&&typeof card.requirements==='string'&&Array.isArray(card.choices)&&
          card.choices.every(c=>[c.id,c.label,c.name,c.note].every(x=>typeof x==='string'))&&
          Array.isArray(card.rejected)&&card.rejected.every(s=>typeof s==='string'))return {card,index:i};
      }catch{/* Old or incomplete messages have no interactive controls. */}
      return;
    }
    if(/^experiments\.(?:inference_|run$|history_select|draft_presentation|sampling_presentation|tables_list)/.test(e.data.tool))return;
  }
}

export function predictionDecision(text:string,card:InferenceDraft|undefined,approved:boolean){
  if(!approved||!card?.editable||!card.ready||card.probe_id||!card.review_token||card.run_id||
      card.state&&card.state!=='draft'||!Number.isInteger(card.revision)||card.revision<1)return;
  if(!/^(?:请)?确认(?:并)?(?:开始|执行)?(?:预测|推理)[。！!]*$/.test(text.trim()))return;
  return {kind:'inference_confirm' as const,revision:card.revision,review_token:card.review_token};
}

export function predictionCounts(classes:Record<string,string>,files:{counts:Record<string,number>}[]){
  return Object.keys(classes).map(id=>({id,label:classes[id],
    count:files.reduce((n,file)=>n+(file.counts[id]??0),0)})).sort((a,b)=>b.count-a.count);
}
