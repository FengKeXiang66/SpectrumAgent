// Only dashboard snapshots are disposable. Task execution and its event stream
// continue even when the window is hidden.
export function pollDashboard<T>(interval: number, request: () => Promise<T>,
    update: (data:T) => void, failed: (error:unknown) => void) {
  let stopped = false, busy = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let previous: string | undefined;
  const read = async () => {
    clearTimeout(timer);
    if (stopped || busy || document.hidden) return;
    busy = true;
    try {
      const data = await request();
      if (stopped) return;
      const signature = JSON.stringify(data);
      if (signature !== previous) update(data);
      previous = signature;
    } catch (error) {
      previous = undefined;
      if (!stopped) failed(error);
    } finally {
      busy = false;
      if (!stopped && !document.hidden) timer = setTimeout(read, interval);
    }
  };
  document.addEventListener('visibilitychange', read);
  void read();
  return () => {
    stopped = true;
    clearTimeout(timer);
    document.removeEventListener('visibilitychange', read);
  };
}
