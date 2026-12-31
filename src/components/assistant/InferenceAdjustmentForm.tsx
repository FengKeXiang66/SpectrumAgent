import type { InlineAdjustment, SendAction } from './ui-actions';
import type { InferenceDraft } from './InferenceDraftCard';
import { agent, type ForegroundProbe } from './api';
import { decodeBrightness, paintBrightness } from './brightness-preview';
import { useEffect, useMemo, useRef, useState, type FormEvent } from 'react';

const cropFields = [
  {key:'top_min',label:'顶部固定裁切行数',hint:'从画面顶部向下屏蔽（默认 0 行）',integer:true,min:0},
  {key:'bottom_min',label:'底部固定裁切行数',hint:'从画面底部向上屏蔽（默认 0 行）',integer:true,min:0},
  {key:'left_min',label:'左侧固定裁切列数',hint:'单位：列 · 固定屏蔽画面最左侧列数（默认 0）',integer:true,min:0},
  {key:'right_min',label:'右侧固定裁切列数',hint:'单位：列 · 固定屏蔽画面最右侧列数（默认 0）',integer:true,min:0},
];
const edgeAdvancedFields = [
  {key:'edge_search_columns',label:'每侧自动探边列数',hint:'单位：列 · 从两侧向内自动探边，填 0 关闭自动探边',integer:true,min:0},
  {key:'edge_bad_fraction',label:'边缘异常列占比',hint:'0–1 · 单列异常像元超过该比例时屏蔽整列',max:1},
  {key:'edge_low',label:'边缘过暗下限',hint:'亮度低于此值视为边缘异常像元'},
  {key:'edge_high',label:'边缘过亮上限',hint:'亮度高于此值视为边缘异常像元'},
];
const qualityFields = [
  {key:'min_mean',label:'最低光谱均值',hint:'过滤极暗/无效光谱，通常保持 0'},
  {key:'min_std',label:'最低光谱标准差',hint:'过滤近乎平直的无效光谱，通常保持 0',min:0},
  {key:'max_zero_fraction',label:'零值波段占比上限',hint:'0–1 · 原始零值波段超过该比例时过滤',min:0,max:1},
];
const saturationField = {key:'saturation',label:'过曝饱和上限',hint:'原始 DN · 达到此值的过曝像元将被排除'};

type NumberField = {key:string; label:string; hint:string; integer?:boolean; min?:number; max?:number};

export type InferenceEdit = {revision:number; probeId?:string; values:Record<string,string>};

function parseFinite(value?: string): number | undefined {
  if (!value) return undefined;
  const n = Number(value);
  return Number.isFinite(n) ? n : undefined;
}

function formatSliderNumber(value: number, step: number): string {
  const decimals = step >= 1 ? 0 : Math.min(6, Math.max(2, Math.ceil(-Math.log10(step))));
  return String(Number(value.toFixed(decimals)));
}

function sliderStep(min: number, max: number): number {
  const span = Math.abs(max - min);
  if (!Number.isFinite(span) || span <= 0) return 0.01;
  const raw = span / 200;
  const mag = 10 ** Math.floor(Math.log10(raw));
  const norm = raw / mag;
  const nice = norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 5 ? 5 : 10;
  return nice * mag;
}

export function extractCurrentForeground(card?: InferenceDraft) {
  const group = card?.groups.find(g => g.title === '前景筛选');
  const byLabel = Object.fromEntries((group?.fields ?? []).map(f => [f.label, f.value]));
  return {
    enabled: card?.foreground_enabled,
    threshold: parseFinite(byLabel['亮度阈值']),
    edgeLow: parseFinite(byLabel['边缘亮度下限']),
    edgeHigh: parseFinite(byLabel['边缘亮度上限']),
    topMin: parseFinite(byLabel['顶部屏蔽行数']),
    bottomMin: parseFinite(byLabel['底部屏蔽行数']),
    leftMin: parseFinite(byLabel['至少屏蔽左侧列数']),
    rightMin: parseFinite(byLabel['至少屏蔽右侧列数']),
    edgeSearchCols: parseFinite(byLabel['每侧探查列数']),
  };
}

function Field({field,disabled,required,values,currentValue}:{
  field:NumberField;disabled?:boolean;required?:boolean;values:Record<string,string>;currentValue?:number;
}) {
  const placeholder = currentValue !== undefined ? `当前 ${currentValue} · ${field.hint}` : field.hint;
  return <label>{field.label}
    <input type="number" name={field.key} defaultValue={values[field.key]} placeholder={placeholder} title={field.hint}
      step={field.integer ? 1 : 'any'} min={field.min} max={field.max} disabled={disabled} required={required}/>
  </label>;
}

export function BrightnessPreview({probe,threshold,crop}:{probe:ForegroundProbe;threshold:number;crop:Record<string,number>}) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const grid = useMemo(()=>decodeBrightness(probe),[probe]);
  const [fraction,setFraction] = useState<number>();
  useEffect(()=>{
    const ctx = canvas.current?.getContext('2d');
    if (!grid || !ctx) return;
    const image = ctx.createImageData(grid.columns,grid.rows);
    setFraction(paintBrightness(grid,threshold,image.data,crop));
    ctx.putImageData(image,0,0);
  },[grid,threshold,crop]);
  if (!grid) return <p role="status">亮度预览数据不可用，请重新探查前景。</p>;
  return <div className="brightness-preview">
    {probe.holdout_notice && <p className="draft-warning" role="status">{probe.holdout_notice}</p>}
    <canvas ref={canvas} width={grid.columns} height={grid.rows} aria-label="亮度阈值抽样预览"
      style={{aspectRatio:String(grid.aspect),width:`min(100%, ${220*grid.aspect}px)`}}/>
    {fraction!==undefined && <strong>预计保留 {(fraction*100).toFixed(1)}% 像元</strong>}
    <small>抽样图 · {probe.sample} · 黑色为滤除部分，按亮度和四边固定裁切估算，未计自动探边、邻域和质量筛选。</small>
  </div>;
}

export default function InferenceAdjustmentForm({edit,card,sessionId,enabled,conflict,save,canAct,send,onCancel}:{
  edit:InferenceEdit;card?:InferenceDraft;sessionId?:string;enabled?:boolean;
  conflict:boolean;save:(edit:InferenceEdit)=>void;canAct:boolean;send:SendAction;onCancel:()=>void;
}) {
  const {revision,probeId,values}=edit;
  const panel=useRef<HTMLFormElement>(null);
  useEffect(()=>{panel.current?.scrollIntoView({behavior:'smooth',block:'nearest'});},[]);
  const [probe,setProbe]=useState<ForegroundProbe|null>(null);
  const [unavailable,setUnavailable]=useState(false);
  useEffect(()=>{
    setProbe(null);
    setUnavailable(false);
    if(!sessionId || !enabled)return;
    let alive=true;
    void agent.foregroundProbe(sessionId)
      .then(value=>{
        if(!alive)return;
        if(value.current && value.revision===revision && (!probeId || probeId===value.probe_id))setProbe(value);
        else setUnavailable(true);
      })
      .catch(()=>{if(alive)setUnavailable(true);});
    return()=>{alive=false;};
  },[sessionId,enabled,revision,probeId]);

  const current = extractCurrentForeground(card);
  const suggestedThreshold = typeof probe?.suggestion?.threshold === 'number' ? probe.suggestion.threshold : undefined;
  const q = probe?.brightness_quantiles;
  const editedThreshold = parseFinite(values.threshold);
  const referenceThreshold = editedThreshold ?? current.threshold ?? suggestedThreshold;
  const baseMin = q?.p02 ?? current.edgeLow ?? 0;
  const baseMax = q?.p995 ?? current.edgeHigh ?? (referenceThreshold && referenceThreshold > 0 ? referenceThreshold * 2 : 1);
  const rangeMin = Math.min(baseMin, referenceThreshold ?? baseMin);
  const rawMax = Math.max(baseMax, referenceThreshold ?? baseMax);
  const rangeMax = rawMax > rangeMin ? rawMax : rangeMin + 1;
  const step = sliderStep(rangeMin, rangeMax);
  const sliderVal = referenceThreshold ?? (rangeMin + rangeMax) / 2;

  const saturationMode=values.saturationMode??'keep';
  const foregroundMode=values.foregroundMode??'keep';
  const fgDisabled=foregroundMode==='off';
  const [error,setError]=useState('');

  const currentCrop:Record<string,number|undefined> = {top_min:current.topMin,bottom_min:current.bottomMin,
    left_min:current.leftMin,right_min:current.rightMin};
  const crop = Object.fromEntries(cropFields.map(({key})=>[key,parseFinite(values[key]) ?? currentCrop[key] ?? 0]));
  const hasCropEdits = cropFields.some(({key})=>Boolean(values[key]) || (currentCrop[key] ?? 0)>0);
  const windowSize=card?.neighborhood;
  const hasAdvancedEdits = Boolean(
    values.wavelengths_nm || values.edge_search_columns || values.edge_bad_fraction
    || values.edge_low || values.edge_high || values.min_mean || values.min_std
    || values.max_zero_fraction || values.saturation || saturationMode !== 'keep',
  );

  const setThreshold = (nextValue: string) => {
    save({...edit, values: {...values, threshold: nextValue}});
  };

  const submit=(event:FormEvent<HTMLFormElement>)=>{
    event.preventDefault();
    if(!canAct)return;
    setError('');
    const data = new FormData(event.currentTarget);
    const read = (name:string) => String(data.get(name)??'').trim();
    const collect = (fields:NumberField[])=>Object.fromEntries(fields.flatMap(({key})=>
      read(key) ? [[key,Number(read(key))]] : [])) as Record<string,number>;
    const qValues:NonNullable<InlineAdjustment['quality']> = collect(qualityFields);
    if(saturationMode==='off') qValues.saturation=null;
    else if(read('saturation')) qValues.saturation=Number(read('saturation'));
    let fg:InlineAdjustment['foreground'];
    if(foregroundMode==='off') fg={mode:'none'};
    else {
      const allFg = [
        {key:'threshold',label:'亮度阈值',hint:''},
        ...cropFields,
        ...edgeAdvancedFields,
      ];
      const fgValues = collect(allFg);
      if (fgValues.edge_bad_fraction!==undefined && fgValues.edge_bad_fraction<=0) {
        setError('边缘异常列占比须大于 0。');return;
      }
      const waves = read('wavelengths_nm').split(/[\s,，、;；]+/).filter(Boolean).map(Number);
      if(read('wavelengths_nm') && (!waves.length || waves.some(w=>!Number.isFinite(w)||w<=0)
          || new Set(waves).size!==waves.length)) {
        setError('请填写不同的正数波长，可用逗号或空格分隔。');return;
      }
      if(foregroundMode==='on'||waves.length||Object.keys(fgValues).length) {
        fg={mode:'brightness_edges', ...fgValues, ...(waves.length?{wavelengths_nm:waves}:{})};
      }
    }
    const neighborhood=card?.window_adjustable ? parseFinite(read('neighborhood')) : undefined;
    const windowChanged=neighborhood!==undefined && neighborhood!==windowSize;
    if(!Object.keys(qValues).length&&!fg&&!windowChanged){setError('请填写至少一个要修改的参数，或选择开关。');return;}
    void send({kind:'inference_adjust',expected_revision:revision,...(probeId?{probe_id:probeId}:{}),
      ...(windowChanged?{neighborhood}:{}),
      ...(Object.keys(qValues).length?{quality:qValues}:{}), ...(fg?{foreground:fg}:{})});
  };
  return <form ref={panel} className="inference-adjustment" aria-label="微调推理参数" onSubmit={submit}
    onChange={event=>{
      const field:EventTarget=event.target;
      if(!(field instanceof HTMLInputElement || field instanceof HTMLSelectElement) || !field.name || field.name==='threshold')return;
      save({...edit,values:{...values,[field.name]:field.value}});
    }}>
    {conflict && <p role="alert">草稿修订或探查已变化。已保留原微调内容，不能覆盖当前配置。请核对后取消微调，再从新方案编辑。</p>}
    {unavailable?<p className="draft-warning" role="status">暂时无法读取前景预览，请核对输入后重新探查，或手动填写固定参数、关闭前景筛选。</p>:
    <p className="adjustment-intro">常用调整只需开关去背景或拖动亮度阈值；留空项保持原设置。{probeId?'未填项沿用本次探查建议。':'调整后可点「重新探查前景」核对效果。'}</p>}
    {windowSize && <fieldset disabled={!canAct}><legend>空间平滑窗口</legend>
      {card?.window_adjustable ? <>
        <select name="neighborhood" aria-label="空间平滑窗口" defaultValue={values.neighborhood ?? windowSize}>
          {Array.from(new Set([1,3,5,7,windowSize])).map(k=>
            <option key={k} value={k}>{k}×{k} {k===1?'单像元':'滑动平均'}</option>)}
        </select>
        <small>仅影响推理。启用前景筛选时，窗口内全部像元都须高于阈值。大窗口可能混合不同材质。</small>
      </> : <span>{windowSize}×{windowSize}（固定与模型训练邻域一致，不可修改）</span>}
    </fieldset>}
    <fieldset disabled={!canAct}><legend>常用调整 · 前景去背景</legend>
      <div className="adjustment-grid">
        <label>去背景模式<select aria-label="前景开关" name="foregroundMode" defaultValue={foregroundMode}>
          <option value="keep">保留当前设置{current.enabled === false ? '（已关闭）' : current.enabled === true ? '（已启用）' : ''}</option>
          <option value="on">启用去暗背景</option>
          <option value="off">关闭（全图参与推理）</option>
        </select></label>
        <label>亮度阈值
          <input type="number" name="threshold" value={values.threshold ?? ''} step="any" disabled={fgDisabled}
            placeholder={current.threshold !== undefined ? `当前 ${current.threshold} · 留空保持原值` : '高于该亮度的像元才参与染色'}
            title="低于此亮度的暗背景不参与染色；调小保留更多暗区，调大滤除更多背景"
            onChange={event => setThreshold(event.target.value)}/>
        </label>
      </div>
      {!fgDisabled && !unavailable && <div className="threshold-slider-box">
        <input type="range" aria-label="亮度阈值滑条" min={rangeMin} max={rangeMax} step={step}
          value={Math.min(rangeMax, Math.max(rangeMin, sliderVal))}
          disabled={!canAct}
          onChange={event => setThreshold(formatSliderNumber(Number(event.target.value), step))}/>
        <div className="threshold-slider-scale">
          <span>← 放宽（保留更多暗区 · {formatSliderNumber(rangeMin, step)}）</span>
          {suggestedThreshold !== undefined && <button type="button" className="threshold-suggest-btn" disabled={!canAct}
            onClick={() => setThreshold(formatSliderNumber(suggestedThreshold, step))}>
            自动建议 {formatSliderNumber(suggestedThreshold, step)}
          </button>}
          <span>收紧（滤除更多背景 · {formatSliderNumber(rangeMax, step)}）→</span>
        </div>
        {values.wavelengths_nm?.trim() ? <small>探测波段已修改，应用后请重新探查前景。</small>
          : probe?.brightness_preview && !conflict ? <BrightnessPreview probe={probe} threshold={sliderVal} crop={crop}/>
          : <small className="adjustment-hint">
          {probe?.sample_retained !== undefined && !values.threshold
            ? `当前建议抽样保留约 ${(probe.sample_retained * 100).toFixed(1)}% 像元；背景留太多就往右拖，样品边缘被黑掉就往左拖。`
            : '背景留太多就往右调大，样品暗部被吃掉就往左调小；范围基于当前图亮度分布。'}
        </small>}
      </div>}
    </fieldset>

    <details className="draft-details adjustment-section" open={hasCropEdits||unavailable}>
      <summary>四边固定裁切（上 / 下 / 左 / 右）</summary>
      <fieldset disabled={!canAct}><div className="adjustment-grid">
        {cropFields.map(field=><Field key={field.key} field={field} values={values} disabled={fgDisabled}
          currentValue={currentCrop[field.key]}/>)}
      </div></fieldset>
    </details>

    <details className="draft-details adjustment-section" open={hasAdvancedEdits||unavailable}>
      <summary>{unavailable?'固定前景参数与质量筛选':'高级参数（边缘自动探测、探测波段与质量筛选，一般无需修改）'}</summary>
      {unavailable&&<p className="adjustment-hint">首次启用时请填写亮度阈值、左右裁切列数、探测波段及以下边缘参数。无需裁切或自动探边时，对应列数填 0。</p>}
      <fieldset disabled={!canAct}><legend>边缘自动探测与探测波段</legend><div className="adjustment-grid">
        <label>亮度探测波段<input name="wavelengths_nm" defaultValue={values.wavelengths_nm} disabled={fgDisabled}
          placeholder={unavailable?'单位 nm，多波段用逗号分隔':'单位：nm · 留空自动取代表波段中位数，多波段用逗号分隔'}/></label>
        {edgeAdvancedFields.map(field=><Field key={field.key} field={field} values={values} disabled={fgDisabled}
          currentValue={field.key==='edge_search_columns'?current.edgeSearchCols
            : field.key==='edge_low'?current.edgeLow
            : field.key==='edge_high'?current.edgeHigh : undefined}/>)}
      </div></fieldset>
      <fieldset disabled={!canAct}><legend>光谱质量筛选（默认沿用训练配置）</legend><div className="adjustment-grid">
        {qualityFields.map(field=><Field key={field.key} field={field} values={values}/>)}
        <label>过曝饱和筛选<select aria-label="饱和筛选" name="saturationMode" defaultValue={saturationMode}>
          <option value="keep">保留当前设置</option><option value="set">设置上限</option><option value="off">关闭饱和筛选</option>
        </select></label>
        <Field field={saturationField} values={values} disabled={saturationMode==='off'} required={saturationMode==='set'}/>
      </div></fieldset>
    </details>

    {error&&<p role="alert" className="agent-error">{error}</p>}
    <div className="work-actions">
      <button type="submit" className="draft-primary" disabled={!canAct}>应用修改</button>
      <button type="button" onClick={onCancel}>取消微调</button>
    </div>
  </form>;
}
