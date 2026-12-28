import SettingsPanel from '../components/settings/SettingsPanel';
import ProjectPathsPanel from '../components/settings/ProjectPathsPanel';
import SmokePanel from '../components/settings/SmokePanel';
import '../components/settings/settings.css';
import type {Snapshot} from '../status';

export default function S11({ onBack, status }: { onBack(): void;status?:Pick<Snapshot,'phase'|'generation_id'> }) {
  return <section className="model-panel settings-screen" aria-label="设置">
    <h2>设置</h2>
    <SettingsPanel onClose={onBack} />
    <ProjectPathsPanel summary />
    <details><summary>诊断与引擎状态</summary>
    <SmokePanel />
    {status&&<section aria-label="引擎状态"><h3>引擎状态</h3><p>相位：{status.phase==='Ready'?'已就绪':status.phase}；代次：{status.generation_id}</p></section>}
    </details>
    <details><summary>数据删除与隐私</summary>
      <p>删除数据集即永久删除：数据库记录与程序产物一并清除，不可恢复；原始 ENVI 源文件保持不变。删除事件写入只增不改的审计表。</p>
    <h3>禁止发送到模型的内容</h3><ul>
      <li>NAS 路径与文件名</li><li>凭据与访问密钥</li><li>原始光谱文件与像素数据</li>
    </ul></details>
  </section>;
}
