import { LEVELS, type AnnotationLevel } from './annotationLevels.ts';

type Props = { value: AnnotationLevel; disabled: boolean; onChange(level: AnnotationLevel): void };

export default function AnnotationLevels({ value, disabled, onChange }: Props) {
  return <nav className="annotation-levels" aria-label="标注等级">
    {LEVELS.map(level => <button type="button" key={level.id} aria-pressed={value === level.id}
      disabled={disabled || !level.available} title={level.description}
      onClick={() => { if (level.available) onChange(level.id); }}>
      <span className="annotation-level-title"><b>{level.id}</b> {level.name}</span>
      {!level.available ? <small>未开放</small>
        : <small className={value === level.id ? 'annotation-level-current' : undefined}>
          {value === level.id ? '当前选择' : '点击选择'}
        </small>}
    </button>)}
  </nav>;
}
