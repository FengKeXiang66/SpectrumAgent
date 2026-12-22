import { useState } from 'react';
import { spectralTables, type ProbePreview } from './spectral-table-api';
import { requestError, type Scalars } from './sse';
import type { SendAction, UiAction } from './ui-actions';

const layouts: Record<string, string> = {
  canonical_sa_csv_3: 'SA-CSV-3 规范表', wide_spectral: '宽格式光谱表',
  auxiliary_table: '辅助表', suspected_long: '疑似长表', suspected_transposed: '疑似转置表', ambiguous: '布局待确认',
};

const quantities: Record<string, string> = {
  dn: '原始光强 / DN', reflectance: '反射率', absorbance: '吸光度', intensity: '强度',
  transformed: '预处理后数值', unknown: '物理量未知',
};

function list(value: unknown): string[] {
  if (typeof value !== 'string') return [];
  try {
    const parsed: unknown = JSON.parse(value);
    return Array.isArray(parsed) ? parsed.filter((item): item is string => typeof item === 'string') : [];
  } catch {
    return [];
  }
}

type Update = Extract<UiAction, { kind: 'csv_import_update' }>;
type ReviewChoices = Pick<Update, 'wavelength_unit' | 'values_stage' | 'ordinary_without_complete_batches'>
  & { target?: string; target_kind?: Update['target_kind'] };

const wavelengthUnits = [['nm', 'nm'], ['um', 'µm']] as const;
const valueStages = [
  ['raw_dn', '原始光强 / DN'], ['reflectance', '反射率'], ['absorbance', '吸光度'],
  ['preprocessed', '预处理后数值'], ['unknown', '物理含义未知'],
] as const;

function targetCandidates(value: unknown): { ref: string; name: string }[] {
  if (typeof value !== 'string') return [];
  try {
    const candidates: unknown = JSON.parse(value);
    return Array.isArray(candidates) ? candidates.filter(
      item => item && typeof item.ref === 'string' && /^C[1-9][0-9]*$/.test(item.ref) && typeof item.name === 'string'
    ) : [];
  } catch {
    return [];
  }
}

export function CsvReviewOptions({ card, canAct, choices, setChoices, send }: {
  card: Scalars; canAct: boolean; choices: ReviewChoices; setChoices: (choices: ReviewChoices) => void; send: SendAction;
}) {
  const { source_ref, expected_sha256 } = card;
  if (card.stage !== 'review' || !['wide_spectral', 'canonical_sa_csv_3'].includes(String(card.layout_kind))
      || typeof source_ref !== 'string' || typeof expected_sha256 !== 'string') return null;
  const needs = list(card.needs_confirmation_json);
  const target = needs.includes('target_column');
  const wavelength = needs.includes('wavelength_unit');
  const values = needs.includes('values_stage');
  const batches = needs.includes('ordinary_without_complete_batches');
  const labeled = card.layout_kind === 'wide_spectral' && (choices.target || card.target_col_ref) && choices.target !== 'unlabeled' && !card.unlabeled_confirmed;
  if (!labeled && !target && !wavelength && !values && !batches) return null;
  const selected = (labeled && choices.target_kind) || (target && !!choices.target) || (wavelength && !!choices.wavelength_unit)
    || (values && !!choices.values_stage) || (batches && !!choices.ordinary_without_complete_batches);

  return <form className="csv-review-options" onSubmit={event => {
    event.preventDefault();
    if (!canAct || !selected) return;
    void send({
      kind: 'csv_import_update', source_ref, expected_sha256,
      ...(labeled && choices.target_kind && {target_kind: choices.target_kind}),
      ...(target && choices.target && (choices.target === 'unlabeled'
        ? { unlabeled_confirmed: true } : { target_col_ref: choices.target })),
      ...(wavelength && choices.wavelength_unit && { wavelength_unit: choices.wavelength_unit }),
      ...(values && choices.values_stage && { values_stage: choices.values_stage }),
      ...(batches && choices.ordinary_without_complete_batches && { ordinary_without_complete_batches: true }),
    });
  }}>
    <fieldset disabled={!canAct}>
      <legend>补齐导入声明</legend>
      {target && <label className="csv-review-target">目标列
        <select value={choices.target ?? ''} onChange={event => setChoices({ ...choices, target: event.target.value })}>
          <option value="">选择目标列</option>
          {targetCandidates(card.target_candidates_json).map(({ ref, name }) =>
            <option key={ref} value={ref}>{ref} {name}</option>)}
          <option value="unlabeled">此表无标签（用于推理）</option>
        </select>
      </label>}
      {!!labeled && <fieldset><legend>任务类型</legend>
        {(['classification','regression'] as const).map(kind => <label key={kind}>
          <input type="radio" checked={(choices.target_kind ?? card.target_kind) === kind}
            onChange={() => setChoices({...choices, target_kind:kind})}/>
          {kind === 'classification' ? '分类' : '回归'}</label>)}
        {card.suggested_target_kind === 'regression' && <small>连续数值列，建议选择回归</small>}
      </fieldset>}
      {wavelength && <fieldset>
        <legend>波长单位</legend>
        <div className="csv-review-radios">{wavelengthUnits.map(([value, name]) => <label key={value}>
          <input type="radio" name="wavelength_unit" value={value} checked={choices.wavelength_unit === value}
            onChange={() => setChoices({ ...choices, wavelength_unit: value })}/>{name}
        </label>)}</div>
      </fieldset>}
      {values && <fieldset>
        <legend>光谱物理含义</legend>
        <div className="csv-review-radios">{valueStages.map(([value, name]) => <label key={value}>
          <input type="radio" name="values_stage" value={value} checked={choices.values_stage === value}
            onChange={() => setChoices({ ...choices, values_stage: value })}/>{name}
        </label>)}</div>
      </fieldset>}
      {batches && <label>
        <input type="checkbox" checked={choices.ordinary_without_complete_batches ?? false}
          onChange={event => setChoices({ ...choices, ordinary_without_complete_batches: event.target.checked })}/>
        无完整批次列，明确按普通数据保存
      </label>}
    </fieldset>
    <button type="submit" disabled={!canAct || !selected}>应用选择并核验</button>
    <small>如需调整分隔符、表头行或波段范围，也可直接在下方对话中说明。</small>
  </form>;
}

import {objectFor,showInteraction} from './workflow-actions';
import type {WorkflowActions,WorkflowState} from './api';

export default function CsvImportCard({ card, sessionId, canAct, send, view, current, onRefresh }: {
  view?:WorkflowActions|null; current?:WorkflowState['csv_import']; onRefresh?:()=>Promise<void>;
  card: Scalars; sessionId?: string; canAct: boolean; send: SendAction;
}) {
  const [revision, setRevision] = useState<Scalars>();
  card = revision ?? card;
  const [preview, setPreview] = useState<ProbePreview>();
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const [choices, setChoices] = useState<ReviewChoices>({});
  const next = card.next_intent === 'training' || card.next_intent === 'inference' ? card.next_intent : undefined;
  if (card.stage === 'imported' && typeof card.table_id === 'string') {
    const table_id = card.table_id;
    return <section className="draft-review csv-import-review" aria-label="CSV 已导入">
      <strong>CSV 已导入</strong>
      <p>{card.row_count} 条观测 · {card.feature_count} 个特征</p>
      <div className="work-actions">
        {card.has_target === true && <button className={next === 'training' ? 'draft-primary' : undefined}
          disabled={!canAct||!!view&&!showInteraction(objectFor(view,'training','entry',undefined,'csv'),'prepare')} onClick={() => send({ kind: 'csv_start_training', table_id })}>用此 CSV 新建训练方案</button>}
        <button className={next === 'inference' ? 'draft-primary' : undefined}
          disabled={!canAct||!!view&&!showInteraction(objectFor(view,'inference','entry',undefined,'archive'),'prepare')} onClick={() => send({ kind: 'inference_from_csv', table_id })}>用已归档模型预测此表</button>
        <button type="button" disabled={!canAct}
          onClick={() => send({kind:'data_profile_run',source_kind:'project_csv',table_id})}>查看数据分布与类间差异</button>
      </div>
    </section>;
  }
  const reasons = list(card.blocking_reasons_json);
  const notices = reasons.length ? reasons : list(card.needs_confirmation_json);
  const columns = (role: string) => [card[role + '_ref'], card[role + '_name']].filter(Boolean).join(' ');
  const grouped = [columns('sample_col'), columns('batch_col'), columns('source_col')].filter(Boolean).join(' / ');
  const range = typeof card.feature_wavelength_start === 'number' && typeof card.feature_wavelength_end === 'number'
    ? card.feature_wavelength_start + '–' + card.feature_wavelength_end : null;
  const row=objectFor(view,'csv','draft',typeof card.draft_revision==='number'?card.draft_revision:undefined,String(card.source_ref));
  const sameReview=current?.source_ref===card.source_ref && !!current && current.review_token===card.review_token
    && current.operation_ref===card.operation_ref;
  const ready = card.ready === true && typeof card.operation_ref === 'string' && typeof card.review_token === 'string'
    && (!view || showInteraction(row,'confirm') && (current?.source_ref===card.source_ref ? sameReview : typeof card.draft_revision==='number'));
  canAct=canAct&&(!view||showInteraction(row,'edit'));
  const load = async () => {
    if (!sessionId || loading || typeof card.source_ref !== 'string' || typeof card.expected_sha256 !== 'string') return;
    setLoading(true);
    setError('');
    setPreview(undefined);
    try {
      setPreview(await spectralTables.probePreview({
        session_id: sessionId, source_ref: card.source_ref, expected_sha256: card.expected_sha256, preview_rows: 5,
        encoding: typeof card.encoding === 'string' ? card.encoding : undefined,
        delimiter: typeof card.delimiter === 'string' ? card.delimiter : undefined,
        header_row: typeof card.header_row === 'number' ? card.header_row : undefined,
      }));
    } catch (failure) {
      setError(requestError(failure));
    } finally {
      setLoading(false);
    }
  };
  return <section className="draft-review csv-import-review" aria-label="CSV 导入审阅">
    {view&&<p className="draft-todo">{!canAct||card.ready&&!ready?'原导入卡已变化，请查看当前映射。':row?.note}</p>}
    <strong>CSV 导入 · {ready ? '待确认' : '待补充'}</strong>
    <p>{layouts[String(card.layout_kind)] ?? 'CSV'} · {card.row_count ?? '—'} 条观测 · {card.column_count ?? '—'} 列</p>
    {!!card.feature_count && <p>波段 {range ?? (String(card.feature_col_start) + '–' + String(card.feature_col_end))} · {card.feature_count} 个 · {card.wavelength_unit ?? '单位待确认'}</p>}
    <p>目标列 · {card.unlabeled_confirmed ? '已确认无标签' : columns('target_col') || '待确认'}</p>
    {grouped && <p>样品／分组线索 · {grouped}</p>}
    {card.values_quantity && <p>数值声明 · {quantities[String(card.values_quantity)]}{card.values_unit ? ' · ' + card.values_unit : ''}</p>}
    {card.ordinary_without_complete_batches === true && <p>批次信息不完整 · 按普通数据保存</p>}
    {!!(card.empty_count || card.non_numeric_count || card.non_finite_count || card.irregular_rows || card.duplicate_column_count)
      && <p>质量告警 · 缺失 {card.empty_count ?? 0} · 非数值 {card.non_numeric_count ?? 0} · 非有限 {card.non_finite_count ?? 0}
        {' · '}异常行 {card.irregular_rows ?? 0} · 重复列名 {card.duplicate_column_count ?? 0}</p>}
    {notices.length > 0 && <div className="draft-todo csv-import-checks"><strong>待确认事项</strong>
      <ul>{notices.map((notice, i) => <li key={i}>{notice}</li>)}</ul></div>}
    <CsvReviewOptions card={card} canAct={canAct} choices={choices} setChoices={setChoices} send={async action => {
      if (action.kind !== 'csv_import_update' || !action.target_kind) return send(action);
      if (!sessionId || loading) return;
      setLoading(true);
      try {
        setRevision(await spectralTables.call<Scalars>('review', {session_id:sessionId, ui_action:action}));
        await onRefresh?.();
        setChoices({});
        setError('');
      } catch { setError('无法更新任务类型，请核对目标列与文件版本。'); }
      finally { setLoading(false); }
    }}/>
    <details className="draft-details" onToggle={event => { if (event.currentTarget.open) void load(); }}>
      <summary>查看本机前 5 行预览</summary>
      {loading && <p>正在读取本机预览…</p>}
      {error && <p role="alert">{error}</p>}
      {preview && <div className="spectral-preview"><table>
        <thead><tr>{preview.columns.map((name, i) => <th key={i}>{name}</th>)}</tr></thead>
        <tbody>{preview.preview.map((row, i) => <tr key={i}>{row.map((value, j) => <td key={j}>{value}</td>)}</tr>)}</tbody>
      </table></div>}
    </details>
    <div className="work-actions"><button className="draft-primary" disabled={!canAct || loading || !!choices.target_kind || !ready}
      onClick={() => ready && send({ kind: 'csv_import_confirm', operation_ref: String(card.operation_ref),
        review_token: String(card.review_token), ...(next ? { next_intent: next } : {}) })}>确认导入</button></div>
  </section>;
}
