import { useEffect, useRef, type ReactNode } from 'react';

const symbols = {
  auto: 'M10 3l2.3 6.7L19 12l-6.7 2.3L10 21l-2.3-6.7L1 12l6.7-2.3Z M19 2v6m-3-3h6m-3 12v4m-2-2h4',
  image: 'M5 3h14q2 0 2 2v14q0 2-2 2H5q-2 0-2-2V5q0-2 2-2Z M3 17l6-6 4 4 3-3 5 5 M16 7a1 1 0 1 0 0 .1Z',
  previous: 'M15 5l-7 7 7 7',
  next: 'M9 5l7 7-7 7',
  down: 'M6 9l6 6 6-6',
  save: 'M4 3h12l5 5v13H3V3Z M8 3v6h7V3 M8 21v-7h8v7',
  pick: 'M3 9V4h5 M16 4h5v5 M3 15v5h5 M10 10l11 4-5 2-2 5Z',
  brush: 'M13 15l8-11-1-1L9 11m4 4-4-4 M5 14c-2 2 0 4-3 6 5 2 11-1 8-5-1-2-4-2-5-1Z',
  polygon: 'M3 4h4v4H3Z M17 3h4v4h-4Z M11 17h4v4h-4Z M7 6l10-1m2 2-5 10m-2 0L5 8',
  erase: 'M8 20l-6-6L14 2l8 8-10 10Zm-1-11 8 8m-7 3h14',
  undo: 'M9 5l-6 6 6 6M3 11h11a7 7 0 0 1 7 7',
  adjust: 'M3 7h3m5 0h10M3 17h10m5 0h3M6 7a2.5 2.5 0 1 0 5 0 2.5 2.5 0 1 0-5 0M13 17a2.5 2.5 0 1 0 5 0 2.5 2.5 0 1 0-5 0',
  layers: 'M12 3l10 5-10 5L2 8Z M2 12l10 5 10-5 M2 16l10 5 10-5',
  fit: 'M3 9V3h6m6 0h6v6m0 6v6h-6m-6 0H3v-6',
  more: 'M5 12h.1m6.9 0h.1m6.9 0h.1',
  check: 'M4 12l5 5L20 6',
  plus: 'M5 12h14M12 5v14',
  minus: 'M5 12h14',
};
export function Icon({ name, size = 17 }: { name: keyof typeof symbols; size?: number }) {
  return <svg aria-hidden="true" width={size} height={size} viewBox="0 0 24 24" fill="none"
    stroke="currentColor" strokeWidth={name === 'more' ? 3.6 : 1.8} strokeLinecap="round" strokeLinejoin="round">
    <path d={symbols[name]} />
  </svg>;
}

export function Popup({ title, icon, children, className = '', label = true, active = false }: {
  title: string; icon: keyof typeof symbols; children: ReactNode; className?: string; label?: boolean; active?: boolean;
}) {
  const ref = useRef<HTMLDetailsElement>(null);
  useEffect(() => {
    const outside = (event: Event) => {
      if (ref.current?.open && !ref.current.contains(event.target as Node)) ref.current.open = false;
    };
    document.addEventListener('pointerdown', outside);
    document.addEventListener('focusin', outside);
    return () => {
      document.removeEventListener('pointerdown', outside);
      document.removeEventListener('focusin', outside);
    };
  }, []);
  return <details ref={ref} className={'aw-popup ' + className} onKeyDown={event => {
    if (event.key === 'Escape' && ref.current?.open) {
      ref.current.open = false;
      ref.current.querySelector('summary')?.focus();
      event.stopPropagation();
    }
  }}>
    <summary aria-label={title} title={title} className={active ? 'is-active' : ''}>
      <Icon name={icon}/>{label && title}
    </summary>
    <div className="aw-flyout" onClick={event => {
      if (event.target instanceof Element && event.target.closest('button') && ref.current) ref.current.open = false;
    }}>{children}</div>
  </details>;
}

export function Sheet({ title, close, children }: { title: string; close(): void; children: ReactNode }) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => { ref.current?.showModal(); }, []);
  return <dialog ref={ref} className="aw-sheet" aria-label={title} onCancel={event=>{event.preventDefault();close();}}>
    <header><h3>{title}</h3><button onClick={close}>关闭</button></header>
    {children}
  </dialog>;
}
