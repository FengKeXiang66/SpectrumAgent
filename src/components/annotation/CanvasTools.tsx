import { Icon, Popup } from './WorkbenchControls.tsx';
import { ASSISTED_METHODS, modeToolName, type AnnotationMode } from './annotationLevels.ts';
import type { Preferences, Tool } from './shortcuts.ts';

type Props = {
  mode: AnnotationMode;
  tool: Tool;
  bindings: Preferences['bindings'];
  disabled: boolean;
  editing: boolean;
  showRegions: boolean;
  activate(mode: AnnotationMode, next?: Tool): void;
};

const drawingTools = { polygon: '多边形', brush: '手绘', erase: '橡皮' } as const;

export default function CanvasTools({ mode, tool, bindings, disabled, editing, showRegions, activate }: Props) {
  return <>
    <span className="aw-divider"/>
    {showRegions && <button disabled={disabled} aria-pressed={editing && mode === 'automatic'} onClick={() => activate('automatic')}>
      <Icon name="layers"/>整图编辑
    </button>}
    <button title="点选或框选物体" disabled={disabled} aria-pressed={editing && mode === 'sam'} onClick={() => activate('sam')}>
      <Icon name="pick"/>点选
    </button>
    {(['polygon', 'brush', 'erase'] as const).map(next =>
      <button key={next} disabled={disabled} title={modeToolName('manual', next) + ' · ' + bindings[next]}
        aria-pressed={editing && mode === 'manual' && tool === next} onClick={() => activate('manual', next)}>
        <Icon name={next}/>{drawingTools[next]}
      </button>)}
    <Popup title="更多工具" icon="more" label={false}
      active={editing && ASSISTED_METHODS.some(m => m.id !== 'sam' && m.id === mode)}>
      {ASSISTED_METHODS.filter(m => m.id !== 'sam').map(m =>
        <button key={m.id} disabled={disabled} aria-pressed={m.id === mode} onClick={() => activate(m.id)}>{m.name}</button>)}
    </Popup>
  </>;
}
