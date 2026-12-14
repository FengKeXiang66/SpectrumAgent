import type { DatasetTransport, Preview } from './types.ts';

const MAX_CONCURRENT_PREVIEWS = 3;

export function createThumbnailQueue(api: Pick<DatasetTransport, 'preview'>) {
  const pending = new Set<() => void>();
  let active = 0;

  function startNext() {
    if (active >= MAX_CONCURRENT_PREVIEWS) return;
    const job = pending.values().next().value;
    if (!job) return;
    pending.delete(job);
    job();
  }

  return (id: string, resolve: (preview: Preview) => void, reject: (error: unknown) => void) => {
    let cancelled = false;
    const load = () => {
      active++;
      void Promise.resolve().then(() => {
        if (!cancelled) return api.preview(id, 0);
      }).then(preview => {
        if (!cancelled && preview) resolve(preview);
      }, error => {
        if (!cancelled) reject(error);
      }).finally(() => {
        active--;
        startNext();
      });
    };
    pending.add(load);
    startNext();
    return () => {
      cancelled = true;
      pending.delete(load);
    };
  };
}
