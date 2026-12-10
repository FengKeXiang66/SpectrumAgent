import type {useCsvWorkflow} from './csv-workflow';
import type {ModelingParameters} from './csv-modeling-api';
import {chainLabel} from './csv-search';

type Workflow=ReturnType<typeof useCsvWorkflow>;
export function PreprocessingSearchControls({workflow:w,disabled}:{workflow:Workflow;disabled:boolean}){
 const selected=w.preprocessingCandidates??[],presets=w.modelMethods?.search?.preprocessing_presets??[];
 const all=[...presets,...(w.steps.length?[{label:'当前手动处理链',steps:w.steps}]:[])];
 return <section aria-label="预处理寻优候选模板">
  <p>配置候选链，建模时在训练折内比较；本步不训练、不查看测试集评分。</p>
  {all.map((p,i)=>{const key=JSON.stringify(p.steps),checked=selected.some(c=>JSON.stringify(c)===key);
   return <label key={i}><input type="checkbox" checked={checked} disabled={disabled} onChange={e=>w.choosePreprocessingCandidates(e.target.checked?[...selected,p.steps]:selected.filter(c=>JSON.stringify(c)!==key))}/>{p.label}：{chainLabel(p.steps)}</label>;})}
  {!selected.length&&<p>请选择至少一个候选链。</p>}
 </section>;
}

export function ModelingSearchControls({workflow:w,disabled}:{workflow:Workflow;disabled:boolean}){
 const p=w.modelParameters;
 const edit=(patch:ModelingParameters)=>{w.chooseModeling(patch);};
 return <fieldset aria-label="自动寻优范围" disabled={disabled}>
  <legend>{w.modelSearch?'模型搜索范围':'预处理候选比较'}</legend>
  <label>训练集内交叉验证折数<input type="number" min={2} value={p.search_folds??''} onChange={e=>edit({search_folds:e.target.value===''?undefined:Number(e.target.value)})}/></label>
  {w.modelSearch&&<>
   <div className="guide-actions">{w.modelMethods?.search?.models.map(model=><button type="button" key={model} aria-pressed={p.search_models?.includes(model)??false}
    onClick={()=>edit({search_models:p.search_models?.includes(model)?p.search_models.filter(m=>m!==model):[...(p.search_models??[]),model]})}>{p.task?w.modelMethods?.tasks[p.task][model]:({pls:'PLS',svm:'SVM / SVR',rf:'随机森林'}[model])}</button>)}</div>
   {([['pls','search_components','PLS 潜变量'],['svm','search_C','SVM / SVR C'],['rf','search_trees','随机森林树数']] as const).filter(([m])=>p.search_models?.includes(m)).map(([,key,label])=>
    <label key={key}>{label}候选值（逗号分隔）<input key={key+':'+(w.binding?.review.draft?.revision??'new')} defaultValue={p[key]?.join(', ')??''}
     onChange={e=>edit({[key]:e.target.value.split(/[,，\s]+/).filter(Boolean).map(Number)})}/></label>)}
  </>}
  <p>分类按验证折 Macro-F1 选优；回归按验证折 RMSE 选优。测试集只在选定后评价一次。</p>
  {w.preprocessingSearch&&<p>预处理候选：{w.preprocessingCandidates.map(chainLabel).join('；')}。</p>}
 </fieldset>;
}
