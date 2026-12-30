import type { IntakeCardAction, SendAction } from './ui-actions';
import { useEffect, useMemo, useRef, useState } from 'react';
import type { DatasetReference, CatalogRecord } from '../datasets/types.ts';
import FolderNameReview from '../annotation/FolderNameReview.tsx';
import MappingReview from './MappingReview.tsx';
import { open } from '@tauri-apps/plugin-dialog';
import { parseLabelNames, replaceLabelRows, slashLabelParts, splitLabelInput } from './label-names.ts';
import { annotations } from '../annotation/api';
import { describeAnnotationError, type Label } from '../annotation/types';

export type DataIntake = {
  id: string; stage: 'choose_mode' | 'need_images' | 'need_annotations' | 'review' | 'imported' | 'cancelled' | 'labels';
  mode: 'unlabeled' | 'labeled' | null;
  sampling_stamp?:string;
  mapping_revision?: string|null;
  image_names: string[]; annotation_names: string[]; classes: string[];
  image_count: number; paired_count: number; missing_count: number; issue_count: number;
  imported_count: number; ready_count: number;
  labels?: { id: string; code: string; name: string; color_hex: string; existing: boolean }[];
  label_form_open?: boolean;
  label_draft?: string[];
  annotation_retry?: boolean;
  missing_labels?: string[];
  pairs?: { image_name: string; annotation_name: string; region_count: number; labels: string[] }[];
};

export default function DataIntakeCard({ card, guided, active, enabled, send, edit, projectName, projectId, sessionId, records, onExtract, onSelectTraining,
  message,mappingRecorded,mappingPaused,hideMapping,mappingReview,hasNextActions,manualRequested,labelCount,canPreview=true,children }: {
  guided?:boolean; mappingRecorded?:boolean; mappingReview?:boolean; hasNextActions?:boolean; manualRequested?:boolean; labelCount?:number;
  children?:React.ReactNode;
  canPreview?:boolean;
  message?(text:string):void; mappingPaused?:boolean; hideMapping?:boolean;
  sessionId?: string;
  card: DataIntake; active: boolean; enabled: boolean;
  records?: DatasetReference[];
  projectName?: string; projectId?: string;
  onExtract?():void;
  onSelectTraining?():void;
  send: SendAction; edit(text: string): void;
}) {
  const [error, setError] = useState('');
  const [picking, setPicking] = useState(false);
  const [labelNames, setLabelNames] = useState(() => card.label_draft?.length ? card.label_draft : ['']);
  const [projectLabels, setProjectLabels] = useState<Label[]>([]);
  const [deleting, setDeleting] = useState(false);
  const labelInputs = useRef<(HTMLInputElement | null)[]>([]);
  const nextFocus = useRef<number | null>(null);
  const [labelForm, setLabelForm] = useState(card.label_form_open ?? false);
  const live = useRef(true);
  const current = useRef({ active, enabled });
  current.current = { active, enabled };
  useEffect(() => { live.current = true; return () => { live.current = false; }; }, []);
  const canAct = active && enabled && !picking && !deleting;
  const showReview = active && !!projectId && card.stage === 'imported' && !card.annotation_retry &&
    (card.mode==='unlabeled' || card.imported_count > card.ready_count);
  const [mappingBusy,setMappingBusy] = useState(false);
  const [inspectMapping,setInspectMapping] = useState(false);
  const more = useRef<HTMLDetailsElement>(null);
  const mapping = active && sessionId && projectId && card.mode==='unlabeled' && !card.annotation_retry;
  const sources = useMemo(() => showReview ? records?.filter((row): row is CatalogRecord =>
    'source_path' in row && 'available' in row && row.available === true) : undefined, [records, showReview]);
  const [loadedProject, setLoadedProject] = useState('');
  useEffect(() => {
    if (!active || (!labelForm && !showReview) || !projectId) return;
    let current = true;
    void annotations.labels(projectId).then(schemas => {
      if (current) { setProjectLabels(schemas.flatMap(schema => schema.labels)); setLoadedProject(projectId); }
    }).catch(failure => { if (current) setError(describeAnnotationError(failure)); });
    return () => { current = false; };
  }, [active, labelForm, projectId, showReview, card.id]);
  useEffect(() => {
    if (nextFocus.current !== null) {
      labelInputs.current[nextFocus.current]?.focus();
      nextFocus.current = null;
    }
  }, [labelNames]);
  const editLabelRows = (index: number, remove: number, values: string[], focus: number) => {
    nextFocus.current = focus;
    setLabelNames(rows => replaceLabelRows(rows, index, remove, values));
  };
  async function deleteUnusedLabel(id: string) {
    if (!canAct || !projectId) return;
    setDeleting(true);
    setError('');
    try {
      await annotations.deleteLabel(id, true);
      if (live.current) setProjectLabels(labels => labels.filter(label => label.id !== id));
    } catch (failure) {
      if (live.current) setError(describeAnnotationError(failure));
    } finally {
      if (live.current) setDeleting(false);
    }
  }
  const retryPaired = card.annotation_retry && !card.missing_labels?.length;
  const remaining = Math.max(0, card.imported_count - card.ready_count);
  const hasLabels = (labelCount ?? card.labels?.length ?? 0) > 0 || projectLabels.some(label=>!label.is_background);
  const act = (kind: IntakeCardAction) => send({kind, intake_id: card.id});
  const choose = async (directory: boolean) => {
    setError(''); setPicking(true);
    try {
      const images = card.stage === 'need_images' || card.stage === 'imported';
      const path = await open({ title: images ? '选择原图位置' : '选择标注位置', directory, multiple: !directory,
        ...(!directory ? { filters: [{ name: images ? 'ENVI 原图' : 'ROI 标注', extensions: images ? ['hdr', 'spe', 'img', 'dat', 'raw'] : ['json'] }] } : {}) });
      if (!path || !live.current || !current.current.active || !current.current.enabled) return;
      const files = Array.isArray(path) ? path : [path];
      if (!files.length) return;
      if (files.length>20 || files.some(p=>/["\r\n]/.test(p))) {
        setError('一次最多选 20 个文件，更多图片请直接选择目录。');
        return;
      }
      const selection = files.map(p=>'"'+p+'"').join(' ');
      const prompt = (card.stage === 'imported' ? '再导入 ' : images ? '原图位置为 ' : '标注位置为 ') + selection;
      if (message && prompt.length <= 3600) message(prompt);
      else edit(prompt);
    } catch { setError('无法打开文件选择器，请输入本地路径。'); }
    finally { setPicking(false); }
  };
  const importUnlabeled =
    <button disabled={!canAct} onClick={() => send({kind:'intake_select_mode', intake_id:card.id, mode:'unlabeled'})}>{card.imported_count ? '只保留原图' : '按未标注直接导入'}</button>;
  const viewIssues = card.issue_count > 0 &&
    <button disabled={!canAct} onClick={() => act('intake_view_issues')}>查看接入异常</button>;
  const cancel = active && <button disabled={!canAct} onClick={() => act('intake_cancel')}>取消本次导入</button>;
  const folderReview = projectId && loadedProject === projectId && !!sources?.length && !labelForm &&
    <FolderNameReview key={projectId} records={sources} labels={projectLabels} disabled={!canAct} previewOnly
      confirm={async names => {
        await send({kind:'intake_create_labels', intake_id:card.id, names});
      }}/>;
  const standard = !hasNextActions && !hideMapping && !mappingReview && !card.annotation_retry;
  const manualFirst = standard && manualRequested;
  const annotate = standard && remaining > 0 && !manualFirst;
  const createFirst = annotate && (mapping ? !mappingRecorded : !hasLabels && !card.ready_count);
  const trainFirst = standard && !remaining && !manualFirst && !guided;
  const folderLabels = mapping && !mappingReview && !hideMapping && remaining>0 &&
    <button type="button" className={createFirst ? 'draft-primary' : undefined}
      data-chat-step="folders" data-chat-id={card.id} disabled={!canAct||mappingBusy} onClick={()=>act('intake_preview_folders')}>按文件夹绑定类别</button>;
  const labelsButton = <button type="button" className={createFirst && !folderLabels ? 'draft-primary' : undefined}
    disabled={!canAct||mappingBusy} aria-expanded={labelForm}
    onClick={() => { setError(''); setLabelForm(true); }}>{hasLabels ? '管理标签名' : '创建标签名'}</button>;
  const preview = canPreview && remaining>0 && !retryPaired && !hideMapping && !labelForm &&
    <button className={annotate && !createFirst ? 'draft-primary' : undefined} disabled={!canAct||mappingBusy}
      data-chat-step="preview" data-chat-id={card.id} onClick={()=>act('intake_preview_auto')}>预览本批自动标注</button>;
  const manual = !hasNextActions && <button className={manualFirst ? 'draft-primary' : undefined} disabled={!canAct||mappingBusy}
    onClick={() => act('intake_enter_annotation')}>进入人工标注</button>;
  const train = card.ready_count > 0 && <button className={trainFirst ? 'draft-primary' : undefined}
    disabled={!canAct} onClick={() => act('intake_start_training')}>配置预处理与训练</button>;
  return <section className="draft-review intake-card" aria-label="数据接入">
    {card.stage !== 'imported' && <header className="intake-meta">
      <strong>{card.image_names.length ? card.image_names.join('、') : '数据接入'}</strong>
      {projectName && <span>项目 · {projectName}</span>}
      {card.annotation_names.length > 0 && <span>标注 · {card.annotation_names.length>2 ? card.annotation_names.length+' 个来源' : card.annotation_names.join('、')}</span>}
    </header>}
    {card.stage === 'cancelled' && card.image_names.length>0 &&
      <button disabled={!canAct} onClick={()=>act('intake_resume')}>继续上次导入</button>}
    {card.stage === 'labels' && <>
      {!!card.labels?.length && <p role="status">标签已就绪：{card.labels.map(label => label.name).join('、')}</p>}
      {!labelForm && <div className="work-actions">{labelsButton}{cancel}</div>}
    </>}
    {card.stage === 'choose_mode' && <>
      <div className="work-actions">
        <button disabled={!canAct} onClick={() => send({kind:'intake_select_mode', intake_id:card.id, mode:'unlabeled'})}>尚未标注</button>
        <button disabled={!canAct} onClick={() => send({kind:'intake_select_mode', intake_id:card.id, mode:'labeled'})}>已有标注</button>
        {viewIssues}
        <details className="intake-more"><summary>更多操作</summary>
          <div className="work-actions">
            <button disabled={!canAct} onClick={() => act('intake_check_same_dir')}>检查目录中的标注文件</button>
            {cancel}
          </div>
        </details>
      </div>
    </>}
    {(card.stage === 'need_images' || card.stage === 'need_annotations') && <>
      <p>{card.stage === 'need_images' ? '可直接粘贴路径，或选择一个目录、多个文件。' : '请选择标注目录或 ROI JSON 文件，也可以在对话框输入路径。'}</p>
      <div className="work-actions">
        <button disabled={!canAct} onClick={() => void choose(true)}>选择目录</button>
        <button disabled={!canAct} onClick={() => void choose(false)}>选择文件</button>
        {viewIssues}{cancel}
        {card.stage === 'need_annotations' && <details className="intake-more"><summary>更多操作</summary>
          <div className="work-actions">
            {card.stage === 'need_annotations' && <button disabled={!canAct} onClick={() => act('intake_check_same_dir')}>与原图同目录</button>}
            {card.stage === 'need_annotations' && importUnlabeled}
            {card.stage === 'need_annotations' && card.imported_count > 0 &&
              <button disabled={!canAct} onClick={() => act('intake_enter_annotation')}>返回人工标注</button>}
          </div>
        </details>}
      </div>
    </>}
    {(card.stage === 'review' || (card.stage === 'imported' && card.annotation_retry)) && !!card.missing_labels?.length && <div className="draft-todo">
        <p>当前项目缺少标签：{card.missing_labels.join('、')}</p>
        <button className="draft-primary" disabled={!canAct} onClick={() => send({kind:'intake_create_labels', intake_id:card.id,
          names:card.missing_labels!.slice(0,100)})}>预览创建缺失标签（{card.missing_labels.length > 100 ? '前 100 个' : card.missing_labels.length}）</button>
      </div>}
    {card.stage === 'review' && <>
      <p>原图 {card.image_count} 个 · 成功配对 {card.paired_count} 个 · 未配对 {card.missing_count} 个 · 异常 {card.issue_count} 条</p>
      <p>类别：{card.classes.join('、') || '尚未识别到有效类别'}</p>
      {!!card.pairs?.length && <details><summary>查看原图、标注及区域数量</summary>
        <ul>{card.pairs.map((pair, index) => <li key={index}>{pair.image_name} → {pair.annotation_name} · {pair.region_count} 个区域 · {pair.labels.join('、')}</li>)}</ul>
      </details>}
      <p>只沿用核对过的标注。缺少的标签可以补建，已有标注不会被覆盖。</p>
      <div className="work-actions">
        <button disabled={!canAct || !card.paired_count} onClick={() => act('intake_use_paired')}>使用成功配对的 {card.paired_count} 个标注</button>
        {importUnlabeled}{cancel}
        <details className="intake-more"><summary>更多操作</summary>
        <button disabled={!canAct} onClick={() => act('intake_adjust_annotations')}>调整标注路径</button>
        <button disabled={!canAct} onClick={() => act('intake_view_issues')}>查看异常与未配对原图</button>
        </details>
      </div>
    </>}
    {card.stage === 'imported' && <>
      {!mappingReview && <div className="intake-status" title={card.image_names.join('、')}>
        <span>{projectName && projectName+' · '}共 {card.imported_count} 张 · 已保存 {card.ready_count} 张{remaining>0 && ' · 待标注 '+remaining+' 张'}</span>
      </div>}
      {!mappingReview && !!card.labels?.length && <details><summary>已有标签 · {card.labels.length}</summary>{card.labels.map(label=>label.name).join('、')}</details>}
      {retryPaired && <p className="draft-todo">标签已补齐，请重新接入已配对的 ROI 标注。</p>}
      {!labelForm && <div className="work-actions intake-actions">
        {children}
        {card.annotation_retry && <button className={retryPaired ? 'draft-primary' : undefined}
          disabled={!canAct} onClick={() => act('intake_use_paired')}>重新接入标注</button>}
        {trainFirst && train}
        {remaining>0&&card.ready_count>0&&onSelectTraining&&<button type="button" disabled={!canAct}
          onClick={onSelectTraining}>从已保存图片中选择训练数据</button>}
        {folderLabels}
        {createFirst && labelsButton}
        {annotate && !createFirst && preview}
        {(annotate && (!createFirst || !folderLabels) || manualFirst) && manual}
        {viewIssues}
        <details ref={more} className="intake-more" open={mappingReview}>
          <summary>{mappingReview ? '核对分类' : '更多操作'}</summary>
          {!mappingReview && <div className="work-actions">
            {mapping && mappingPaused && !hideMapping && <button disabled={!canAct} onClick={()=>message?.('选择整个导入批次')}>重新选择整批</button>}
            {!createFirst && labelsButton}
            {message && <>
              {hasLabels && <button disabled={!canAct || mappingBusy} onClick={()=>message('按标签查看')}>查看分类</button>}
              <button disabled={!canAct || mappingBusy} onClick={()=>void choose(true)}>继续导入</button>
              {!!card.issue_count && <button disabled={!canAct || mappingBusy} onClick={()=>act('intake_retry_failed')}>重试登记失败项</button>}
            </>}
            {(!annotate || createFirst) && preview}
            {(createFirst && folderLabels || !annotate && !manualFirst) && manual}
            {!trainFirst && train}
            {card.ready_count > 0 && onExtract && <button type="button" disabled={!canAct} onClick={()=>onExtract()}>打开采样卡</button>}
            {card.ready_count > 0 && <button type="button" disabled={!canAct}
              onClick={() => send({kind:'data_profile_run',source_kind:'workspace_annotations'})}>查看数据分布与类间差异</button>}
            {!hideMapping && !card.annotation_retry &&
              <details><summary>已有区域标注文件？</summary><button disabled={!canAct || mappingBusy} onClick={() => act('intake_adjust_annotations')}>补充标注文件</button></details>}
            {mapping && !hideMapping && !mappingPaused && !inspectMapping &&
              <button disabled={!canAct || mappingBusy} onClick={()=>setInspectMapping(true)}>分类详情</button>}
          </div>}
          {mapping && projectId && sessionId && !mappingPaused && !hideMapping && (mappingReview || inspectMapping) && <MappingReview
            key={[sessionId,projectId,card.id,card.mapping_revision].join('-')}
            session={sessionId} project={projectId} intake={card.id} labels={projectLabels}
            message={message} onReviewRequired={()=>{if(more.current)more.current.open=true;}}
            disabled={!canAct} writing={setMappingBusy} refresh={async()=>{
              const palette=await annotations.labels(projectId);
              if(live.current)setProjectLabels(palette.flatMap(schema=>schema.labels));
            }} legacy={folderReview}/>}
          {!mapping && folderReview}
        </details>
      </div>}
    </>}
      {active && labelForm && ['imported', 'labels', 'review', 'need_annotations', 'need_images', 'choose_mode'].includes(card.stage) && <form className="intake-label-form" aria-label="批量创建标签" onSubmit={event => {
        event.preventDefault();
        if (!canAct) return;
        try { const names = parseLabelNames(labelNames.join('\n')); setError(''); void send({kind:'intake_create_labels', intake_id:card.id, names}); }
        catch (failure) { setError(failure instanceof Error ? failure.message : '标签名称不合法。'); }
      }}>
        <div className="intake-label-rows">
          {labelNames.map((name, index) => {
            const parts = slashLabelParts(name);
            return <div key={index} className="intake-label-row">
              <input autoFocus={index === 0} aria-label={'标签名称 ' + (index + 1)} placeholder={index === 0 ? '例如 PE' : '标签名称'}
                disabled={!canAct} value={name} ref={input => { labelInputs.current[index] = input; }}
                onChange={event => {
                  const value = event.target.value;
                  setLabelNames(rows => replaceLabelRows(rows, index, 1, [value]));
                }}
                onKeyDown={event => {
                  if (event.key === 'Enter' && !event.nativeEvent.isComposing) {
                    event.preventDefault();
                    editLabelRows(index + 1, 0, [''], index + 1);
                  }
                }}
                onPaste={event => {
                  const pasted = event.clipboardData.getData('text');
                  if (!/[、,，;；\r\n]/.test(pasted)) return;
                  const values = splitLabelInput(pasted);
                  if (!values.length) return;
                  event.preventDefault();
                  editLabelRows(index, name.trim() ? 0 : 1, values, index + values.length - 1);
                }}/>
              <button type="button" aria-label={'删除输入项 ' + (index + 1)} disabled={!canAct}
                onClick={() => editLabelRows(index, 1, [], Math.max(0, index - 1))}>×</button>
              {parts.length > 1 && <button type="button" disabled={!canAct}
                onClick={() => editLabelRows(index, 1, parts, index)}>按 / 拆分为 {parts.length} 项</button>}
            </div>;
          })}
        </div>
        <button type="button" disabled={!canAct} onClick={() => editLabelRows(labelNames.length, 0, [''], labelNames.length)}>+ 添加</button>
        <p>多个名称用逗号或换行分隔。同名标签会复用。</p>
        {!!projectLabels.length && <ul aria-label="当前项目已有标签" className="intake-existing-labels">
          {projectLabels.map(label => <li key={label.id}>
            <span>{label.name}</span>
            {!label.is_background && <button type="button" disabled={!canAct} aria-label={'改名 ' + label.name}
              onClick={() => edit('把标签“'+label.name+'”改为')}>改名</button>}
            <button type="button" disabled={!canAct} aria-label={'删除空标签 ' + label.name}
              onClick={() => void deleteUnusedLabel(label.id)}>删除空标签</button>
          </li>)}
        </ul>}
        <div className="work-actions">
          <button type="submit" disabled={!canAct || !labelNames.some(name => name.trim())}>预览创建标签</button>
          <button type="button" disabled={!canAct} onClick={() => { setLabelForm(false); setError(''); }}>收起</button>
          {cancel}
        </div>
      </form>}
    {!active && <small>历史导入记录，操作已停用。</small>}
    {error && <p role="alert">{error}</p>}
  </section>;
}
