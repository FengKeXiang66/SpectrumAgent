"""Public, stateless help for the desktop. No session, ToolOffer or execution API."""
from typing import get_args

from .agent.tool_policy import Caller, V2_POLICIES
from .experiments.schema import ClassifierConfig, ExperimentConfig, StudySpec
from .extraction.sampling import SamplingDraft
from .operator_catalog import catalog, parameter_model
from .sidebar_labels import GROUPS, MODEL, MODELS, OPERATORS
from .sidebar_services import PAGES, SERVICES

SCENES = {
    'preprocess.image_run': ('影像配方', '选择影像，核对已保存的标注和配方。'),
    'preprocess.matrix': ('纯矩阵内核', '需要调用方提供光谱矩阵。'),
    'modeling.regression': ('工作台回归', '需要样品、连续目标与训练划分。'),
    'modeling.classification': ('工作台分类', '需要类别、已标注影像与训练划分。'),
    'experiments.pipeline': ('实验训练', '需要训练草稿及相应的光谱、标签或连续目标。'),
    'spectral_tables.preprocess': ('历史表格预处理', '历史表格只读。'),
    'spectral_tables.modeling': ('历史表格建模', '历史表格只读。'),
    'extraction.image': ('影像取谱', '需要固定的已保存标注、对应原图和有效区域。'),
    'csv.preprocess': ('项目 CSV', '需要已登记的 CSV，核对物理量、波长轴和处理顺序。'),
}


def _policy(names):
    visible = [V2_POLICIES[n] for n in names if n in V2_POLICIES and not V2_POLICIES[n].hidden]
    return dict(tools=[p.name for p in visible],
                model=any(Caller.MODEL in p.access.callers for p in visible),
                confirm=any(p.human_check or p.numerical for p in visible))


def _schema(cls, schema):
    # Pydantic omits factory defaults (e.g. CNN channels) from JSON Schema.
    for key, field in cls.model_fields.items():
        if field.default_factory and key in schema['properties']:
            schema['properties'][key]['default'] = field.get_default(call_default_factory=True)
    return schema


def _variant(row):
    path = row['adapter'].rsplit('.', 1)[0]
    scene, requires = SCENES[path]
    publication = row['publication']
    cap = row['capabilities']['execute']
    semantics = row['semantics']
    destination, names, note = None, [], ''
    if not cap['available']:
        note = '；'.join(cap['reasons']) or '此实现未开放'
    elif path == 'preprocess.image_run' and publication.get('recipe_editor'):
        destination = 'recipe'
        if publication.get('agent'):
            names = ['preprocess.draft_update']
    elif path == 'experiments.pipeline' and publication.get('agent'):
        destination, names = 'training', ['experiments.draft_update']
    elif path == 'csv.preprocess':
        destination = 'tables'
    elif path == 'extraction.image':
        if row['op'] in get_args(SamplingDraft.model_fields['method'].annotation):
            destination = 'sampling'
        else:
            note = '当前采样卡未开放这一取谱方式。'
    elif path == 'modeling.regression' and cap['available']:
        destination = 'regression'
    else:
        note = ('反射率标定由影像流程自动处理，不能重复加入配方。'
                if row['op'] == 'reflectance' and path == 'preprocess.image_run'
                else '该内核没有独立的公开编辑入口。')
    selector = row['selector']
    schema = _schema(parameter_model(path, row['op']), row['params_schema'])
    if row['op'] in ('sg_smooth', 'sg_derivative', 'savgol'):
        requires += '窗口须为奇数且大于多项式阶数。'
    if row['op'] == 'snv' and 'ddof' not in schema['properties']:
        requires += semantics['mathematics'].split('；zero_std')[0] + '。'
    if row['op'] == 'band_select':
        allowed, required, rule = {
            'explicit': (['wavelengths_nm', 'tolerance_nm'], ['wavelengths_nm'], '需至少两个不同的正波长。'),
            'spa': (['top_k'], ['top_k'], '需指定保留波段数。'),
            'vip': (['top_k', 'threshold', 'n_components'], [], '保留数量和阈值至少填写一项。'),
        }[selector['method']]
        schema['properties'] = {k: v for k, v in schema['properties'].items() if k in ['op', 'method', *allowed]}
        schema['required'] = [*schema.get('required', []), *required]
        requires += rule
    return dict(**row['identity'], registration=row['adapter'], selector=selector, scene=scene, path=path, requires=requires,
                schema=schema, principle=semantics['mathematics'], fit=semantics.get('fit_scope', 'per_spectrum_or_fixed_parameters'),
                output=semantics.get('output_axis', 'extracted_spectra'),
                checks=[item['rule'] for item in row['input_conditions']],
                reasons=cap['reasons'] if cap['available'] else [],
                destination=destination, note=note, **_policy(names))


def _models():
    for cls in get_args(get_args(ClassifierConfig)[0]):
        schema = _schema(cls, cls.model_json_schema())
        kind = schema['properties']['kind']['const']
        if kind not in MODELS:
            continue
        title, summary = MODELS[kind]
        regression = kind in ('plsr', 'svr', 'rfr')
        task = 'regression' if regression else 'classification'
        yield dict(id='model.' + kind, group=MODEL, title=title, summary=summary,
                   task=task, schema=schema, version=ExperimentConfig.model_fields['schema_version'].default,
                   requires='需要有限连续目标值及单位。' if regression else '需要至少两个类别和对应的训练标签。',
                   destination='training', **_policy(['experiments.draft_update']))


def _service_fields():
    # Only business parameters, never the complete agent input or reference schema.
    from .agent.tools.experiments import CsvImportDraft, CsvSplit
    from .agent.tools.interactive import Regression
    return {
        'experiments.study_prepare': (StudySpec, 'folds seed profiles normalizations model_kinds grouping evaluation_target'),
        'experiments.sampling_draft': (SamplingDraft, 'method target_kind export_npz step patch_size radius n_clusters'),
        'experiments.csv_import_draft': (CsvImportDraft, 'encoding delimiter header_row target_kind wavelength_unit values_stage'),
        'experiments.csv_split': (CsvSplit, 'test_fraction test_tail_per_class seed'),
        'modeling.regress': (Regression, 'split_strategy test_ratio cv_strategy cv_folds seed n_components max_components'),
    }


def public_catalog():
    families = {}
    for row in catalog():
        key = row['identity']['canonical_id']
        label = OPERATORS.get(key.removeprefix('spectral.'))
        if not label or row['adapter'].rsplit('.', 1)[0] not in SCENES:
            continue
        group, title, summary = label
        family = families.setdefault(key, dict(id=key, group=group, title=title, summary=summary, variants=[]))
        family['variants'].append(_variant(row))
    items = [*families.values(), *_models()]
    fields = _service_fields()
    for group, title, summary, destination, names in SERVICES:
        policy = _policy(names.split())
        if policy['tools']:
            item = dict(id='service.' + names.split()[0], group=group, title=title,
                        summary=summary, destination=destination, **policy)
            for name in policy['tools']:
                if name in fields:
                    cls, keys = fields[name]
                    properties = cls.model_json_schema()['properties']
                    item['schema'] = dict(properties={k: properties[k] for k in keys.split()})
                    item['parameter_source'] = name
            items.append(item)
    for group, destination, title, summary in PAGES:
        items.append(dict(id='page.' + destination, group=group, title=title,
                          summary=summary, destination=destination, **_policy([])))
    return dict(version=1, authority='advisory_only', groups=GROUPS, items=items)
