import {useLayoutEffect,type RefObject} from 'react';

export type SamplingPurpose = 'classify' | 'inspect' | 'export';
export type SamplingChoice = {method:'region_mean'|'patch_mean';patch_size?:number};
export type ChatCommand = RefObject<((text:string)=>boolean)|null>;

export function useChatCommand(command:ChatCommand|undefined,handle:(text:string)=>boolean){
  useLayoutEffect(()=>{
    if(!command)return;
    command.current=handle;
    return ()=>{if(command.current===handle)command.current=null;};
  });
}

// Match complete, unambiguous requests only. Questions, exclusions and extra
// parameters stay with the dialogue agent. These choices never confirm a write.
export function samplingChoice(text:string):SamplingChoice|undefined{
  const value=text.trim().replace(/[。！!]$/,'').replace(/\s+/g,'').replace(/^(?:请)?(?:帮我|给我|我想)?(?:开始|进行|先|改成|换成|使用|用|预览)?/,'');
  if(/^(?:采样|推荐采样|光谱采样|按区域(?:采样|取均值|取平均)?|区域均值(?:采样)?|每个区域(?:取)?一条(?:平均)?(?:光谱)?|(?:想)?看整体)$/.test(value))
    return {method:'region_mean'};
  if(/^(?:智能分块(?:预览)?|(?:按|无重叠)?分块(?:均值|取平均)?(?:采样)?|(?:想)?看局部差异|推荐(?:分)?块大小|恢复推荐|无重叠块均值(?:采样)?)$/.test(value))
    return {method:'patch_mean'};
  const size=value.match(/^(?:分块|块大小)?(\d{1,3})[xX×*]\1(?:无重叠)?(?:分块|块)?(?:均值)?(?:采样)?$/);
  if(size&&Number(size[1])>=3&&Number(size[1])%2===1)return {method:'patch_mean',patch_size:Number(size[1])};
}

type Props = {
  images: number;
  disabled: boolean;
  choose: (choice:SamplingChoice) => void;
  command?: ChatCommand;
  back?: () => void;
};

export default function SamplingGoals({images,disabled,choose,command,back}:Props){
  useChatCommand(command,text=>{
    const choice=samplingChoice(text);
    if(!choice||disabled)return false;
    choose(choice);
    return true;
  });
  return <section className="sampling-goals" aria-label="下一步采样">
    <strong>{images} 张图的标注已保存。下一步，怎么采样？</strong>
    <p>每个区域取一条平均光谱，适合看整体。想看局部差异，可以分块采样。</p>
    <div className="work-actions">
      <button type="button" className="draft-primary" disabled={disabled} onClick={()=>choose({method:'region_mean'})}>按区域采样</button>
      <button type="button" disabled={disabled} onClick={()=>choose({method:'patch_mean'})}>分块采样</button>
      {back&&<button type="button" className="sampling-link" disabled={disabled} onClick={back}>查看标注</button>}
    </div>
  </section>;
}
