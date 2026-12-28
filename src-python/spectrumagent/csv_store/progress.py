"""Transient local progress. Nothing here authorizes work or changes a receipt."""
from contextlib import contextmanager
from contextvars import ContextVar


_current = ContextVar('table_progress', default=None)


@contextmanager
def tracking(active, key, label, *, input_label):
    # The confirmation request and worker each have their own execution context.
    # Replace whole snapshots so polling never waits for the sampling lock.
    token = _current.set((active, key, input_label))
    try:
        stage('verify', label)
        yield
    finally:
        _current.reset(token)
        active.pop(key, None)


def stage(name, label):
    context = _current.get()
    if context:
        active, key, _ = context
        active[key] = dict(stage=name, label=label)


def inputs(items, unit):
    context = _current.get()
    if not context:
        return items
    active, key, label = context
    # Revalidating the same locked files must not restart the progress bar.
    if label is None:
        return items
    _current.set((active, key, None))

    def verify():
        yield from counted(items, label, unit)
        stage('verify', '核对标注范围与采样参数')
    return verify()


def counted(items, label, unit):
    context = _current.get()
    if not context:
        return items
    active, key, _ = context
    total = len(items)
    info = dict(stage=active[key]['stage'], label=label, total=total, unit=unit)
    active[key] = dict(info, completed=0)
    # Large pixel selections do not need a UI update for every pixel.
    stride = max(1, total // 500)

    def iterate():
        for i, item in enumerate(items, 1):
            yield item
            if i % stride == 0 or i == total:
                active[key] = dict(info, completed=i)
    return iterate()
