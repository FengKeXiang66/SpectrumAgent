"""Real save, DB scopes and read spies. No model or external project."""
import json
import pytest
from backend.database import connect_database
from spectrumagent.actions import image as action_image
from spectrumagent.data import DataError
from test_operator_prompts import body
from test_sidebar_actions import actions, configured, image, workspace, proposal


def restrict(env, kind='test'):
    service, sid, _, cube, *_ = env
    row = dict(cube_id=cube, roi_ref='held')
    doc = dict(workspace_selection=[row])
    if kind == 'reserve':
        doc['inference_reserve'] = [row]
    elif kind == 'split':
        doc['train'] = dict(members=[dict(roi_ref='held', region_split=dict(test_ids=[1]))])
    else:
        doc['test'] = dict(members=[dict(roi_ref='held')])
    with connect_database(service.database) as db:
        if kind == 'exclude':
            project = service._scope(db, sid)
            db.execute("INSERT INTO annotation_reference_usage VALUES (?,?,?,?,?,?,?,?,?)",
                       ('e'*64,project,cube,'a'*64,'','','exclude',0,1))
        else:
            db.execute("INSERT INTO experiment_dialogue(session_id,document_json,revision,active) VALUES (?,?,1,1)",
                       (sid, json.dumps(doc)))


def counts(service):
    with connect_database(service.database) as db:
        return tuple(db.execute('SELECT COUNT(*) FROM '+name).fetchone()[0] for name in
                     ('operator_action_card','operator_action','business_operation','preprocess_run'))


@pytest.fixture
def reads(actions, monkeypatch):
    calls = []
    def watch(obj, name):
        original = getattr(obj, name)
        def read(*args, **kwargs):
            calls.append(name)
            return original(*args, **kwargs)
        monkeypatch.setattr(obj, name, read)
    watch(actions[0].runner.registry, 'readable')
    watch(action_image, 'file_sha256')
    watch(action_image.snapshots, 'capture')
    watch(action_image, 'facts_for')
    return calls


@pytest.mark.parametrize('kind', ['test','reserve','split','exclude'])
def test_restricted_before_binding(actions, reads, kind):
    service, sid, _, cube, _, app = actions
    prompts = app.state.operator_prompts
    restrict(actions, kind)
    assert prompts.options(sid)['source'] is None
    for mode in ('operator_add_to_plan','operator_execute_once','operator_compare_plans'):
        with pytest.raises(DataError) as exc:
            service.issue(sid, proposal(actions, mode))
        assert exc.value.code == ('ACTION_REQUIREMENT_UNMET' if kind=='exclude' else 'DATA_PROFILE_INPUT_INVALID')
    with pytest.raises(DataError):
        prompts.preview(sid, body(actions))
    with pytest.raises(DataError):
        prompts.options(sid, cube)
    assert counts(service) == (0,0,0,0)
    assert reads == []


def test_restricted_after_review(actions, reads):
    service, sid, _, _, _, app = actions
    prompts = app.state.operator_prompts
    preview = prompts.preview(sid, body(actions))
    verified = prompts.verify(sid, preview['prompt_id'], preview['text'])
    card = service.issue(sid, proposal(actions))
    assert {'facts_for','capture','readable','file_sha256'} <= set(reads)
    reads.clear()
    restrict(actions)
    with pytest.raises(DataError):
        prompts.prepare_send(sid, preview['prompt_id'], verified['verification_id'], preview['text'])
    with pytest.raises(DataError):
        prompts.verify(sid, preview['prompt_id'], preview['text'])
    assert not prompts.get(sid, preview['prompt_id'])['verified']
    with pytest.raises(DataError):
        service.submit(sid, card['action'])
    assert counts(service) == (1,0,0,0)
    assert reads == []


@pytest.mark.parametrize('stage',['before_dispatch','after_dispatch','before_business','after_member_record'])
def test_restricted_at_claim(actions, reads, stage):
    service, sid, *_ = actions
    job = service.submit(sid, service.issue(sid, proposal(actions,'operator_compare_plans'))['action'])
    def change(point):
        if point == stage and not changed:
            changed.append(point)
            restrict(actions)
            reads.clear()
    changed = []
    service.fault = change
    service.dispatch(job['receipt_id'])
    assert changed
    result = service.by_card(sid, job['card_id'])
    service.dispatch(job['receipt_id'])
    assert result['status']=='failed' and not result['members'][-1]['run_id']
    completed = int(stage=='after_member_record')
    assert sum(m['status']=='succeeded' for m in result['members'])==completed
    assert counts(service) == (1,1,1+completed,completed)
    assert reads == []
