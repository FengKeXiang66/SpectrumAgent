"""ER5: a dependency outage is not a new segmentation attempt."""
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient

from backend.database import connect_database
from backend.identity import EngineIdentity
from spectrumagent.app import create_app
from spectrumagent.annotation import folders, schemes, references
from test_annotation_quick import scan, authorize
from spectrumagent.annotation.engines.sam import packed, unpacked
from spectrumagent.data import DataError
from test_annotation_auto import masks
from test_annotation_preparation import request, wait
from test_annotation_references import create, draw
from test_annotation_standards import (
    standards, auto, scene, workspace, library, install, call, freeze, files, act,
)


def receipt(service, ref):
    with connect_database(service.paths.database) as db:
        return unpacked(db.execute('SELECT payload FROM annotation_preparation WHERE ref=?',
                                   (ref,)).fetchone()[0])


def replace_receipt(service, job):
    with connect_database(service.paths.database) as db:
        db.execute('UPDATE annotation_preparation SET payload=? WHERE ref=?',
                   (packed(job), job['job_ref']))


class Pair:
    def __init__(self, standards, tmp_path, patch):
        s, app, identity, a, keys, pp, pe, path, manage, args = standards
        (tmp_path/'source'/'PP').mkdir()
        a,_ = create(s,tmp_path,'PP/target')
        self.a, self.keys, self.pp = a, keys, pp
        self.b, _ = create(s, tmp_path, 'PP/retry-target', .001)
        self.path = tmp_path/'source'/'ref1.dat'
        self.calls = []
        self.outage = None
        self.before = files(s)
        self.receipt = authorize(s, dict(scan(s,[a,self.b])['folder_scope'],mode=folders.SPECTRAL))
        scope = dict(selected=keys,targets=[a,self.b],remaining_only=True,edge_mode='purify')
        self.token = call(s, a, 'preview', **scope)['preview']
        call(s, a, 'freeze', preview=self.token, **scope)
        self.body = request(scope['targets'], reference_id=self.token)
        self.body.mode = folders.SPECTRAL
        self.body.folder_batch = self.receipt['batch_id']
        self.body.scheme = schemes.template(folders.SPECTRAL)
        self.body.scheme['steps'][2] = dict(id='sam_purify', version='1', params=dict(source='samples'))
        self.verify = references.verify
        self.patch = patch
        self.attach(app, identity)

    def attach(self, app, identity):
        self.app, self.identity = app, identity
        self.manager = app.state.annotation_preparation
        self.s = s = app.state.automatic_annotation
        s.sam.weight_hash = 'b'*64

        def verify(*args,**kwargs):
            if self.outage in ('library','map'):
                raise DataError('REFERENCE_INVALID','人工参考样本或映射已变更')
            return self.verify(*args,**kwargs)

        def segment(cube, *args):
            self.calls.append(cube)
            if cube == self.b and self.calls.count(cube) == 1:
                raise DataError('SIMULATED', 'first B search failed')
            return masks()

        self.patch.setattr(references,'verify',verify)
        self.patch.setattr(s, '_masks', segment)

    def run(self, parent=None):
        base = f'/api/v1/datasets/{self.a}/annotations/preparation/'
        with TestClient(self.app, headers={'Authorization': 'Bearer '+self.identity.token}) as api:
            response = (api.post(base+'retry', json={'job_ref': parent}) if parent else
                        api.post(base+'start', json=self.body.model_dump(mode='json')))
            assert response.is_success, response.text
            ref = response.json()['job_ref']
            result = wait(self.manager, self.a, ref)
            assert result == api.post(base+'read', json={'job_ref': ref}).json()
            assert all('ready_binding' not in row and 'attempt_ref' not in row for row in result['items'])
        assert files(self.s) == self.before
        return result

    def failed_retry(self, outage='library', review=False):
        first = self.run()
        assert [i['status'] for i in first['items']] == ['ready', 'failed']
        self.first = first['job_ref']
        if review:
            act(self.s, self.a, 'reject', 1)
        self.original = self.s._load(self.a)
        self.draft = self.s.sessions.drafts.get(self.a)
        self.outage = outage
        held = self.path.with_suffix('.held')
        if outage == 'file':
            self.path.rename(held)
        try:
            mid = self.run(self.first)
            assert mid['failed_count'] == 2
            assert mid['items'][0]['error']['code'] == 'READY_INVALIDATED'
            assert self.s.read(self.a)['reference_issue']
            assert self.s._load(self.a) == self.original and self.calls == [self.a, self.b]
            return mid['job_ref']
        finally:
            if outage == 'file':
                held.rename(self.path)
            self.outage = None

    def assert_restored(self, parent):
        result = self.run(parent)
        assert (result['ready_count'], result['failed_count']) == (2, 0), result
        assert result['items'][0]['action'] == 'retained'
        assert self.calls == [self.a, self.b, self.b]
        assert self.s._load(self.a) == self.original
        assert self.s.sessions.drafts.get(self.a) == self.draft
        initial = receipt(self.s, self.first)
        recovered = receipt(self.s, result['job_ref'])
        assert recovered['retry_of'] == parent and recovered['request'] == initial['request']
        for i, cube in enumerate((self.a, self.b)):
            job = self.s._load(cube)
            row = recovered['items'][i]
            assert job['job_ref'] == row['auto_job_ref']
            assert job['reference_attempt'] == [row['attempt_ref'], self.token]
            assert row['attempt_ref'] == (self.first if i == 0 else result['job_ref'])
            assert initial['items'][i]['source_hash'] == row['source_hash'] == job['baseline']
            assert row['candidate_count'] == len(job['candidates'])
            assert self.s.read(cube)['reference_id'] == self.token


@pytest.fixture
def pair(standards, tmp_path, monkeypatch):
    return Pair(standards, tmp_path, monkeypatch)


@pytest.mark.parametrize('outage,restart,review', [
    ('library', False, False), ('library', True, False),
    ('library', True, True), ('file', True, True), ('map', False, True),
])
def test_http_restores_only_original_success(pair, workspace, outage, restart, review):
    parent = pair.failed_retry(outage, review)
    if restart:
        identity = EngineIdentity()
        pair.attach(create_app(workspace, identity), identity)
    with pytest.raises(DataError):
        pair.manager.retry(pair.a, pair.first)
    pair.assert_restored(parent)
    if review:
        assert pair.original['candidates'][1]['status'] == 'rejected'
        pair.s.sessions.undo(pair.a)
        assert pair.s.read(pair.a)['candidates'][1]['status'] == 'pending'
    else:
        assert pair.draft is None
    assert files(pair.s) == pair.before


def test_skipped_retries_keep_split_and_undo(pair, workspace):
    parent = pair.failed_retry(review=True)
    act(pair.s, pair.a, 'split', 0, axis='x', position=50)
    pair.original = pair.s._load(pair.a)
    pair.draft = pair.s.sessions.drafts.get(pair.a)
    assert sum(bool(c.get('parent_ref')) for c in pair.original['candidates']) == 2
    manager = pair.manager
    for _ in range(2):
        # Pause the real worker after it checks A's source. Stop while A is
        # being revalidated and B has not yet consumed its failure receipt.
        entered, release = Event(), Event()
        original = manager._retained
        def pause(batch, row):
            entered.set()
            assert release.wait(20)
            return original(batch, row)
        with pair.patch.context() as patch:
            patch.setattr(manager, '_retained', pause)
            pair.outage = 'library'
            ref = manager.retry(pair.a, parent)['job_ref']
            try:
                assert entered.wait(20)
                manager.cancel(pair.a, ref)
            finally:
                release.set()
            stopped = wait(manager, pair.a, ref)
            assert stopped['status'] == 'canceled'
            assert [r['status'] for r in stopped['items']] == ['failed', 'not_attempted']
            assert all(r['attempt_ref'] == pair.first for r in receipt(pair.s, ref)['items'])
            assert pair.s._load(pair.a) == pair.original
            parent = ref
    identity = EngineIdentity()
    pair.attach(create_app(workspace, identity), identity)
    pair.outage = None
    pair.assert_restored(parent)
    pair.s.sessions.undo(pair.a)
    assert len(pair.s.read(pair.a)['candidates']) == 2
    assert pair.s.read(pair.a)['candidates'][1]['status'] == 'rejected'


def test_valid_legacy_chain_can_recover(pair):
    parent = pair.failed_retry(review=True)
    for ref in (pair.first, parent):
        old = receipt(pair.s, ref)
        old['items'][0].pop('ready_binding')
        replace_receipt(pair.s, old)
    pair.assert_restored(parent)


@pytest.mark.parametrize('field', ['attempt_ref', 'auto_job_ref', 'source_hash', 'ready_binding',
                                   'retry_of', 'request', 'wrong_project', 'cross_cube', 'missing_round'])
def test_reject_inconsistent_success_chain(pair, field):
    parent = pair.failed_retry()
    batch = receipt(pair.s, parent)
    if field == 'retry_of':
        batch['retry_of'] = parent
    elif field == 'missing_round':
        batch['request']['sam']['reference_id'] = None
    elif field == 'request':
        batch['request']['sam']['min_pixels'] += 1
    elif field == 'wrong_project':
        batch['project_id'] = 'other-project'
    elif field == 'cross_cube':
        batch['items'].reverse()
    else:
        batch['items'][0][field] = parent if field == 'attempt_ref' else '0'*64
    replace_receipt(pair.s, batch)
    with pytest.raises(DataError, match='重新核对'):
        pair.manager.retry(pair.a, parent)
    assert pair.s._load(pair.a) == pair.original and pair.calls == [pair.a, pair.b]
    assert files(pair.s) == pair.before


@pytest.mark.parametrize('change', ['same_id_new_round', 'new_job', 'edit_failed', 'source',
                                    'config', 'revoke', 'map'])
def test_never_adopt_a_replacement_as_original(pair, change):
    parent = pair.failed_retry(review=True)
    s, a, b = pair.s, pair.a, pair.b
    if change in ('same_id_new_round', 'new_job'):
        opts = dict(resegment=True)
        if change == 'same_id_new_round':
            from copy import deepcopy
            from uuid import uuid4
            replacement = deepcopy(s._load(a))
            replacement['request']['reference_id']=str(uuid4())
            s._store(replacement)
            assert s.read(a)['reference_issue']
        else:
            start = request([a], **opts).sam
            start.revision = s.read(a)['current_revision']
            ref = s.start(a, start, enqueue=False)['job_ref']
            s._run(a, ref)
            assert s.read(a)['status'] == 'ready' and not s.read(a).get('error')
            assert (ref == pair.original['job_ref']) == (change == 'same_id_new_round')
    elif change == 'edit_failed':
        draw(s, b, pair.pp, 3)
    elif change == 'source':
        hdr = Path(s.registry.readable(a)[0].header_path)
        hdr.write_bytes(hdr.read_bytes()+b'\n')
    elif change == 'config':
        job = s._load(a)
        job['request']['points_per_side'] = 16
        s._store(job)
    elif change == 'revoke':
        sample = next(r for r in call(s, a)['rows'] if r['key'] == pair.keys[0])
        usage = {k: sample[k] for k in ('key', 'revision', 'object_id', 'batch')}
        call(s, a, 'configure', changes=[dict(usage, purpose='exclude', allowed=False)])
    else:
        pair.outage = 'map'
    target = b if change == 'edit_failed' else a
    original = s._load(target)
    draft = s.sessions.drafts.get(target)
    count = pair.calls.count(target)
    if change == 'revoke':
        # Revoking a sample invalidates the whole frozen scope before enqueue.
        with TestClient(pair.app, headers={'Authorization':'Bearer '+pair.identity.token}) as api:
            response=api.post(f'/api/v1/datasets/{a}/annotations/preparation/retry', json={'job_ref':parent})
            assert response.status_code==400 and response.json()['error']=='REFERENCE_INVALID'
        assert pair.manager.read(a)['job_ref']==parent and s.read(a)['reference_issue']
        assert pair.calls==[a,b]
    else:
        result = pair.run(parent)
        assert result['items'][int(target == b)]['status'] == 'failed', result
        if change == 'map':
            assert result['failed_count'] == 2 and s.read(a)['reference_issue']
    assert s._load(target) == original and s.sessions.drafts.get(target) == draft
    assert pair.calls.count(target) == count and files(s) == pair.before
