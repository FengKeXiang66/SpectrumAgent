export type SamplingPurpose = 'classify' | 'inspect' | 'export';

export const purposeLabels = {
  classify: '按区域分类',
  inspect: '看光谱差异',
  export: '只导出光谱',
  image: '给新图上色',
};

type Props = {
  images: number;
  canClassify?: boolean;
  disabled: boolean;
  choose: (purpose: SamplingPurpose) => void;
  image?: () => void;
};

export default function SamplingGoals({images, canClassify=true, disabled, choose, image}: Props) {
  return <section className="sampling-goals" aria-label="选择分析目标">
    <strong>已保存 {images} 张，接下来想做什么？</strong>
    <div className="work-actions">
      {canClassify && <button type="button" disabled={disabled} onClick={()=>choose('classify')}>{purposeLabels.classify}</button>}
      <button type="button" disabled={disabled} onClick={()=>choose('inspect')}>{purposeLabels.inspect}</button>
      <button type="button" disabled={disabled} onClick={()=>choose('export')}>{purposeLabels.export}</button>
      {image && canClassify && <button type="button" disabled={disabled} onClick={image}>{purposeLabels.image}</button>}
    </div>
    <small>{canClassify?'例如“我想区分不同品种”。':'目前只有一类，可先看光谱分布。'}
      {image && canClassify?'上色会保留原图，先建像元训练方案。':'可以直接说出你的分析目标。'}</small>
  </section>;
}
