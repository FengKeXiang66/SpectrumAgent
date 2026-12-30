import type { SendAction } from './ui-actions';
import { createContext, useContext, useEffect, useState } from 'react';
import PredictionPicker from './PredictionPicker';
import ClassScores from './ClassScores';
import type { ChatEntry } from './sse';
import { agent, type ExperimentResult } from './api';
import { InferenceHistory } from './InferenceTaskCard';
import type { OpenInferenceView } from './InferenceResultsView';
import SampleEvaluationCard from './SampleEvaluationCard';
import { BandReuse } from './BandReuse';
import {compareClasses,displayScore} from './class-order';
import {projectResults} from '../project-results/api';

const number=(value:number|null|undefined)=>value==null?'未定义':value.toFixed(6);
const scoreNotes:Record<string,string>={
  uncalibrated_pls_response:'PLS 响应未经概率校准。',
  uncalibrated_svm_margin:'SVM 决策分数不是概率。',
  uncalibrated_cnn_logit:'1D-CNN 输出为网络原始分类响应（logits），未经概率校准。',
  rf_tree_vote_fraction:'随机森林分数为各树叶节点类别频率的平均值，未经概率校准。',
};
const units:Record<string,string>={region:'标注区域',center_pixel:'中心像元',spectrum:'光谱记录'};
type Reference = {taskId:string;experimentId?:never}|{taskId?:never;experimentId:string};
type ResultProps = Reference & {bandsDisabled?:boolean;sessionId:string;enabled:boolean;projectId?:string;initialResult?:ExperimentResult;openSampleForm?:boolean;ensureSession?:()=>Promise<string>;onPredict?:SendAction;onAction?:SendAction;onInferenceView?:OpenInferenceView};
function Plot({sessionId,taskId,experimentId,name,enabled,projectId}:ResultProps & {name:string}) {
  const [image,setImage]=useState(''),[error,setError]=useState(''),[retry,setRetry]=useState(0);
  useEffect(()=>{
    let active=true;setImage('');setError('');
    if(enabled)void (projectId&&experimentId?projectResults.plot(projectId,experimentId,name):experimentId!==undefined?agent.archivedExperimentPlot(sessionId,experimentId,name):agent.experimentPlot(sessionId,taskId,name)).then(value=>{
      if(active){if(value.name!==name){setError('曲线身份不一致');return;}setImage('data:image/png;base64,'+value.png_base64);}
    }).catch(()=>{if(active)setError('曲线读取失败或产物校验未通过。');});
    return()=>{active=false;};
  },[sessionId,taskId,experimentId,name,enabled,retry,projectId]);
  const alt=name==='regression_scatter.png'?'实测与预测散点图':name==='regression_residuals.png'?'残差图':name==='wavelength_importance.png'?'关键波段权重图':
    name.includes('processed')?'处理后均值与标准差曲线':'输入均值与标准差曲线';
  return error?<p role="alert">{error}<button disabled={!enabled} onClick={()=>setRetry(x=>x+1)}>重新读取曲线</button></p>
    :image?<img className="experiment-plot" alt={alt} src={image}/>:<p role="status">正在读取已保存的曲线…</p>;
}

export function RegressionScores({metrics,evaluationScope}:{metrics:ExperimentResult['metrics'];evaluationScope?:string}) {
  const roles = (['train','test'] as const).filter(role => !!metrics[role]);
  return <div className="experiment-table"><table><caption>回归指标 · 残差为预测减实测</caption>
    <thead><tr>{['数据','观测数','R² ↑','RMSE ↓','MAE ↓','RPD ↑','Bias（越近 0 越好）'].map(label=><th key={label}>{label}</th>)}</tr></thead>
    <tbody>{roles.map(role=>{const row=metrics[role]!;return <tr key={role}><th>{role==='train'?'训练集拟合':row.purpose==='independent_test'?(evaluationScope??'独立测试'):row.purpose==='development_regression'?'开发复现核验':'测试'}</th>
      <td>{row.n}</td>{(['r2','rmse','mae','rpd','bias'] as const).map(k=>
        <td key={k}>{row[k]?.toFixed(4)??'—'}</td>)}</tr>;})}</tbody></table></div>;
}

export function WavelengthImportance({result,bandsDisabled,onAction,...reference}:ResultProps & {result:ExperimentResult}) {
  const importance = result.wavelength_importance;
  if (!importance) return null;
  const vip=importance.method==='plsda_vip';
  const labels:Record<string,[string,string]>={
    plsr_vip:['PLSR 波段贡献','VIP'],svr_linear_weight:['线性 SVR 波段权重','权重'],rfr_importance:['随机森林回归重要性','重要性'],
    plsda_vip:['关键波段贡献（VIP）','VIP'],
    rf_gini_importance:['随机森林波段重要性','基尼重要性'],
    svm_linear_weight:['线性 SVM 波段权重','权重范数'],
  };
  const [title,metric]=labels[importance.method]??['关键波段贡献','分数'];
  const rows = importance.top_wavelengths;
  const ranking = (start:number,end:number) => <div className="experiment-table"><table>
      <caption>{metric} {start ? `排名第 16–${end}` : `排名前 ${end}`} 的波段</caption>
      <thead><tr><th>排名</th><th>波长（nm）</th><th>{metric}</th></tr></thead>
      <tbody>{rows.slice(start,end).map(row=><tr key={row.rank}>
        <th scope="row">{row.rank}</th><td>{row.wavelength_nm}</td><td>{number(vip?row.vip:row.score)}</td>
      </tr>)}</tbody>
    </table></div>;
  return <section aria-label="关键波段贡献">
    <h4>{title}</h4>
    {vip&&importance.above_one_count!=null&&
      <p>VIP ≥ 1.0 的波段 {importance.above_one_count} / {importance.band_count}。图中系数使用 PLS 拟合尺度。</p>}
    {result.has_importance_plot&&<Plot {...reference} name="wavelength_importance.png"/>}
    {ranking(0,Math.min(15,rows.length))}
    {rows.length>15&&<details><summary>展开其余排名（共 {rows.length} 个）</summary>{ranking(15,rows.length)}</details>}
    {onAction&&result.experiment_id&&<BandReuse waves={rows.map(row=>row.wavelength_nm)} experimentId={result.experiment_id} onAction={onAction}
      frozen={importance.selected_wavelengths_nm} disabled={!reference.enabled||bandsDisabled}/>}
    {!!importance.selected_wavelengths_nm?.length&&<details><summary>冻结入选波段（nm）</summary>
      <p>{importance.selected_wavelengths_nm.join('、')}</p>
    </details>}
  </section>;
}

export const SampleEvaluationRevisions = createContext<ReadonlyMap<string,number>>(new Map());

export function sampleEvaluationRevisions(entries: readonly ChatEntry[]) {
  const revisions = new Map<string,number>();
  for (const entry of entries) {
    if (entry.event !== 'step' || entry.data.status !== 'ok' ||
        !['experiments.sample_evaluation_update','experiments.sample_evaluation_form'].includes(entry.data.tool)) continue;
    const {experiment_id,revision} = entry.data.result_summary;
    if (typeof experiment_id === 'string' && typeof revision === 'number')
      revisions.set(experiment_id, Math.max(revision, revisions.get(experiment_id) ?? 0));
  }
  return revisions;
}

export function ArchiveScope({result}:{result:ExperimentResult}){
  const partition=result.model.csv_partition;
  if(!partition?.evaluation_scope)return null;
  const {train,test}=result.metrics;
  const source=test?.purpose==='development_regression'
    ?partition.development_regression_source_table_id:partition.independent_test_source_table_id;
  function side(label:string,rows:number,groups?:number,id?:string){
    return <span title={id}>{label}表 {id?.slice(0,8)??'来源未知'} · {rows} 行{groups!=null&&' · '+groups+' 组'}</span>;
  }
  return <p className="experiment-note">归档数据范围 · {partition.evaluation_scope}<br/>
    {side('训练',train.n,partition.train_groups,partition.train_source_table_id)}
    {test&&<> ／ {side('测试',test.n,partition.test_groups,source)}</>}
    <br/>光谱行和分组均不等于独立实物。归档指标仅适用于本次实验。</p>;
}

export default function ExperimentResults({sessionId,taskId,experimentId,enabled,projectId,initialResult,openSampleForm,bandsDisabled,ensureSession,onPredict,onAction,onInferenceView}:ResultProps) {
  const [result,setResult]=useState<ExperimentResult|null>(null),[error,setError]=useState(''),[retry,setRetry]=useState(0);
  const [role,setRole]=useState<'train'|'test'>('test'),[stage,setStage]=useState<'input'|'processed'>('input');
  const [choosing,setChoosing]=useState(false);
  const [saving,setSaving]=useState(false),[message,setMessage]=useState('');
  useEffect(()=>{
    let active=true;setResult(null);setError('');setChoosing(false);
    if(!enabled)return;
    const read=projectId&&experimentId?(retry===0&&initialResult?Promise.resolve(initialResult):projectResults.detail(projectId,{kind:'experiment',id:experimentId}).then(v=>v.data as ExperimentResult)):
      experimentId!==undefined?agent.archivedExperimentResult(sessionId,experimentId):agent.experimentResult(sessionId,taskId);
    void read.then(value=>{
      if((experimentId!==undefined&&value.experiment_id!==experimentId)||value.model.experiment_id!==value.experiment_id)throw Error('实验身份不一致');
      if(active)setResult(value);
    })
      .catch(()=>{if(active)setError('结果读取失败或产物校验未通过，未显示未经核验的数据。');});
    return()=>{active=false;};
  },[sessionId,taskId,experimentId,enabled,retry,projectId,initialResult]);
  const revisions = useContext(SampleEvaluationRevisions);
  const loadedId = result?.experiment_id;
  const savedRevision = result?.sample_evaluation?.revision;
  const incomingRevision = loadedId ? revisions.get(loadedId) : undefined;
  useEffect(() => {
    if (projectId || !enabled || !loadedId || incomingRevision === undefined || incomingRevision <= (savedRevision ?? -1)) return;
    let active = true;
    void agent.archivedExperimentResult(sessionId, loadedId).then(next => {
      if (!active || !next.sample_evaluation || next.sample_evaluation.revision < incomingRevision) return;
      setResult(current => current?.experiment_id === next.experiment_id ? {...current,sample_evaluation:next.sample_evaluation} : current);
    }).catch(() => { if (active) setMessage('实物评价已保存，但暂时无法刷新结果。'); });
    return () => { active = false; };
  }, [enabled, sessionId, loadedId, savedRevision, incomingRevision, projectId]);
  async function save(kind:'report'|'bundle') {
    if(!result||saving)return;
    setSaving(true);setMessage('');
    try {
      const {save}=await import('@tauri-apps/plugin-dialog');
      const date=new Date();
      const suffix=[date.getMonth()+1,date.getDate()].map(n=>String(n).padStart(2,'0')).join('')+'01';
      const extension=kind==='report'?'html':'zip';
      const path=await save({title:kind==='report'?'保存可独立打开的HTML报告':'保存报告与指标包',
        defaultPath:(kind==='report'?'B训练模型报告-':'模型与指标-')+suffix+'.'+extension,filters:[{name:extension.toUpperCase(),extensions:[extension]}]});
      if(!path)return;
      const owner=ensureSession?await ensureSession():sessionId;
      const saved=await agent.archivedExperimentExport(owner,result.experiment_id,kind,path);
      setMessage(saved.saved?`已保存，${saved.bytes} 字节。HTML可用浏览器打开；导出文件在退出应用后仍保留。`:'未保存文件。');
    } catch(e){setMessage(e&&typeof e==='object'&&'detail' in e?String(e.detail):'导出失败，服务器产物保留，请选择新的文件名后重试。');}
    finally{setSaving(false);}
  }
  if(error)return <p role="alert">{error}<button disabled={!enabled} onClick={()=>setRetry(x=>x+1)}>重新读取结果</button></p>;
  if(!result)return <p role="status">正在读取本地实验结果…</p>;
  const reference=experimentId!==undefined?{experimentId,projectId}:{taskId};
  const predict=onPredict??onAction;
  const regression=result.task_type==='regression';
  const hasTest=!!result.metrics.test;
  const activeRole:'train'|'test'=hasTest?role:'train';
  const rawScore=result.metrics[activeRole]!;
  const score=regression?rawScore:displayScore(rawScore,result.classes);
  const max=regression?1:Math.max(1,...score.confusion.flat());
  const regressionPlots = hasTest
    ? ['regression_scatter','regression_residuals','train_input','test_input','train_processed','test_processed']
    : ['regression_scatter','regression_residuals','train_input','train_processed'];
  return <section className="experiment-results" aria-label="实验结果">
    <h4>{result.name} · {hasTest?'训练与测试结果':'仅训练拟合定型结果'}</h4>
    <p>{result.model.goal} · 输入光谱 {result.model.spectrum_label??'未记录'}</p>
    <p>已归档 · 实验 {result.experiment_id.slice(0,8)} · 模型 {result.model.model_id.slice(0,8)}</p>
    {result.model.csv_partition&&<p className="experiment-note">{!hasTest?
      '当前只有训练拟合结果。请用未参与建模的数据验证预测能力。':
      regression?'结合测试集误差与残差图，检查哪些实测值范围预测偏差更大。':
      '先看测试集的混淆矩阵，找出容易混淆的类别，再结合各类样本数判断表现。'}</p>}
    <ArchiveScope result={result}/>
    {predict&&!choosing&&<p className="experiment-note">可说“模型评价”查看表现，或说“预测新数据”核对输入。</p>}
    <div className="work-actions">
      {predict&&<button type="button" className="draft-primary" aria-expanded={choosing} disabled={!enabled||bandsDisabled}
        onClick={()=>setChoosing(open=>!open)}>用此模型预测新数据</button>}
      {predict&&!!result.reserved_image_count&&<button disabled={!enabled||bandsDisabled}
        onClick={()=>predict({kind:'inference_from_reserve',experiment_id:result.experiment_id})}>
        用预留的 {result.reserved_image_count} 张图片建推理方案</button>}
      {predict&&result.model_holdout_available&&<button disabled={!enabled||bandsDisabled}
        onClick={()=>predict({kind:'inference_from_holdout',model_id:result.model.model_id})}>预测空间留出区域</button>}
      <button data-chat-step="report-b" data-chat-id={result.experiment_id} disabled={!enabled||saving} onClick={()=>void save('report')}>导出 B 报告（HTML）</button>
      <button disabled={!enabled||saving} onClick={()=>void save('bundle')} title="含报告、指标、曲线、配置和来源记录，不含模型、逐样本预测和原始数据">导出报告与指标包（ZIP）</button>
    </div>
    {message&&<p role="status">{message}</p>}
    {predict&&choosing&&<PredictionPicker key={result.model.model_id} result={result}
      disabled={!enabled||!!bandsDisabled} onClose={()=>setChoosing(false)} send={predict}/>}
    {!hasTest&&<p className="experiment-note">本次实验未设留出测试集，仅展示训练集拟合指标与归档模型；模型可直接用于推理。</p>}
    <p className="experiment-note" style={{whiteSpace:'pre-line'}}>{result.split_check_text}</p>
    {result.split_warning&&<p className="agent-error" role="alert" style={{border:'2px solid',padding:'0.6rem',fontWeight:'bold'}}>{result.split_warning}</p>}
    {result.training_sampling&&<p>训练抽样 · 每类上限 {result.training_sampling.max_per_class} · 种子 {result.training_sampling.sampling_seed}
      <br/>抽样数／合格数 {Object.entries(result.training_sampling.class_counts).sort((a,b)=>compareClasses(result.classes[a[0]]??a[0],result.classes[b[0]]??b[0])).map(([id,item])=>`${result.classes[id]} ${item.selected}／${item.eligible}`).join('、')}</p>}
    <details className="experiment-model"><summary>归档模型与处理方案（实验阶段）</summary>
      <p>模型编号：{result.model.model_id}<br/>SHA-256：{result.model.sha256}</p>
      <p>目标波长：{result.model.wavelengths_nm[0]}–{result.model.wavelengths_nm.at(-1)} nm，共 {result.model.wavelengths_nm.length} 个通道；{result.model.region_sampling ?? `空间邻域：${result.model.neighborhood}`}。</p>
      <pre>{JSON.stringify({输入阶段:result.model.input_stage,预处理:result.model.preprocessing,模型参数:result.model.parameters},null,2)}</pre>
      <p>模型保留训练时拟合的预处理参数。推理复用此方案，不重新训练。</p>
    </details>
    {!projectId&&<InferenceHistory sessionId={sessionId} modelId={result.model.model_id} enabled={enabled} onView={onInferenceView}/>}
    {regression?<><RegressionScores metrics={result.metrics} evaluationScope={result.model.csv_partition?.evaluation_scope}/>
      {regressionPlots.map(name=>
        <details key={name} open={name.startsWith('regression')}><summary>{name==='regression_scatter'?'实测与预测':name==='regression_residuals'?'残差':
          (name.startsWith('train')?'训练':'测试')+(name.endsWith('input')?'输入':'处理后')+'整体均值 ± 标准差'}</summary>
        <Plot {...reference} sessionId={sessionId} enabled={enabled} name={name+'.png'}/></details>)}
      {result.model.parameters.kernel==='rbf'&&<p>RBF SVR 无直接线性波段权重。</p>}
    </>:<>
    <div role="group" aria-label="评价数据选择">
      <button aria-pressed={activeRole==='train'} onClick={()=>setRole('train')}>训练集拟合</button>
      {hasTest&&<button aria-pressed={activeRole==='test'} onClick={()=>setRole('test')}>测试数据</button>}
    </div>
    <p>评价单位：{units[score.evaluation_unit]??score.evaluation_unit}；用途：{score.purpose==='training_fit'?'训练拟合':score.purpose==='development_regression'?'开发复现核验':result.model.csv_partition?.evaluation_scope??'独立测试'}。</p>
    {score.purpose==='development_regression'&&<p className="experiment-note">该数据用于既有方案的开发复现，不能作为新的独立泛化成绩。</p>}
    <div className="experiment-table"><table><caption>总体指标</caption><thead><tr><th>指标</th><th>数值</th></tr></thead><tbody>
      <tr><th>观测数／正确数</th><td>{score.n}／{score.correct}</td></tr><tr><th>准确率</th><td>{(score.accuracy*100).toFixed(2)}%</td></tr>
      {(['macro_precision','macro_recall','macro_f1','kappa','weighted_f1','balanced_accuracy'] as const).filter(key=>key in score).map(key=><tr key={key}><th>{{macro_precision:'宏平均精确率',macro_recall:'宏平均召回率',macro_f1:'宏平均 F1',kappa:'Kappa',weighted_f1:'加权 F1',balanced_accuracy:'平衡准确率'}[key]}</th><td>{number(score[key])}</td></tr>)}
    </tbody></table></div>
    <ClassScores key={`${projectId??sessionId}:${result.experiment_id}:${activeRole}`} sessionId={sessionId}
      projectId={projectId} result={result} score={score} role={activeRole} unit={units[score.evaluation_unit]??score.evaluation_unit}/>
    <p>宏平均仅包括真值中出现的类别；无定义指标显示“未定义”。{scoreNotes[result.score_definition]??'模型分数未经概率校准。'}</p>
    <div className="experiment-table"><table><caption>混淆矩阵：行是真值，列是预测；单元格为计数</caption><thead><tr><th>真值 ↓ ／预测 →</th>{score.confusion_labels.map(id=><th key={id}>{result.classes[String(id)]??id}</th>)}</tr></thead><tbody>
      {score.confusion.map((row,i)=><tr key={score.confusion_labels[i]}><th>{result.classes[String(score.confusion_labels[i])]}</th>{row.map((value,j)=><td key={j} style={{backgroundColor:`rgba(30,130,210,${.04+.5*value/max})`}}>{value}</td>)}</tr>)}
    </tbody></table></div>
    <p>颜色按全矩阵最大计数缩放。</p>
    {result.sample_evaluation&&<SampleEvaluationCard key={`${sessionId}:${result.experiment_id}`} initial={result.sample_evaluation}
      experimentId={result.experiment_id} sessionId={sessionId} classes={result.classes} enabled={enabled&&!projectId} openForm={openSampleForm} onAction={projectId?undefined:onAction}/>}
    <h4>各类别代表性曲线</h4>
    <div role="group" aria-label="光谱处理阶段"><button aria-pressed={stage==='input'} onClick={()=>setStage('input')}>输入光谱</button><button aria-pressed={stage==='processed'} onClick={()=>setStage('processed')}>处理后曲线</button></div>
    <p>横轴：{stage==='processed'&&result.processed_axis==='component'?'PCA主成分序号':'波长（nm）'}。按每个观测等权求均值，阴影为总体标准差（ddof=0）。</p>
    {stage==='processed'&&result.wavelength_importance?.selected_wavelengths_nm&&result.processed_wavelengths_nm&&
      <p>处理后使用冻结入选的 {result.processed_wavelengths_nm.length} 个物理波段。</p>}
    <Plot sessionId={sessionId} {...reference} name={`${activeRole}_${stage}.png`} enabled={enabled}/>
    <p>图例编号：{Object.entries(result.classes).sort((a,b)=>compareClasses(a[1],b[1])).map(([id,name])=>`${id}=${name}`).join('，')}</p>
    </>}
    <WavelengthImportance onAction={onAction} bandsDisabled={bandsDisabled} sessionId={sessionId} {...reference} enabled={enabled} result={result}/>
    {onAction&&<div role="group" aria-label="后续操作">
      <button data-chat-step="evaluate" data-chat-id={result.experiment_id} disabled={!enabled} onClick={()=>onAction({kind:'experiment_explain',experiment_id:result.experiment_id})}>{regression?'解读回归指标与残差':hasTest?'解释测试混淆情况':'解释训练拟合情况'}</button>
      <button disabled={!enabled} onClick={()=>onAction({kind:'study_from_archive',experiment_id:result.experiment_id})}>基于此数据寻优</button>
    </div>}
  </section>;
}
