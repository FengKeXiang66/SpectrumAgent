"""Synthetic saved labels only. Never dispatch a worker, even on regression."""
import pytest

from backend.database import connect_database
from spectrumagent.extraction import inputs, sampling
from test_operator_read_scope import restrict
from test_spectral_sampling import application, workspace, saved, client, SamplingDraft, confirm


@pytest.mark.parametrize('kind', ['test', 'reserve', 'split'])
def test_scope_on_every_review(saved, client, monkeypatch, kind):
    app, service, caller, cube, *_ = saved
    sampler = service.sampling
    calls = []
    def watch(obj, name):
        original = getattr(obj, name)
        def record(*args, **kwargs):
            calls.append(name)
            return original(*args, **kwargs)
        monkeypatch.setattr(obj, name, record)
    for obj, name in [(service.sessions.registry, 'readable'), (inputs.snapshots, 'capture'),
                      (inputs, 'digest'), (inputs, 'readonly_pin'), (sampling, 'patch_plan')]:
        watch(obj, name)
    class NoWorker(sampling.Thread):
        def start(self):
            calls.append('worker')
    monkeypatch.setattr(sampling, 'Thread', NoWorker)
    def counts():
        with connect_database(service.database) as db:
            return [db.execute('SELECT count(*) FROM '+t).fetchone()[0] for t in
                    ('configuration_draft', 'csv_user_operation', 'business_operation', 'spectral_table')]
    def post(endpoint, **body):
        resp = client.post('/api/v1/agent/extractions/'+endpoint, json=dict(session_id=caller.session_id, **body))
        result = resp.json()
        print(kind, endpoint, resp.status_code, 'image', bool(result.get('image')),
              'raw', calls.count('readable'), 'status', result.get('status') or result.get('code'), counts())
        return resp
    spec = SamplingDraft(method='patch_mean', patch_size=3, cube_ids=[cube])
    card = sampler.prepare(caller, spec)
    assert card['status']=='review' and calls.count('readable')==1
    calls.clear()
    query = dict(review_token=card['review_token'], image_index=0)
    assert post('current', **query).json()['image'] and calls.count('readable')==1
    before = counts()
    restrict((app.state.operator_actions, caller.session_id, None, cube), kind)
    calls.clear()
    responses = [post('current', **query), post('current', sampling=True),
                 post('prepare', ui_action=dict(kind='sampling_update', review_token=card['review_token'],
                                                spec=spec.model_dump(exclude_unset=True)))]
    if not calls:
        responses.append(post('prepare', ui_action=confirm(card).model_dump()))
    assert calls == [] and len(responses)==4
    assert all(400 <= r.status_code < 500 and 'image' not in r.json() for r in responses)
    assert before == counts() and sampler.read(caller)['card']==card


def test_cross_session_external_and_mixed_selection(saved, monkeypatch):
    from spectrumagent.extraction import scope
    from spectrumagent.data import DataError
    from spectrumagent.data.readers.fallback import FallbackEnviReader
    from test_spectral_extraction import document
    from spectral.io import envi
    import numpy as np

    app, service, caller, cube, _, data, folder = saved
    other = folder/'second.hdr'
    envi.save_image(str(other), data+20, dtype=np.float64, ext='.dat',
                    metadata={'wavelength':[1000,1010],'reflectance scale factor':100})
    second = str(app.state.dataset_registry.import_path(str(other), raw=False).datasets[0].id)
    doc = document(second, data.shape)
    doc['classes'] = doc['classes'][:1]
    doc['classes'][0]['code'] = app.state.test_extraction_label_code
    app.state.annotation_sessions.import_external(second, doc)
    sid = app.state.agent_sessions.create(project_id=caller.project_id)['id']
    restrict((app.state.operator_actions,sid,None,cube),'reserve')
    def forbidden(*a, **kw):
        pytest.fail('whole selection must be checked before first read')
    monkeypatch.setattr(inputs,'readonly_pin',forbidden)
    monkeypatch.setattr(service.sessions.registry,'readable',forbidden)
    monkeypatch.setattr(FallbackEnviReader,'header',forbidden)
    with pytest.raises(DataError, match='留出'):
        service.sampling.prepare(caller, SamplingDraft(method='patch_mean',cube_ids=[second,cube]))
    with pytest.raises(DataError, match='留出'):
        scope.companions(service.store,caller.project_id,[other,folder/'image.hdr'])
    assert not service.sampling.read(caller)


def test_managed_hold_with_alias_and_no_live_dialogue(saved, monkeypatch):
    from spectrumagent.experiments import managed, source_use
    from spectrumagent.data import DataError
    from spectrumagent.extraction import scope
    app,service,caller,cube,*_ = saved
    review = service.sampling.prepare(caller,SamplingDraft(method='patch_mean',cube_ids=[cube]))
    state = service.sampling.read(caller)
    binary = state['fixed'][0]['parts']['source/data']
    held = dict(images=[source_use.image('other',binary)])
    monkeypatch.setattr(managed,'reservations',lambda db: iter([('binding',1,held)]))
    monkeypatch.setattr(inputs,'readonly_pin',lambda *a: pytest.fail('unexpected read'))
    with pytest.raises(DataError):
        service.sampling.prepare(caller,SamplingDraft(method='patch_mean',cube_ids=[cube]))
    with pytest.raises(DataError):
        service.sampling.preview_image(caller,sampling.PatchQuery(
            session_id=caller.session_id,review_token=review['review_token'],image_index=0))
    with connect_database(service.database) as db, pytest.raises(DataError):
        scope.protect(db,service.store,caller.project_id,[source_use.image(cube,binary)])


def test_recheck_before_task_admission(saved, monkeypatch):
    from test_spectral_extraction import body
    from spectrumagent.data import DataError
    app,service,caller,cube,*_ = saved
    review = service.prepare(caller,body(saved))
    assert review['review_token']
    restrict((app.state.operator_actions,caller.session_id,None,cube),'split')
    monkeypatch.setattr(inputs,'readonly_pin',lambda *a: pytest.fail('unexpected read'))
    monkeypatch.setattr(service.protocol,'dispatch',lambda *a: pytest.fail('unexpected dispatch'))
    with pytest.raises(DataError):
        service.commit(caller,review['operation_ref'],review['review_token'])
    with connect_database(service.database) as db:
        assert not db.execute('SELECT 1 FROM business_operation').fetchone()
        assert not db.execute('SELECT 1 FROM spectral_table').fetchone()


def test_saved_table_preview_denies_workspace_hold_before_table_read(saved,monkeypatch):
    from spectrumagent.data import DataError
    from uuid import uuid4
    app,service,caller,cube,*_=saved
    sampler=service.sampling
    sampler.prepare(caller,SamplingDraft(method='region_mean',cube_ids=[cube]))
    state=sampler.read(caller)
    table=str(uuid4())
    state['card'].update(status='succeeded',table_id=table)
    sampler.save(caller,state)
    restrict((app.state.operator_actions,caller.session_id,None,cube),'split')
    monkeypatch.setattr(service.store,'read',lambda *a,**kw:pytest.fail('unexpected table read'))
    query=sampling.SpectrumPreviewQuery(session_id=caller.session_id,table_id=table,
        review_token=state['card']['review_token'],preset='snv',acknowledge_development=True)
    with pytest.raises(DataError) as error:
        sampler.preview_spectrum(caller,query)
    assert error.value.code=='DATA_PROFILE_INPUT_INVALID'


def test_external_pair_control_then_held_before_inventory(saved,monkeypatch):
    import json
    from spectrumagent.experiments import pairing
    from spectrumagent.data import DataError
    app,service,caller,cube,_,_,folder=saved
    header=folder/'image.hdr'
    annotation=folder/'label.json'
    annotation.write_text(json.dumps(dict(source_hdr=str(header),imageHeight=5,imageWidth=5,
        shapes=[dict(label='A',shape_type='rectangle',points=[[0,0],[4,4]])])))
    sampler=service.sampling
    monkeypatch.setattr(sampler.dialogue,'_source',lambda _,ref:header if ref=='S1' else annotation)
    spec=SamplingDraft(image_refs=['S1'],annotation_refs=['S2'],method='region_mean')
    assert sampler.prepare(caller,spec)['regions']==1
    restrict((app.state.operator_actions,caller.session_id,None,cube),'test')
    monkeypatch.setattr(pairing,'open_envi',lambda *a,**kw:pytest.fail('unexpected pairing read'))
    with pytest.raises(DataError) as error:
        sampler.prepare(caller,spec)
    assert error.value.code=='DATA_PROFILE_INPUT_INVALID'
