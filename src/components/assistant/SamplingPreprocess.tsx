import {useEffect,useRef,useState} from 'react';
import {extractions} from './extraction-api';
import {requestError} from './sse';
import {useChatCommand,type ChatCommand} from './SamplingGoals';
import {presetLabels,type Preset,type SendAction} from './ui-actions';

type Preview={preset:Preset;original:number[];processed:number[];bands:number[]};
type Props={
  sessionId?:string;token:string;tableId:string;command?:ChatCommand;send:SendAction;
  images?:string[];disabled:boolean;canTrain:boolean;newChat?:boolean;
  pending?:boolean;canModel:boolean;
};

export function preprocessingChoice(text:string):Preset|undefined {
  const value=text.trim().toLowerCase().replace(/\s+/g,'').replace(/[。！!]$/,'')
    .replace(/^(?:请)?(?:帮我|给我|我想)?(?:试试|先试|选择|改成|换成|使用|用|做|添加)?/,'');
  if(/^(?:snv(?:标准化|预处理)?|标准正态变量变换)$/.test(value))return 'snv';
  if(/^(?:l2(?:归一化|预处理)?|单位向量归一化)$/.test(value))return 'l2';
  if(/^(?:保留原谱|原谱|原始光谱|保留原始光谱|跳过预处理|不做预处理)$/.test(value))return 'raw';
}

function Curve({values,bands,label}:{values:number[];bands:number[];label:string}){
  const lo=Math.min(...values),hi=Math.max(...values);
  const points=values.map((v,i)=>[
    4+(bands[i]-1)*292/(bands[bands.length-1]-1),
    hi>lo?79-74*(v-lo)/(hi-lo):42,
  ].join(',')).join(' ');
  const format=(value:number)=>Number(value.toPrecision(4)).toString();
  return <figure>
    <figcaption>{label} <small>{format(lo)} ～ {format(hi)}</small></figcaption>
    <svg viewBox="0 0 300 84" role="img" aria-label={label+'随波段的变化'}>
      <path d="M4 5H296 M4 42H296 M4 79H296" stroke="#d7e6ea" fill="none"/>
      <polyline points={points} fill="none" stroke="currentColor" strokeWidth="2" strokeLinejoin="round"/>
    </svg>
  </figure>;
}

const notes={
  raw:'保留原始强度，适合作为比较基准。',
  snv:'减小整体亮度和散射差异，突出光谱形状。绝对强度信息会丢失。',
  l2:'把每条光谱的向量长度调到 1，适合比较相对强度。',
};

export default function SamplingPreprocess({sessionId,token,tableId,command,send,images,
  disabled,canTrain,newChat,pending,canModel}:Props){
  const [preset,select]=useState<Preset>();
  const [data,setData]=useState<Preview>();
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState('');
  const panel=useRef<HTMLElement>(null);
  const version=useRef(0);
  useEffect(()=>()=>{version.current++;},[]);
  useEffect(()=>{
    if(preset)panel.current?.scrollIntoView({block:'nearest'});
  },[preset,data,error]);
  function choose(next:Preset){
    if(next===preset)return;
    version.current++;
    setData(undefined);setBusy(false);setError('');select(next);
  }
  useChatCommand(command,text=>{
    if(disabled)return false;
    const choice=preprocessingChoice(text);
    if(choice){choose(choice);panel.current?.scrollIntoView({block:'nearest'});return true;}
    if(!/^(?:开始|进入|下一步)?(?:数据)?预处理[。！!]*$/.test(text.trim()))return false;
    panel.current?.scrollIntoView({block:'center'});
    panel.current?.focus({preventScroll:true});
    return true;
  });
  async function preview(){
    if(busy||!sessionId||!preset||preset==='raw')return;
    const ticket=++version.current;
    setBusy(true);setData(undefined);setError('');
    try{
      const value=await extractions.call<Preview>('current',{session_id:sessionId,review_token:token,
        table_id:tableId,preset,acknowledge_development:true});
      if(ticket===version.current)setData(value);
    }catch(e){if(ticket===version.current)setError(requestError(e));}
    finally{if(ticket===version.current)setBusy(false);}
  }
  return <section className="sample-preprocess" aria-label="选择光谱预处理" ref={panel} tabIndex={-1}>
    <strong>下一步，光谱要怎么预处理？</strong>
    <div className="work-actions">
      {(['raw','snv','l2'] as const).map(key=>
        <button type="button" key={key} aria-pressed={key===preset} disabled={disabled}
          onClick={()=>choose(key)}>{presetLabels[key]}</button>)}
    </div>
    <p aria-live="polite">{preset?notes[preset]:'先用原谱作对照。亮度差异大时，可以试试 SNV。'}</p>
    {preset&&<>
      {preset!=='raw'&&sessionId&&!data&&<div className="sample-preview-opt">
        <button type="button" disabled={disabled||busy} onClick={()=>void preview()}>{busy?'正在试算…':'预览第 1 条光谱'}</button>
        <small>预览会将这条光谱的来源记为开发数据，不能再作独立测试。</small>
      </div>}
      {error&&<p role="alert">{error}</p>}
      {data&&<div className="sample-compare">
        <Curve values={data.original} bands={data.bands} label="原谱"/>
        <Curve values={data.processed} bands={data.bands} label={presetLabels[data.preset]}/>
        <small>第 1 条光谱 · 第 1–{data.bands.at(-1)} 波段 · 两图纵轴刻度不同，原表未修改。</small>
      </div>}
      {!canModel?<small>目前只有一类。要做分类，请再补充其他类别的标注。</small>:
        <SamplingDraftActions preset={preset} images={images} disabled={disabled} tableId={tableId}
          canTrain={canTrain} pending={pending} newChat={newChat} send={send}/>}
    </>}
  </section>;
}

export function SamplingDraftActions({preset,images,disabled,canTrain,pending,tableId,newChat,send}:
  Pick<Props,'images'|'disabled'|'canTrain'|'pending'|'tableId'|'newChat'|'send'>&{preset:Preset}){
  return <>
    <small>{pending?'物理量或数值阶段未声明。采样表仅用于探索，不能作为独立测试依据。':
      '建方案后先划分训练集和测试集，确认后才训练。'}</small>
    {!canTrain&&!images&&<small>请先处理当前对话的待办，再新建方案。</small>}
    <div className="work-actions">
      <button type="button" className="draft-primary" disabled={disabled||!canTrain}
        onClick={()=>void send({kind:'csv_start_training',table_id:tableId,preset})}>
        {pending?'用采样表建探索方案':'用采样表建方案'}{newChat?'（新对话）':''}
      </button>
      {images&&<button type="button" disabled={disabled}
        onClick={()=>void send({kind:'annotation_complete',cube_ids:images,preset})}>改用标注原图建方案</button>}
    </div>
  </>;
}
