import type { IntakeCardAction, SendAction } from './ui-actions';
import { useEffect, useMemo, useRef, useState } from 'react';
import type { DatasetReference, CatalogRecord } from '../datasets/types.ts';
import FolderNameReview from '../annotation/FolderNameReview.tsx';
import { open } from '@tauri-apps/plugin-dialog';
import { parseLabelNames, replaceLabelRows, slashLabelParts, splitLabelInput } from './label-names.ts';
import { annotations } from '../annotation/api';
import { describeAnnotationError, type Label } from '../annotation/types';

export type DataIntake = {
  id: string; stage: 'choose_mode' | 'need_images' | 'need_annotations' | 'review' | 'imported' | 'cancelled' | 'labels';
  mode: 'unlabeled' | 'labeled' | null;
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

export default function DataIntakeCard({ card, active, enabled, send, edit, projectName, projectId, records, onExtract }: {
  card: DataIntake; active: boolean; enabled: boolean;
  records?: DatasetReference[];
  projectName?: string; projectId?: string;
  onExtract?():void;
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
  const showReview = active && !!projectId && card.stage === 'imported' && card.imported_count > card.ready_count && !card.annotation_retry;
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
  const act = (kind: IntakeCardAction) => send({kind, intake_id: card.id});
  const choose = async (directory: boolean) => {
    setError(''); setPicking(true);
    try {
      const images = card.stage === 'need_images';
      const path = await open({ title: images ? '选择原图位置' : '选择标注位置', directory, multiple: false,
        ...(!directory ? { filters: [{ name: images ? 'ENVI 原图' : 'ROI 标注', extensions: images ? ['hdr'] : ['json'] }] } : {}) });
      // A picker is local and reversible. The eventual submission still checks
      // the session/epoch in useSession, and the backend owns the intake ID.
      if (typeof path === 'string' && live.current && current.current.active && current.current.enabled)
        edit(`${images ? '原图' : '标注'}位置为 "${path}"`);
    } catch { setError('无法打开文件选择器，请输入本地路径。'); }
    finally { setPicking(false); }
  };
  const importUnlabeled = card.imported_count === 0 &&
    <button disabled={!canAct} onClick={() => send({kind:'intake_select_mode', intake_id:card.id, mode:'unlabeled'})}>按未标注直接导入</button>;
  const viewIssues = card.issue_count > 0 &&
    <button disabled={!canAct} onClick={() => act('intake_view_issues')}>查看接入异常</button>;
  return <section className="draft-review" aria-label="数据接入">
    <strong>数据接入</strong>
    {projectName && <p className="intake-project">所属项目：<strong>{projectName}</strong> · 数据可在本项目的其他对话中继续使用</p>}
    {card.image_names.length > 0 && <p>原图：{card.image_names.join('、')}</p>}
    {card.annotation_names.length > 0 && <p>标注：{card.annotation_names.join('、')}</p>}
    {card.stage === 'labels' && <>
      <p>在对话中填写标签名称，提交后由助手创建并保存。</p>
      {!!card.labels?.length && <p role="status">标签已就绪：{card.labels.map(label => label.name).join('、')}</p>}
      <button type="button" disabled={!canAct} aria-expanded={labelForm} onClick={() => setLabelForm(value => !value)}>创建标签</button>
    </>}
    {card.stage === 'choose_mode' && <>
      <p>请选择这批数据的标注情况。</p>
      <div className="work-actions">
        <button disabled={!canAct} onClick={() => send({kind:'intake_select_mode', intake_id:card.id, mode:'unlabeled'})}>尚未标注</button>
        <button disabled={!canAct} onClick={() => send({kind:'intake_select_mode', intake_id:card.id, mode:'labeled'})}>已有标注</button>
        <button disabled={!canAct} onClick={() => act('intake_check_same_dir')}>检查目录中的标注文件</button>
        {viewIssues}
      </div>
    </>}
    {(card.stage === 'need_images' || card.stage === 'need_annotations') && <>
      <p>{card.stage === 'need_images' ? '请选择原图目录或 ENVI 文件。' : '请选择标注目录或 ROI JSON 文件，也可以在对话框输入路径。'}</p>
      <div className="work-actions">
        <button disabled={!canAct} onClick={() => void choose(true)}>选择目录</button>
        <button disabled={!canAct} onClick={() => void choose(false)}>选择文件</button>
        {card.stage === 'need_annotations' && <button disabled={!canAct} onClick={() => act('intake_check_same_dir')}>与原图同目录</button>}
        {card.stage === 'need_annotations' && importUnlabeled}
        {card.stage === 'need_annotations' && card.imported_count > 0 &&
          <button disabled={!canAct} onClick={() => act('intake_enter_annotation')}>返回人工标注</button>}
        {viewIssues}
      </div>
    </>}
    {(card.stage === 'review' || (card.stage === 'imported' && card.annotation_retry)) && !!card.missing_labels?.length && <div className="draft-todo">
        <p>当前项目缺少标签：{card.missing_labels.join('、')}</p>
        <button disabled={!canAct} onClick={() => send({kind:'intake_create_labels', intake_id:card.id,
          names:card.missing_labels!.slice(0,100)})}>创建缺失标签（{card.missing_labels.length > 100 ? '前 100 个' : card.missing_labels.length}）</button>
      </div>}
    {card.stage === 'review' && <>
      <p>原图 {card.image_count} 个 · 成功配对 {card.paired_count} 个 · 未配对 {card.missing_count} 个 · 异常 {card.issue_count} 条</p>
      <p>类别：{card.classes.join('、') || '尚未识别到有效类别'}</p>
      {!!card.pairs?.length && <details><summary>查看原图、标注及区域数量</summary>
        <ul>{card.pairs.map((pair, index) => <li key={index}>{pair.image_name} → {pair.annotation_name} · {pair.region_count} 个区域 · {pair.labels.join('、')}</li>)}</ul>
      </details>}
      <p>接入只匹配已有标签，不自动创建类别；缺少的标签请在 AI 对话中创建。未配对样品保留为待标注。</p>
      <div className="work-actions">
        <button disabled={!canAct || !card.paired_count} onClick={() => act('intake_use_paired')}>使用成功配对的 {card.paired_count} 个标注</button>
        <button disabled={!canAct} onClick={() => act('intake_adjust_annotations')}>调整标注路径</button>
        {importUnlabeled}
        <button disabled={!canAct} onClick={() => act('intake_view_issues')}>查看异常与未配对原图</button>
      </div>
    </>}
    {card.stage === 'imported' && <>
      <p>已登记 {card.imported_count} 个数据集 · 已保存区域标注 {card.ready_count} 个 · 待标注 {remaining} 个</p>
      {!!card.labels?.length && <p role="status">标签类别已就绪：{card.labels.map(label => label.name).join('、')}</p>}
      {retryPaired ? <p className="draft-todo"><strong>标签已补齐，请点击“重新接入标注”挂接已配对的 ROI 标注。</strong></p> : remaining > 0 && <p className="draft-todo">{card.labels?.length
        ? '点击“开始数据标注”进入工作台，自动生成区域后核查类别并确认保存。保存后可配置分类训练或采样提取为轻数据（CSV / NPZ）。'
        : '边界清晰且每个文件夹只有一类时，可按文件夹名称标注。边界不清时，先人工标注并保存样本，再用 SAM 和样本光谱处理剩余图片。'}</p>}
      {projectId && loadedProject === projectId && !!sources?.length && !labelForm &&
        <FolderNameReview key={projectId} records={sources} labels={projectLabels} disabled={!canAct}
          confirm={async names => {
            await send({kind:'intake_create_labels', intake_id:card.id, names});
            if (!live.current) return;
            const palette = (await annotations.labels(projectId)).flatMap(schema => schema.labels);
            setProjectLabels(palette);
            if (!names.every(name => palette.some(label => label.name.toLowerCase() === name.toLowerCase())))
              throw new Error('部分标签未创建，请核对对话中的提示。');
          }}/>}
      {!retryPaired && remaining > 0 && <p>创建标签只准备类别名称。核查并确认保存后，才计入已保存区域标注。</p>}
      <div className="work-actions">
        {card.ready_count > 0 && <button className={retryPaired ? undefined : 'draft-primary'} disabled={!canAct} onClick={() => act('intake_start_training')}>配置预处理与训练</button>}
        {card.ready_count > 0 && onExtract && <button type="button" disabled={!canAct} onClick={onExtract}>采样提取为轻数据（CSV / NPZ）</button>}
        {card.ready_count > 0 && <button type="button" disabled={!canAct}
          onClick={() => send({kind:'data_profile_run',source_kind:'workspace_annotations'})}>查看数据分布与类间差异</button>}
        {card.annotation_retry && <button className={retryPaired ? 'draft-primary' : undefined} disabled={!canAct} onClick={() => act('intake_use_paired')}>重新接入标注</button>}
        <button type="button" className={retryPaired || card.labels?.length ? undefined : 'draft-primary'} disabled={!canAct} aria-expanded={labelForm}
          onClick={() => { setError(''); setLabelForm(value => !value); }}>{card.labels?.length ? '添加标签' : '创建标签'}</button>
        <button className={!retryPaired && remaining > 0 && card.labels?.length ? 'draft-primary' : undefined} disabled={!canAct}
          onClick={() => act('intake_enter_annotation')}>开始数据标注</button>
        {viewIssues}
      </div>
      <details><summary>已有区域标注文件？</summary>
        <p>如果已有 ROI JSON，可提供路径直接接入；在画布中人工标注无需填写标注路径。</p>
        <button disabled={!canAct} onClick={() => act('intake_adjust_annotations')}>补充标注路径</button>
      </details>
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
              <input aria-label={'标签名称 ' + (index + 1)} placeholder={index === 0 ? '例如 PE' : '标签名称'}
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
        <p>可粘贴用顿号、逗号、分号或换行分隔的名称。斜杠会保留，可按需拆分。项目内同名标签会复用。</p>
        {!!projectLabels.length && <ul aria-label="当前项目已有标签" className="intake-existing-labels">
          {projectLabels.map(label => <li key={label.id}>
            <span>{label.name}</span>
            <button type="button" disabled={!canAct} aria-label={'删除空标签 ' + label.name}
              onClick={() => void deleteUnusedLabel(label.id)}>删除空标签</button>
          </li>)}
        </ul>}
        <button type="submit" disabled={!canAct || !labelNames.some(name => name.trim())}>创建并保存标签</button>
      </form>}
    {active && !['imported', 'cancelled'].includes(card.stage) && <div className="work-actions">
      <button disabled={!canAct} onClick={() => act('intake_cancel')}>取消本次导入</button>
    </div>}
    {!active && <small>历史导入记录，操作已停用。</small>}
    {error && <p role="alert">{error}</p>}
  </section>;
}
