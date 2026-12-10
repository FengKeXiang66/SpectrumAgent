import type {ModelingParameters,SearchChain} from './csv-modeling-api';

export const searchDefaults={search_model_mode:'automatic' as const,search_folds:3,search_models:['pls','svm','rf'] as ('pls'|'svm'|'rf')[],
  search_components:[1,2,3],search_C:[0.1,1,10],search_trees:[100,300]};

export function chainLabel(chain:SearchChain){
  const names:Record<string,string>={snv:'SNV',l2:'L2',savgol:'SG',absorbance:'吸光度',continuum:'连续统',crop:'裁剪',resample:'重采样'};
  return chain.length?chain.map(s=>names[s.op]??s.op).join(' → '):'保留输入';
}

export function modelingPreparation(parameters:ModelingParameters,chains?:SearchChain[]){
  if(parameters.search_models===undefined&&chains===undefined)return {configuration_version:2 as const,
    parameters:Object.fromEntries(Object.entries(parameters).filter(([k])=>!k.startsWith('search_')))};
  const {model,n_components,C,n_estimators,...rest}=parameters;
  const automatic=parameters.search_model_mode!=='manual'&&parameters.search_models!==undefined;
  return {configuration_version:3 as const,parameters:{...rest,search_model_mode:parameters.search_model_mode??(parameters.search_models===undefined?'manual':'automatic'),
    search_preprocessing:chains??parameters.search_preprocessing??[[]],
    search_folds:parameters.search_folds,
    search_models:automatic?parameters.search_models:(model?[model]:undefined),
    search_components:automatic?parameters.search_components:(n_components!==undefined?[n_components]:undefined),
    search_C:automatic?parameters.search_C:(C!==undefined?[C]:undefined),
    search_trees:automatic?parameters.search_trees:(n_estimators!==undefined?[n_estimators]:undefined)}};
}
