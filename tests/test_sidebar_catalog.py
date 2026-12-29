"""No engine, provider, workspace or app credentials needed."""
from collections import Counter
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from spectrumagent import sidebar_catalog as sidebar
from spectrumagent.agent.tool_policy import Caller, V2_POLICIES
from spectrumagent.api.preprocess import make_router
from spectrumagent.experiments.schema import ExperimentConfig
from spectrumagent.operator_catalog import catalog, ADAPTERS
from spectrumagent.sidebar_labels import MODELS, OPERATORS
from spectrumagent.sidebar_services import SERVICES, INTERNAL


def test_policy_coverage_is_explicit_and_unique():
    mapped = [name for *_, names in SERVICES for name in names.split()] + list(INTERNAL)
    assert Counter(mapped) == Counter(n for n, policy in V2_POLICIES.items() if not policy.hidden)
    data = sidebar.public_catalog()
    ids = [item['id'] for item in data['items']]
    assert len(ids) == len(set(ids))
    assert set(data['groups']) == {item['group'] for item in data['items']}
    for item in data['items']:
        for row in item.get('variants', [item]):
            assert not set(row['tools']).intersection(INTERNAL)
            policies = [V2_POLICIES[name] for name in row['tools']]
            assert not any(p.hidden for p in policies)
            assert row['model'] == any(Caller.MODEL in p.access.callers for p in policies)
            assert row['confirm'] == any(p.numerical or p.human_check for p in policies)
    numerical = next(i for i in data['items'] if 'modeling.infer' in i.get('tools', []))
    assert numerical['confirm'] and not numerical['model']


def test_operator_and_model_coverage_matches_live_registries():
    items = sidebar.public_catalog()['items']
    families = {i['id']: i['variants'] for i in items if 'variants' in i}
    assert set(families) == {'spectral.' + k for k in OPERATORS}
    assert set(ADAPTERS) == set(sidebar.SCENES)
    rows = catalog()

    def key(v):
        return v['canonical_id'], v['adapter'], v['implementation_version'], json.dumps(v['selector'], sort_keys=True)

    actual = [v for choices in families.values() for v in choices]
    assert Counter(map(key, actual)) == Counter(key(dict(**r['identity'], selector=r['selector'])) for r in rows)
    by_id = {key(v): v for v in actual}
    for row in rows:
        variant = by_id[key(dict(**row['identity'], selector=row['selector']))]
        assert variant['registration'] == row['adapter']
        assert variant['principle'] and (variant['destination'] or variant['note'])
        if not row['capabilities']['execute']['available'] or variant['path']=='preprocess.matrix':
            assert not variant['destination'] and not variant['model']
        if variant['path'] == 'preprocess.image_run':
            assert variant['model'] == row['publication']['agent']
    models = {i['id'].split('.')[1]: i for i in items if 'task' in i}
    schema = ExperimentConfig.model_json_schema()
    mapping = schema['properties']['model']['discriminator']['mapping']
    assert set(mapping) == set(models) == set(MODELS)
    for kind, ref in mapping.items():
        config = schema['$defs'][ref.split('/')[-1]]
        assert models[kind]['schema'].get('required', []) == config.get('required', [])
        assert models[kind]['schema']['properties'].keys() == config['properties'].keys()
    assert models['cnn1d']['schema']['properties']['conv_channels']['default']
    snv = {v['path']: v for v in families['spectral.snv']}
    assert 'ddof=0' in snv['preprocess.image_run']['principle']
    assert 'ddof' not in snv['preprocess.image_run']['schema']['properties']
    assert snv['experiments.pipeline']['schema']['properties']['ddof']['default'] == 1
    assert {v['selector']['derivative'] for v in families['spectral.savgol_derivative']
            if v['path']=='experiments.pipeline'} == {1, 2}


def test_stateless_read_and_empty_registry(monkeypatch):
    app = FastAPI()
    app.include_router(make_router(SimpleNamespace(recipes=None, drafts=None), None))
    client = TestClient(app)
    url = '/api/v1/preprocess/sidebar-catalog'
    response = client.get(url)
    assert response.status_code == 200
    assert response.json()['authority'] == 'advisory_only'
    assert 'entrypoint' not in response.text and 'execution_entry' not in response.text
    assert client.post(url).status_code == 405
    snapshot = Path(__file__).parents[1]/'src-python/spectrumagent/api/openapi.json'
    assert app.openapi()['paths'][url] == json.loads(snapshot.read_bytes())['paths'][url]
    monkeypatch.setattr(sidebar, 'catalog', lambda: [])
    assert not any('variants' in row for row in client.get(url).json()['items'])
    monkeypatch.setattr(sidebar, '_models', lambda: [])
    monkeypatch.setattr(sidebar, 'V2_POLICIES', {})
    monkeypatch.setattr(sidebar, 'PAGES', ())
    assert client.get(url).json()['items'] == []
