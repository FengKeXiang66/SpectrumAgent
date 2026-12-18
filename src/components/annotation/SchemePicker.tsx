import { useEffect, useRef, useState } from 'react';
import { describeAnnotationError, type BandInfo, type BandRequest, type SampleRun } from './types.ts';
import { assignmentNames, operators, probeLabel, probeStats, schemes, withSource,
  type Compatibility, type IndexParams, type Probe, type Scheme, type SchemeCatalog, type SchemeSource, type Trial } from './scheme-api.ts';

type Props = {
  id: string; project: string; records: {id: string; display_name?: string}[];
  ids: string[]; source: SchemeSource; refs: boolean; single: boolean; radius: number; minimum: number;
  active?: Scheme; previous?: Scheme; locked: boolean;
  open:boolean; setOpen(open:boolean):void;
  apply(value?: Scheme): void;
};
const key = (project: string) => 'spectrum.annotation.schemes.' + project;
function read(project: string): Scheme[] {
  try {
    const rows = JSON.parse(localStorage.getItem(key(project)) || '[]');
    return Array.isArray(rows) ? rows.filter(p => p?.version===1 && p.steps?.length===4 && p.steps[0]?.params) : [];
  } catch { return []; }
}
function keep(project: string, value: Scheme) {
  const rows = [value, ...read(project).filter(p => p.id !== value.id)].slice(0, 20);
  localStorage.setItem(key(project), JSON.stringify(rows));
}
// Present a single editor, but keep every parameter on the capability that owns it.
function indexParams(plan: Scheme): IndexParams {
  const [proposal,components,spatial]=plan.steps;
  return {...proposal.params,...components.params,...spatial.params} as IndexParams;
}
function patchParams(plan:Scheme, patch:Partial<IndexParams>):Scheme {
  const steps=plan.steps.map(step=>({...step,params:{...step.params}}));
  for(const [field,value] of Object.entries(patch)){
    const owner=steps.slice(0,3).find(step=>Object.hasOwn(step.params,field));
    if(!owner)throw new Error('未知参数 '+field);
    owner.params[field]=value;
  }
  return {...plan,steps};
}
function fromProbe(template: Scheme, probe: Probe, i: number): Scheme {
  const p = probe.candidates[i];
  const params = { ...template.steps[0].params, operator:p.operator, bands:p.bands, unit:'index',
    threshold:p.threshold, polarity:p.polarity };
  return { ...template, name:probeLabel(p), id:'custom-'+crypto.randomUUID(),based_on:p.operator,
    calibration:{...probe.calibration, basis:probe.calibration.basis+'，'+probeStats(p)},
    steps:template.steps.map((step,n) => n ? step : {...step,params}) };
}

export function BandTransfer({id, project, request, runs, info}: {
  id:string; project:string; request:BandRequest; runs:SampleRun[]; info:BandInfo;
}) {
  const factor=info.mode==='scaled'?1:info.mode==='raw_dn'?info.scale:undefined;
  const threshold=request.params.threshold!=null && factor && factor>0
    ? request.params.threshold/factor : null;
  const [note,setNote] = useState('');
  const [probe,setProbe] = useState<Probe>();
  const [busy,setBusy] = useState(false);
  const current = useRef(0);
  useEffect(()=>{
    current.current++;setProbe(undefined);setNote('');setBusy(false);
    return ()=>{current.current++;};
  },[id,project,request,runs]);
  async function save(index?:number) {
    const version = ++current.current;
    setBusy(true);
    try {
      const catalog = await schemes.catalog(id,project);
      if (current.current!==version) return;
      const base = catalog.schemes.find(s=>s.id==='single')!;
      const p = request.params;
      if(threshold!=null && !Number.isFinite(threshold))throw new Error('阈值超出缩放范围，请重新选择');
      const item: Scheme = index!=null && probe ? fromProbe(base,probe,index) : {
        ...patchParams(base,{bands:[p.band],polarity:p.polarity,threshold,min_area:p.min_area,fill:p.fill}),
        id:'custom-'+crypto.randomUUID(),name:'单图波段 #'+p.band,based_on:base.id,
        calibration:{basis:'单图波段选区，'+info.reading,assumptions:threshold==null?'按目标图重新计算 Otsu 阈值':'按相同采集条件和缩放应用手动阈值',examples:[id]} };
      const result=await schemes.check(id,{project_id:project,cube_ids:[id],class_source:'folder',
        references_available:false,single_object:false,edge_trim_radius:0,min_pixels:4},[item]);
      if(current.current!==version)return;
      const row=result.checks[0];
      if(!row?.compatible)throw new Error(row?.issues[0]?.reason || '波段参数不可用');
      if(item.calibration)item.calibration.condition_hash=row.condition_hash;
      keep(project,item);
      setNote('已保存至本项目方案列表。退出选区后可在自动标注中试运行。');
    } catch(e){if(current.current===version)setNote(describeAnnotationError(e));}
    finally{if(current.current===version)setBusy(false);}
  }
  async function analyze() {
    const version=++current.current;
    setBusy(true);setNote('');
    try {
      const result=await schemes.probe(id,project,[id],runs);
      if(current.current===version)setProbe(result);
    } catch(e){if(current.current===version)setNote(describeAnnotationError(e));}
    finally{if(current.current===version)setBusy(false);}
  }
  return <details className="aw-schemes"><summary>用于批量方案</summary>
    <small>保留波段、明暗、最小面积和填孔设置。{threshold==null?'逐图自动计算阈值。':'批量使用缩放读数，手动阈值为 '+Number(threshold.toPrecision(6))+'。'}点选和笔画不会保存。</small>
    <button type="button" disabled={busy} onClick={()=>void save()}>保留当前波段设置</button>
    {!!runs.length && <button type="button" disabled={busy} onClick={()=>void analyze()}>用笔画比较单波段与组合</button>}
    {probe && <ProbeRows probe={probe} disabled={busy} choose={i=>void save(i)} action="保留"/>}
    {note && <p role="status">{note}</p>}
  </details>;
}

function ProbeRows({probe,choose,disabled,action}:{probe:Probe;choose(i:number):void; disabled:boolean;action:string}) {
  return <div className="aw-probes">
    {probe.notes.map(text=><p key={text}>{text}</p>)}
    {!probe.candidates.length && <p>没有找到在所有代表图上方向一致、阈值区间相交的组合。</p>}
    {probe.candidates.map((p,i)=><div key={i}>
      <button type="button" disabled={disabled} onClick={()=>choose(i)}>{action} · {probeLabel(p)}</button>
      <small>{probeStats(p)}</small>
    </div>)}
  </div>;
}

export default function SchemePicker(props: Props) {
  const {id,project,ids,source,single,radius,minimum,locked,active,previous,records,refs}=props;
  const {open,setOpen}=props;
  const [catalog,setCatalog]=useState<SchemeCatalog>();
  const [compatibility,setCompatibility]=useState<Compatibility[]>([]);
  const [saved,setSaved]=useState<Scheme[]>([]);
  const [draft,setDraft]=useState<Scheme>();
  const [images,setImages]=useState<string[]>([]);
  const [probe,setProbe]=useState<Probe>();
  const [trial,setTrial]=useState<Trial>();
  const [comparison,setComparison]=useState('sam_default');
  const [advanced,setAdvanced]=useState('');
  const [thresholdText,setThresholdText]=useState('');
  const [error,setError]=useState('');
  const [note,setNote]=useState('');
  const [busy,setBusy]=useState(false);
  const epoch=useRef(0);
  const selection=JSON.stringify([id,project,ids,source,single,refs,radius,minimum]);
  const label=(cube:string)=>records.find(r=>r.id===cube)?.display_name || cube;
  const directory=source==='folder' || source==='folder_spectral';
  const scope={project_id:project,cube_ids:ids,class_source:source,references_available:refs,
    single_object:directory && (draft?.recommended_single??single),edge_trim_radius:radius,min_pixels:minimum};
  const items=[...(catalog?.schemes??[]),...saved];
  const params=draft && indexParams(draft);
  const templateIssue=compatibility[items.findIndex(s=>s.id===draft?.id)]?.issues[0];
  function reset() {
    epoch.current++;setBusy(false);setError('');setNote('');setTrial(undefined);
  }
  function edit(next?:Scheme) {
    reset();setDraft(next && withSource(next,source));setAdvanced('');
    setThresholdText(String(next?.steps[0].params.threshold??''));
  }
  function update(patch:Partial<IndexParams>) {
    if (!draft) return;
    edit(patchParams(draft,patch));
  }
  async function run(work:()=>Promise<()=>void>) {
    const version=++epoch.current;
    setError('');setBusy(true);setNote('');
    try {
      const accept=await work();
      if(version===epoch.current)accept();
    } catch(e){if(version===epoch.current)setError(describeAnnotationError(e));}
    finally{if(version===epoch.current)setBusy(false);}
  }
  useEffect(()=>{
    reset();setProbe(undefined);setCompatibility([]);
    if(!open)return;
    if(!catalog)edit();
    setImages(ids.slice(0, Math.min(3,ids.length)));setSaved(read(project));
    void run(async()=>{
      const listing=await schemes.catalog(id,project);
      const templates=listing.schemes.map(item=>withSource(item,source));
      const checks=ids.length && ids.length<=1000 ? (await schemes.check(id,scope,templates)).checks : [];
      return ()=>{
        setCatalog(listing);setCompatibility(checks);
        edit(draft ?? active ?? listing.schemes.find(s=>s.id==='single'));
      };
    });
    return ()=>{epoch.current++;};
  },[open,selection]);
  function plan():Scheme {
    if(!draft)throw new Error('请先选择方案');
    if(advanced)throw new Error('请先应用或取消高级参数');
    if(params?.threshold!=null && (!thresholdText.trim() || !Number.isFinite(Number(thresholdText))))
      throw new Error('请填写有效的手动阈值');
    return withSource(draft,source);
  }
  function compare(){
    void run(async()=>{
      const first=plan();
      const other=items.find(s=>s.id===comparison);
      const choices=other?[first,withSource(other,source)]:[first];
      const result=await schemes.compare(id,{...scope,cube_ids:images},choices);
      return ()=>setTrial(result);
    });
  }
  function confirm(save:boolean) {
    void run(async()=>{
      const next=plan();
      const calibration=trial?.calibration;
      const selected:Scheme={...next,id:'custom-'+crypto.randomUUID(),based_on:next.based_on??next.id,
        recommended_single:directory?scope.single_object:next.recommended_single,
        calibration:calibration?{...(next.calibration??calibration),
          condition_hash:calibration.condition_hash??next.calibration?.condition_hash,
          trial_images:calibration.images}:next.calibration};
      const check=await schemes.check(id,scope,[selected]);
      const row=check.checks[0];
      if(!row?.compatible)throw new Error((row?.failed??0)+' 张不兼容。'+
        (row?.issues??[]).map(r=>label(r.cube_id)+' · '+r.reason).join('。'));
      if(trial && !trial.results.some(r=>r.index===0 && !r.issue && r.count))
        throw new Error('当前方案在代表图上未找到目标，请调整参数后重试');
      return ()=>{
        if(save){keep(project,selected);setSaved(read(project));}
        props.apply(selected);setOpen(false);
      };
    });
  }
  return <div className="aw-schemes">
    <strong>轮廓方案 · {active?.name ?? 'SAM 自动选区'}</strong>
    <div className="annotation-actions">
      <button type="button" disabled={locked} onClick={()=>{edit();setOpen(!open);}}>{open?'关闭方案编辑':'选择与试运行方案'}</button>
      {active && <button type="button" disabled={locked} onClick={()=>{props.apply();setOpen(false);}}>恢复 SAM</button>}
    </div>
    {open && <fieldset disabled={locked || busy}>
      {catalog && !catalog.sam_available && <small>本机未检测到完整 SAM 环境，可使用光谱指数方案。</small>}
      <label>选择模板或本机已存方案<select value={draft?.id??''}
        onChange={e=>edit(items.find(s=>s.id===e.target.value))}>
        {draft && !items.some(s=>s.id===draft.id) && <option value={draft.id}>当前 · {draft.name}</option>}
        {items.map((s,i)=>s.id!=='sam_default' && <option key={s.id} value={s.id}>{s.name}
          {compatibility[i]?.failed?' · '+compatibility[i].failed+' 张需调整':''}</option>)}
      </select></label>
      {previous?.steps[0].id==='spectral_index_threshold' &&
        <button type="button" onClick={()=>edit(previous)}>载入上次批次的参数</button>}
      {draft && params && <>
        <label>方案名称<input value={draft.name} maxLength={100} onChange={e=>edit({...draft,name:e.target.value})}/></label>
        <small>{operators[params.operator]} → 连通域 → {draft.steps[2].id==='relative_inset'?'空间校验并收边':'空间校验'} → {assignmentNames[source]}</small>
        {templateIssue && <small>模板默认值需调整 · {templateIssue.reason}</small>}
        {directory && <label><input type="checkbox" checked={scope.single_object}
          onChange={e=>edit({...draft,recommended_single:e.target.checked})}/> 选用时按单目标直接赋类</label>}
        {draft.calibration && <small>{draft.calibration.basis} · {draft.calibration.assumptions}</small>}
        <div className="aw-band-row">
          <label>波段单位<select value={params.unit} onChange={e=>update({unit:e.target.value as IndexParams['unit']})}>
            <option value="index">原始编号（从 0 起）</option><option value="nm">波长 nm</option></select></label>
          <label>目标<select value={params.polarity} onChange={e=>update({polarity:e.target.value as IndexParams['polarity']})}>
            <option value="bright">亮</option><option value="dark">暗</option></select></label>
        </div>
        <div className="aw-band-row">{params.bands.map((b,i)=><label key={i}>波段 {i+1}
          <input type="number" min="0" step={params.unit==='index'?1:'any'} value={b}
            onChange={e=>update({bands:params.bands.map((v,j)=>i===j?Number(e.target.value):v)})}/></label>)}</div>
        <label><input type="checkbox" checked={params.threshold==null}
          onChange={e=>update({threshold:e.target.checked?null:0})}/> 逐图计算 Otsu 阈值</label>
        {params.threshold!=null && <label>手动阈值<input inputMode="decimal" value={thresholdText}
          onChange={e=>{
            const value=e.target.value;
            if(value.trim() && Number.isFinite(Number(value)))update({threshold:Number(value)});
            else reset();
            setThresholdText(value);
          }}/></label>}
        <label>连通域<select value={params.components} onChange={e=>update({components:e.target.value as IndexParams['components']})}>
          <option value="all">保留全部合格区域</option><option value="largest">仅最大区域</option></select></label>
        <label>连通域最小面积（像素）<input type="number" min="1" value={params.min_area}
          onChange={e=>update({min_area:Number(e.target.value)})}/></label>
        <label><input type="checkbox" checked={params.fill} onChange={e=>update({fill:e.target.checked})}/> 填充内部孔洞</label>
        <label><input type="checkbox" checked={!!params.exclude_border} onChange={e=>update({exclude_border:e.target.checked})}/> 排除触边区域</label>
        <label>提纯方法<select value={draft.steps[2].id}
          onChange={e=>{
            const spatial={...draft.steps[2].params};
            if(e.target.value==='relative_inset')spatial.fraction=.05;
            else delete spatial.fraction;
            edit({...draft,steps:draft.steps.map((s,i)=>i!==2?s:{id:e.target.value,version:'1',params:spatial})});
          }}>
          <option value="spatial_check">空间校验，保留原边界</option>
          <option value="relative_inset">空间校验，按物体大小向内收边</option>
        </select></label>
        {draft.steps[2].id==='relative_inset' && <label>收边占内切半径的比例
          <input type="number" min={1} max={45} step={1} value={Math.round(Number(draft.steps[2].params.fraction)*100)}
            onChange={e=>update({fraction:Number(e.target.value)/100})}/> %</label>}
        <small>后续还会去边 {radius} 像素，保留至少 {minimum} 像素的区域。使用缩放读数，换采集条件请重新试运行。</small>
        <button type="button" onClick={()=>setAdvanced(JSON.stringify(params,null,2))}>高级参数 · 形态学、亮度和空间范围</button>
        {advanced!=='' && <><textarea rows={10} value={advanced} onChange={e=>setAdvanced(e.target.value)}/>
          <div className="annotation-actions"><button type="button" onClick={()=>void run(async()=>{
            let parsed;
            try{ parsed=JSON.parse(advanced); }catch{ throw new Error('请输入有效的 JSON 参数对象'); }
            if(!Array.isArray(parsed?.bands) || !Object.hasOwn(operators,parsed.operator))
              throw new Error('请保留波段列表和有效的运算方式');
            const next=patchParams(draft,parsed);
            // Validate the new stage parameters before rendering any user-edited values.
            // Full data compatibility is checked again for the chosen batch on confirmation.
            await schemes.check(id,{...scope,cube_ids:[ids[0]??id]},[next]);
            return ()=>edit(next);
          })}>应用参数</button><button type="button" onClick={()=>setAdvanced('')}>取消编辑</button></div></>}
        <details open><summary>代表图 · 已选 {images.length} / 3</summary>
          <div className="aq-list">{records.map(r=><label key={r.id}><input type="checkbox" checked={images.includes(r.id)}
            disabled={images.length===3 && !images.includes(r.id)} onChange={e=>{
              reset();setProbe(undefined);
              setImages(e.target.checked?[...images,r.id]:images.filter(i=>i!==r.id));
            }}/>{label(r.id)}</label>)}</div>
          <small>建议选择 2–3 张。探针需要已保存的手绘区域，用周边未标注像素估计背景。试运行可选未标注图片，SAM 对照只读取同源缓存。测试样品请留作独立验收。</small>
          <button type="button" disabled={!images.length} onClick={()=>void run(async()=>{
            const p=await schemes.probe(id,project,images);return ()=>setProbe(p);
          })}>分析代表图的波段可分性</button>
          {probe && <ProbeRows probe={probe} disabled={busy} action="采用" choose={i=>{
            const base=catalog?.schemes.find(s=>s.id==='single');
            if(base)edit(fromProbe(base,probe,i));
          }}/>}
          <label>并排对照<select value={comparison} onChange={e=>{reset();setComparison(e.target.value);}}>
            <option value="">仅当前方案</option>
            {items.map(s=><option key={s.id} value={s.id}>{s.name}</option>)}
          </select></label>
          <button type="button" disabled={!images.length} onClick={compare}>试运行 · 不写入标注</button>
          {trial && images.map(cube=><div key={cube}><strong>{label(cube)}</strong>
            <div className="aw-trial">{trial.results.filter(r=>r.cube_id===cube).map(r=><div key={r.index}>
              <small>{r.index?items.find(s=>s.id===comparison)?.name:'当前参数'}</small>
              {r.issue?<small>{r.issue}</small>:<>
                <img alt="试运行轮廓" src={'data:image/png;base64,'+r.png_base64}/>
                <small>{r.count} 个 · {r.pixels} px · {((r.fraction??0)*100).toFixed(1)}%</small>
                <small>{r.cached?'缓存筛选 ':''}{r.elapsed_ms} ms{r.threshold!=null?' · 阈值 '+Number(r.threshold.toPrecision(4)):''}</small>
              </>}
            </div>)}</div></div>)}
        </details>
        <div className="annotation-actions">
          <button type="button" disabled={!ids.length} onClick={()=>confirm(false)}>检查并选用</button>
          <button type="button" disabled={!ids.length} onClick={()=>confirm(true)}>另存并选用</button>
        </div>
        <small>另存保留在本机当前项目中，最多 20 份。确认选用后可开始自动标注，直接关闭会舍弃本次调整。</small>
      </>}
    </fieldset>}
    {open && busy && <small role="status">正在读取方案或分析代表图…</small>}
    {open && (error||note) && <p role="alert" className="annotation-warning">{error||note}</p>}
  </div>;
}
