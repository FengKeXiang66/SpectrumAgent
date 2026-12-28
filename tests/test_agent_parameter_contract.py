"""Cross-check the Agent's editable and queryable fields against execution schemas."""
from copy import deepcopy
from typing import get_args

import pytest
from pydantic import TypeAdapter, ValidationError

from spectrumagent.agent.tools import _parameters
from spectrumagent.agent.tools import experiments as tools, inference as predictions
from spectrumagent.experiments import inference, schema, workspace_parameters as rules
from spectrumagent.experiments.workspace_plan import compose, parameters


def variants(union, key):
    return {get_args(model.model_fields[key].annotation)[0]: model for model in get_args(get_args(union)[0])}


def workspace():
    return dict(train=dict(kind='roi_images', neighborhood=1, members=[]), workspace_selection=[{}],
                wavelengths_nm=list(range(950, 980)), preprocessing=[], model={'kind':'lda'})


def test_edit_query_and_preflight_share_the_executable_catalog():
    steps = variants(schema.Step, 'op')
    models = variants(schema.ClassifierConfig, 'kind')
    editable = variants(tools.PreprocessingStep, 'op')
    query = _parameters(TypeAdapter(tools.ParameterQuery))['properties']
    assert set(editable) == set(steps) == set(query['op']['anyOf'][0]['enum'])
    assert set(models) == set(_parameters(TypeAdapter(tools.ModelDraft))['properties']['kind']['anyOf'][0]['enum'])
    # Image annotations supply classes. Continuous targets are matrix/table-only.
    classifiers = {k:v for k,v in models.items() if k not in ('plsr','svr','rfr')}
    assert rules.MODELS == classifiers
    assert set(query['model']['anyOf'][0]['enum']) == set(classifiers)
    for name, step in steps.items():
        assert editable[name].model_fields.keys() == step.model_fields.keys()
        doc = workspace()
        result = rules.describe(deepcopy(doc), doc, {}, tools.ParameterQuery(topic='preprocessing', op=name))
        # Hypothetical steps can still lack required values. Check the returned parameters.
        assert result['op'] == name
        assert {k[6:] for k in result if k.startswith('param_')} == step.model_fields.keys() - {'op'}
    for name, model in classifiers.items():
        assert model.model_fields.keys() <= tools.ModelDraft.model_fields.keys()
        doc = workspace()
        result = rules.describe(deepcopy(doc), doc, {}, tools.ParameterQuery(topic='model', model=name))
        assert result['model'] == name
        assert {k[6:] for k in result if k.startswith('param_')} == model.model_fields.keys() - {'kind'}


def test_lda_preview_and_default_lookup_match_training():
    original = dict(workspace(), model=dict(kind='svm', kernel='rbf', C=1))
    changes = tools.WorkspaceChanges(model={'kind':'lda'}).model_dump(exclude_unset=True)
    params = parameters(original, {}, changes)
    candidate, error = compose(original, params)
    assert error is None
    assert not rules.inspect(candidate, original, params).issues
    for key in ('solver', 'shrinkage'):
        lookup = tools.ParameterQuery(topic='model', field=key, target='candidate', plan_ref='P123456789abc')
        result = rules.describe(candidate, original, params, lookup)
        assert result['candidate'] == result['default'] == getattr(schema.ShrinkageLDAConfig(), key)
    assert original['model']['kind'] == 'svm'


@pytest.mark.parametrize('draft, executable, fields', [
    (tools.QualityDraft, schema.Quality, ('min_std','max_zero_fraction')),
    (tools.ImageDraft, schema.ImageInput, ('mapping_window_nm','nearest_tolerance_nm','neighborhood',
                                          'sampling_seed','max_per_class','sampling_stride','erosion_radius')),
    (tools.ArchiveDraft, schema.ArchiveInput, ('neighborhood',)),
    (predictions.NPZDraft, inference.NPZInference, ('neighborhood',)),
    (predictions.CsvDraft, inference.CsvInference, ('neighborhood',)),
    (predictions.ENVIDraft, inference.ENVIInference, ('mapping_window_nm','nearest_tolerance_nm')),
    (predictions.BrightnessDraft, inference.BrightnessEdges,
     ('left_min','right_min','edge_search_columns','edge_bad_fraction','wavelengths_nm')),
])
def test_partial_edits_expose_execution_bounds_without_losing_clear(draft, executable, fields):
    props = _parameters(TypeAdapter(draft))['properties']
    for key in fields:
        actual, clear = props[key]['anyOf']
        assert clear == {'type':'null'}
        expected = executable.model_json_schema()['properties'][key]
        for constraint in ('minimum','maximum','exclusiveMinimum','exclusiveMaximum','minItems'):
            assert actual.get(constraint) == expected.get('anyOf',[expected])[0].get(constraint), key


def test_numeric_correction_preserves_omitted_and_explicit_clear():
    draft = dict(kind='roi_images', mapping_window_nm=2, nearest_tolerance_nm=0)
    assert tools.ImageDraft(**draft).model_dump(exclude_unset=True) == draft
    clear = tools.ImageDraft(**draft, max_per_class=None, sampling_seed=None)
    assert clear.model_dump(exclude_unset=True) == dict(draft, max_per_class=None, sampling_seed=None)
    with pytest.raises(ValidationError):
        tools.ImageDraft(**draft, quality={'max_zero_fraction':1.1})
    with pytest.raises(ValidationError):
        predictions.ENVIDraft(kind='envi', mapping_window_nm=0)
    assert predictions.ENVIDraft(kind='envi', nearest_tolerance_nm=0).nearest_tolerance_nm == 0
