"""P2-F first acceptance repairs. Only synthetic projects and isolated receipts."""
import pytest
import numpy as np

from backend.identity import EngineIdentity
from spectrumagent.app import create_app
from spectrumagent.annotation.labels import LabelStore, SimpleLabelRequest
from spectrumagent.annotation.engines.sam import packed
from spectrumagent.data import DataError
from test_annotation_evaluation import (
    auto, scene, workspace, library, standards, install, call, submit, ticket, act,
    prepare, draw, create, lib, call_project, snapshot, evaluation, scope_for,
    run_scope, publish, finish, masks,
)
from test_annotation_references import freeze


def configure(s, cube, rows):
    return call(s, cube, 'configure', changes=[
        dict(key=r['key'], revision=r['revision'], purpose='reference', allowed=True,
             object_id=r['object_id'], batch=r['batch']) for r in rows])


@pytest.mark.parametrize('grouping', ['object', 'batch'])
def test_casefold_calibration_and_empty_groups(grouping):
    rows = [dict(object_id=f'Straße-{i%2}', batch='lot', binary=str(i),
                 label_id=i%2, curve=[1-i%2, i%2]) for i in range(4)]
    for i, r in enumerate(rows[2:]):
        r['object_id'] = f'  STRASSE-{i} ' if grouping == 'object' else f'other-{i}'
        r['batch'] = ' LOT '
    assert lib.calibrate(rows, grouping)['comparisons'] == 0
    assert lib.group_counts(rows) == dict(object_id=2 if grouping == 'object' else 4, batch=1)
    for i, r in enumerate(rows[2:]):
        r.update(batch='other', object_id='other-'+str(i))
    assert lib.calibrate(rows, grouping)['comparisons'] == 4
    rows[0]['object_id' if grouping == 'object' else 'batch'] = '   '
    assert lib.calibrate(rows, grouping)['reason']


@pytest.mark.parametrize('field', ['object_id', 'batch'])
def test_preview_and_old_token_recheck(standards, field, workspace, monkeypatch):
    s, app, _, t, keys, pp, pe, path, manage, args = standards
    publish(s, t, pp, pe)
    version = install(manage, args)
    send = evaluation(s, t)
    grouping = 'batch' if field == 'batch' else 'object'
    scope = scope_for(send, t, selected=keys, grouping=grouping)
    target = scope['targets'][0]
    target['batches'] = {k:'Target' for k in target['instances']}
    preview = send('preview', scope=scope)
    assert preview['basis']['methods']['project']['groups'] == dict(object_id=4, batch=4)
    assert preview['basis']['groups'] == dict(object_id=2, batch=1)
    rows = [r for r in call(s, t)['rows'] if r['key'] in keys]
    for i, r in enumerate(rows):
        name = 'lot' if field == 'batch' else 'cup-' + r['name']
        r[field] = name if i < 2 else '  '+name.upper()+'  '
    configure(s, t, rows)
    before = snapshot(s)
    new = create_app(workspace, EngineIdentity()).state.automatic_annotation
    # Restart constructs a new service. Reapply the same synthetic model and
    # two masks as the auto fixture so only the grouping changes across boots.
    monkeypatch.setattr(new.sam, 'weight_hash', s.sam.weight_hash)
    monkeypatch.setattr(new, '_masks', lambda *args: masks())
    send = evaluation(new, t)
    with pytest.raises(DataError):
        send('start', scope=scope, token=preview['token'])
    for external in (None, version):
        with pytest.raises(DataError, match='独立'):
            send('preview', scope=dict(scope, standard_id=external))
    plan = call(new, t, 'preview', targets=[t], selected=keys, grouping=grouping, standard_id=version)
    assert plan['params']['comparisons'] == 0 and plan['external']['reason']
    assert all(not x['passed'] for x in plan['external']['checks'])
    if field == 'object_id':
        assert [c['objects'] for c in plan['external']['counts']] == [1, 1]
    assert run_scope(send, dict(scope, selected=[]))['summary']['geometry']['matched'] == 2
    assert snapshot(new) == before


def test_cross_batch_repeated_reference_and_conflicting_labels(library):
    s, app, _, t, keys, pp, pe = library
    rows = call(s, t)['rows']
    same = next(r for r in rows[1:] if r['label_id']==rows[0]['label_id'])
    same['object_id'] = rows[0]['object_id'].upper()
    configure(s, t, [same])
    with pytest.raises(DataError, match='跨多个批次'):
        call(s, t, 'preview', selected=keys, targets=[t], grouping='batch')
    other = next(r for r in rows if r['label_id']!=rows[0]['label_id'])
    other['object_id'] = rows[0]['object_id'].upper()
    configure(s, t, [other])
    with pytest.raises(DataError, match='类别不一致'):
        call(s, t, 'preview', selected=keys, targets=[t])


@pytest.mark.parametrize('field', ['object_id', 'batch'])
def test_historical_identity_and_legacy_frozen_round(library, field):
    s, app, _, t, keys, pp, pe = library
    grouping = 'batch' if field == 'batch' else 'object'
    token = freeze(s, t, keys, grouping=grouping)
    with lib.connect_database(s.paths.database) as db:
        data = lib.load(db, token)
        data['params']['algorithm'] = lib.LEGACY_ALGORITHM
        def add_legacy():
            key = lib.digest(data)
            db.execute('INSERT INTO annotation_reference_round VALUES (?,?,?,?)',
                       (key, data['project'], packed(data), lib.now()))
            return key
        good = add_legacy()
        assert lib.verify(s, db, t, good)['examples'] == data['examples']
        data['examples'][2][field] = data['examples'][0][field].upper()
        bad = add_legacy()
        with pytest.raises(DataError, match='旧参考'):
            lib.load(db, bad)
        assert lib.load(db, token)['params']['algorithm'] == lib.ALGORITHM
    r = call(s, t)['rows'][0]
    old = dict(r, cube_id='old', binary='original', purpose='test')
    candidate = dict(r, binary='other')
    old[field] = ' '+r[field].upper()+' '
    old['batch' if field == 'object_id' else 'object_id'] = 'unrelated'
    assert lib.reserved({'old':old}, candidate, grouping)
    assert lib.overlaps_target({'old':old}, 'old', [candidate], grouping)
    other = dict(candidate)
    candidate[field] = ''
    assert lib.reserved({'old':old, 'linked':other}, candidate, grouping)


def negative(app, s, cube):
    prepare(app, cube)
    act(s, cube, 'reject', 0)
    act(s, cube, 'non_target', 1)
    act(s, cube, 'no_target')


@pytest.mark.parametrize('mixed', [False, True])
def test_unregistered_negative_diagnosis_only(library, mixed, tmp_path, workspace):
    s, app, _, t, keys, pp, pe = library
    negative(app, s, t)
    send = evaluation(s, t)
    scope = scope_for(send, t)
    if mixed:
        b, _ = create(s, tmp_path, 'positive', .01)
        publish(s, b, pp, pe)
        positive = scope_for(send, b)['targets'][0]
        positive['batches'] = {k:'out' for k in positive['instances']}
        scope['targets'].insert(0, positive)
    before = snapshot(s)
    run = run_scope(send, scope)
    assert run['summary']['geometry']['background'] == 2 and not run['limitations']
    new = create_app(workspace, EngineIdentity()).state.automatic_annotation
    send = evaluation(new, t)
    assert send('read', run=run['run'])['summary'] == run['summary']
    for change, reason in [({'grouping':'batch'}, '批次'), ({'purpose':'test'}, '独立测试用途')]:
        for action in ('preview', 'start'):
            with pytest.raises(DataError, match=reason) as error:
                send(action, scope=dict(scope, **change), token='0'*64)
            assert 'target' in error.value.as_dict()['detail']
    assert snapshot(new) == before


@pytest.mark.parametrize('variant', ['unauthorized', 'authorized', 'same_label', 'explicit', 'reject', 'local'])
def test_score_only_effective_keys(standards, tmp_path, workspace, monkeypatch, variant):
    s, app, _, t, keys, pp, pe, path, manage, args = standards
    ps = LabelStore(s.paths.database).add(SimpleLabelRequest(
        project_id=call_project(s, t), name='PS', color_hex='#770000'))['id']
    # One representative object of each class, plus an unselected region.
    x, _ = create(s, tmp_path, 'more-pp', .003)
    y, _ = create(s, tmp_path, 'more-pe', .007)
    draw(s, x, pp, 3)
    draw(s, y, pe, 11)
    mask = np.zeros((12, 18), bool)
    mask[9:, :4] = True
    s.sessions.edit(x, mask, action='confirm', label_id=pp)
    for cube in (x, y):
        assert submit(s, cube, ticket(s, cube))['results'][0]['saved']
    extras = [r for r in call(s, t)['rows'] if r['cube_id'] in (x, y)]
    source = sorted(extras, key=lambda r: (-r['pixels'], r['name']))
    for i, r in enumerate(source):
        r.update(object_id='extra'+str(i), batch='third')
    configure(s, t, source if variant == 'authorized' else source[:2])
    selected = keys + [r['key'] for r in source[:2]]
    if variant == 'reject':
        t, _ = create(s, tmp_path, 'far', .19)
    publish(s, t, pp if variant == 'explicit' else ps, pe)
    version = None if variant == 'local' else install(manage, args)
    send = evaluation(s, t)
    scope = scope_for(send, t, selected=selected, standard_id=version)
    if variant == 'explicit':
        target = scope['targets'][0]
        target['unknown'] = target['instances'][:1]
    before = snapshot(s)
    calls = []
    original = lib.match
    def trace(data, *args):
        calls.append({r['key'] for r in data['examples']})
        return original(data, *args)
    monkeypatch.setattr(lib, 'match', trace)
    report = run_scope(send, scope)
    method = report['basis']['methods']['project']
    assert calls.count(set(selected)) == 2
    assert {r['key'] for r in method['examples']} == set(selected)
    assert len(method['examples']) == 6 and method['groups'] == dict(object_id=6, batch=5)
    assert set(method['labels']) == {pp, pe}
    issue = 'unknown_reject' if variant == 'reject' else 'unknown_accept'
    for key, result in report['summary']['methods'].items():
        assert {r['label'] for r in result['classes']} == {pp, pe}
        unknown = 1 if variant=='explicit' else 2
        assert sum(r['actual'] for r in result['classes']) == 2-unknown
        assert result['counts']['known']==2-unknown
        assert result['counts']['unknown']==result['counts'][issue]==unknown
        assert result['counts'].get('wrong',0)==int(variant=='explicit')
        first = report['detail']['methods'][key]['matches'][0]
        assert first['truth'] is None and first['issues'] == [issue]
        assert first['guess'] == (None if variant == 'reject' else pp)
        assert issue in report['images'][0]['issues']
    new = create_app(workspace, EngineIdentity()).state.automatic_annotation
    send = evaluation(new, t)
    restored = send('read', run=report['run'])
    assert restored['basis'] == report['basis'] and not restored['limitations']
    assert restored['summary'] == report['summary']
    assert send('locate', run=report['run'])['cube'] == t
    assert snapshot(new) == before


def test_prior_report_warning_without_rewriting_evidence(library, workspace):
    s, app, _, t, keys, pp, pe = library
    negative(app, s, t)
    send = evaluation(s, t)
    report = run_scope(send, scope_for(send, t, selected=keys))
    run = report['run']
    with lib.connect_database(s.paths.database) as db:
        basis = report['basis']
        del basis['rules']['scope_version']
        basis['scope'].update(purpose='test', grouping='batch')
        basis['methods']['project']['examples'].append(dict(key='not-selected'))
        old = packed(basis)
        db.execute('UPDATE annotation_evaluation SET basis=? WHERE id=?', (old, run))
        image = db.execute('SELECT result FROM annotation_evaluation_image WHERE run=?', (run,)).fetchone()
    before = snapshot(s)
    new = create_app(workspace, EngineIdentity()).state.automatic_annotation
    restored = evaluation(new, t)('read', run=run)
    assert restored['basis'] == basis and restored['summary'] == report['summary']
    assert len(restored['limitations']) == 2
    assert '参考清单' in restored['limitations'][0] and '无目标图' in restored['limitations'][1]
    with lib.connect_database(s.paths.database) as db:
        assert db.execute('SELECT basis FROM annotation_evaluation WHERE id=?', (run,)).fetchone() == (old,)
        assert db.execute('SELECT result FROM annotation_evaluation_image WHERE run=?', (run,)).fetchone() == image
    assert snapshot(new) == before


def test_runtime_change_cannot_produce_scores(library, monkeypatch):
    s, app, _, t, keys, pp, pe = library
    publish(s, t, pp, pe)
    send = evaluation(s, t)
    scope = scope_for(send, t, selected=keys)
    token = send('preview', scope=scope)['token']
    rows = [r for r in call(s, t)['rows'] if r['key'] in keys]
    rows[2]['object_id'] = rows[0]['object_id'].upper()
    before = snapshot(s)
    def change_during_segmentation(*_):
        configure(s, t, [rows[2]])
        return masks()
    monkeypatch.setattr(s, '_masks', change_during_segmentation)
    report = finish(send, send('start', scope=scope, token=token)['run'])
    assert report['detail']['status'] == 'failed' and not report['summary']['methods']
    assert report['summary']['excluded_images'] == 1
    after = snapshot(s)
    assert after[:2] == before[:2]
    assert after[2].pop('annotation_reference_usage') != before[2].pop('annotation_reference_usage')
    assert after == before


def test_rejected_preview_and_completed_replay_preserve_undo(library, tmp_path):
    s, app, _, t, keys, pp, pe = library
    publish(s, t, pp, pe)
    work, _ = create(s, tmp_path, 'live', .008)
    manual, _ = create(s, tmp_path, 'brush', .009)
    draw(s, manual, pp, 3)
    assert prepare(app, work)['status'] == 'ready'
    act(s, work, 'reject', 0)
    before = snapshot(s)
    send = evaluation(s, t)
    with pytest.raises(DataError):
        send('preview', scope=scope_for(send, t, selected=keys+keys[:1]))
    assert run_scope(send, scope_for(send, t, selected=keys))['status'] == 'completed'
    assert snapshot(s) == before
    assert s.read(work)['candidates'][0]['status'] == 'rejected'
    s.sessions.undo(work)
    assert s.read(work)['candidates'][0]['status'] == 'pending'
    assert len(s.sessions.drafts.get(manual)['document']['regions']) == 1
    s.sessions.undo(manual)
    assert s.sessions.drafts.get(manual)['document']['regions'] == []
    assert snapshot(s)[:2] == before[:2]
