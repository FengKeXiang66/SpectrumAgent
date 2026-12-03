import type { IntakeCardAction, SendAction } from './ui-actions';
import { useEffect, useRef, useState } from 'react';
import { open } from '@tauri-apps/plugin-dialog';
import { parseLabelNames } from './label-names.ts';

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
  pairs?: { image_name: string; annotation_name: string; region_count: number; labels: string[] }[];
};

export default function DataIntakeCard({ card, active, enabled, send, edit, projectName }: {
  card: DataIntake; active: boolean; enabled: boolean;
  projectName?: string;
  send: SendAction; edit(text: string): void;
}) {
  const [error, setError] = useState('');
  const [picking, setPicking] = useState(false);
  const [labelNames, setLabelNames] = useState((card.label_draft ?? []).join('\n'));
  const [labelForm, setLabelForm] = useState(card.label_form_open ?? false);
  const live = useRef(true);
  const current = useRef({ active, enabled });
  current.current = { active, enabled };
  useEffect(() => { live.current = true; return () => { live.current = false; }; }, []);
  const canAct = active && enabled && !picking;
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
      {remaining > 0 && <p className="draft-todo">{card.labels?.length
        ? '下一步：选择 SAM 智能选物，点击物体后确认类别；也可选择超像素标注。保存后即可配置预处理与训练。'
        : '下一步：先创建标签类别，再选择 SAM 智能选物或超像素标注。'}</p>}
      {remaining > 0 && <p>创建标签只准备类别名称；点选区域并保存后，才计入已保存区域标注。</p>}
      <div className="work-actions">
        {card.ready_count > 0 && <button className="draft-primary" disabled={!canAct} onClick={() => act('intake_start_training')}>配置预处理与训练</button>}
        {card.annotation_retry && <button disabled={!canAct} onClick={() => act('intake_use_paired')}>重新接入标注</button>}
        <button type="button" className={card.labels?.length ? undefined : 'draft-primary'} disabled={!canAct} aria-expanded={labelForm}
          onClick={() => { setError(''); setLabelForm(value => !value); }}>{card.labels?.length ? '添加标签' : '创建标签'}</button>
        <button className={remaining > 0 && card.labels?.length ? 'draft-primary' : undefined} disabled={!canAct}
          onClick={() => act('intake_enter_annotation')}>{remaining > 0 ? '下一步：选择标注方式' : '调整人工标注'}</button>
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
        try { const names = parseLabelNames(labelNames); setError(''); void send({kind:'intake_create_labels', intake_id:card.id, names}); }
        catch (failure) { setError(failure instanceof Error ? failure.message : '标签名称不合法。'); }
      }}>
        <label htmlFor={`intake-labels-${card.id}`}>标签名称</label>
        <textarea id={`intake-labels-${card.id}`} rows={3} disabled={!canAct} value={labelNames}
          placeholder="例如：PE、PET、PP" onChange={event => setLabelNames(event.target.value)}
          aria-describedby={`intake-label-help-${card.id}`} />
        <p id={`intake-label-help-${card.id}`}>多个名称用顿号、逗号、分号或换行分隔。同名标签不区分大小写并复用已有标签。</p>
        <button type="submit" disabled={!canAct || !labelNames.trim()}>创建并保存标签</button>
      </form>}
    {active && !['imported', 'cancelled'].includes(card.stage) && <div className="work-actions">
      <button disabled={!canAct} onClick={() => act('intake_cancel')}>取消本次导入</button>
    </div>}
    {!active && <small>历史导入记录，操作已停用。</small>}
    {error && <p role="alert">{error}</p>}
  </section>;
}
