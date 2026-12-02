import type { StudyCandidate, StudyResult } from './api';

export function compatibleCandidates(result:Pick<StudyResult,'candidates'|'evaluation_target'>) {
  return result.candidates.filter(row=>(row.evaluation_target??'pixel')===(result.evaluation_target??'pixel'));
}

export type CandidateSortKey = 'balanced' | 'precision' | 'recall';

export function hasPrecisionRecall(rows:StudyCandidate[]) {
  return rows.some(row=>!row.error && Number.isFinite(row.cv_precision) && Number.isFinite(row.cv_recall));
}

export function sortCandidates(rows:StudyCandidate[], sortKey:CandidateSortKey) {
  const metric = {balanced:'cv_f1', precision:'cv_precision', recall:'cv_recall'} as const;
  const score = (row:StudyCandidate, key:'cv_f1'|'cv_precision'|'cv_recall') =>
    Number.isFinite(row[key]) ? row[key]! : -Infinity;
  const key = metric[sortKey];
  const valid = (row:StudyCandidate) => !row.error && Number.isFinite(row[key]);
  return [...rows].sort((a,b)=>Number(valid(b))-Number(valid(a))
    || score(b,key)-score(a,key) || score(b,'cv_f1')-score(a,'cv_f1')
    || a.n_components-b.n_components || a.preprocessing.length-b.preprocessing.length || a.id-b.id);
}

export function topCandidates(rows:StudyCandidate[]) {
  return rows.slice(0,10);
}

export const candidateCommand = (studyId:string, id:number) => '采用候选 '+id+'新建正式训练 '+studyId;

export function filterCandidates(rows:StudyCandidate[], name:string, search:string) {
  const query = search.trim().toLowerCase();
  return rows.filter(row=>(!name||row.name===name)
    && (!query || [row.id,row.name,row.n_components,row.error??''].some(value=>String(value).toLowerCase().includes(query))));
}

export const candidatePageSize = 20;

export function candidatePage(rows:StudyCandidate[], page:number) {
  return rows.slice(page*candidatePageSize,(page+1)*candidatePageSize);
}
