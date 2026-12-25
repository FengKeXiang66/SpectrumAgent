"""Project read capability, never a grant to operate another chat's task.

Only the registered training artifact reader may establish joblib trust. The
caller supplied model id is never interpreted as a path.
"""
from contextlib import contextmanager, ExitStack
from io import BytesIO
import platform
import joblib
import numpy as np
from backend.database import connect_database
from spectrumagent.tasks import Caller
from spectrumagent.tasks.service import digest
from spectrumagent.csv_store.store import fail, json_value, bounded
from spectrumagent.contracts.schema_v2 import axis_definition
from spectrumagent.experiments.classifiers import SCORE_DEFINITIONS, responses_for

# Raw SHA-256 of experiments/classifiers.py in Git, LF and CRLF respectively.
# cd3111c^ (a4f2428)
_CLASSIFIERS_BEFORE_SVM_CAP = frozenset({
    '9dac7252fc0bdb6db2ac4eb31567c58e483d02a2dff8a7e5f656723094428c7b',
    '2a5b1901665660a019d45c47bbd5ff1e88c2ef2f58790f8fb12d47abe1fbf607',
})
# cd3111c (5f867ee) only caps fitting.
_CLASSIFIERS_WITH_SVM_CAP = frozenset({
    '2aace02f549990f1fbfe29789c1331b26d15f9d526f658dbf03a26b602fe88b7',
    '9c4c67acece5611c1d03e9e8d23b50c1bae98ea90a757e5f52c97dbb76deb761',
})
# 8f7ad21 (86a6a14) adds the separate cnn1d response branch.
_CLASSIFIERS_WITH_CNN = frozenset({
    'de335fce4bf39a3c10be9b1c476ee42ca7ff79f191cf90907be87a7bee7e3f8a',
    'f11a9d6baf7d45bee56fdc5994590668b81d855720512eaed6a710cbb3a6edc5',
})
# 57cfc62 (abe70df) adds a disjoint plsr/svr/rfr branch.
_CLASSIFIERS_WITH_REGRESSION = frozenset({
    '6fef404bad62f89b2f9814c3c71744e6701386bda7dab12e502d20e16bdda8f6',
    '6e3dc582e179e812dec31f5ccd23de6d5ac5872d3d6e5ed15745f574a15c9073',
})
# Linear SVM switched to LinearSVC(dual='auto') and SVC cache_size raised; SVC responses unchanged.
_CLASSIFIERS_WITH_LINEAR_SVC = frozenset({
    'cac9a95505a822849b575070083b13cf5e622658fb48c48e4905d1c58fff62c9',
    '4214b4a6ccec5db6336aadd8f298b12d4bc5b7f26e5dbfa691c87d89228599a2',
})

# Each pair lists the deployed source and the saved sources it can read.
# Within one revision only the line endings may differ.
_CLASSIFIER_READERS = (
    (_CLASSIFIERS_BEFORE_SVM_CAP, _CLASSIFIERS_BEFORE_SVM_CAP),
    (_CLASSIFIERS_WITH_SVM_CAP, _CLASSIFIERS_BEFORE_SVM_CAP | _CLASSIFIERS_WITH_SVM_CAP),
    (_CLASSIFIERS_WITH_CNN, _CLASSIFIERS_BEFORE_SVM_CAP | _CLASSIFIERS_WITH_SVM_CAP | _CLASSIFIERS_WITH_CNN),
    (_CLASSIFIERS_WITH_REGRESSION, _CLASSIFIERS_BEFORE_SVM_CAP | _CLASSIFIERS_WITH_SVM_CAP
     | _CLASSIFIERS_WITH_CNN | _CLASSIFIERS_WITH_REGRESSION),
    (_CLASSIFIERS_WITH_LINEAR_SVC, _CLASSIFIERS_BEFORE_SVM_CAP | _CLASSIFIERS_WITH_SVM_CAP
     | _CLASSIFIERS_WITH_CNN | _CLASSIFIERS_WITH_REGRESSION | _CLASSIFIERS_WITH_LINEAR_SVC),
)

_FITTED_SOURCES = frozenset({'engine_v2.py', 'split.py', 'training_split.py', 'training_models.py',
                             'training_state.py', 'classifiers.py', 'pipeline.py'})
_IMPLEMENTATION_FILES = {
    'csv-model/1': frozenset({'engine.py', 'split.py', 'classifiers.py'}),
    'csv-model/2': _FITTED_SOURCES,
    'csv-model/3': _FITTED_SOURCES | {'search_engine.py', 'search_split.py', 'search_models.py'},
}


def _historical_classifier(detail, expected, current):
    """Use only pinned task artifacts to determine eligibility before loading."""
    if not any(current in readers and expected in saved for readers, saved in _CLASSIFIER_READERS):
        return None
    from sklearn.cross_decomposition import PLSRegression
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.svm import SVC

    record, training, evaluation = detail['record'], detail['training'], detail['evaluation']
    name = record.get('model')
    config = training.get('config')
    if (name not in ('pls', 'svm', 'rf') or not isinstance(config, dict)
            or config.get('model') != name or evaluation.get('protocol') != record['protocol']
            or any(item.get('task') != 'classification' for item in (record, config, evaluation))
            or not record.get('classes') or evaluation.get('classes') != record['classes']):
        return None
    estimator = {'pls': PLSRegression, 'svm': SVC, 'rf': RandomForestClassifier}[name]
    score = SCORE_DEFINITIONS['plsda' if name == 'pls' else name]
    if (training.get('estimator_class') != estimator.__module__ + '.' + estimator.__qualname__
            or record.get('score_definition') != score or evaluation.get('score_definition') != score):
        return None
    return estimator


def _check_implementations(detail):
    from hashlib import sha256
    from pathlib import Path

    package = Path(__file__).parents[1]
    training = detail['training']
    hashes = training.get('implementation_sha256') if isinstance(training, dict) else None
    required = _IMPLEMENTATION_FILES.get(detail['record']['protocol'])
    message = '训练实现与当前后端不同，不能静默改变处理行为'
    if not isinstance(hashes, dict) or hashes.keys() != required:
        fail(message, 'PREDICTION_IMPLEMENTATION')
    compatible_type = None
    for name, expected in hashes.items():
        directory = 'experiments' if name in ('classifiers.py', 'pipeline.py') else 'csv_modeling'
        try:
            current = sha256((package / directory / name).read_bytes()).hexdigest()
        except OSError:
            fail(message, 'PREDICTION_IMPLEMENTATION')
        if current == expected:
            continue
        if name != 'classifiers.py' or not isinstance(expected, str):
            fail(message, 'PREDICTION_IMPLEMENTATION')
        compatible_type = _historical_classifier(detail, expected, current)
        if compatible_type is None:
            fail(message, 'PREDICTION_IMPLEMENTATION')
    return compatible_type


def same_axis(actual, expected):
    if actual.axis_kind == 'unknown' or expected.axis_kind == 'unknown':
        fail('轴定义未知，不能仅凭特征数量判定预测兼容', 'PREDICTION_AXIS_UNKNOWN')
    if axis_definition(actual) != axis_definition(expected):
        fail('特征含义、单位或顺序与模型入口不符', 'PREDICTION_AXIS_MISMATCH')


def ancestry(store, data):
    """A verified linear, stateless CSV chain, with each precision boundary kept."""
    from spectrumagent.csv_modeling.search_engine import preprocessing

    chain = []; seen = set()
    while True:
        key = data.record['id']
        if key in seen:
            fail('CSV 父链循环', 'PREDICTION_HISTORY')
        seen.add(key); chain.append(data)
        parents = getattr(data.metadata, 'parents', [])
        if not parents:
            break
        if len(parents) != 1 or parents[0].kind != 'data_model_v3':
            fail('上游处理缺少可重放的本地 CSV 父链', 'PREDICTION_HISTORY')
        data = store.read(parents[0].artifact_id, cache=False)
    chain.reverse()
    plans = []
    for parent, child in zip(chain, chain[1:]):
        before = parent.metadata.processing.steps
        after = child.metadata.processing.steps
        if after[:len(before)] != before or len(after) < len(before):
            fail('CSV 上游步骤不是可验证的追加链', 'PREDICTION_HISTORY')
        if len(after)==len(before):
            # A canonical re-publication may add an identity parent without
            # adding a computation. Prove equality, rather than replay twice.
            if (parent.metadata.axis!=child.metadata.axis or parent.metadata.values!=child.metadata.values
                    or parent.X.dtype!=child.X.dtype or not np.array_equal(parent.X,child.X,equal_nan=True)):
                fail('无新增步骤的父项改变了实际数值或特征定义','PREDICTION_HISTORY')
            continue
        steps = after[len(before):]; declarations = []
        for step in steps:
            op = step.operation.adapter.removeprefix('csv.preprocess.')
            if (step.operation.adapter != 'csv.preprocess.'+op or step.fit_state != 'not_required'
                    or step.operation.implementation_version != '1'):
                fail('上游包含不可重放的处理实现', 'PREDICTION_HISTORY')
            declarations.append(dict(op=op, params={k:v for k,v in step.params.items() if k not in ('op','source')}))
        plans.append((preprocessing(parent.metadata, declarations), child.metadata.matrix.storage_dtype,
                      child.metadata.axis.model_dump(mode='json')))
    return chain, plans


class Models:
    def __init__(self, modeling):
        self.modeling = modeling
        self.base = modeling.legacy

    def owner(self, caller, model_id):
        with connect_database(self.base.database) as db:
            self.base.protocol._scope(db, caller, writing=False)
            row = db.execute('SELECT session_id,document FROM spectral_table_run WHERE id=? AND project_id=?',
                             (model_id, caller.project_id)).fetchone()
            task = db.execute('SELECT document_json FROM business_operation_intent WHERE operation_id=? AND project_id=?',
                              (model_id, caller.project_id)).fetchone()
        if not row or not task or json_value(row[1].encode()).get('protocol') not in ('csv-model/1','csv-model/2','csv-model/3'):
            fail('当前项目没有此成功 CSV 模型', 'PREDICTION_MODEL_SCOPE')
        owner = Caller.model_validate(json_value(task[0].encode())['intent']['caller'])
        if owner.project_id != caller.project_id or owner.session_id != row[0]:
            fail('原训练任务与模型归属不符', 'PREDICTION_MODEL_SCOPE')
        return owner

    @contextmanager
    def locked(self, caller, model_id):
        import scipy
        import sklearn
        from spectrumagent.csv_modeling.training_state import restore
        from spectrumagent.csv_modeling.search_engine import preprocessing

        owner = self.owner(caller, model_id)
        artifacts = self.modeling.artifacts_for(owner, model_id)
        context = artifacts.context(owner, model_id)
        with artifacts.locked(context), ExitStack() as pins:
            detail = artifacts._read(context)  # hashes, original task, input ancestry, frozen state
            record = detail['record']; folder = artifacts.folder(context)
            current = dict(python=platform.python_version(), numpy=np.__version__, scipy=scipy.__version__,
                           sklearn=sklearn.__version__, joblib=joblib.__version__)
            if current != record['environment']:
                fail('模型依赖版本与当前后端不同，不能静默加载', 'PREDICTION_ENVIRONMENT')
            # Registered implementation hashes bind scientific behavior as well
            # as package versions; PyInstaller includes these source resources.
            compatible_type = _check_implementations(detail)
            model = joblib.load(BytesIO(bounded(folder/'model.joblib')))
            if (model.get('protocol') != record['protocol'] or model.get('task') != record['task']
                    or compatible_type is not None and (model.get('model') != record['model']
                                                        or type(model.get('estimator')) is not compatible_type)
                    or model.get('input') != record['input'] or model.get('classes') != record['classes']):
                fail('模型内部身份与登记不符', 'PREDICTION_MODEL_CHANGED')
            data = self.base.store.read(record['table_id'], cache=False)
            chain, upstream = ancestry(self.base.store, data)
            from spectrumagent.extraction.inputs import readonly_pin
            from spectrumagent.exports.common import safe_path
            for table in chain:
                for name in self.base.store.plan(table.record['id'])['files']:
                    pins.enter_context(readonly_pin(safe_path(self.base.store.root(),f"spectra/{table.record['id']}/{name}")))
            artifacts._verify(context)
            pipeline = None; selected = []
            if record['protocol'] != 'csv-model/1':
                state = json_value(bounded(folder/'preprocessing.json'))
                if model.get('frozen_preprocessing') != state:
                    fail('joblib 与权威冻结状态不一致', 'PREDICTION_STATE')
                pipeline = restore(state)  # No fit, no saved Python pipeline execution.
                if record['protocol'] == 'csv-model/3':
                    search = json_value(bounded(folder/'search.json'))
                    if model.get('search') != search or model.get('stateless_preprocessing') != search['selected_preprocessing']:
                        fail('选优链与权威报告不一致', 'PREDICTION_STATE')
                    selected = preprocessing(data.metadata, search['selected_preprocessing'])
            encoder = model.get('label_encoder')
            if model['task'] == 'classification' and (encoder is None or encoder.classes_.tolist() != model['classes']):
                fail('训练编码顺序不完整', 'PREDICTION_STATE')
            root = chain[0]; p = root.evidence.get('provenance', {})
            image_reason = None
            if root.metadata.extraction is None:
                image_reason = '训练 CSV 没有影像样本单位和提取定义，只支持表格预测。'
            elif p.get('raw_read') is not True:
                image_reason = '缺少原始数值读取证据，不能确定 ENVI 缩放方式。'
            elif root.metadata.processing.path != 'none':
                image_reason = '影像根表具有未解析的前置处理，不能重放。'
            elif root.metadata.axis.axis_kind != 'wavelength':
                image_reason = '原始影像特征轴缺少物理波长定义。'
            descriptor = dict(source_type='registered_csv_model',id=model_id, name=record['name'], project_id=caller.project_id,
                training_session_id=owner.session_id, task_id=model_id, protocol=record['protocol'],
                task=model['task'], model=model['model'], classes=model['classes'], model_sha256=record['model_sha256'],
                input_axis=data.metadata.axis.model_dump(mode='json'), raw_axis=root.metadata.axis.model_dump(mode='json'),
                output_axis=model['axis'], input_values=data.metadata.values.model_dump(mode='json'),
                raw_values=root.metadata.values.model_dump(mode='json'),
                input_transform=data.metadata.processing.transform_fingerprint,
                raw_transform=root.metadata.processing.transform_fingerprint,
                extraction=root.metadata.extraction.model_dump(mode='json') if root.metadata.extraction else None,
                raw_read=p.get('raw_read'), source_dtype=root.metadata.matrix.source_dtype,
                upstream=[dict(steps=[dict(op=v[0],params=v[2]) for v in plan],storage_dtype=dtype) for plan,dtype,_ in upstream],
                selected=[dict(op=v[0],params=v[2]) for v in selected],
                frozen_state_sha256=state['state_sha256'] if pipeline else None,
                score_definition=detail['evaluation']['score_definition'], score_note=detail['evaluation']['score_note'],
                class_names=detail['evaluation']['class_names'], target_unit=detail['evaluation']['target_unit'],
                capabilities=dict(csv=data.metadata.axis.axis_kind!='unknown',
                    csv_reason='模型入口轴未知，不能仅凭列数或空波长列表确认新数据兼容。' if data.metadata.axis.axis_kind=='unknown' else None,
                    envi=image_reason is None,envi_reason=image_reason))
            loaded = Loaded(model, descriptor, upstream, selected, pipeline)
            yield loaded
            artifacts._verify(context)

    def describe(self, caller, model_id):
        with self.locked(caller, model_id) as model:
            return model.descriptor

    def discover(self, caller):
        with connect_database(self.base.database) as db:
            self.base.protocol._scope(db, caller, writing=False)
            rows=db.execute('SELECT id FROM spectral_table_run WHERE project_id=? ORDER BY created_at', (caller.project_id,)).fetchall()
        from spectrumagent.data import DataError
        models=[]; unavailable=[]
        for row in rows:
            try: models.append(self.describe(caller,row[0]))
            except (DataError,OSError,ValueError) as error:
                unavailable.append(dict(id=row[0],reason=str(error)))
        return dict(models=models, unavailable=unavailable)


class Loaded:
    def __init__(self, model, descriptor, upstream, selected, pipeline):
        self.model,self.descriptor,self.upstream,self.selected,self.pipeline=model,descriptor,upstream,selected,pipeline

    def predict(self, X, level):
        from spectrumagent.csv_modeling.search_engine import apply_plan

        X=np.asarray(X)
        if X.ndim!=2 or not len(X) or X.dtype.kind not in 'fiu' or not np.isfinite(X).all():
            fail('预测需要非空有限实数矩阵；不填补或删除观测', 'PREDICTION_NONFINITE')
        if X.dtype.kind in 'iu' and any(int(float(v))!=int(v) for v in X.flat):
            fail('输入整数不能无损转换到模型 float64', 'PREDICTION_PRECISION')
        if level=='raw':
            for plan,dtype,_ in self.upstream:
                X=apply_plan(X,plan).astype(dtype)
        X=apply_plan(X,self.selected)
        X=self.pipeline.transform(X) if self.pipeline else np.asarray(X,dtype=np.float64)
        if not np.isfinite(X).all():fail('变换产生非有限值', 'PREDICTION_NONFINITE')
        m=self.model
        if m['task']=='regression':
            prediction=np.asarray(m['estimator'].predict(X),dtype=np.float64).reshape(-1)
            if not np.isfinite(prediction).all():fail('预测产生非有限值','PREDICTION_NONFINITE')
            return prediction,None
        kind='plsda' if m['model']=='pls' else m['model']
        scores=responses_for(m['estimator'],kind,X,np.arange(len(m['classes'])))
        if not np.isfinite(scores).all():fail('分类分数非有限','PREDICTION_NONFINITE')
        return m['label_encoder'].inverse_transform(np.argmax(scores,axis=1)),scores
