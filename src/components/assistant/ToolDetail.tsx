import {useEffect, useRef, useState} from 'react';
import {choices,editable,parameters,type Field} from './tool-parameters';
import ImageAction from './ImageAction';
import {agent} from './api';
import VoteSetup from './VoteSetup';
import TrainingChange from './TrainingChange';
import {schemaValues, type PromptSchema} from './operator-prompt-types';
import {readImageSummaries, savedAnnotation} from './TrainingSelection';
import {spectralTables, type SpectralTable} from './spectral-table-api';
import type {AssistantSession} from './useSession';
import {availability, destinations, intent, sceneName, variantId,
  type Catalog,type Context, type Entry, type Variant, type Destination} from './sidebar-catalog';

const fitLabels:Record<string,string>={
  per_spectrum_or_fixed_parameters:'逐谱或固定参数，无跨样本拟合',supplied_matrix:'输入矩阵',
  selected_labeled_pixels_or_unlabeled_fallback_excluding_uncertain:'选中标注像元，必要时回退到未标注像元，排除不确定区',
  training_fold_or_training_partition:'仅训练折或训练集',input_wavelength_axis:'输入波长轴'
};
const axes:Record<string,string>={
  component:'分量轴',preserve:'保留输入轴',selected_physical_bands:'选中物理波段',
  selected_input_columns:'选中输入列',aggregated_physical_bands:'聚合波段',
  explicit_source_or_target:'筛选或重采样后的波长轴',extracted_spectra:'提取的光谱记录'
};
const labels:Record<string,string>={
  ddof:'标准差自由度',zero_std:'零标准差处理',window:'窗口长度',polyorder:'多项式阶数',
  derivative:'导数阶数',order:'阶数',mode:'边界模式',delta_nm:'波长间隔 (nm)',reference:'参考谱',
  n_components:'分量数',top_k:'保留数量',threshold:'阈值',method:'方法',random_state:'随机种子',
  kernel:'核函数',C:'惩罚系数',gamma:'核系数',max_iter:'最大迭代次数',class_weight:'类别权重',
  n_estimators:'树的数量',max_depth:'最大深度',min_samples_leaf:'叶节点最少样本',scale:'缩放',
  epsilon:'容差',tol:'收敛容差',epochs:'训练轮数',batch_size:'批大小',learning_rate:'学习率',
  step:'步长',radius:'半径',wavelengths_nm:'目标波长 (nm)',tolerance_nm:'容差 (nm)',
};

function limits(field:Field):string{
  if(field.anyOf)return field.anyOf.filter(f=>f.type!=='null').map(limits).join(' 或 ');
  if(field.enum)return field.enum.join(' / ');
  if('const' in field)return String(field.const);
  return [({number:'数值',integer:'整数',string:'文字',array:'数组',boolean:'布尔值'} as Record<string,string>)[field.type??''],
    field.minimum!=null&&'≥ '+field.minimum,field.maximum!=null&&'≤ '+field.maximum,
    field.exclusiveMinimum!=null&&'> '+field.exclusiveMinimum,field.exclusiveMaximum!=null&&'< '+field.exclusiveMaximum,
    field.minItems!=null&&'至少 '+field.minItems+' 项',field.maxItems!=null&&'至多 '+field.maxItems+' 项'].filter(Boolean).join(' ');
}
export function Parameters({schema,selector={}}:{schema:PromptSchema;selector?:Record<string,unknown>}){
  const values=schemaValues(schema,selector);
  const keys=Object.keys(values).filter(k=>!['op','kind'].includes(k));
  const row=(key:string)=>{
    const field=schema.properties![key];
    const fixed=key in selector||'const' in field;
    const value=values[key];
    return <div className="tool-param" key={key}>
      <strong>{labels[key]&&labels[key]+' '}{key}</strong>
      <span>{fixed?'固定 ':schema.required?.includes(key)?'必填':value?'默认 ':'选填'}
        {value==='null'?'未设置 (null)':value}</span>
      {!fixed&&<small>{limits(field)}</small>}
    </div>;
  };
  return <section><h4>参数与默认值</h4>
    {!keys.length&&<p>无需附加参数。</p>}
    {keys.slice(0,4).map(row)}
    {keys.length>4&&<details><summary>更多参数 · {keys.length-4}</summary>{keys.slice(4).map(row)}</details>}
  </section>;
}

function InputCheck({session,variant}:{session:AssistantSession;variant:Variant}){
  const [result,setResult]=useState('');
  const controller=useRef<AbortController|null>(null);
  const cube=session.workspace.cube_id;
  useEffect(()=>{
    setResult('');
    return ()=>controller.current?.abort();
  },[cube,session.records,session.active?.workflow_state]);
  const csv=variant.path==='csv.preprocess';
  const single=variant.path==='preprocess.image_run';
  async function check(){
    controller.current?.abort();
    const {signal}=controller.current=new AbortController();
    setResult('检查中…');
    try{
      let message:string;
      if(csv){
        const {tables}=await spectralTables.call<{tables:SpectralTable[]}>('list');
        const count=tables.filter(t=>t.storage_kind==='csv_v3').length;
        message=count?'项目有 '+count+' 张 V3 表，需在表中核对波长和物理量。':'需先导入项目 CSV。';
      }else if(single){
        const sid=session.activeSessionId;
        const source=sid&&cube?(await agent.operatorPromptOptions(sid,cube)).source:null;
        message=source?'当前影像已保存标注，签卡时将核对实际输入。':'请先打开会话并选择已保存标注的影像。';
      }else{
        const records=session.records;
        const rows=await readImageSummaries(records,signal);
        const count=rows.filter(r=>r.available&&savedAnnotation(r)).length;
        message=count?'有 '+count+' 张可读影像已保存标注，参数和实际适用性仍待核对。':'需可读影像与已保存标注。';
      }
      if(!signal.aborted&&session.isCurrentEpoch(session.selectionEpoch))setResult(message);
    }catch{if(!signal.aborted)setResult('输入状态读取失败，请重试。');}
  }
  if(!variant.destination||!session.projectId||!session.enabled||session.chatScope||
    !['extraction.image','preprocess.image_run','csv.preprocess'].includes(variant.path)||single&&!cube)return null;
  return <div><button type="button" disabled={result==='检查中…'} onClick={()=>void check()}>检查本机输入</button>
    <p role="status">{result}</p></div>;
}

export function ToolDetail({item,session,ctx,onFill,onOpen,catalog,configure,onVote}:{
  onVote?:import('./InferenceResultsView').OpenInferenceView;
  catalog?:Catalog;configure?:boolean;
  item:Entry;session:AssistantSession;ctx:Context;onFill(line:string):void;onOpen(target:Destination):void;
}){
  const variants='variants' in item?item.variants:[];
  const [choice,choose]=useState(()=>{
    if(!configure)return '';
    const preferred=variants.find(v=>editable(v)&&v.path===ctx.recommended)??variants.find(editable);
    return preferred?variantId(preferred):'';
  });
  const [edits,setEdits]=useState<Record<string,string>>({});
  const [editing,setEditing]=useState(configure);
  const selected=variants.length===1?variants[0]:variants.find(v=>variantId(v)===choice);
  const policy='variants' in item?selected:item;
  const task='task' in item?item.task:undefined;
  const state=policy&&availability(policy,ctx,task);
  const schema=selected?.schema??('schema' in item?item.schema:undefined);
  const canEdit=selected?editable(selected):!!task&&'version' in item&&item.version===1;
  const config=canEdit&&schema&&editing?parameters(schema,selected?.selector??{},edits):null;
  const line=intent(item,selected,config?.fields);
  const ready=ctx.current&&!ctx.blocked&&session.canSend&&!session.interrupting&&!session.goals?.sending;
  const goal=session.goals?.state;
  const scope=JSON.stringify([session.active?.history_watermark,session.state.entries.length,goal?.goal_id,goal?.goal_version,goal?.instructions.at(-1)?.seq,ready]);
  const model='task' in item&&item.task;
  const input=(key:string,field:Field)=>{
    if(!config||['op','kind'].includes(key))return null;
    const fixed='const' in field||key in (selected?.selector??{});
    const options=choices(field);
    const initial=config.defaults[key];
    const raw=edits[key]??(options?initial:initial==='null'?'':initial?.replace(/^"|"$/g,''));
    const change=(value:string)=>setEdits({...edits,[key]:value});
    const name=labels[key]??key;
    return <label key={key}>{name} {fixed?'· 固定 '+initial:!initial?'· 必填':''}
      {!fixed&&(options?<select value={raw} onChange={e=>change(e.target.value)}>
        {!initial&&<option value="">请选择</option>}
        {options.map(v=><option key={String(v)} value={JSON.stringify(v)}>{v===null?'未设置':String(v)}</option>)}
      </select>:<input type={field.type==='number'||field.type==='integer'?'number':'text'}
        step={field.type==='integer'?1:'any'} value={raw} onChange={e=>change(e.target.value)}/>)}
      {!fixed&&<small>{initial?'默认 '+initial+' · ':''}{limits(field)}{field.type==='array'?' · JSON 数组':''}</small>}
    </label>;
  };
  if(item.id==='page.results')return <VoteSetup item={item} session={session} ctx={ctx} onOpen={onOpen} onVote={onVote}/>;
  return <article className="tool-detail">
    <small>{item.group}</small><h3>{item.title}</h3><p>{item.summary}</p>
    {variants.length>1&&<label>应用场景
      <select value={choice} onChange={event=>{choose(event.target.value);setEdits({});setEditing(true);}}>
        <option value="">请选择实现 · {variants.length} 种</option>
        {variants.map(v=><option key={variantId(v)} value={variantId(v)}>
          {sceneName(v)}{!v.destination?' · 仅查阅':ctx.recommended===v.path?' · 推荐':''}
        </option>)}
      </select>
    </label>}
    {!policy&&<p>不同场景的参数和算法可能不同。选择后可查看默认值。</p>}
    {policy&&state&&<div key={choice}>
      <div className="tool-note">
        {selected&&<strong>{sceneName(selected)} · v{selected.implementation_version}</strong>}
        {task&&<strong>{task==='regression'?'连续目标回归':'类别预测'} · 方案 v{'version' in item&&item.version}</strong>}
        <p>{selected?.requires??('requires' in item?item.requires:null)}</p>
        <p>{config&&ready&&selected?.path==='preprocess.image_run'?'请在下方明确选择单张影像':state.reason}{selected?.destination?' · 适用性待检查':''}</p>
        {selected?.note&&<p>{selected.note}</p>}
        {selected?.reasons.map(r=><p key={r}>{r.replace(/^.*Value error, /,'')}</p>)}
        {selected&&!ctx.blocked&&!config&&<InputCheck session={session} variant={selected}/>}
        {policy.model&&!config&&<small>AI 策略允许相关工具，实际调用以本轮权限和参数核验为准。</small>}
      </div>
      {config&&schema?<fieldset><legend>参数配置</legend>
        {Object.entries(schema.properties??{}).map(([k,f])=>input(k,f))}
        {item.id==='spectral.snv'&&<small>影像固定 ddof=0，实验训练默认 ddof=1。</small>}
        {'window' in config.fields&&<small>{selected?.path==='preprocess.image_run'?'按波段序号，间隔固定为 1。':'按 nm 等距波长轴，在 PCA 和波段选择前使用。'}</small>}
        <button type="button" onClick={()=>setEdits({})}>恢复默认</button>
        {config.error&&<p role="alert">{config.error}</p>}
      </fieldset>:canEdit&&<button type="button" onClick={()=>setEditing(true)}>配置参数</button>}
      <div className="tool-actions">
        {state.link&&<button type="button" onClick={()=>onOpen(state.link!)}>{destinations[state.link]}</button>}
        {line&&<button type="button" className="tool-fill" disabled={!session.canSend||ctx.blocked||!!config?.error||canEdit&&!config}
          onClick={()=>onFill(line)}>填入对话</button>}
      </div>
      {line&&<small>{!session.canSend?session.sendBlockedReason:'仅追加可编辑文字，不会发送或运行。'}</small>}
      {config&&ready&&selected?.path==='preprocess.image_run'&&catalog&&
        <ImageAction key={scope} session={session} catalog={catalog} variant={selected} params={config.values} invalid={!!config.error}/>}
      {config&&(model||selected?.path==='experiments.pipeline')&&
        <TrainingChange session={session} ready={ready&&!!ctx.draft?.active&&(!model||ctx.draft.task_type===model)}
          params={config.values} invalid={!!config.error} edits={edits} scope={scope} setEdits={setEdits}
          modelKind={model?item.id.slice(6):undefined}/>}
      {selected&&<>
        <p>输出 · {axes[selected.output]??selected.output}</p>
        <p>拟合 · {fitLabels[selected.fit]??selected.fit}</p>
        <details><summary>原理与适用条件</summary><p>{selected.principle}</p>
          {selected.checks.map((rule,index)=><p key={index}>{rule}</p>)}
          <small>{selected.canonical_id} · {selected.registration}</small>
        </details>
      </>}
      {task&&<p>仅在训练折或训练集拟合，输出{task==='regression'?'连续目标预测值':'预测类别'}。</p>}
      {'parameter_source' in item&&<small>常用参数 · {item.parameter_source}</small>}
      {schema&&!config&&<Parameters schema={schema} selector={selected?.selector}/>}
    </div>}
  </article>;
}
