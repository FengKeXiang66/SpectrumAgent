export type SamplingPurpose = 'classify' | 'inspect' | 'export';
export type SamplingChoice = {method:'region_mean'|'patch_mean';patch_size?:number};

type Props = {
  images: number;
  disabled: boolean;
  choose: (choice:SamplingChoice) => void;
  trainDirectly?: () => void;
  back?: () => void;
};

export default function SamplingGoals({images,disabled,choose,trainDirectly,back}:Props){
  return <section className="sampling-goals" aria-label="下一步采样">
    <strong>{images} 张图的标注已保存。下一步，怎么采样？</strong>
    <p>每个区域取一条平均光谱，适合看整体。想看局部差异，可以分块采样。</p>
    <div className="work-actions">
      <button type="button" className="draft-primary" disabled={disabled} onClick={()=>choose({method:'region_mean'})}>按区域采样</button>
      <button type="button" disabled={disabled} onClick={()=>choose({method:'patch_mean'})}>分块采样</button>
      {trainDirectly&&<button type="button" disabled={disabled} onClick={trainDirectly}>直接用标注原图建方案</button>}
      {back&&<button type="button" className="sampling-link" disabled={disabled} onClick={back}>查看标注</button>}
    </div>
  </section>;
}
