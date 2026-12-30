import type { StudyCandidate, StudyResult } from './api';

export function compatibleCandidates(result:Pick<StudyResult,'candidates'|'evaluation_target'>) {
  return result.candidates.filter(row=>(row.evaluation_target??'pixel')===(result.evaluation_target??'pixel'));
}

export type CandidateSortKey = 'balanced' | 'precision' | 'recall';

export function accuracyGap(row:StudyCandidate) {
  const {train_accuracy:train,cv_accuracy:cv}=row;
  if(row.error||row.evaluation_target==='sample'||train==null||cv==null||
     !Number.isFinite(train)||!Number.isFinite(cv))return null;
  // Percentage points, rounded once after subtraction. Emphasis is a display hint only.
  const points=Number(((train-cv)*100).toFixed(2));
  return {text:(points>0?'+':'')+points.toFixed(2), highlight:points>=10};
}

export function hasPrecisionRecall(rows:StudyCandidate[]) {
  return rows.some(row=>!row.error && Number.isFinite(row.cv_precision) && Number.isFinite(row.cv_recall));
}

export const modelLabel = (row:StudyCandidate) => row.model_label ?? (
  row.n_components == null ? ({plsr:'PLSR',svr:'SVR',rfr:'随机森林回归',svm:'SVM',rf:'随机森林',cnn1d:'1D-CNN',plsda:'PLS-DA',lda:'收缩 LDA'}[row.model_kind ?? 'plsda']) : `${row.n_components} 潜变量`
);

function compareComplexity(a:StudyCandidate,b:StudyCandidate) {
  const order={plsr:0,svr:1,rfr:2,plsda:0,lda:0,svm:1,rf:2,cnn1d:3};
  const key=(row:StudyCandidate)=>row.model_complexity ?? [order[row.model_kind??'plsda'],row.n_components??0];
  const left=key(a), right=key(b);
  for(let i=0;i<Math.min(left.length,right.length);i++){
    if(left[i]!==right[i])return left[i]-right[i];
  }
  return left.length-right.length;
}

export function sortCandidates(rows:StudyCandidate[], sortKey:CandidateSortKey) {
  const metric = {balanced:'cv_f1', precision:'cv_precision', recall:'cv_recall'} as const;
  const score = (row:StudyCandidate, key:'cv_f1'|'cv_precision'|'cv_recall') =>
    Number.isFinite(row[key]) ? row[key]! : -Infinity;
  const key = metric[sortKey];
  const valid = (row:StudyCandidate) => !row.error && Number.isFinite(row[key]);
  return [...rows].sort((a,b)=>Number(valid(b))-Number(valid(a))
    || score(b,key)-score(a,key) || score(b,'cv_f1')-score(a,'cv_f1')
    || compareComplexity(a,b) || a.preprocessing.length-b.preprocessing.length || a.id-b.id);
}

export function topCandidates(rows:StudyCandidate[]) {
  return rows.slice(0,10);
}

export const candidateCommand = (studyId:string, id:number) => '采用候选 '+id+'新建正式训练 '+studyId;

export function filterCandidates(rows:StudyCandidate[], name:string, search:string) {
  const query = search.trim().toLowerCase();
  return rows.filter(row=>(!name||row.name===name)
    && (!query || [row.id,row.name,row.n_components??'',modelLabel(row),row.model_kind??'plsda',row.model_kind==='rf'?'随机森林':'',row.error??''].some(value=>String(value).toLowerCase().includes(query))));
}

export const candidatePageSize = 20;

export function candidatePage(rows:StudyCandidate[], page:number) {
  return rows.slice(page*candidatePageSize,(page+1)*candidatePageSize);
}
