import { useCallback, useEffect, useRef, useState } from 'react';
import { preparation, preparationRunning, type PreparationJob } from './preparation-api.ts';
import { describeAnnotationError } from './types.ts';
import { preparationChanges, readSummaries, type Summary } from './overview.ts';
import type { CatalogRecord } from '../datasets/types.ts';

export function useAnnotationOverview(ids: string[], detail: string | undefined, paused: boolean,
    versions: Record<string, number>, refresh: number, records: CatalogRecord[]) {
  const [rows, setRows] = useState<Map<string, Summary>>(new Map());
  const [job, setJob] = useState<PreparationJob | null>(null);
  const [error, setError] = useState('');
  const [progressError, setProgressError] = useState('');
  const [loading, setLoading] = useState(false);
  const previous = useRef<PreparationJob | null>(null);
  const dirty = useRef(new Set<string>());
  const known = useRef(new Map<string, number>());
  const sources = useRef(new Map<string, string>());
  const spectral = useRef(new Set<string>());
  const generation = useRef(refresh);
  const [changes, setChanges] = useState(0);
  const receive = useCallback((next: PreparationJob) => {
    const last = previous.current;
    const changed = last ? preparationChanges(last, next) : new Set<string>();
    previous.current = next;
    // Per-image search frames belong to the progress dialog only.
    if (!last || changed.size || last.job_ref !== next.job_ref || last.status !== next.status ||
        last.processed_count !== next.processed_count || last.total !== next.total ||
        last.error?.detail !== next.error?.detail) setJob(next);
    setProgressError('');
    if (!changed.size) return;
    for (const id of changed) dirty.current.add(id);
    setChanges(n => n + 1);
  }, []);

  const anchor = ids[0];
  useEffect(() => {
    if (!anchor || paused) return;
    let stopped = false, timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const next = await preparation.read(anchor);
        if (stopped) return;
        receive(next);
        if (!preparationRunning(next)) return;
      } catch (e) {
        if (stopped) return;
        setProgressError(describeAnnotationError(e));
        if (!preparationRunning(previous.current)) return;
      }
      timer = setTimeout(poll, 850);
    };
    void poll();
    return () => { stopped = true; clearTimeout(timer); };
  }, [anchor, detail, paused, receive, refresh]);

  // One serial reader drains changed ids. Receipts may arrive faster than a
  // page can be read, so do not cancel the whole scan on each progress tick.
  const flush = useRef<() => void>(() => {});
  useEffect(() => {
    if (detail) dirty.current.add(detail);
    else for (const id of spectral.current) dirty.current.add(id);
    if (generation.current !== refresh) {
      known.current.clear();
      generation.current = refresh;
    }
    const scope = new Set(ids);
    const nextSources = new Map<string,string>();
    for (const record of records) {
      const key = JSON.stringify([record.source_path,record.available,record.availability_reason]);
      nextSources.set(record.id,key);
      if (sources.current.get(record.id)!==key) dirty.current.add(record.id);
    }
    sources.current = nextSources;
    for (const id of ids) {
      if (known.current.get(id) !== (versions[id] ?? 0)) dirty.current.add(id);
    }
    let stopped = false, running = false;
    let inFlight: string[] = [];
    const read = async () => {
      if (running || stopped) return;
      running = true;
      setError('');
      try {
        while (!stopped && dirty.current.size) {
          const page: string[] = [];
          for (const id of dirty.current) {
            dirty.current.delete(id);
            if (scope.has(id)) page.push(id);
            if (page.length === 200) break;
          }
          if (!page.length) continue;
          inFlight = page;
          setLoading(true);
          let items: Summary[];
          try { items = await readSummaries(page); }
          catch (e) {
            for (const id of page) dirty.current.add(id);
            throw e;
          }
          if (stopped) return;
          inFlight = [];
          for (const id of page) known.current.set(id, versions[id] ?? 0);
          for (const row of items) {
            if (row.spectral) spectral.current.add(row.cube_id);
            else spectral.current.delete(row.cube_id);
          }
          setRows(old => {
            let next = old;
            for (const row of items) {
              const last = old.get(row.cube_id);
              if (last && JSON.stringify(last) === JSON.stringify(row)) continue;
              if (next === old) next = new Map(old);
              next.set(row.cube_id, row);
            }
            return next;
          });
        }
      } catch (e) {
        if (!stopped) setError(describeAnnotationError(e));
      } finally {
        running = false;
        if (!stopped) setLoading(false);
      }
    };
    flush.current = () => { void read(); };
    void read();
    return () => {
      stopped = true;
      flush.current = () => {};
      // The in-flight page may already have been removed from dirty.
      for (const id of inFlight) dirty.current.add(id);
    };
  }, [ids, detail, versions, refresh, records]);
  useEffect(() => { flush.current(); }, [changes]);
  return { rows, job, receive, loading, error: error || progressError };
}
