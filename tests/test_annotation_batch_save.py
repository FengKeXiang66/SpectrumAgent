"""Batch preview reuses only unchanged inputs and complex masks survive export."""
from collections import Counter
import json
from pathlib import Path

import numpy as np

from spectrumagent.annotation import projection
from spectrumagent.preprocess import run
from test_annotation_prefill import auto, scene, workspace, library, summary, submit
from test_annotation_references import create, call
from test_annotation_quick import authorize, scan
from test_annotation_preparation import request, wait
from spectrumagent.annotation import folders, schemes


def test_preview_reference_hashes_are_local_and_submit_rechecks(library, tmp_path, monkeypatch):
    service, app, _, _, keys, _, _ = library
    (tmp_path/'source'/'PP').mkdir()
    ids = [create(service, tmp_path, 'PP/'+name, .0001*i)[0] for i,name in enumerate(('first','second'))]
    receipt = authorize(service, dict(scan(service,ids)['folder_scope'], mode=folders.SPECTRAL))
    scope = dict(remaining_only=True, edge_mode='purify', selected=keys, targets=ids)
    token = call(service,ids[0],'preview',**scope)['preview']
    call(service,ids[0],'freeze',preview=token,**scope)
    req = request(ids,reference_id=token)
    req.mode, req.folder_batch = folders.SPECTRAL, receipt['batch_id']
    req.scheme = schemes.template(folders.SPECTRAL)
    req.scheme['steps'][2] = dict(id='sam_purify', version='1', params=dict(source='samples'))
    prep = app.state.annotation_preparation
    job = wait(prep,ids[0],prep.start(ids[0],req)['job_ref'])
    assert job['ready_count']==2, job
    original = run.file_sha256
    calls = Counter()
    def counted(path):
        calls[Path(path).name] += 1
        return original(path)
    monkeypatch.delenv('SPECTRUMAGENT_SOURCE_HASH_POLICY', raising=False)
    monkeypatch.setattr(run, 'file_sha256', counted)
    plan = summary(service, ids)
    assert plan['operation'], plan
    assert calls['ref1.dat'] == calls['ref2.dat'] == 1
    plan = summary(service, ids)
    assert calls['ref1.dat'] == calls['ref2.dat'] == 2
    # Even if a file's timestamp is restored, preview hashes cannot authorize a save.
    import os
    path = tmp_path / 'source' / 'ref1.dat'
    stat = path.stat()
    raw = path.read_bytes()
    path.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert all('error' in item for item in submit(service, ids, plan))
    assert calls['ref1.dat'] > 2


def test_disconnected_hole_slots_export_exact_grouped_parts():
    mask = np.array([[int(c) for c in row] for row in (
        '1111011', '1111111', '1101101', '1101111', '0111110', '1101111', '0111010'
    )], dtype=bool)
    assert not projection._open_holes(mask)[-1]
    expected = np.pad(mask, ((3, 2), (5, 1)))
    labels = np.where(expected, 0, -1)
    text, meta = projection.project(labels, {0:'L001'}, rule_version=1)
    assert (text, meta) == projection.project(labels, {0:'L001'}, rule_version=1)
    parts = json.loads(text)['shapes']
    assert len(parts) > 1 and len({p['group_id'] for p in parts}) == 1
    assert parts[0]['group_id'] is not None and meta['bridge_pixels'] == 0
    restored = np.zeros_like(labels)
    for part in parts:
        assert part['label'] == 'L001'
        restored += projection._rasterize(part['points'], labels.shape)
    np.testing.assert_array_equal(restored, expected)
