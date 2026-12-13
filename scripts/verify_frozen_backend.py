"""Exercise the source or frozen Windows engine in an isolated workspace."""
import argparse
from hashlib import sha256
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
import urllib.error
import urllib.request
from uuid import uuid4

ROOT=Path(__file__).resolve().parents[1]
SESSIONS = '/api/v1/agent/sessions'
SETTINGS = '/api/v1/settings/llm'


@contextmanager
def tool_provider(request, kit, tool_name, arguments):
    """Supply one fixture tool through the real loopback model gateway."""
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == '/v1/chat/completions'
            request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            offered = {tool['function']['name'] for tool in request['tools']}
            name = 'sa_' + tool_name.replace('.', '__')
            if name not in offered:
                name = 'sa_tools__enable_kit'
                assert name in offered
                patch = {'kit': kit}
            else:
                patch = arguments(request['messages'])
            answer = {'tool_calls': [{'index': 0, 'id': name, 'type': 'function',
                                      'function': {'name': name, 'arguments': json.dumps(patch)}}]}
            finish = 'tool_calls'
            if request['stream']:
                payload = {'choices': [{'index': 0, 'delta': answer, 'finish_reason': finish}]}
                message = ('data: ' + json.dumps(payload) + '\n\ndata: [DONE]\n\n').encode()
                content_type = 'text/event-stream'
            else:
                message = json.dumps({'choices': [{'message': answer, 'finish_reason': finish}]}).encode()
                content_type = 'application/json'
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(message)))
            self.end_headers()
            self.wfile.write(message)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            request(SETTINGS, {'base_url': f'http://127.0.0.1:{server.server_port}/v1', 'model': 'smoke',
                               'timeout_ms': '10000'}, method='PUT')
            yield
        finally:
            request(SETTINGS, {}, method='PUT')
            server.shutdown()
            worker.join()


def wait_for_task(request, url):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        state = request(url)
        if state['status'] not in {'queued', 'running'}:
            assert state['status'] == 'succeeded', state
            return
        time.sleep(0.05)
    raise TimeoutError(url)


def verify_sessions(request):
    owner, archived = (request(SESSIONS, {})['id'] for _ in range(2))
    def listed():
        return {item['id'] for item in request(SESSIONS + '?kind=global')['sessions']}
    assert owner != archived and {owner, archived} <= listed()
    receipt = request(f'{SESSIONS}/{archived}/archive', {})
    assert receipt['archived'] is True and receipt['session_id'] == archived
    assert owner in listed() and archived not in listed()
    return owner


def verify_inference(request, chat, owner, model, header, experiment_folder):
    def input_patch(messages):
        draft = next(json.loads(message['content'])['inference_draft'] for message in messages
                     if message['role'] == 'system' and message['content'].startswith('{"inference_draft"'))
        return {'expected_revision': draft['revision'], 'input': {
            'kind': 'envi', 'source_refs': ['I1'], 'wavelength_unit': 'nm',
            'mapping_window_nm': 5.0, 'nearest_tolerance_nm': 5.0,
            'quality': {'min_mean': 0.0, 'min_std': 0.0, 'max_zero_fraction': 1.0, 'saturation': None},
            'foreground': {'mode': 'none'},
        }}

    with tool_provider(request, 'inference', 'experiments.inference_update', input_patch):
        _, plan = chat(owner, f'使用模型 {model} 推理 ENVI "{header}"')
        assert '确认推理' in plan, plan
        identifier = chat(owner, '确认推理')[0]['inference_run_id']
    url = f'{SESSIONS}/{owner}/experiment-history/{model}/inferences/{identifier}'
    wait_for_task(request, url)
    result = request(url + '/result')
    assert result['kind'] == 'envi' and len(result['files']) == 1, result
    assert result['files'][0]['classified'] > 0
    assert request(url + '/report', {}) == {'ready': True}
    folder = experiment_folder / 'inferences' / identifier
    html = (folder / 'report.html').read_text('utf-8')
    assert header.name in html and '逐像元' in html and '准确率' not in html
    for name in ('0.png', '0_input.png'):
        assert name in html and (folder / name).read_bytes().startswith(b'\x89PNG\r\n\x1a\n')


def verify_study(request, chat, owner, model):
    preview, reply = chat(owner, f'基于此数据寻优 {model}')
    assert '确认寻优' in reply and preview.get('study_preview_id'), reply
    with tool_provider(request, 'experiment', 'experiments.study_prepare', lambda _: {
        'edit': True, 'folds': 2, 'components_min': 1, 'components_max': 2,
        'profiles': ['raw'], 'normalizations': ['none'],
    }):
        chat(owner, '调整寻优，折数 2，潜变量 1-2；预处理候选：原谱；归一化候选：无')
    identifier = chat(owner, '确认寻优')[0]['study_id']
    url = f'{SESSIONS}/{owner}/studies/{identifier}'
    wait_for_task(request, url)
    report = request(url + '/result')
    assert report['folds'] == 2 and report['group_count'] == 6, report
    assert report['recommended'] in {candidate['id'] for candidate in report['candidates'] if 'cv_f1' in candidate}


def verify_milp(request, chat, owner, source, header):
    images, labels = source / 'images', source / 'labels'
    images.mkdir()
    labels.mkdir()
    for index, label in enumerate(('PE', 'PE', 'PP', 'PP')):
        stem = f'group-{index}'
        copy = images / (stem + '.hdr')
        copy.write_bytes(header.read_bytes())
        copy.with_suffix('.img').write_bytes(header.with_suffix('.img').read_bytes())
        annotation = {'source_hdr': str(copy), 'sample_id': stem, 'imageWidth': 8, 'imageHeight': 8,
                      'shapes': [{'label': label, 'shape_type': 'rectangle', 'points': [[0, 0], [7, 7]]}]}
        (labels / (stem + '.json')).write_text(json.dumps(annotation), 'utf-8')
    with tool_provider(request, 'experiment', 'experiments.group_split_preview',
                       lambda _: {'images': ['S1'], 'annotations': ['S2']}):
        _, reply = chat(owner, f'原图在“{images}”，标注在“{labels}”，帮我划分训练集和测试集。')
    assert '分组交叉 0' in reply, reply
    _, reply = chat(owner, '确认保存划分')
    assert '已保存逐图划分清单' in reply, reply


def verify_startup_log(path):
    stages = ('import_app', 'create_app', 'uvicorn_bind', 'publish_handshake')
    events = [json.loads(line) for line in path.read_text('utf-8', errors='replace').splitlines()
              if line.startswith('{') and '"startup_stage_' in line]
    expected = [(stage, f'startup_stage_{event}') for stage in stages for event in ('started', 'finished')]
    assert [(entry['stage'], entry['event']) for entry in events] == expected, events
    elapsed = {}
    for entry in events[1::2]:
        assert entry['status'] == 'ok' and entry['elapsed_ms'] >= 0, entry
        elapsed[entry['stage']] = entry['elapsed_ms']
    return elapsed


def verify_csv_search(request, source, read_response):
    """Exercise packaged v3 adapters, all estimators and report recovery via HTTP."""
    import numpy as np
    methods = request('/api/v1/agent/csv-modeling/methods')
    assert methods['search']['configuration_version'] == 3, methods
    owner = request(SESSIONS, {})['id']
    rng = np.random.default_rng(42)
    config = dict(encoding='utf-8-sig', feature_columns=['a', 'b', 'c', 'd', 'e'],
                  storage_dtype='float64', precision='preserve', target_column='y',
                  target_kind='classification', target_dtype='utf8', target_unit=None,
                  sample_column=None, batch_column=None, source_column='source',
                  grouping_basis='source', grouping_scope_id='frozen-smoke',
                axis=dict(axis_kind='feature', feature_count=5, wavelengths=None, wavelength_unit=None,
                          names=list('abcde'), units=['unitless']*5, fingerprint_policy='definition_only', implementation=None, axis_sha256=None),
                  values=dict(stage='unknown', quantity='unknown', unit=None, scale=None, offset=None,
                              declaration_source='user', warnings=[]), missing_tokens=[''])
    for task in ('classification', 'regression'):
        lines = ['a,b,c,d,e,y,source']
        for group in range(12):
            for label in range(2):
                row = rng.normal(size=5) + label * np.array([1., 2., 0., -1., 2.])
                y = str(label) if task == 'classification' else str(float(row[0] + 2 * row[1]))
                lines.append(','.join([*(str(float(v)) for v in row), y, f'group-{group}']))
        path = source / (task + '.csv')
        raw = ('\n'.join(lines) + '\n').encode('utf-8')
        path.write_bytes(raw)
        mapping = {**config, 'target_kind': task, 'target_dtype': 'utf8' if task == 'classification' else 'float64'}
        prepared = request('/api/v1/agent/spectral-tables/prepare', dict(session_id=owner,
            client_request_id=str(uuid4()), source=dict(mode='external', path=str(path), source_sha256=sha256(raw).hexdigest()),
            name='Frozen ' + task, mapping=mapping, ordinary_without_complete_batches=True))
        assert prepared['review_token'], prepared
        table = request('/api/v1/agent/spectral-tables/commit', dict(session_id=owner,
            operation_ref=prepared['operation_ref'], review_token=prepared['review_token']))['dataset']
        prepared = request('/api/v1/agent/csv-modeling/prepare', dict(configuration_version=3, session_id=owner,
            client_request_id=str(uuid4()), table_id=table['id'], name='Frozen search ' + task,
            parameters=dict(task=task, split_mode='holdout', grouping='source', seed=42, test_fraction=0.25,
                training_order=['standard_scale'], search_model_mode='automatic', search_folds=3,
                search_preprocessing=[[], [dict(op='snv', params={})]], search_models=['pls', 'svm', 'rf'],
                search_components=[1], search_C=[1.0], search_trees=[5])))
        assert prepared['review_token'], prepared
        grant = dict(session_id=owner, operation_ref=prepared['operation_ref'], review_token=prepared['review_token'])
        completed = request('/api/v1/agent/csv-modeling/commit', grant)
        assert completed['task']['status'] == 'succeeded', completed
        identifier = completed['run']['id']
        result = request('/api/v1/agent/csv-modeling/result', dict(session_id=owner, run_id=identifier))
        report = result['search']
        assert len(report['candidates']) == 6 and all(c['error'] is None for c in report['candidates']), report
        assert report['test_used_for_selection'] is False
        test_rows = set(report['test_row_ids'])
        for fold in report['folds']:
            assert not (set(fold['train_row_ids']) | set(fold['validation_row_ids'])) & test_rows
        assert request(f'/api/v1/agent/csv-modeling/sessions/{owner}/runs/{identifier}/files/search.json') == report
        assert request('/api/v1/agent/csv-modeling/commit', grant)['task']['task_id'] == completed['task']['task_id']
        assert request('/api/v1/agent/csv-modeling/current', dict(session_id=owner))['current']['run']['id'] == identifier
        verify_csv_prediction(request,read_response,source,owner,identifier,lines,config)
    return 'passed'


def verify_local_model(request, project, source):
    from create_local_example import create_example
    import numpy as np
    from spectral.io import envi
    from uuid import uuid4

    datasets = '/api/v1/datasets/'
    current = '/api/v1/preprocess/current'
    labels = [request('/api/v1/labels', dict(project_id=project, name=name, color_hex=color))['id']
              for name, color in [('材料A', '#167d95'), ('材料B', '#da7136')]]
    assert request('/api/v1/labels', dict(project_id=project, name='材料a', color_hex='#000000'))['id'] == labels[0]
    old = create_example(source / 'batch')
    cubes = [row['id'] for row in request(datasets+'import', dict(path=str(old), project_id=project))['datasets']]
    assert len(cubes) == 4
    recipe = request(current)['recipes'][0]['id']
    for cube in cubes:
        for i, label in enumerate(labels):
            row = 4 * i
            request(datasets+cube+'/annotations/regions', dict(action='confirm', label_id=label,
                    geometry=dict(polygon=[[row,0],[row,7],[row+3,7],[row+3,0]])))
        request(datasets+cube+'/annotations/save', {})
        run = request(current+'/datasets/'+cube+'/run', dict(recipe_id=recipe))
        assert run['status'] == 'succeeded', run
    members = [row for row in request(current)['members'] if row['cube_id'] in cubes]
    assert all(row['run_id'] and row['annotation_id'] for row in members)
    new = source / 'moved-batch'
    old.rename(new)
    body = dict(project_id=project, cube_ids=cubes, path=str(new), directory=True)
    preview = request(datasets+'relink', body)
    assert all(row['level']=='full' for row in preview['items']), preview
    assert request(datasets+'relink', dict(body, preview_token=preview['preview_token']))['applied'] == cubes
    assert members == [row for row in request(current)['members'] if row['cube_id'] in cubes]
    field = request('/api/v1/labels', dict(project_id=project,
        schema=dict(name='含水量', tree_path='含水量', field_type='continuous', unit='%')))
    assert field['field_type']=='continuous' and field['unit']=='%'
    model = dict(task='classification', target='label', cv_strategy='group_kfold', cv_folds=3, seed=17,
                 evaluation_protocol='nested_group_cv', cube_ids=[row['cube_id'] for row in members],
                 annotation_version_ids=[row['annotation_id'] for row in members],
                 preprocess_run_ids=[row['run_id'] for row in members],
                 sample_groups={cube:str(i) for i,cube in enumerate(cubes)})
    result = request('/api/v1/models/runs/preflight', model)
    assert result['status']=='succeeded', result['leak_report'].get('near_duplicate_spectra')
    job_path = '/api/v1/models/training-jobs/'+str(uuid4())
    job = request(job_path, dict(model, split_strategy='none', confidence_threshold=0), method='PUT')
    deadline = time.monotonic()+90
    while job['status'] in ('queued','running') and time.monotonic() < deadline:
        time.sleep(.3)
        job = request(job_path)
    assert job['status']=='succeeded', job
    result = request('/api/v1/models/runs/'+job['run_id'])
    assert result['status']=='succeeded', result

    big = source / 'large.hdr'
    envi.save_image(str(big), np.zeros((512, 512, 9), dtype=np.float32), ext='.img')
    cube = request(datasets+'import', dict(project_id=project, path=str(big)))['datasets'][0]['id']
    big.rename(new/big.name)
    big.with_suffix('.img').rename(new/'large.img')
    body.update(cube_ids=[cube])
    preview = request(datasets+'relink', body)
    assert preview['items'][0]['level']=='sample', preview
    body.update(preview_token=preview['preview_token'])
    try:
        request(datasets+'relink', body)
    except RuntimeError as error:
        assert 'RELINK_CONFIRM' in str(error), error
    else:
        raise AssertionError('sampled sources require explicit confirmation')
    assert request(datasets+'relink', dict(body, accept_partial=True))['applied']==[cube]


def verify_relink(request, project, other_project, header, cube):
    api = '/api/v1/datasets/'
    data = header.with_suffix('.img')
    folder = header.parent / '换盘'
    folder.mkdir()
    moved = folder / header.name
    target = folder / data.name
    body = dict(project_id=project, cube_ids=[cube], path=str(moved), directory=False)

    def reject(payload, code):
        try:
            request(api+'relink', payload)
        except RuntimeError as error:
            assert code in str(error), error
        else:
            raise AssertionError(f'Expected {code}')

    reject(dict(body, project_id=other_project), 'RESOURCE_NOT_FOUND')
    header.rename(moved)
    assert request(api+'relink', body)['items'][0]['level'] == 'blocked'
    data.rename(target)
    original = target.read_bytes()
    preview = request(api+'relink', body)
    assert preview['items'][0]['level'] == 'full', preview
    assert request(api+cube)['dataset']['header_path'] == str(header)
    target.write_bytes(bytes([original[0] ^ 1]) + original[1:])
    reject(dict(body, preview_token=preview['preview_token']), 'RELINK_STALE')
    assert request(api+'relink', body)['items'][0]['level'] == 'blocked'
    target.write_bytes(original)
    preview = request(api+'relink', body)
    assert request(api+'relink', dict(body, preview_token=preview['preview_token']))['applied'] == [cube]
    assert request(api+cube)['dataset']['header_path'] == str(moved)
    assert request(api+cube+'/preview?band=0')['width'] == 8
    moved.rename(header)
    target.rename(data)
    body.update(directory=True, path=str(header.parent))
    preview = request(api+'relink', body)
    assert request(api+'relink', dict(body, preview_token=preview['preview_token']))['applied'] == [cube]
    assert request(api+'import', dict(project_id=project, path=str(header)))['datasets'][0]['id'] == cube


def verify_csv_prediction(request,read_response,source,owner,identifier,lines,config):
    """Actual frozen inference, publication, report download and independent replay."""
    import sys
    import csv
    from io import StringIO
    sys.path[:0]=[str(ROOT),str(ROOT/'src-python')]
    import joblib
    import numpy as np
    from spectrumagent.experiments.classifiers import responses_for
    # Reuse the model from a different chat without moving its original task.
    sid=request(SESSIONS,{})['id']
    models=request('/api/v1/agent/prediction/models',dict(session_id=sid))['models']
    descriptor=next(m for m in models if m['id']==identifier)
    matrix=np.asarray([[float(v) for v in line.split(',')[:5]] for line in lines[1:4]])
    path=source/('new-'+descriptor['task']+'.csv')
    path.write_text('a,b,c,d,e\n'+'\n'.join(','.join(map(str,row)) for row in matrix)+'\n','utf-8')
    ready=request('/api/v1/agent/prediction/prepare',dict(session_id=sid,client_request_id=str(uuid4()),model_id=identifier,
        name='Frozen saved model inference',source=dict(kind='csv',path=str(path)),
        mapping=dict(feature_columns=list('abcde'),axis=config['axis'],values=config['values'],input_level='raw',transform_fingerprint=descriptor['raw_transform'])))
    assert ready['review_token'],ready
    grant=dict(session_id=sid,operation_ref=ready['operation_ref'],review_token=ready['review_token'])
    done=request('/api/v1/agent/prediction/commit',grant);assert done['task']['status']=='succeeded',done
    result=request('/api/v1/agent/prediction/result',dict(session_id=sid,run_id=done['task']['task_id']))
    model=joblib.load(source.parent/'products'/descriptor['project_id']/'spectra'/'runs'/identifier/'model.joblib')
    X=model['pipeline'].transform(matrix)
    if model['task']=='classification':
        scores=responses_for(model['estimator'],'plsda' if model['model']=='pls' else model['model'],X,np.arange(len(model['classes'])))
        expected=model['label_encoder'].inverse_transform(np.argmax(scores,axis=1))
        assert [r['prediction'] for r in result['preview']]==expected.tolist()
        np.testing.assert_allclose([[float(r['score_'+str(i)]) for i in range(len(model['classes']))] for r in result['preview']],scores,rtol=1e-12,atol=1e-12)
    else:
        expected=np.asarray(model['estimator'].predict(X)).reshape(-1)
        np.testing.assert_allclose([float(r['prediction']) for r in result['preview']],expected,rtol=1e-12,atol=1e-12)
    assert result['record']['metrics'] is None and result['record']['fit_performed'] is False
    assert request('/api/v1/agent/prediction/commit',grant)['task']['task_id']==done['task']['task_id']
    base=f"/api/v1/agent/prediction/sessions/{sid}/runs/{done['task']['task_id']}/files/"
    assert '未提供真值' in read_response(base+'report.html')
    exported=list(csv.DictReader(StringIO(read_response(base+'predictions.csv').lstrip('\ufeff'))))
    assert len(exported)==3 and all(not r['sample_id'] for r in exported)


def verify(executable, output):
    output.mkdir(parents=True,exist_ok=False)
    # Release paths are deliberately descriptive. Keep synthetic runtime data
    # short and outside the system temp directory, which the engine uses as a
    # writable root and cannot register as a read-only data source.
    workspace = TemporaryDirectory(prefix='.tmp-smoke-', dir=ROOT)
    try:
        run_checks(executable, output, Path(workspace.name))
    finally:
        # On Windows the venv launcher can exit before its Python child has
        # finished releasing SQLite handles.
        for attempt in range(12):
            try:
                workspace.cleanup()
                break
            except PermissionError:
                if attempt == 11:
                    raise
                time.sleep(0.25)


def run_checks(executable, output, runtime):
    command = [str(executable)] if executable is not None else [sys.executable, '-B', '-m', 'backend']
    prefix = 'frozen_' if executable is not None else 'source_'
    env={**os.environ,'SPECTRUMAGENT_DATA_ROOT':str(runtime/'app'),
         'SPECTRUMAGENT_PERMANENT_ROOT':str(runtime/'app'), 'PYTHONIOENCODING':'utf-8'}
    checks={'engine_mode': 'frozen' if executable is not None else 'source'}
    for diagnostic in ('geotiff','worker'):
        result=subprocess.run([*command,'--selfcheck-'+diagnostic],cwd=ROOT,env=env,capture_output=True,
                              text=True,encoding='utf-8',errors='replace',timeout=60)
        (output/(diagnostic+'.log')).write_text(result.stdout+result.stderr,'utf-8')
        assert result.returncode==0,(diagnostic,(result.stdout+result.stderr)[-2000:])
        checks[diagnostic]='passed'
    if executable is not None:
        package=executable.parent/'_internal'/'spectrumagent'
        source_package = ROOT / 'src-python' / 'spectrumagent'
        resources = list(source_package.rglob('*.json'))
        assert any(original.name == 'plastic.json' for original in resources)
        for original in resources:
            assert (package/original.relative_to(source_package)).read_bytes()==original.read_bytes()
        checks['package_json']='passed'
        for original in source_package.rglob('*.py'):
            assert (package/original.relative_to(source_package)).read_bytes()==original.read_bytes()
        checks['implementation_sources']='passed'
    import numpy as np
    from spectral.io import envi
    from sklearn.cross_decomposition import PLSRegression
    from sklearn.preprocessing import StandardScaler
    source=runtime/'source';source.mkdir()
    waves=np.arange(1100,1145,5,dtype=float)
    rng=np.random.default_rng(123)
    rows={}
    for role,count in (('train',36),('test',18)):
        X=rng.normal(size=(count,len(waves)))+(0 if role=='train' else 20)
        y=np.tile([1,2],count//2)
        groups = {'objects': np.repeat(np.arange(6), 6)} if role == 'train' else {}
        np.savez(source/(role+'.npz'),X=X,y=y,wavelengths_nm=waves,**groups)
        rows[role]=(X,y)
    header=source/'tiny.hdr'
    envi.save_image(str(header),rng.uniform(.1,.8,(8,8,len(waves))).astype(np.float32),
                    metadata={'wavelength': waves.tolist(), 'wavelength units': 'Nanometers'}, ext='.img')
    started=time.perf_counter()
    with (output/'engine.log').open('w',encoding='utf-8') as log:
        process=subprocess.Popen(command,cwd=ROOT,env=env,stdout=log,stderr=subprocess.STDOUT,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    try:
        handshake=runtime/'app'/'run'/'handshake.json'
        deadline=time.perf_counter()+45
        while not handshake.exists():
            assert process.poll() is None, f'engine exited before handshake; see {output/"engine.log"}'
            if time.perf_counter()>deadline:raise TimeoutError(f'engine handshake; see {output/"engine.log"}')
            time.sleep(.05)
        checks['fresh_process_ready_s']=time.perf_counter()-started
        identity=json.loads(handshake.read_text('utf-8'))
        def read_response(path, body=None, method=None):
            req=urllib.request.Request(f"http://127.0.0.1:{identity['port']}"+path,
                data=None if body is None else json.dumps(body).encode('utf-8'),
                headers={'Authorization':'Bearer '+identity['token'],'Content-Type':'application/json'}, method=method)
            try:
                with urllib.request.urlopen(req,timeout=90) as response:
                    return response.read().decode('utf-8')
            except urllib.error.HTTPError as error:
                raise RuntimeError(f'{path}: HTTP {error.code}: {error.read().decode("utf-8")}') from error

        def request(path, body=None, method=None):
            return json.loads(read_response(path, body, method))

        def chat(session, content):
            raw = read_response(f'{SESSIONS}/{session}/messages', {'content': content, 'request_id': str(uuid4())})
            summary, reply = {}, ''
            for block in raw.split('\n\n'):
                if not block.strip():
                    continue
                event, data = block.split('\n', 1)
                data = json.loads(data.removeprefix('data: '))
                assert event != 'event: error', data
                if event == 'event: step':
                    summary.update(data['result_summary'])
                elif event in {'event: done', 'event: clarify'}:
                    reply = data.get('content', data.get('question', ''))
            assert reply, raw
            return summary, reply

        assert request('/health')['boot_id'] == identity['boot_id']
        checks['startup_stage_ms'] = verify_startup_log(output / 'engine.log')
        checks['startup_logging'] = 'passed'
        assert request('/smoke')['bands'] == 8
        checks['deferred_smoke_sample'] = 'passed'
        local_project = request('/api/v1/agent/projects', {'name': 'Local smoke'})
        local_products = runtime / 'app' / 'projects' / local_project['id']
        assert local_products.is_dir()
        checks['project_default_directory'] = 'passed'
        project = request('/api/v1/agent/projects', dict(name='Smoke experiment', output_root=str(runtime / 'products')))
        assert (runtime / 'products' / project['id']).is_dir()
        request(f"/api/v1/agent/projects/{project['id']}/current", {}, method='PUT')
        owner = verify_sessions(request)
        checks['multi_session'] = 'passed'
        config={'name':'Numerical check',**{role:{'kind':'npz','paths':[str(source/(role+'.npz'))],
            'spectra_key':'X','labels_key':'y','wavelengths_key':'wavelengths_nm','input_stage':'neighborhood_mean',
            'neighborhood':3,'evaluation_unit':'center_pixel'} for role in ('train','test')},
            'wavelengths_nm':waves.tolist(),'classes':{1:'A',2:'B'},'preprocessing':[{'op':'standard_scale'}],
            'model':{'n_components':2,'scale':False,'max_iter':1000},'test_usage':'independent_test'}
        config['train']['groups_key'] = 'objects'
        experiment=request('/api/v1/experiments/run',config)
        assert experiment['status']=='succeeded'
        model=PLSRegression(n_components=2,scale=False,max_iter=1000)
        scaler=StandardScaler().fit(rows['train'][0])
        model.fit(scaler.transform(rows['train'][0]),(rows['train'][1][:,None]==[1,2]).astype(float))
        expected=model.predict(scaler.transform(rows['test'][0]))
        folder=runtime/'products'/project['id']/'experiments'/experiment['experiment_id']
        with np.load(folder/'test_predictions.npz') as archive:
            np.testing.assert_allclose(archive['responses'],expected,rtol=1e-12,atol=1e-12)
        assert (folder/'report.html').is_file() and list(folder.glob('*.png'))
        checks[prefix+'pls_and_png_report']='passed'
        import_path = '/api/v1/datasets/import'
        before = request('/api/v1/datasets/catalog')['total']
        try:
            request(import_path, {'path': str(header), 'project_id': local_project['id']})
        except RuntimeError as error:
            assert 'HTTP 404' in str(error) and 'RESOURCE_NOT_FOUND' in str(error), error
        else:
            raise AssertionError('stale project import must be rejected')
        assert request('/api/v1/datasets/catalog')['total'] == before
        imported = request(import_path, {'path': str(header), 'project_id': project['id']})
        checks['project_scoped_import'] = 'passed'
        cube=imported['datasets'][0]['id']
        if executable is None:
            verify_relink(request, project['id'], local_project['id'], header, cube)
            checks['source_relink'] = 'passed'
        prepared=request(f'/api/v1/datasets/{cube}/superpixels',{'n_segments':8,'compactness':.5,'pca_components':5})
        assert prepared['superpixel_count']>0
        checks[prefix+'pca_slic']='passed'
        verify_inference(request, chat, owner, experiment['experiment_id'], header, folder)
        checks[prefix+'envi_inference_and_offline_report'] = 'passed'
        verify_study(request, chat, owner, experiment['experiment_id'])
        checks[prefix+'study'] = 'passed'
        split_owner = request(SESSIONS, {})['id']
        verify_milp(request, chat, split_owner, source, header)
        checks[prefix+'group_split_milp'] = 'passed'
        checks[prefix+'csv_joint_search_classification_and_regression'] = verify_csv_search(request, source, read_response)
        checks[prefix+'saved_csv_prediction_classification_regression_report'] = 'passed'
        if executable is None:
            verify_local_model(request, project['id'], source)
            checks['source_labels_batch_relink_local_classification'] = 'passed'
    finally:
        process.terminate()
        try:process.wait(10)
        except subprocess.TimeoutExpired:process.kill();process.wait()
    if executable is not None:
        checks['payload_bytes']=sum(p.stat().st_size for p in executable.parent.rglob('*') if p.is_file())
    (output/'checks.json').write_text(json.dumps(checks,indent=2),'utf-8')
    print(json.dumps(checks),flush=True)


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    engine = parser.add_mutually_exclusive_group(required=True)
    engine.add_argument('executable', nargs='?', type=Path, help='frozen app.exe')
    engine.add_argument('--source', action='store_true', help='run the source engine with this interpreter')
    parser.add_argument('output',type=Path,help='new directory for check results and logs')
    args = parser.parse_args()
    verify(args.executable.resolve() if args.executable else None, args.output.resolve())
