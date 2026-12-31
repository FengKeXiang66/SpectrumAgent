"""Synthetic ENVI drafts. Exercise the local routes without submitting any task."""
from collections import Counter
import json
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from backend.database import connect_database
from spectrumagent.agent import foreground_trials as trials, foreground_text
from spectrumagent.agent.tools.inference import ForegroundPreview
from spectrumagent.data import DataError, readers
from spectrumagent.experiments import foreground_probe, foreground_sources as fg
from test_object_receipts import actions, cited, configured, image, workspace, Model, run, tool
from test_operator_read_scope import restrict
from test_region_vote import checksum, encode, entry, write_json
from spectrumagent.agent.scope import ScopedToolRegistry


def scoped(app, sid):
    tools = ScopedToolRegistry(app.state.agent_tools, app.state.agent_sessions, sid,
                               annotations=app.state.annotation_sessions, request_id=str(uuid4()))
    tools.resolve(trials.TOOL)
    return tools


@pytest.fixture
def scene(cited, configured):
    service, sid, app, base, first, alias, group, cube = cited
    root = service.paths.experiment_archive / first['model_id']
    record = json.loads((root/'result.json').read_text(encoding='utf8'))
    record['experiment_id'] = first['model_id']
    record['config'].setdefault('model', dict(kind='plsda'))
    record['config']['train'].update(wavelength_unit='nm', mapping_window_nm=5., nearest_tolerance_nm=5.,
        quality=dict(min_mean=0., min_std=.002, max_zero_fraction=.05, saturation=None))
    record['config_sha256'] = checksum(encode(record['config']).encode())
    write_json(root/'config.json', record['config'])
    record['artifacts'].update({'config.json':entry((root/'config.json').read_bytes()),
                                'model.joblib':dict(sha256='b'*64, bytes=1)})
    write_json(root/'result.json', record)
    other = app.state.agent_sessions.create(project_id=configured)['id']
    app.state.agent_sessions.activate(sid)
    ds = service.runner.registry.get(cube)[0]
    return base.inference, sid, app, other, Path(ds.header_path), Path(ds.data_path)


def cite(cited):
    _, sid, app, _, _, alias, group, _ = cited
    script = Model(tool('objects.inference_draft', dict(model=alias, images=[group])))
    events = run(app, sid, script, dict(content=f'仅建稿 @{alias} @{group}'), str(uuid4()))
    assert events[-1][0]=='done', events


def button(scene, revision, action='probe', *, request=None, **kwargs):
    _, sid, app, *_ = scene
    model = Model()
    body = dict(ui_action=dict(kind='inference_probe', action=action, revision=revision, **kwargs))
    events = run(app, sid, model, body, request or str(uuid4()))
    assert not model.requests
    return events


def snapshot(scene):
    infer, sid, app, *_ = scene
    with connect_database(infer.database) as db:
        return (infer.read(sid, db), tuple(app.state.agent_sessions.foreground_trials.groups),
                *(db.execute('SELECT * FROM '+table+' ORDER BY rowid').fetchall() for table in (
                    'inference_foreground_probe', 'experiment_confirmation', 'image_source_use',
                    'experiment_inference_task', 'foreground_adoption')))


def watch(scene, monkeypatch):
    infer, sid, app, other, hdr, binary = scene
    counts = Counter()
    def spy(obj, name):
        original = getattr(obj, name)
        def called(*args, **kwargs):
            counts[name] += 1
            return original(*args, **kwargs)
        monkeypatch.setattr(obj, name, called)
    for obj, name in ((readers,'open_envi'), (foreground_text,'open_envi'), (fg,'open_scene'),
                      (fg,'identity'), (fg,'sha256'), (infer.registry,'readable'),
                      (foreground_probe,'suggest'), (trials,'suggest'), (trials.screen,'screen')):
        spy(obj, name)
    original = Path.open
    def opened(path, *args, **kwargs):
        if path in (hdr, binary):
            counts['hdr' if path==hdr else 'binary'] += 1
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'open', opened)
    return counts


def observe(counts, label, fn):
    counts.clear()
    try:
        result = fn()
    except DataError as exc:
        result = exc
    print('READS', label, dict(counts), result.code if isinstance(result, DataError)
          else result[-1][0] if isinstance(result, list) else list(result))
    return result, dict(counts)


@pytest.mark.parametrize('kind', ['test', 'independent_test', 'reserve', 'split'])
def test_changed_after_citation(scene, cited, kind, monkeypatch):
    infer, sid, app, other, *_ = scene
    cite(cited)
    row = infer.read(sid)
    restrict((cited[0], other, None, cited[-1]), kind)
    if kind=='independent_test':
        with connect_database(infer.database) as db:
            db.execute("""UPDATE experiment_dialogue SET document_json=json_set(document_json,
                          '$.test_usage','independent_test') WHERE session_id=?""", (other,))
    tools = scoped(app, sid)
    counts = watch(scene, monkeypatch)
    before = snapshot(scene)
    paths = {
        'presented': lambda: infer.presented(sid, 'preview'),
        'button': lambda: button(scene, row['revision']),
        'direct': lambda: infer.probe(sid, revision=row['revision']),
        'suggest': lambda: trials.execute(tools, ForegroundPreview(mode='suggest')),
        'compare': lambda: trials.execute(tools, ForegroundPreview(mode='compare')),
        'parameters': lambda: trials.execute(tools, ForegroundPreview(mode='parameters', images=[1])),
    }
    results = {k:observe(counts, kind+' '+k, fn) for k, fn in paths.items()}
    assert not any(c for result, c in results.values())
    assert isinstance(results['presented'][0], DataError)
    assert isinstance(results['direct'][0], DataError)
    assert results['button'][0][-1][0]=='error'
    assert all(results[k][0].get('issue_code') and 'foreground_group' not in results[k][0]
               for k in ('suggest','compare','parameters'))
    assert snapshot(scene)==before and not getattr(tools, 'pending_foreground', None)


def test_displayed_ordinary_probe_and_adoption(scene, cited, monkeypatch):
    infer, sid, app, other, hdr, _ = scene
    infer.prepare_files(sid, cited[4]['model_id'], [str(hdr)])
    rev = infer.read(sid)['revision']
    counts = watch(scene, monkeypatch)
    request = str(uuid4())
    events, reads = observe(counts, 'allowed button', lambda: button(scene, rev, request=request))
    assert button(scene, rev, request=request)==events
    card = next(json.loads(p['result_summary']['inference_card_json']) for k,p in events
                if k=='step' and p['tool']=='experiments.inference_presentation')
    assert card['editable'] and card['envi'] and card['revision']==rev and card['probe_id']
    assert reads['suggest']==1 and infer.probe_result(sid)['current']
    client = TestClient(app, headers={'Authorization':'Bearer '+app.state.testing_identity.token})
    url = f'/api/v1/agent/sessions/{sid}/foreground-probe'
    visible = client.get(url)
    assert visible.status_code==200 and visible.headers['cache-control']=='no-store'
    assert visible.json()['brightness_preview'] and '_proof' not in visible.json()
    with connect_database(infer.database) as db:
        assert db.execute('SELECT verified FROM image_source_use WHERE purpose=?',(fg.PURPOSE,)).fetchall()==[(1,)]
    restrict((cited[0], other, None, cited[-1]), 'test')
    before = snapshot(scene)
    cached, a = observe(counts, 'cache', lambda: infer.probe_result(sid))
    stale = client.get(url)
    print('GET foreground-probe', visible.status_code, stale.status_code, dict(counts))
    assert isinstance(cached, DataError) and cached.payload.context['reason_code'] == 'probe_blocked_on_holdout'
    assert stale.json()['context']['reason_code'] == 'probe_blocked_on_holdout'
    assert 400<=stale.status_code<500 and 'brightness_preview' not in stale.text and not counts
    replay = button(scene, rev, request=request)
    assert len(replay)==1 and '已失效' in replay[0][1]['content'] and not counts
    retry, c = observe(counts, 'old card', lambda: button(scene, rev))
    adopt, b = observe(counts, 'adopt', lambda: button(scene, rev, 'adopt', probe_id=card['probe_id']))
    assert not (a or b or c)
    assert adopt[-1][0]==retry[-1][0]=='error'
    assert snapshot(scene)==before


def test_reviewed_before_real_workspace_split(scene, cited, configured, image, monkeypatch):
    from copy import deepcopy
    from spectral.io import envi
    from spectrumagent.annotation.labels import LabelStore, SimpleLabelRequest
    from spectrumagent.experiments import workspace_training

    infer, sid, app, other, hdr, _ = scene
    infer.prepare_files(sid, cited[4]['model_id'], [str(hdr)])
    revision = infer.read(sid)['revision']
    button(scene, revision)
    probe = infer.probe_result(sid)
    assert '_proof' not in probe
    events = button(scene, revision, 'adopt', probe_id=probe['probe_id'])
    card = next(json.loads(p['result_summary']['inference_card_json']) for k,p in events
                if k=='step' and p['tool']=='experiments.inference_presentation')
    assert card['editable'] and card['envi'] and card['ready'] and card['checked_files']==1
    assert infer.read(sid)['review_turn']==card['review_token']
    cubes = [cited[-1]]
    second = LabelStore(infer.database).add(SimpleLabelRequest(project_id=configured,name='对照',color_hex='#442233'))
    for index in range(1, 4):
        header = hdr.with_name(f'control{index}.hdr')
        envi.save_image(str(header), image[3]+index, ext='.dat',
                        metadata={'wavelength':list(range(1000,1060,10))})
        cube = str(infer.registry.import_path(str(header), raw=True).datasets[0].id)
        doc = deepcopy(image[4])
        doc['cube_id'] = cube
        if index%2:
            doc['classes'][0].update(code=second['code'], name='对照', color='#442233')
        app.state.annotation_sessions.import_external(cube, doc)
        cubes.append(cube)
    workspace_training.prepare(cited[3], infer.registry, app.state.annotation_sessions, other, cubes,
                               test_numbers=[1,2], test_usage='development_regression')
    assert cited[3]._read(other)['document']['test']
    counts = watch(scene, monkeypatch)
    before = snapshot(scene)
    result, reads = observe(counts, 'reviewed button', lambda: button(scene, card['revision']))
    assert not reads and result[-1][0]=='error' and snapshot(scene)==before


def test_ai_cache_and_batch_after_change(scene, cited, monkeypatch):
    from spectrumagent.agent.session_history import SessionHistory
    from spectrumagent.agent.state import AgentStore, StateMachine
    from spectrumagent.experiments import foreground_batch
    infer, sid, app, other, hdr, _ = scene
    # Use a fresh ordinary session. The catalog fixture has only a partial intake receipt.
    sid, other = other, sid
    app.state.agent_sessions.activate(sid)
    infer.prepare_files(sid, cited[4]['model_id'], [str(hdr)])
    tools = scoped(app, sid)
    script = Model(tool(trials.TOOL, dict(mode='compare', show='mask')))
    def create(request):
        assert request==tools.request_id
        return StateMachine(AgentStore(infer.database), sid, script, tools)
    counts = watch(scene, monkeypatch)
    events = list(SessionHistory(app.state.agent_sessions).execute(
        sid, dict(content='给我看看前景预览图'), create, tools.request_id))
    cache = tools.service.foreground_trials
    entry = cache.latest(tools)
    print('READS allowed AI', dict(counts))
    assert entry and counts['screen']==1 and len(script.requests)==1, events
    group = entry['group']
    assert cache.view(tools, group, 1, 'current', 'current', 'mask')['png_base64']
    restrict((cited[0], other, None, cited[-1]), 'reserve')
    counts.clear()
    assert not cache.context(tools)
    replay = run(app, sid, Model(), dict(content='给我看看前景预览图'), tools.request_id)
    assert len(replay)==1 and '已失效' in replay[0][1]['content']
    with pytest.raises(DataError):
        foreground_batch.inspect(infer, entry, entry['frozen']['config'], lambda: None)
    with pytest.raises(DataError):
        cache.view(tools, group, 1, 'current', 'current', 'mask')
    print('READS stale AI layer and batch', dict(counts))
    assert not counts and not cache.latest(tools)


def test_mixed_and_external_aliases(scene, cited, monkeypatch):
    from shutil import copyfile
    infer, sid, app, other, hdr, binary = scene
    clean = hdr.with_name('first.hdr')
    copyfile(hdr, clean)
    clean.with_suffix('.dat').write_bytes(bytes(binary.stat().st_size))
    hard = hdr.with_name('alias.hdr')
    hard.hardlink_to(hdr)
    duplicate = hdr.with_name('registered.hdr')
    copyfile(hdr, duplicate)
    copyfile(binary, duplicate.with_suffix('.dat'))
    infer.registry.import_path(str(duplicate), raw=True)
    external = hdr.with_name('elsewhere.hdr')
    external.write_text(hdr.read_text()+'\ndata file = '+binary.name+'\n')
    restrict((cited[0], other, None, cited[-1]), 'split')
    counts = watch(scene, monkeypatch)
    for candidate in (hdr, hard, duplicate, external):
        infer.prepare_files(sid, cited[4]['model_id'], [str(clean), str(candidate)])
        before = snapshot(scene)
        result, reads = observe(counts, 'mixed '+candidate.name, lambda: infer.probe(sid))
        assert isinstance(result, DataError) and result.code=='INFERENCE_PROBE_REQUIRED'
        assert result.payload.context['reason_code']=='probe_blocked_on_holdout'
        assert not reads and snapshot(scene)==before


def test_managed_alias_and_file_replacement(scene, cited, monkeypatch):
    from spectrumagent.experiments import managed, source_use
    infer, sid, app, other, hdr, binary = scene
    infer.prepare_files(sid, cited[4]['model_id'], [str(hdr)])
    probe = infer.probe(sid)
    held = dict(images=[source_use.image('held-alias', fg.sha256(binary))])
    with monkeypatch.context() as m:
        m.setattr(managed, 'reservations', lambda db: iter([('binding',1,held)]))
        counts = watch(scene, m)
        with pytest.raises(DataError):
            infer.probe_result(sid)
        with pytest.raises(DataError):
            infer.probe(sid)
        assert not counts
    binary.write_bytes(bytes(binary.stat().st_size))
    with pytest.raises(DataError):
        infer.probe_result(sid)
    with pytest.raises(DataError):
        infer.apply_probe(sid, True, probe_id=probe['probe_id'])


@pytest.mark.parametrize('field', ['object_id', 'batch'])
def test_associated_workbench_member(scene, cited, monkeypatch, field):
    infer, sid, app, other, hdr, _ = scene
    infer.prepare_files(sid, cited[4]['model_id'], [str(hdr)])
    rows = [dict(cube_id=cited[-1], roi_ref='one', identity={field:'Group-A'}),
            dict(cube_id=str(uuid4()), roi_ref='two', identity={field:'group-a'})]
    doc = dict(workspace_selection=rows, test=dict(members=[dict(roi_ref='two')]))
    with connect_database(infer.database) as db:
        db.execute('INSERT INTO experiment_dialogue(session_id,document_json,revision,active) VALUES (?,?,1,1)',
                   (other, json.dumps(doc)))
    counts = watch(scene, monkeypatch)
    before = snapshot(scene)
    with pytest.raises(DataError) as err:
        infer.probe(sid)
    assert err.value.code=='INFERENCE_PROBE_REQUIRED' and not counts and snapshot(scene)==before
    assert err.value.payload.context['reason_code']=='probe_blocked_on_holdout'


def test_unregistered_copy_checked_before_mixed_tuning(scene, cited, monkeypatch):
    from shutil import copyfile
    infer, sid, app, other, hdr, binary = scene
    paths = [hdr.with_name(n+'.hdr') for n in ('first','copy')]
    for path in paths:
        copyfile(hdr, path)
    paths[0].with_suffix('.dat').write_bytes(bytes(binary.stat().st_size))
    copyfile(binary, paths[1].with_suffix('.dat'))
    infer.prepare_files(sid, cited[4]['model_id'], list(map(str, paths)))
    restrict((cited[0], other, None, cited[-1]), 'reserve')
    counts = watch(scene, monkeypatch)
    before = snapshot(scene)
    result, reads = observe(counts, 'unknown copies', lambda: trials.execute(
        scoped(app,sid), ForegroundPreview(mode='suggest', images=[1,2])))
    assert result.get('issue_code') and 'foreground_group' not in result
    assert reads=={'sha256':2} and snapshot(scene)==before


def test_recheck_after_suggest_before_publish(scene, cited, monkeypatch):
    infer, sid, app, other, hdr, _ = scene
    infer.prepare_files(sid, cited[4]['model_id'], [str(hdr)])
    row = infer.read(sid)
    counts = watch(scene, monkeypatch)
    suggest = foreground_probe.suggest
    def change(*args, **kwargs):
        result = suggest(*args, **kwargs)
        restrict((cited[0], other, None, cited[-1]), 'test')
        counts.clear()
        return result
    monkeypatch.setattr(foreground_probe, 'suggest', change)
    with pytest.raises(DataError):
        infer.probe(sid)
    assert not counts and infer.read(sid)==row
    with connect_database(infer.database) as db:
        assert not db.execute('SELECT 1 FROM inference_foreground_probe').fetchone()
        assert db.execute('SELECT verified FROM image_source_use WHERE purpose=?',(fg.PURPOSE,)).fetchall()==[(0,)]
        assert db.execute('SELECT count(*) FROM experiment_inference_task').fetchone()[0]==2


def test_cited_positive_then_wrong_fingerprint(scene, cited, monkeypatch):
    infer, sid, app, other, hdr, _ = scene
    cite(cited)
    monkeypatch.setattr(infer, 'preset', lambda model: (None, {}))
    view = infer.presented(sid, 'review')
    assert view.get('probe'), view['question']
    assert infer.probe_result(sid)['current']
    archive = cited[3].service.archive
    metadata = archive.model_metadata
    monkeypatch.setattr(archive, 'model_metadata', lambda *a,**kw: dict(metadata(*a,**kw),sha256='c'*64))
    counts = watch(scene, monkeypatch)
    before = snapshot(scene)
    with pytest.raises(DataError):
        infer.probe_result(sid)
    with pytest.raises(DataError):
        infer.probe(sid)
    assert trials.execute(scoped(app,sid), ForegroundPreview(mode='suggest')).get('issue_code')
    assert not counts and snapshot(scene)==before


@pytest.mark.parametrize('hold', ['test', 'reserve', 'split'])
def test_ordinary_auto_probe_and_fixed_parameter_preflight(scene, cited, monkeypatch, hold):
    infer, sid, app, other, hdr, _ = scene
    monkeypatch.setattr(infer, 'preset', lambda model: (None, {}))
    infer.prepare_files(sid, cited[4]['model_id'], [str(hdr)])
    restrict((cited[0], other, None, cited[-1]), hold)
    counts = watch(scene, monkeypatch)
    before = snapshot(scene)
    with pytest.raises(DataError) as blocked:
        infer.probe(sid)
    assert blocked.value.code == 'INFERENCE_PROBE_REQUIRED'
    assert blocked.value.payload.context['reason_code'] == 'probe_blocked_on_holdout'
    assert not counts
    view, reads = observe(counts, 'ordinary auto probe', lambda: infer.presented(sid, 'automatic'))
    assert not reads and not view.get('probe') and not view['ready'] and snapshot(scene)==before
    card = view['presentation']
    assert card['foreground_pending'] and card['probe_reason'] == 'probe_blocked_on_holdout'
    assert '关闭前景筛选' in card['todo'] and '体检' not in card['todo'] and 'probe_id' not in card
    if hold == 'split':
        infer.apply_inline(sid, dict(expected_revision=before[0]['revision'], foreground=dict(
            mode='brightness_edges', wavelengths_nm=[1000], threshold=.2, left_min=0, right_min=0,
            edge_search_columns=0, edge_bad_fraction=.5, edge_low=0., edge_high=1.)))
    else:
        infer.apply_probe(sid, False, revision=before[0]['revision'])
    assert infer.read(sid)['revision'] == before[0]['revision'] + 1
    review = infer.presented(sid, 'fixed')
    assert review['ready'] and review['presentation']['checked_files']==1
    assert review['presentation']['foreground_enabled'] == (hold == 'split')
    assert review['presentation']['review_token'] and not infer.read(sid)['run_id']
    assert not counts['suggest'] and snapshot(scene)[4:]==before[4:]


def test_change_at_persistence_and_legacy_record(scene, cited, monkeypatch):
    infer, sid, app, other, hdr, _ = scene
    infer.prepare_files(sid, cited[4]['model_id'], [str(hdr)])
    row = infer.read(sid)
    with connect_database(infer.database) as db:
        db.execute('INSERT INTO inference_foreground_probe VALUES (?,?,?)',
                   (sid, row['revision'], json.dumps(dict(probe_id='old', suggestion={'mode':'none'}))))
    with pytest.raises(DataError):
        infer.probe_result(sid)
    before = snapshot(scene)
    counts = watch(scene, monkeypatch)
    original = fg.legacy_probe
    def change(*args, **kwargs):
        result = original(*args, **kwargs)
        restrict((cited[0], other, None, cited[-1]), 'split')
        counts.clear()
        return result
    monkeypatch.setattr(fg, 'legacy_probe', change)
    with pytest.raises(DataError, match='图内留出'):
        infer.probe(sid)
    after = snapshot(scene)
    assert not counts and before[:4]==after[:4] and before[5:]==after[5:]
    assert len(after[4])==len(before[4])+1
