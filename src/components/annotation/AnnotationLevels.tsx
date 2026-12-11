import { LEVELS, type AnnotationLevel } from './annotationLevels.ts';

type Props = { value: AnnotationLevel; disabled: boolean; onChange(level: AnnotationLevel): void };

export default function AnnotationLevels({ value, disabled, onChange }: Props) {
  return <nav className="annotation-levels" aria-label="标注等级">
    {LEVELS.map(level => <button type="button" key={level.id} aria-pressed={value === level.id}
      disabled={disabled || !level.available} title={level.description}
      onClick={() => { if (level.available) onChange(level.id); }}>
      {level.id} {level.name}{!level.available && <small>未开放</small>}
    </button>)}
  </nav>;
}
