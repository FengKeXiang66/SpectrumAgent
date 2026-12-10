import {useEffect,useRef,useState} from 'react';
import {agent} from './api';
import type {AssistantSession} from './useSession';
import {fieldValues,schemaValues,type PromptOptions,type PromptPurpose,type PromptRecord} from './operator-prompt-types';
import {requestError} from './sse';
import {displayName} from '../datasets/types';
import './preprocessing-editor.css';

export default function OperatorPromptTemplate({session,onClose}:{session:AssistantSession;onClose():void}) {
  const [options,setOptions]=useState<PromptOptions|null>(null),[cube,setCube]=useState(session.workspace.cube_id??'');
  const [selection,setSelection]=useState(''),[fields,setFields]=useState<Record<string,string>>({});
  const [purpose,setPurpose]=useState<PromptPurpose>('add_to_plan');
  const [record,setRecord]=useState<PromptRecord|null>(null),[text,setText]=useState('');
  const [busy,setBusy]=useState(false),[error,setError]=useState(''),[sent,setSent]=useState(false);
  const serial=useRef(0),live=useRef(true),running=useRef(false),owner=useRef(session);
  owner.current=session;
  const disabled=busy||!session.canSend||!!session.state.pending;
  const row=selection!==''?options?.operators[Number(selection)]:undefined;
  const invalidate=()=>{serial.current++;setRecord(null);setSent(false);};
  useEffect(()=>{live.current=true;return ()=>{live.current=false;serial.current++;};},[]);
  useEffect(()=>{invalidate();},[session.workspace.cube_id,session.state.entries.length]);
  async function run<T>(work:(id:string)=>Promise<T>,accept:(result:T)=>void) {
    if(running.current||disabled)return;
    running.current=true;setBusy(true);setError('');
    const ticket=++serial.current,epoch=session.currentEpoch();
    try {
      const id=await session.ensureSession();
      if(!live.current||!owner.current.isCurrentEpoch(epoch))return;
      const result=await work(id);
      if(live.current&&ticket===serial.current&&owner.current.isCurrentEpoch(epoch))accept(result);
    }catch(failure){if(live.current&&ticket===serial.current)setError(requestError(failure));}
    finally{running.current=false;if(live.current)setBusy(false);}
  }
  function load() {
    invalidate();setOptions(null);setSelection('');setFields({});
    void run(id=>agent.operatorPromptOptions(id,cube||undefined),setOptions);
  }
  function choose(value:string) {
    invalidate();setSelection(value);
    const chosen=value!==''?options?.operators[Number(value)]:undefined;
    setFields(chosen?schemaValues(chosen.params_schema,chosen.selector):{});
  }
  function preview() {
    invalidate();
    if(!row||!options?.source)return;
    let params:Record<string,unknown>;
    try{params=fieldValues(fields);}catch{setError('参数值须为合法 JSON；字符串使用双引号，数组使用方括号。');return;}
    void run(id=>agent.operatorPromptPreview(id,{...options.source!,adapter:row.identity.adapter.slice(0,row.identity.adapter.lastIndexOf('.')),
      op:row.op,version:row.version,params,purpose}),next=>{setRecord(next);setText(next.text);});
  }
  function verify() {
    if(!record)return;
    setRecord({...record,verified:false,verification_id:null,final_definition:null});setSent(false);
    void run(id=>agent.operatorPromptVerify(id,record.prompt_id,text),setRecord);
  }
  function send() {
    if(!record?.verified||!record.verification_id||text!==record.text||disabled)return;
    const definition=record.final_definition;
    if(definition?.project_id!==session.projectId||definition.session_id!==session.activeSessionId){invalidate();setError('项目或会话已变化，请重新预览。');return;}
    void session.request({content:text,operator_prompt:{prompt_id:record.prompt_id,verification_id:record.verification_id}},
      {preserveComposer:true});
    setSent(true);setRecord({...record,verified:false,verification_id:null});
  }
  return <section className="preprocessing-editor" aria-label="算子提示词模板">
    <h3>算子提示词模板</h3>
    <p>选择 → 参数 → 预览 → 编辑 JSON → 核验 → 发送给 AI。仅讨论意图；数值执行仍须 T04 明确动作受理。</p>
    <label>固定输入影像<select aria-label="固定输入影像" disabled={disabled} value={cube} onChange={e=>{setCube(e.target.value);invalidate();setOptions(null);setSelection('');}}>
      <option value="">请选择影像</option>{session.records.map(r=><option key={r.id} value={r.id}>{displayName(r)}</option>)}
    </select></label>
    <button disabled={disabled||!cube} onClick={load}>读取模板及已确认标注引用</button>
    {options?.source&&<p>已确认标注：{options.source.annotation_version_id}。预览后绑定实际内容，后续变化须重新预览。</p>}
    <label>算子实现<select aria-label="算子实现" disabled={disabled||!options} value={selection} onChange={e=>choose(e.target.value)}>
      <option value="">请选择算子及实现</option>{options?.operators.map((r,index)=><option key={index} value={index} disabled={!r.template_available}>
        {r.op} · {r.identity.adapter} · {r.identity.implementation_version} · {JSON.stringify(r.selector)}{!r.template_available?'（未开放）':''}
      </option>)}
    </select></label>
    {options&&<details><summary>未开放组合及原因</summary>{options.operators.filter(r=>!r.template_available).map((r,i)=><p key={i}>{r.identity.adapter}：{r.template_reason}；{r.semantics.mathematics}</p>)}</details>}
    <label>意图用途<select aria-label="意图用途" disabled={disabled} value={purpose} onChange={e=>{setPurpose(e.target.value as PromptPurpose);invalidate();}}>
      <option value="add_to_plan">讨论加入方案</option><option value="execute_once">讨论执行一次</option><option value="compare_plans">讨论与零用户步骤基线比较</option>
    </select></label>
    {row&&<><p>{row.semantics.mathematics}</p><p>拟合范围：{row.semantics.fit_scope}；B01：{row.semantics.b01}</p>
      <p>可加入方案与当前可执行分别核验。用途只是讨论目标，未签发动作卡片；本页不更新方案或执行处理。</p>
      <details><summary>目录的方案／执行条件（尚非实际输入授权）</summary><pre>{JSON.stringify({plan:row.capabilities.plan,execute:row.capabilities.execute},null,2)}</pre></details>
      <fieldset disabled={disabled}><legend>共用参数 schema（值使用 JSON）</legend>{Object.entries(row.params_schema.properties??{}).filter(([key])=>key!=='op').map(([key,schema])=>
        <label key={key}>{key}{row.params_schema.required?.includes(key)?'（必填）':''}
          <input aria-label={`参数 ${key}`} value={fields[key]??''} onChange={e=>{setFields({...fields,[key]:e.target.value});invalidate();}}/>
          <small>{JSON.stringify(schema)}</small></label>)}</fieldset></>}
    <button disabled={disabled||!row?.template_available||!options?.source} onClick={preview}>生成预览</button>
    {record&&<><p>模板版本：{String(record.original.template_version)}；三层身份、固定输入及范围如下。字段含义由目录定义；不接受 JSON 外自由文字。</p>
      <textarea aria-label="编辑提示词" rows={18} disabled={disabled} value={text} onChange={e=>{serial.current++;setText(e.target.value);setSent(false);setRecord({...record,verified:false,verification_id:null,final_definition:null});}}/>
      <button disabled={disabled} onClick={verify}>重新解析并核验</button>
      <p role="status">{record.verified?'核验通过；发送前仍会重验输入内容':'尚未核验，不能发送'}</p>
      {record.verified&&<><h4>与原定义差异</h4><pre>{JSON.stringify(record.differences,null,2)}</pre><h4>最终结构化意图</h4><pre>{JSON.stringify(record.final_definition,null,2)}</pre></>}
      <details><summary>输入、阶段、轴和动作条件</summary><pre>{JSON.stringify(record.conditions,null,2)}</pre></details>
      <button disabled={disabled||!record.verified||text!==record.text} onClick={send}>发送已核验提示词给 AI</button></>}
    {sent&&<p role="status">已提交发送请求；请查看对话回执。未创建计算任务。</p>}
    {error&&<p role="alert">{error}</p>}
    <button onClick={onClose}>关闭模板</button>
  </section>;
}
