import {useEffect,useRef,useState} from 'react';
import {agent} from './api';
import {displayName} from '../datasets/types';
import {preprocessing as api,type Receipt,type Proposal} from '../preprocess/api';
import {draftsChanged} from '../preprocess/recipe-events';
import type {IssuedAction} from '../preprocess/operator-action-types';
import type {AssistantSession} from './useSession';
import type {Catalog,Variant} from './sidebar-catalog';
import type {Values} from './tool-parameters';
import {readImageSummaries,savedAnnotation} from './TrainingSelection';
import {actions,checkCard,checkReceipt,compile,type Target} from './image-proposal';

const states={accepted:'已受理',running:'运行中',succeeded:'成功',failed:'失败',needs_reconciliation:'结果待核对',pending:'待处理',calling:'调用中'};
const errors:Record<string,string>={
  ACTION_EXPIRED:'核对已过期',ACTION_STALE:'输入或修订已变化',ACTION_SCOPE_MISMATCH:'不属于当前项目会话',
  ACTION_REQUIREMENT_UNMET:'请核对已保存标注、波段数、零方差及步骤组合',ACTION_INVALID:'步骤或参数不合法',
  ACTION_OUTPUT_UNAVAILABLE:'请检查项目保存位置',GOAL_CHANGED:'对话目标已变化',GOAL_PENDING:'插话待核对',
  DATA_PROFILE_INPUT_INVALID:'包含留出或预留图片',BAND_SELECTION:'影像已封存'
};
function reason(e:unknown){
  return errors[(e as {error?:string})?.error??'']??'未能核验，请检查引擎及输入条件';
}
function Steps({rows}:{rows:{op:string;params:Values}[]}){
  return <ol>{rows.map((s,i)=><li key={i}>{s.op} · {Object.entries(s.params).map(([k,v])=>
    k+'='+(Array.isArray(v)?v.length+' 项':String(v))).join('，')}</li>)}</ol>;
}
export default function ImageAction({session,catalog,variant,params,invalid}:{
  session:AssistantSession;catalog:Catalog;variant:Variant;params:Values;invalid:boolean;
}){
  const sid=session.activeSessionId!,project=session.projectId!;
  const key='spectrumagent.action.v1.'+project+'.'+sid;
  const [cube,choose]=useState('');
  const [target,setTarget]=useState<Target>();
  const [pending,setPending]=useState<IssuedAction>();
  const [receipt,show]=useState<Receipt>();
  const [saved,remember]=useState(()=>{try{return localStorage.getItem(key);}catch{return null;}});
  const [busy,setBusy]=useState(false);
  const [message,note]=useState('');
  const [retry,setRetry]=useState(false);
  const [absentCard,setAbsentCard]=useState<string>();
  const issuance=useRef<{proposal:string;id:string}|null>(null);
  const serial=useRef(0),lock=useRef(false);
  const row=session.records.find(r=>r.id===cube);
  const plan=target&&compile(catalog,target,variant,params);
  const dirty=()=>session.editorBuffers?.current.has(JSON.stringify([project,sid,'recipe']));
  const identity=JSON.stringify([params,invalid,cube]);
  useEffect(()=>{
    issuance.current=null;setPending(undefined);setRetry(false);note('');
    return ()=>{serial.current++;lock.current=false;setBusy(false);};
  },[identity]);
  useEffect(()=>{
    if(!pending)return;
    const timer=setTimeout(()=>{setPending(undefined);note('核对已过期，请重新读取。');},Math.max(0,pending.card.expires_at_ms-Date.now()));
    return ()=>clearTimeout(timer);
  },[pending]);
  function current(ticket:number){return ticket===serial.current&&session.isCurrentEpoch(session.selectionEpoch);}
  async function run(work:(ticket:number)=>Promise<void>){
    if(lock.current||!session.isCurrentEpoch(session.selectionEpoch))return;
    lock.current=true;setBusy(true);note('');
    const ticket=++serial.current;
    try{await work(ticket);}
    catch(e){if(current(ticket))note(reason(e));}
    finally{if(current(ticket)){lock.current=false;setBusy(false);}}
  }
  function load(){
    issuance.current=null;setTarget(undefined);setPending(undefined);
    void run(async ticket=>{
      if(dirty())return note('配方有未保存编辑，请先提交或放弃。');
      const {source}=await agent.operatorPromptOptions(sid,cube);
      if(!current(ticket)||source?.cube_id!==cube)return;
      const [summary]=await readImageSummaries([{id:cube}],new AbortController().signal);
      if(!current(ticket))return;
      if(!summary?.available||summary.cube_id!==cube||!savedAnnotation(summary))return note('请先完成标注核查并正式保存。');
      const draft=await agent.preprocessingEditor(sid,'recipe',cube);
      if(!current(ticket))return;
      if(!source||source.cube_id!==cube||draft.axis_cube_id!==cube||!draft.bands)return note('无法核对影像与标注。');
      if(!draft.draft_id||draft.revision==null)return note('请点击“打开配方”，新建或载入草稿后重新读取。');
      setTarget({draft,source});
    });
  }
  function review(kind:Proposal['kind']){
    if(!plan||!target||pending||invalid||!row)return;
    void run(async ticket=>{
      if(dirty())return note('请先处理配方页未保存的编辑。');
      const proposal=plan.proposal(kind);
      const encoded=JSON.stringify(proposal);
      if(issuance.current?.proposal!==encoded)issuance.current={proposal:encoded,id:crypto.randomUUID()};
      const result=await api.issue(sid,proposal,issuance.current.id);
      if(!current(ticket))return;
      checkCard(result,proposal,project,sid);
      issuance.current=null;setPending(result);
    });
  }
  async function accept(ticket:number,card:string,result:Receipt){
    if(!current(ticket))return;
    checkReceipt(result,project,sid,card);
    show(result);setPending(undefined);setRetry(false);
    if(result.kind==='operator_add_to_plan'&&result.status==='succeeded'){
      draftsChanged();
      setTarget(undefined);
      try{
        const draft=await agent.preprocessingEditor(sid,'recipe',cube||undefined);
        if(!current(ticket))return;
        if(target&&draft.draft_id===target.draft.draft_id)setTarget({...target,draft});
        note('回读当前草稿修订 '+(draft.revision??'无')+'。');
        await session.refreshSession();
      }catch{if(current(ticket))note('回执已取得，草稿刷新失败，请重新读取。');}
    }
  }
  async function lookup(ticket:number,card:string){
    try{await accept(ticket,card,await api.byCard(sid,card));}
    catch(e){
      if(!current(ticket))return;
      const absent=(e as {error?:string})?.error==='ACTION_RECEIPT_NOT_FOUND';
      if(absent){setAbsentCard(card);if(pending?.card.card_id===card)setRetry(true);}
      note(absent?'尚无受理回执。请等待后再查，不会自动提交。':'结果未知，请按原卡回查。');
    }
  }
  function confirm(){
    if(!pending||!row||!target||invalid)return;
    void run(async ticket=>{
      const {card,action}=pending;
      if(dirty()||card.expires_at_ms<=Date.now()){
        setPending(undefined);return note('有未保存的编辑或核对已过期。');
      }
      // Persist only a lookup reference, before crossing the write boundary.
      try{localStorage.setItem(key,card.card_id);}catch{return note('无法保存恢复引用，未提交。');}
      remember(card.card_id);show(undefined);setRetry(false);setAbsentCard(undefined);
      let result:Receipt;
      try{result=await api.submitAction(sid,action);}
      catch(e){
        if(!current(ticket))return;
        await lookup(ticket,card.card_id);
        if(current(ticket))note(v=>v?reason(e)+'。'+v:v);
        return;
      }
      if(result.kind!==action.kind||result.plan_revision!==action.plan_revision+Number(action.kind==='operator_add_to_plan'))
        return lookup(ticket,card.card_id);
      await accept(ticket,card.card_id,result);
    });
  }
  const a=pending?.action;
  const signed=a&&(a.kind==='operator_add_to_plan'?a.steps:a.kind==='operator_execute_once'?a.variant.steps:a.variants[1].steps);
  const bands=target?.draft.steps.reduce((width,entry)=>{
    const {op,params:p}=entry as import('../preprocess/types').Step;
    if(['pca','mnf','ica'].includes(op))return Number(p.n_components);
    if(op==='resample'&&Array.isArray(p.target))return p.target.length;
    const range=p.range;
    if(op==='crop'&&Array.isArray(p.source)&&Array.isArray(range))
      return p.source.filter(n=>Number(n)>=Number(range[0])&&Number(n)<=Number(range[1])).length;
    return width;
  },target.draft.bands);
  const tooWide=params.mode==='interp'&&bands!=null&&Number(params.window)>bands&&!plan?.same;
  const unresolved=saved&&(!receipt||!['succeeded','failed'].includes(receipt.status));
  return <fieldset disabled={busy}><legend>单影像配方</legend>
    {saved&&!pending&&<button type="button" onClick={()=>void run(ticket=>lookup(ticket,saved))}>按原卡回查最近回执</button>}
    {receipt&&!pending&&<div className="tool-note" role="status">
      <strong>{actions[receipt.kind]} · {states[receipt.status]}</strong>
      <p>修订 {receipt.plan_revision} · {receipt.task_id?'任务 '+receipt.task_id:'无计算任务'}</p>
      <small>回执 {receipt.receipt_id}</small>
      {receipt.status!=='succeeded'&&receipt.members.some(m=>m.status==='succeeded')&&<p>仅部分成员成功</p>}
      {receipt.members.map(m=><p key={m.member_id}>{m.variant_id==='baseline'?'基线':'所选方案'} · {states[m.status]}
        {m.code&&' · '+(errors[m.code]??'请核对执行条件')}{m.run_id&&<small>运行 {m.run_id}</small>}
        {m.snr_mean!=null&&<small>平均信噪比 {m.snr_mean.toPrecision(5)}</small>}</p>)}
    </div>}
    {unresolved&&!receipt&&!pending&&<p>请先回查上次提交，勿重复计算。
      {absentCard===saved&&<button type="button" onClick={()=>{
        try{if(localStorage.getItem(key)===saved)localStorage.removeItem(key);}catch{return;}
        remember(null);setAbsentCard(undefined);note('已结束本次核对，未取消或重发原请求。');
      }}>已核实未受理，结束核对</button>}</p>}
    {pending&&saved===pending.card.card_id&&<button type="button" onClick={()=>void run(ticket=>lookup(ticket,saved))}>按原卡回查最近回执</button>}
    <label>选择影像<select value={cube} onChange={e=>{choose(e.target.value);setTarget(undefined);}}>
      <option value="">请选择一张影像</option>
      {session.records.map(r=><option key={r.id} disabled={'available' in r&&!r.available} value={r.id}>{displayName(r)}</option>)}
    </select></label>
    <button type="button" disabled={!row||!!pending} onClick={load}>读取已保存标注与当前草稿</button>
    {target&&row&&plan&&<>
      <p>{displayName(row)} · {target.draft.bands} 波段 · 标注 {target.source.annotation_version_id.slice(0,8)}</p>
      <strong>{target.draft.name||'未命名配方'} · 修订 {target.draft.revision}</strong>
      <p>执行时自动前置 B01。{plan.same?'相同步骤已在稿中，直接使用当前顺序。':'拟在末尾新增第 '+plan.chain.length+' 步。'}</p>
      <Steps rows={plan.chain}/>
      {tooWide&&<p role="alert">窗口超过输入波段数。</p>}
      {!a&&!unresolved&&<><small>先生成核对卡，确认前不修改草稿或保存结果。</small>
        {(Object.keys(actions) as Proposal['kind'][]).map(k=><p key={k}><button type="button"
          disabled={invalid||!!tooWide||k==='operator_add_to_plan'&&plan.same} onClick={()=>review(k)}>核对 · {actions[k]}</button></p>)}</>}
      {a&&signed&&<div className="tool-note">
        <strong>请核对 · {actions[a.kind]}</strong>
        <p>{a.kind==='operator_add_to_plan'?'插入第 '+(a.insert_at+1)+' 步，仅改草稿，不计算。':
          a.kind==='operator_compare_plans'?'同一输入，基线仅 B01，对比 B01 加以下步骤。均保存，无训练划分。':'B01 后依次执行并保存，不修改草稿。'}</p>
        <Steps rows={signed.map(s=>({op:s.operation.adapter.split('.').at(-1)!,params:s.params}))}/>
        <small>有效至 {new Date(pending!.card.expires_at_ms).toLocaleTimeString()}</small>
        <button type="button" className="tool-fill" disabled={saved===a.card_id&&!retry} onClick={confirm}>
          {retry?'按原卡重试 · ':'确认'}{actions[a.kind]}</button>
        <button type="button" onClick={()=>{setPending(undefined);setRetry(false);}}>取消核对</button>
      </div>}
    </>}
    {busy&&<p role="status">正在核验…</p>}{message&&<p role="status">{message}</p>}
  </fieldset>;
}
