import type { AssistantSession } from './useSession';
import { currentProjectName } from './SessionScope';

export default function ProjectWelcome({session, onImport, onImportFile, onEdit, onHistory}: {
  session: AssistantSession; onImport(): void; onImportFile?(): void; onEdit(text: string): void; onHistory(): void;
}) {
  const disabled = !session.canSend || !!session.state.pending || !session.projectId;
  return <section className="project-welcome" aria-label="开始本项目的对话">
    <h3>在「{currentProjectName(session)}」中开始</h3>
    <p>数据保存在项目中。同项目的新对话可以继续使用已有数据，无需重新导入。</p>
    <ol className="project-start-steps">
      <li><strong>确认项目</strong><span>左侧切换或新建项目，分别管理不同课题。</span></li>
      <li><strong>准备数据</strong><span>导入新数据，或查看本项目已有数据。</span></li>
      <li><strong>按步骤继续</strong><span>按右侧当前步骤补充参数，核对后再进入下一步。</span></li>
    </ol>
    <div className="work-actions">
      <button type="button" disabled={disabled} onClick={onImport}>选择目录导入数据</button>
      {onImportFile && <button type="button" disabled={disabled} onClick={onImportFile}>选择文件导入（ENVI / CSV / NPZ / MAT）</button>}
      <button type="button" disabled={disabled} onClick={() => onEdit('查看已导入的数据')}>查看项目数据</button>
      <button type="button" disabled={disabled} onClick={onHistory}>查看本项目模型与结果</button>
    </div>
    <p className="project-welcome-note">支持直接将 CSV / ENVI / NPZ / MAT 文件或目录拖入对话区，核对路径后点击发送。继续未完成的步骤，请打开左侧原对话。</p>
  </section>;
}
