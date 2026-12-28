"""Bind one confirmed directory or mapping label to a frozen image and preprocessing inputs."""
from spectrumagent.data import DataError
from . import folders, schemes
from .mapping_store import expectation

VERSION = 'image-class-v1'
EXPECTED = 'expected'
STALE = '预期映射、来源或核对条件已变化，请重新准备'

def mapping(db, cube, checked=None, *, saved_job=None):
    row = expectation(db, cube, checked, saved_job=saved_job)
    if not row:
        return None
    status = row['status']
    if status == 'stale' or status == 'excluded' or row['handling'] == 'skip':
        return dict(status='stale' if status == 'stale' else 'skip')
    config = row['mapping']
    known = status == 'mapped' and row['handling'] == 'expect'
    return dict(batch_id=row['batch_id'], status=status, manual=row['manual'],
                label_id=row['label_id'] if known else None, name=row['name'] if known else '',
                code=row.get('label_code') if known else None, directory=row['directory'],
                source_stamp=row['source_stamp'], mapping_version=folders.digest(config),
                reason='')

def available(info):
    return info and info['status'] not in ('skip', 'stale')


def _expectation(db, cube, checked=None):
    # No mapping grants no directory permission. A later mapping invalidates
    # this explicit absence in the same way as a changed expectation.
    return mapping(db, cube, checked) or dict(status='unmapped', name='', label_id=None,
        batch_id=None, directory='', reason='')


def scope(db, ids, mode, batch, library, purify):
    from spectrumagent import projects
    mapped = mode == EXPECTED
    folders.spectral_scope(db, projects.current(db), batch, ids, library,
                           purify=purify, mapped=mapped)
    inputs, checked = {}, {}
    for cube in ids:
        item = _expectation(db, cube, checked) if mapped else None
        if mapped and not available(item):
            raise DataError('FOLDER_STALE', STALE)
        if mapped and not item['label_id']:
            raise DataError('IMAGE_CLASS_REQUIRED', '每张图片都需要一个有效类别，请先补充指定或跳过')
        inputs[cube] = dict(version=VERSION, mode=mode,
                            revisions=schemes.revisions(db, cube), mapping=item)
    return inputs


def bind(db, cube, batch, source, context):
    if (context['version'] != VERSION
            or schemes.revisions(db, cube) != context['revisions']):
        raise DataError('FOLDER_STALE', STALE)
    if context['mode'] == EXPECTED:
        current = _expectation(db, cube)
        if not available(current) or current != context['mapping']:
            raise DataError('FOLDER_STALE', STALE)
        info = dict(current, source_hash=source)
    else:
        info = folders.spectral_hint(db, cube, batch, source)
    return dict(info, binding_version=VERSION, revisions=context['revisions'], mode=context['mode'])


def live(db, cube, job, expected, checked=None, *, current=None):
    if (expected['binding_version'] != VERSION
            or job['baseline'] != expected['source_hash']
            or expected['revisions'] != schemes.revisions(db, cube)
            or expected['mode'] != job.get('mode')):
        return dict(expected, reason=STALE)
    if expected['mode'] == EXPECTED:
        current = dict(current) if current else _expectation(db, cube, checked)
        if current.get('status') == 'stale' and job.get('saved_revision') is not None:
            current = mapping(db, cube, checked, saved_job=job)
        if not available(current):
            return dict(expected, reason=STALE)
        current['source_hash'] = job['baseline']
    else:
        current = folders._hint(db, cube, job['baseline'], folders.SPECTRAL)
    base = {k:v for k,v in expected.items() if k not in ('binding_version','revisions','mode')}
    return expected if current == base else dict(expected, reason=STALE)
