import {useImperativeHandle,useRef,useState,type RefObject} from 'react';
import {groupPreview,groupRequest,recommended,type Guide,type Selection} from './group-preview';
import type {SendAction} from './ui-actions';

export type GroupPreviewCommand=RefObject<((text:string)=>boolean)|null>;
type Props={guide:Guide;revision:number;disabled:boolean;send:SendAction;command?:GroupPreviewCommand};
const basis={source:'按来源分组',confirmed_sample:'按实物分组',batch:'按批次分组'};

export default function GroupSplitGuide({guide,revision,disabled,send,command}:Props){
  const [selection,select]=useState<Selection>(recommended);
  const [sending,setSending]=useState(false);
  const lock=useRef(false);
  const panel=useRef<HTMLElement>(null);
  const {classes,testNumbers,trainRows,testRows,error}=groupPreview(guide,selection);
  const scarce=classes.find(c=>c.items.length<2);
  const busy=disabled||sending;
  useImperativeHandle(command,()=>(text:string)=>{
    if(busy||scarce)return false;
    const next=groupRequest(text,guide.kind);
    if(!next)return false;
    select(next);
    panel.current?.scrollIntoView({block:'center'});
    return true;
  },[busy,scarce,guide.kind]);
  function change(number:number){
    select({numbers:testNumbers.includes(number)?testNumbers.filter(n=>n!==number):[...testNumbers,number]});
  }
  async function apply(){
    if(lock.current||busy||error||scarce)return;
    lock.current=true;
    setSending(true);
    try{
      await send({kind:'csv_group_split',revision,table_id:guide.table_id,test_numbers:testNumbers});
    }finally{lock.current=false;setSending(false);}
  }
  const unit=guide.kind==='source'?'来源':guide.kind==='batch'?'批次':'实物';
  if(scarce)return <p className="draft-advice" role="status">“{scarce.label}”只有 1 个{unit}组。请补充同类的其他{unit}，或另选测试表。</p>;
  const same=classes.every(c=>c.test===classes[0].test);
  const isDefault='percent' in selection&&selection.percent===recommended.percent;
  const share=Number((100*testNumbers.length/guide.items.length).toFixed(1))+'%';
  const description='numbers' in selection?'自选测试组':
    'perClass' in selection?'每类留'+(selection.tail?'最后 ':' ')+selection.perClass+' 组测试':
    isDefault?'推荐 · '+(same?'每类留 '+classes[0].test+' 组测试':'按类别整组留出'):
    '每类目标 '+selection.percent+'%';
  return <section className="group-split-guide" ref={panel} aria-label="预览训练集和测试集划分">
    <strong>哪些数据留作测试？</strong>
    <p>{basis[guide.kind]}，同组光谱放在一起。{guide.kind==='source'&&'同一实物拍了多张图时，请把它们放在同一侧。'}</p>
    <div aria-live="polite">
      {!error&&<small>{description} · 测试组实际占 {share}</small>}
      <div className="group-split-totals">
        <span>训练 <b>{guide.items.length-testNumbers.length} 组</b> · {trainRows} 条光谱</span>
        <span>测试 <b>{testNumbers.length} 组</b> · {testRows} 条光谱</span>
      </div>
      {error&&<p role="alert">{error}</p>}
    </div>
    <details>
      <summary>按类别查看或调整 · {classes.length} 类</summary>
      <small>{'percent' in selection&&<>每类按 {selection.percent}% 四舍五入，训练和测试各至少 1 组。按组号均匀选取，可手动调整。</>}
        选中的组用于测试，其余训练。{guide.kind==='source'&&'组号可能和原图编号不同。'}</small>
      {classes.map(({label,items,train,test})=><div key={label} className="group-split-class">
        <span>{label} · 训练 {train} 组 / 测试 {test} 组</span>
        <div className="work-actions">{items.map(({number,rows})=>{
          const selected=testNumbers.includes(number);
          return <button key={number} type="button" disabled={busy} aria-pressed={selected}
            aria-label={label+' 第 '+number+' 组，'+rows+' 条光谱，用于测试'}
            onClick={()=>change(number)}>
            <span>{selected?'✓ ':''}第 {number} 组</span><small>{rows} 条光谱</small>
          </button>;
        })}</div>
      </div>)}
    </details>
    <small>确认后锁定分组，用训练集生成 A 数据分析报告。训练需另行确认。</small>
    <div className="work-actions">
      <button type="button" className="draft-primary" disabled={busy||!!error} onClick={()=>void apply()}>
        {sending?'正在划分并体检…':'确认划分'}</button>
      {!isDefault&&
        <button type="button" disabled={busy} onClick={()=>select(recommended)}>恢复推荐</button>}
    </div>
  </section>;
}
