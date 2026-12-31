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
    monkeypatch.setattr(infer,'preset',lambda model:(None,{}))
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
    assert results['direct'][0]['holdout_notice'] == fg.HOLDOUT_NOTICE
    assert results['presented'][0]['presentation']['holdout_notice']==fg.HOLDOUT_NOTICE
    assert results['button'][0][-1][0]=='clarify'
    for name in ('suggest','compare'):
        assert results[name][0].get('holdout_notice') == fg.HOLDOUT_NOTICE, results[name]
    assert not results['parameters'][0].get('issue_code')
    assert snapshot(scene)[5:] == before[5:]
    assert infer.read(sid)['revision'] == row['revision']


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
    assert cached['holdout_notice']==stale.json()['holdout_notice']==fg.HOLDOUT_NOTICE
    assert stale.status_code==200 and stale.json()['brightness_preview']==visible.json()['brightness_preview']
    assert not a.get('suggest') and snapshot(scene)==before
    retry = button(scene, rev)
    fresh = next(json.loads(p['result_summary']['inference_card_json']) for k,p in retry
                 if k=='step' and p['tool']=='experiments.inference_presentation')
    assert fresh['holdout_notice']==fg.HOLDOUT_NOTICE and fresh['probe_id']!=card['probe_id']
    from spectrumagent.agent import model_views
    event = next(p['result_summary'] for k,p in retry if k=='step' and p['tool']=='experiments.foreground_probe')
    assert model_views.receipt('experiments.foreground_probe',event)==dict(
        foreground_probe=True,holdout_notice=fg.HOLDOUT_NOTICE)
    assert button(scene,rev,'adopt',probe_id=card['probe_id'])[-1][0]=='error'
    adopted = button(scene,rev,'adopt',probe_id=fresh['probe_id'])
    assert any(k=='step' and v['tool']=='experiments.inference_presentation' for k,v in adopted)
    assert infer.read(sid)['revision']==rev+1
    assert not infer.read(sid)['run_id']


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
                               test_numbers=[1,2])
    doc = cited[3]._read(other)['document']
    assert doc['test'] and doc['test_usage']=='development_regression'
    from spectrumagent.experiments import workspace_evidence
    assert 1 in workspace_evidence.history_for_goal(infer.database,doc,None).tuned
    # A different import identity with the same bytes must not regain independent status.
    copy = deepcopy(doc)
    copy['workspace_selection'][0]['cube_id']=str(uuid4())
    for item in copy['workspace_selection']:
        item['identity']={'object_id':str(uuid4())}
    copy.pop('development_only',None)
    assert workspace_training.image_plan(copy,[1,2])[1]['audit']['eligible']
    used = workspace_evidence.history_for_goal(infer.database,copy,None)
    candidate, details, reason = workspace_training.image_plan(copy,[1,2],exposed=used)
    assert not reason and candidate['test_usage']=='development_regression'
    assert 1 in details['audit']['band_tuned'] and not details['audit']['eligible']
    counts = watch(scene, monkeypatch)
    before = snapshot(scene)
    result, reads = observe(counts, 'reviewed button', lambda: button(scene, card['revision']))
    assert reads['suggest']==1 and result[-1][0]=='clarify'
    assert infer.probe_result(sid)['holdout_notice']==fg.HOLDOUT_NOTICE
    assert not infer.read(sid)['review_turn'] and snapshot(scene)[5:]==before[5:]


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
    restrict((cited[0], other, None, cited[-1]), 'exclude')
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
    hard.with_suffix('.dat').hardlink_to(binary)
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
        counts.clear()
        result = infer.probe(sid, sample=clean)
        assert result['holdout_notice']==fg.HOLDOUT_NOTICE and counts['suggest']==1
        assert result['brightness_preview'] and snapshot(scene)[5:]==before[5:]
    # Only the selected representative was sampled, not every member of the manifest.
    assert [(r[5],r[8]) for r in snapshot(scene)[4] if r[3]==fg.PURPOSE]==[
        (fg.sha256(clean.with_suffix('.dat')),1)]*4


def test_managed_alias_and_file_replacement(scene, cited, monkeypatch):
    from spectrumagent.experiments import managed, source_use
    infer, sid, app, other, hdr, binary = scene
    infer.prepare_files(sid, cited[4]['model_id'], [str(hdr)])
    probe = infer.probe(sid)
    held = dict(images=[source_use.image('held-alias', fg.sha256(binary))])
    with monkeypatch.context() as m:
        m.setattr(managed, 'reservations', lambda db: iter([('binding',1,held)]))
        assert infer.probe_result(sid)['holdout_notice']==fg.HOLDOUT_NOTICE
        probe = infer.probe(sid)
        assert probe['holdout_notice']==fg.HOLDOUT_NOTICE
        held['invalid'] = True
        with pytest.raises(DataError) as err:
            infer.probe(sid)
        assert err.value.code == 'MANAGED_HOLDOUT'
    binary.write_bytes(bytes(binary.stat().st_size))
    with pytest.raises(DataError):
        infer.probe_result(sid)
    with pytest.raises(DataError):
        infer.apply_probe(sid, True, probe_id=probe['probe_id'])


@pytest.mark.parametrize('field', ['object_id', 'batch'])
def test_associated_workbench_member(scene, cited, monkeypatch, field):
    infer, sid, app, other, hdr, _ = scene
    infer.prepare_files(sid, cited[4]['model_id'], [str(hdr)])
    rows = [dict(cube_id=cited[-1], roi_ref='one', source_hash=fg.sha256(scene[-1]), identity={field:'Group-A'}),
            dict(cube_id=str(uuid4()), roi_ref='two', identity={field:'group-a'})]
    doc = dict(workspace_selection=rows, test=dict(members=[dict(roi_ref='two')]))
    with connect_database(infer.database) as db:
        db.execute('INSERT INTO experiment_dialogue(session_id,document_json,revision,active) VALUES (?,?,1,1)',
                   (other, json.dumps(doc)))
    assert infer.probe(sid)['holdout_notice']==fg.HOLDOUT_NOTICE
    with connect_database(infer.database) as db:
        keys, = db.execute('SELECT tokens_json FROM image_source_use WHERE purpose=?',(fg.PURPOSE,)).fetchone()
        assert any(k.startswith(field+':') for k in json.loads(keys))
        assert 'Group-A' not in keys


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
    assert result['holdout_notice']==fg.HOLDOUT_NOTICE and result['foreground_group']
    assert reads['suggest']==2 and snapshot(scene)[5:]==before[5:]
    infer.prepare_files(sid, cited[4]['model_id'], [str(paths[1])])
    assert infer.probe(sid)['holdout_notice']==fg.HOLDOUT_NOTICE
    with connect_database(infer.database) as db:
        assert db.execute('SELECT count(*) FROM image_source_use WHERE purpose=? AND verified=1 AND binary_hash=?',
                          (fg.PURPOSE,fg.sha256(binary))).fetchone()[0] == 2


def test_recheck_after_suggest_before_publish(scene, cited, monkeypatch):
    infer, sid, app, other, hdr, _ = scene
    infer.prepare_files(sid, cited[4]['model_id'], [str(hdr)])
    row = infer.read(sid)
    counts = watch(scene, monkeypatch)
    suggest = foreground_probe.suggest
    def change(*args, **kwargs):
        result = suggest(*args, **kwargs)
        restrict((cited[0], other, None, cited[-1]), 'exclude')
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
    view = infer.presented(sid, 'automatic')
    assert view['probe'] and not view['ready'] and counts['suggest']==1
    card = view['presentation']
    probe = infer.probe_result(sid)
    assert card['foreground_pending'] and card['probe_id']==probe['probe_id']
    assert card['holdout_notice']==probe['holdout_notice']==fg.HOLDOUT_NOTICE
    assert probe['brightness_preview'] and probe['suggestion']
    trial = trials.execute(scoped(app,sid), ForegroundPreview(mode='suggest'))
    assert trial['holdout_notice']==fg.HOLDOUT_NOTICE and fg.HOLDOUT_NOTICE in trial['local_answer']
    from spectrumagent.agent import model_views
    assert model_views.receipt(trials.TOOL,trial)['holdout_notice']==fg.HOLDOUT_NOTICE
    assert 'holdout_notice' not in model_views.receipt(trials.TOOL,dict(trial,holdout_notice=str(hdr)))
    with connect_database(infer.database) as db:
        rows = db.execute('SELECT verified,binary_hash FROM image_source_use WHERE purpose=?',(fg.PURPOSE,)).fetchall()
        assert rows==[(1,fg.sha256(scene[-1]))]*2
        from spectrumagent.extraction import scope
        from spectrumagent.experiments import source_use
        with pytest.raises(DataError) as denied:
            scope.protect(db,infer.base.data_profiles.csv_store,fg.projects.current(db),
                          [source_use.image(cited[-1], rows[0][1])],registered=True)
        assert denied.value.code=='DATA_PROFILE_INPUT_INVALID'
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
    assert snapshot(scene)[5:]==before[5:]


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
    assert infer.probe(sid)['holdout_notice']==fg.HOLDOUT_NOTICE
    after = snapshot(scene)
    assert before[0]==after[0] and before[5:]==after[5:]
    assert len(after[4])==len(before[4])+1


def test_holdout_does_not_override_scope_or_integrity(scene, cited, monkeypatch):
    infer, sid, app, other, hdr, binary = scene
    infer.prepare_files(sid, cited[4]['model_id'], [str(hdr)])
    restrict((cited[0],other,None,cited[-1]),'test')
    before = snapshot(scene)
    with monkeypatch.context() as m:
        original = fg.sha256
        def tamper(path, check):
            digest = original(path, check)
            if path == binary:
                path.write_bytes(path.read_bytes()+b'x')
            return digest
        m.setattr(fg,'sha256',tamper)
        data = binary.read_bytes()
        with pytest.raises(DataError):
            infer.probe(sid)
        with pytest.raises(DataError) as changed:
            infer.probe(sid)
        assert changed.value.code=='SIZE_MISMATCH'
        binary.write_bytes(data)
    with monkeypatch.context() as m:
        from spectrumagent.data.readers import header
        outside = hdr.parent.parent/'outside.dat'
        outside.write_bytes(data)
        m.setattr(header,'resolve_data',lambda *args:outside)
        with pytest.raises(DataError, match='范围之外'):
            infer.probe(sid)
    with connect_database(infer.database) as db:
        project = fg.projects.current(db)
        for i in (1,2):
            db.execute('INSERT INTO annotation_reference_usage VALUES (?,?,?,?,?,?,?,?,?)',
                       (str(i)*64,project,cited[-1],str(i)*64,'','','test',0,1))
    with pytest.raises(DataError) as err:
        infer.probe(sid)
    assert err.value.code=='EXTRACTION_SCOPE'
    assert trials.execute(scoped(app,sid),ForegroundPreview(mode='suggest')).get('issue_code')
    assert snapshot(scene)==before
