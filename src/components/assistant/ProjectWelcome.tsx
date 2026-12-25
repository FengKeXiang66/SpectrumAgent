import type { AssistantSession } from './useSession';
import { currentProjectName } from './SessionScope';
import SidebarIcon from './SidebarIcon';

export default function ProjectWelcome({session, pickerId, onImport, onImportFile, onEdit, conversationTitle, onSelectTraining}: {
  session: AssistantSession; pickerId: string; onImport(): void; onImportFile(): void; onEdit(text: string): void;
  conversationTitle?: string;
  onSelectTraining?(): void;
}) {
  const welcome = conversationTitle === undefined;
  const disabled = !session.canSend || !!session.state.pending || !session.projectId;
  const pickerDisabled = welcome ? disabled : !session.enabled;
  function suggest(prompt: string) {
    const draft = session.content?.trimEnd();
    onEdit(draft ? draft + '\n' + prompt : prompt);
  }
  return <header className={welcome ? 'project-welcome' : 'conversation-header'}
    aria-label={welcome ? '开始本项目的对话' : '当前对话：'+conversationTitle}>
    <div className="welcome-brand">
      <img src="/spectrum.svg" width="40" height="32" alt=""/>
      SpectrumAgent
    </div>
    {welcome ? <>
    <h2>今天想分析什么数据？</h2>

    <div className="welcome-tasks">
      <button type="button" disabled={disabled} popoverTarget={pickerId}>
        <SidebarIcon name="folder" size={21}/>
        <strong>导入数据</strong>
      </button>
      <button type="button" disabled={disabled} onClick={()=>suggest('开始自动标注')}>
        <svg width="21" height="21" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinejoin="round" aria-hidden="true">
          <path d="M3 4h6l12 12-6 6L3 10z" transform="translate(0 -1)"/><circle cx="7.5" cy="7.5" r="1.2"/>
        </svg>
        <strong>自动标注</strong>
      </button>
      <button type="button" disabled={disabled} onClick={()=>suggest('手动标注')}>
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinejoin="round">
          <path d="M4 16 16 4l4 4L8 20l-5 1zM13 7l4 4"/>
        </svg>
        <strong>手动标注</strong>
      </button>
      <button type="button" disabled={disabled} title="选择已标注图片建方案" onClick={onSelectTraining??(()=>suggest('使用当前已标注数据新建训练方案'))}>
        <svg width="21" height="21" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinejoin="round" aria-hidden="true">
          <path d="M9 3h6v5H9zM3 16h6v5H3zm12 0h6v5h-6zM12 8v4m-6 4v-4h12v4"/>
        </svg>
        <strong>分类建模</strong>
      </button>
    </div>
    </> : <span className="conversation-title" title={conversationTitle}>{conversationTitle}</span>}
    <div id={pickerId} popover="auto" className="welcome-sources" role="group" aria-label="选择数据来源">
      <div className="source-heading"><strong>选择数据来源</strong>
        <button type="button" popoverTarget={pickerId} popoverTargetAction="hide" aria-label="关闭"><SidebarIcon name="close"/></button>
      </div>
      <button type="button" disabled={pickerDisabled} popoverTarget={pickerId} popoverTargetAction="hide" onClick={onImport}>选择目录导入数据</button>
      <button type="button" disabled={pickerDisabled} popoverTarget={pickerId} popoverTargetAction="hide" onClick={onImportFile}>
        {welcome ? '选择文件导入（ENVI / CSV / NPZ / MAT）' : '选择文件'}</button>
      <button type="button" disabled={disabled} popoverTarget={pickerId} popoverTargetAction="hide"
        onClick={()=>suggest('查看已导入的数据')}>查看项目数据 · {currentProjectName(session)}</button>
      {onSelectTraining&&<button type="button" disabled={disabled} popoverTarget={pickerId} popoverTargetAction="hide"
        onClick={onSelectTraining}>选择已标注图片建方案</button>}
      <p>也可把 CSV / ENVI / NPZ / MAT 文件或目录拖入对话区，核对路径后点击发送。</p>
    </div>
  </header>;
}
