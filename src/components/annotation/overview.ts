import { invoke } from '@tauri-apps/api/core';
import { createPreviewQueue } from '../datasets/thumbnails.ts';
import type { DatasetTransport, Preview } from '../datasets/types.ts';
import { preparationRunning, type PreparationJob } from './preparation-api.ts';

export const statuses = {
  new: '未开始', processing: '处理中', pending: '待核对', checked: '已核查待保存',
  saved: '已保存', empty: '未检出', failed: '失败', canceled:'已取消', skipped:'已跳过', stale:'来源失效',
  no_target:'已核查无目标', whole:'已处理待整图核查', legacy:'旧版任务待核查', read_only:'历史只读', draft:'人工草稿',
};
export type Status = keyof typeof statuses;
export type ReviewQueue = {
  ids:string[]; scope:string[]; loading:boolean; filtered?:boolean;
  receive?(job:PreparationJob):void;
};
export const riskNames = {segmentation:'轮廓需核查'};
export type Summary = {
  training_issue?:string|null;
  available:boolean; availability_reason:string|null; has_saved_version:boolean;
  directory:string; directory_ref:string;
  risk?:keyof typeof riskNames|null; needs_review:boolean; priority:number; deferred:boolean; reason?:string;
  cube_id: string; revision: number; job_ref: string | null; stamp: string;
  status: Status; pending: number; dirty: boolean; overlay: boolean; error?: string; spectral?:boolean;
  folder: { id: string; name: string; color: string } | null; mixed: boolean;
};
type Overlay = Pick<Summary, 'revision' | 'stamp' | 'pending'> & {
  issue?:string|null;
  png_base64: string; legend: {name: string; color: string; count: number}[];
};

export async function readSummaries(ids: string[], forTraining=false) {
  const {items} = await invoke<{items: Summary[]}>('annotations_forward', {
    request: { op: 'preparation_overview', id: ids[0], body: { cube_ids: ids, ...(forTraining?{for_training:true}:{}) } },
  });
  return items;
}

export function preparationChanges(previous: PreparationJob | null, next: PreparationJob) {
  const before = new Map(previous?.items.map(item => [item.cube_id, item]));
  const changed = new Set<string>();
  for (const item of next.items) {
    const old = before.get(item.cube_id);
    if (previous?.job_ref !== next.job_ref || old?.status !== item.status || old?.auto_job_ref !== item.auto_job_ref
        || old?.error?.detail !== item.error?.detail || old?.candidate_count !== item.candidate_count
        || (preparationRunning(previous) && !preparationRunning(next) && item.status === 'processing')) {
      changed.add(item.cube_id);
    }
    before.delete(item.cube_id);
  }
  for (const id of before.keys()) changed.add(id);
  return changed;
}

// One pool for both image layers. Cache only completed responses, scoped to
// the current project. Offscreen cards release decoded images and subscriptions.
export function createCardLoader(datasets: DatasetTransport, enqueue = createPreviewQueue()) {
  const listeners = new WeakMap<Element, (visible: boolean) => void>();
  let observer: IntersectionObserver | undefined;
  function cached<T>(limit: number) {
    const cache = new Map<string, T>();
    type Listener = { receive(value:T):void; fail(error:unknown):void };
    const pending = new Map<string, { listeners:Set<Listener>; cancel():void }>();
    return (key: string, request: () => Promise<T>, receive: (value:T)=>void, fail:(e:unknown)=>void) => {
      const hit = cache.get(key);
      if (hit !== undefined) {
        cache.delete(key);
        cache.set(key, hit);
        receive(hit);
        return () => {};
      }
      let job = pending.get(key);
      if (!job) {
        const listeners = new Set<Listener>();
        let started = false;
        const cancel = enqueue(() => {
          started = true;
          return request();
        }, value => {
          pending.delete(key);
          cache.set(key, value);
          if (cache.size > limit) cache.delete(cache.keys().next().value!);
          for (const listener of listeners) listener.receive(value);
        }, error => {
          pending.delete(key);
          for (const listener of listeners) listener.fail(error);
        });
        job = { listeners, cancel: () => {
          // Once sent, the IPC request can still serve a returning card.
          if (!started) {
            pending.delete(key);
            cancel();
          }
        } };
        pending.set(key, job);
      }
      const entry = job;
      const listener = { receive, fail };
      entry.listeners.add(listener);
      return () => {
        entry.listeners.delete(listener);
        if (!entry.listeners.size && pending.get(key) === entry) entry.cancel();
      };
    };
  }
  const base = cached<Preview>(48);
  const overlay = cached<Overlay>(96);
  return {
    observe(element: Element, update: (visible:boolean)=>void) {
      observer ??= new IntersectionObserver(entries => {
        for (const entry of entries) listeners.get(entry.target)?.(entry.isIntersecting);
      });
      listeners.set(element, update);
      observer.observe(element);
      return () => {
        listeners.delete(element);
        observer?.unobserve(element);
      };
    },
    base(id: string, path: string, receive:(value:Preview)=>void, fail:(e:unknown)=>void, bandCount?: number) {
      const selection = bandCount !== undefined && bandCount < 3 ? { band: 0 } : { bands: 'auto' };
      return base(JSON.stringify([id, path, bandCount]), () =>
        datasets.preview(id, { ...selection, stretch:'auto', size:'preview' }), receive, fail);
    },
    overlay(row: Summary, receive:(value:Overlay)=>void, fail:(e:unknown)=>void) {
      const key = JSON.stringify([row.cube_id, row.revision, row.job_ref, row.stamp]);
      return overlay(key, async () => {
        const value = await invoke<Overlay>('annotations_forward', {
          request: { op: 'preparation_thumbnail', id: row.cube_id },
        });
        if (value.stamp !== row.stamp || value.revision !== row.revision) throw new Error('结果已更新，请刷新总览');
        return value;
      }, receive, fail);
    },
  };
}
export type CardLoader = ReturnType<typeof createCardLoader>;
export type CardOverlay = Overlay;
