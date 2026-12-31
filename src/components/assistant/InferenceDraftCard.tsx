import type { SendAction } from './ui-actions';
import {ChangeTable} from './PredictionPicker';
import DraftReview from './DraftReview';
import ForegroundProbeCard from './ForegroundProbeCard';
export { inferenceDraft } from './workflow-guide';

export type InferenceDraft = {
  csv_summary?: {rows:number;matched:number;names:string[];warnings:string[];unknown:boolean};
  csv_input?: {model_id?:string|null;table_ids:string[];choices?:{
    spectrum:string;options:{model_id:string;goal:string;name:string;kind:string;score:string;spectrum:string}[];
  }|null};
  probe_id?: string;
  foreground_pending?: boolean;
  holdout_notice?: string;
  revision: number;
  ready: boolean;
  envi: boolean;
  editable?: boolean;
  state?: 'draft' | 'submitted' | 'closed';
  run_id?: string | null;
  restart_command?: string;
  restart_token?: string | null;
  review_token?: string | null;
  foreground_enabled: boolean;
  window_adjustable?: boolean;
  neighborhood?: number;
  todo: string;
  advice?: string;
  notes?: string;
  groups: {title: string; fields: {label: string; value: string}[]}[];
  changes: {label: string; before: string; after: string}[];
  raw: string;
  science: string;
  checked_files?: number;
  excluded_files?: number;
};

export default function InferenceDraftCard({card, active, canAct, canConfirm, note, send, onEdit, editing, sessionId, enabled}:{
  sessionId?: string; enabled?: boolean;
  onEdit:()=>void; editing:boolean;
  canConfirm?:boolean; note?:string;
  card: InferenceDraft;
  active: boolean;
  canAct: boolean;
  send: SendAction;
}) {
  const csv=card.csv_input;
  const brief=card.ready&&csv?card.csv_summary:undefined;
  const value=(name:string)=>card.groups.flatMap(g=>g.fields).find(f=>f.label===name)?.value;
  const choices=csv?.choices;
  const editable = card.editable === true;
  const changed = new Set(card.changes.map(change => change.label));
  const probeId = active && editable && card.envi ? card.probe_id : undefined;
  const pending = card.foreground_pending ?? (value('前景规则')==='待选择');
  const fieldGroup = (group: InferenceDraft['groups'][number]) => (
    <section className="draft-group" key={group.title}>
      <h3>{group.title}</h3>
      <dl>{group.fields.map(field => <div className={changed.has(field.label) ? 'draft-field is-changed' : 'draft-field'} key={field.label}>
        <dt>{field.label}{changed.has(field.label) && <span className="draft-field-badge">已改</span>}</dt>
        <dd title={field.value}>{field.value}</dd>
      </div>)}
      {group.title === '模型与输入' && card.checked_files !== undefined && <div className="draft-field">
        <dt>已核验文件</dt><dd>{card.checked_files} 个{Boolean(card.excluded_files) && ' · 按范围排除 ' + card.excluded_files + ' 幅'}</dd>
      </div>}</dl>
    </section>
  );
  const ADVANCED_FG = new Set([
    '亮度探测波段', '边缘亮度下限', '边缘亮度上限', '边缘异常比例', '每侧探查列数',
    '顶部屏蔽行数', '底部屏蔽行数', '至少屏蔽左侧列数', '至少屏蔽右侧列数',
  ]);
  const mainGroups: InferenceDraft['groups'] = [];
  const collapsedGroups: InferenceDraft['groups'] = [];
  for (const group of card.groups) {
    if (group.title === '质量筛选') {
      if (group.fields.some(field => changed.has(field.label))) mainGroups.push(group);
      else collapsedGroups.push(group);
      continue;
    }
    if (group.title === '前景筛选') {
      const byLabel = Object.fromEntries(group.fields.map(field => [field.label, field.value]));
      const mode = byLabel['前景规则'];
      const top = Number(byLabel['顶部屏蔽行数'] ?? 0);
      const bottom = Number(byLabel['底部屏蔽行数'] ?? 0);
      const left = Number(byLabel['至少屏蔽左侧列数'] ?? 0);
      const right = Number(byLabel['至少屏蔽右侧列数'] ?? 0);
      const searchCols = byLabel['每侧探查列数'];
      const primaryFields: InferenceDraft['groups'][number]['fields'] = [];
      const advancedFields: InferenceDraft['groups'][number]['fields'] = [];
      if (mode === '已关闭') {
        primaryFields.push({label: '前景规则', value: '已关闭（整图全部像元参与分类染色）'});
      } else if (mode === '待选择') {
        primaryFields.push({label: '前景规则', value: !active||!editable?'待选择':probeId?'待选择（请采用下方建议或关闭去背景）':'待选择（可填写固定参数或关闭前景筛选）'});
      } else if (mode) {
        const edgeNote = (top || bottom || left || right)
          ? `固定裁边 上 ${top} / 下 ${bottom} 行 · 左 ${left} / 右 ${right} 列`
          : searchCols === '0' ? '不裁左右边缘' : '自动检测左右边缘';
        primaryFields.push({label: '前景规则', value: `已启用去暗背景 · ${edgeNote}`});
      }
      for (const field of group.fields) {
        if (field.label === '前景规则') continue;
        const isCropNonZero = ['顶部屏蔽行数','底部屏蔽行数','至少屏蔽左侧列数','至少屏蔽右侧列数'].includes(field.label)
          && Number(field.value) > 0;
        if (!ADVANCED_FG.has(field.label) || isCropNonZero || changed.has(field.label)) {
          primaryFields.push(field);
        } else {
          advancedFields.push(field);
        }
      }
      if (primaryFields.length) mainGroups.push({title: group.title, fields: primaryFields});
      if (advancedFields.length) collapsedGroups.push({title: '前景高级参数', fields: advancedFields});
      continue;
    }
    mainGroups.push(group);
  }
  const collapsedCount = collapsedGroups.reduce((sum, group) => sum + group.fields.length, 0);
  const collapsedLabel = collapsedGroups.length === 1 && collapsedGroups[0].title === '质量筛选'
    ? '查看质量筛选条件'
    : `查看高级筛选与质量参数（共 ${collapsedCount} 项）`;
  return <DraftReview label="推理方案"
    todo={active ? (card.ready ? note??card.todo : card.todo) : '历史推理方案，仅供查看。'}
    changes={card.changes.map(change => {
      const sep = change.before.includes(' → ') || change.after.includes(' → ') ? ' 改为 ' : ' → ';
      return <li key={change.label}>
        <strong>{change.label}</strong> · <span className="draft-before">{change.before}</span>
        <span aria-hidden="true">{sep}</span><span className="draft-after">{change.after}</span>
      </li>;
    })}
    actions={active && editable && !editing && <>
      {!probeId && canConfirm && card.ready && card.review_token && <button type="button" data-chat-step="predict" className="draft-primary" disabled={!canAct} onClick={() => send({kind:'inference_confirm',revision:card.revision,review_token:card.review_token!})}>{brief?'确认预测':'确认推理'}</button>}
      {card.envi&&<button type="button" disabled={!canAct} onClick={onEdit}>微调参数</button>}
      {card.envi && !probeId && (pending || (card.foreground_enabled && (card.ready || card.checked_files !== undefined))) &&
        <button type="button" disabled={!canAct} onClick={() => send({kind:'inference_probe',action:'disable',revision:card.revision})}>关闭前景筛选</button>}
      {card.envi && (pending || probeId || card.ready || card.checked_files !== undefined) &&
        <button type="button" disabled={!canAct} onClick={() => send({kind:'inference_probe',action:'probe',revision:card.revision})}>重新探查前景</button>}
      <button type="button" disabled={!canAct} onClick={()=>send({kind:'inference_cancel',revision:card.revision})}>{brief?'取消本次预测':'关闭推理方案'}</button>
    </>}
    details={<details className="draft-details">
      <summary>原始参数、校验值与科学声明 · 修订 {card.revision}</summary>
      <p>{card.science}</p>
      <pre>{card.raw}</pre>
    </details>}>
    {card.holdout_notice && <p className="draft-warning" role="status">{card.holdout_notice}</p>}
    {brief&&<section className="draft-group prediction-input" aria-label="核对预测数据">
      <h3>{brief.names.join('、')}{(card.checked_files??0)>3?' 等':''} · {brief.rows.toLocaleString('zh-CN')} 条光谱</h3>
      <p>{value('归档模型')} · {value('复用训练预处理')||'按模型处理'}</p>
      <p>{value('模型目标波长')}　{value('模型输入光谱')?.split('来源取谱 ')[1]}</p>
      <p>{brief.matched?('可对照 '+brief.matched.toLocaleString('zh-CN')+' 条已知结果'):'没有匹配的实测值或标签，只显示预测结果。'}</p>
      {brief.unknown&&<p>请确认光谱类型与建模时一致，输入表未注明反射率或吸光度。</p>}
      {brief.warnings.map((note,i)=><p className="draft-advice" key={i}>{note}</p>)}
    </section>}
    {csv&&active&&editable&&<>
      {choices&&<section aria-label="选择预测目标">
        <p>当前表 · {choices.spectrum}</p>
        {[...new Set(choices.options.map(option=>option.goal))].map(goal=><section key={goal} className="draft-group">
          <h3>{goal}</h3>
          <div className="work-actions prediction-tables">
            {choices.options.filter(option=>option.goal===goal).map(option=>
              <button type="button" key={option.model_id} disabled={!canAct}
                onClick={()=>send({kind:'inference_from_csv',table_id:csv.table_ids[0],model_id:option.model_id})}>
                <strong>{option.name} · {option.kind} · {option.model_id.slice(0,8)}</strong>
                <small>{option.score} · {option.spectrum}</small>
              </button>)}
          </div>
        </section>)}
      </section>}
      <ChangeTable disabled={!canAct} exclude={csv.table_ids} onSelect={table_id=>
        send({kind:'inference_from_csv',table_id,...(csv.model_id?{model_id:csv.model_id}:{})})}/>
    </>}
    {card.advice&&<p className="draft-advice">{card.advice}</p>}
    {card.notes&&<p className="draft-advice">{card.notes}</p>}
    {brief?<details className="draft-details"><summary>核对输入、波长与处理步骤</summary>
      <div className="draft-groups">{mainGroups.map(fieldGroup)}</div></details>
      :<div className="draft-groups">{mainGroups.map(fieldGroup)}</div>}
    {collapsedGroups.length > 0 && <details className="draft-details">
      <summary>{collapsedLabel}</summary>{collapsedGroups.map(fieldGroup)}
    </details>}
    {probeId && sessionId && <ForegroundProbeCard key={JSON.stringify([sessionId,card.revision,probeId])}
      sessionId={sessionId} enabled={!!enabled} canAct={canAct && !editing} revision={card.revision}
      probeId={probeId} noticeShown={!!card.holdout_notice} send={send}/>}
    {!editable && <p className="draft-readonly">{card.state === 'submitted'
      ? '该方案已执行，如需修改请新建推理方案。' : card.state === 'closed'
        ? '该方案已关闭，如需修改请新建推理方案。' : '历史方案为只读，请重新打开当前推理方案。'}</p>}
    {active && !editable && <div className="work-actions">
      {card.restart_command && <button type="button" disabled={!canAct} onClick={()=>send({kind:'inference_restart',revision:card.revision,token:card.restart_token??card.restart_command?.split(' ')[2]??null})}>新建推理方案</button>}
      {card.run_id && <button type="button" disabled={!canAct} onClick={()=>send({kind:'inference_view_latest'})}>查看上次推理结果</button>}
    </div>}
  </DraftReview>;
}
