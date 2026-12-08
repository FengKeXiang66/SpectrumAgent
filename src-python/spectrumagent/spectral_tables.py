"""Project-owned spectral tables; CSV rows are samples, never image pixels."""
import csv
import json
from pathlib import Path
import re
from uuid import uuid4

import joblib
import numpy as np

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.annotation.labels import now
from spectrumagent.data import DataError
from spectrumagent.experiments.inputs import sha256
from spectrumagent.experiments.pipeline import SpectralPipeline
from spectrumagent.experiments.schema import grid_hint
from spectrumagent.storage import guard
from spectrumagent.storage.workspaces import atomic_json
from spectrumagent.operator_catalog import TABLE_STANDALONE

MAX_VALUES = 10_000_000
WAVE = re.compile(r'^\s*(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*(nm|um|µm|μm)?\s*$', re.I)


def fail(message, code='SPECTRAL_TABLE_INVALID'):
    raise DataError(code, message)


def csv_rows(path, encoding):
    path = Path(path)
    if not path.is_absolute() or path.suffix.lower() != '.csv' or not path.is_file():
        fail('请选择存在的 CSV 文件绝对路径')
    if path.stat().st_size > 256 * 1024 * 1024:
        fail('CSV 超过 256 MB，请拆分后导入')
    try:
        with path.open('r', encoding=encoding, newline='') as stream:
            reader = csv.reader(stream, strict=True)
            header = [value.strip() for value in next(reader, [])]
            if not header or any(not value for value in header) or len(set(header)) != len(header):
                fail('CSV 首行须为非空且不重复的列名')
            rows = []
            for number, row in enumerate(reader, 2):
                if not row or all(not value.strip() for value in row):
                    continue
                if len(row) != len(header):
                    fail(f'CSV 第 {number} 行列数与表头不一致')
                rows.append([value.strip() for value in row])
                if len(rows) * len(header) > MAX_VALUES:
                    fail('CSV 超过一千万个单元格，请拆分后导入')
    except (UnicodeError, csv.Error) as error:
        fail('CSV 编码或分隔格式无法读取，请核对 UTF-8／GB18030 编码及逗号分隔')
    if not rows:
        fail('CSV 没有样本数据')
    return path.resolve(), header, rows


class SpectralTables:
    def __init__(self, paths):
        self.paths, self.database = paths, paths.database
        with connect_database(self.database) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS spectral_table (
                id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES project(id),
                session_id TEXT NOT NULL REFERENCES agent_session(id), name TEXT NOT NULL,
                document TEXT NOT NULL, created_at TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS spectral_table_run (
                id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES project(id),
                session_id TEXT NOT NULL REFERENCES agent_session(id), table_id TEXT NOT NULL REFERENCES spectral_table(id),
                document TEXT NOT NULL, created_at TEXT NOT NULL)''')

    def identity(self, db, session_id=None):
        identifier = projects.require_project(db, projects.current(db))
        if session_id is not None:
            projects.require(db, 'session', session_id)
        return identifier

    def list(self):
        with connect_database(self.database) as db:
            project = self.identity(db)
            tables = [json.loads(r[0]) for r in db.execute('SELECT document FROM spectral_table WHERE project_id=? ORDER BY created_at,id', (project,))]
            runs = [json.loads(r[0]) for r in db.execute('SELECT document FROM spectral_table_run WHERE project_id=? ORDER BY created_at,id', (project,))]
        return {'tables': tables, 'runs': runs}

    def inspect(self, body):
        with connect_database(self.database) as db:
            self.identity(db)
        path, header, rows = csv_rows(body.path, body.encoding)
        spectral = [name for name in header if WAVE.fullmatch(name) and float(WAVE.fullmatch(name)[1]) > 0]
        targets = [name for name in header if name.lower() in {'label','class','target','y','标签','类别','目标值','含量'}]
        samples = [name for name in header if name.lower() in {'sample_id','sample','样品编号','样本编号','样品','id'}]
        return {'name':path.stem, 'sha256':sha256(path), 'columns':header, 'row_count':len(rows),
                'preview':rows[:5], 'suggested_spectra':spectral,
                'suggested_target':targets[0] if len(targets)==1 else '',
                'suggested_sample':samples[0] if len(samples)==1 else ''}

    def _save_table(self, session_id, name, X, y, samples, document):
        identifier = str(uuid4())
        folder = self.paths.product_root/'spectra'/identifier
        guard.mkdir(folder, parents=True, exist_ok=True)
        target = folder/'data.npz'
        with guard.temporary_directory(dir=folder, prefix='.save-') as temp:
            temporary = Path(temp)/'data.npz'
            with guard.resolve_write(temporary, kind='SPECTRAL_TABLE').open('wb') as stream:
                np.savez_compressed(stream, X=X, y=np.asarray(y, dtype=str), sample_ids=np.asarray(samples, dtype=str),
                                    wavelengths_nm=np.asarray(document['wavelengths_nm'], dtype=float))
            guard.replace(temporary, target)
        document.update(id=identifier, name=name, n_samples=len(X), n_bands=X.shape[1],
                        has_target=bool(len(y)), sample_grouped=bool(document.get('sample_column')),
                        data_relative=f'spectra/{identifier}/data.npz', sha256=sha256(target), created_at=now())
        with connect_database(self.database) as db:
            project = self.identity(db, session_id)
            db.execute('INSERT INTO spectral_table VALUES(?,?,?,?,?,?)',
                       (identifier, project, session_id, name, json.dumps(document, ensure_ascii=False), document['created_at']))
        atomic_json(folder/'metadata.json', document)
        return document

    def import_csv(self, body):
        with connect_database(self.database) as db:
            self.identity(db, body.session_id)
        path, header, rows = csv_rows(body.path, body.encoding)
        if sha256(path) != body.source_sha256:
            fail('CSV 在预览后发生变化，请重新读取并确认列配置', 'SOURCE_CHANGED')
        columns = body.spectral_columns
        selected = [*columns, *([body.target_column] if body.target_column else []), *([body.sample_column] if body.sample_column else [])]
        if len(columns) < 2 or len(selected) != len(set(selected)) or any(name not in header for name in selected):
            fail('请选择至少两个光谱列；光谱、目标和样品编号列须互不重叠且存在于 CSV 中')
        waves = body.wavelengths_nm
        if waves is None:
            waves = []
            for name in columns:
                match = WAVE.fullmatch(name)
                if not match:
                    fail('光谱列名不是波长，请填写逐列对应的波长列表')
                suffix = (match[2] or body.wavelength_unit).lower().replace('µ','u').replace('μ','u')
                if suffix != body.wavelength_unit:
                    fail('列名中的波长单位与所选单位不一致')
                waves.append(float(match[1]) * (1000 if suffix=='um' else 1))
        axis = np.asarray(waves, dtype=float)
        if axis.shape != (len(columns),) or not np.isfinite(axis).all() or np.any(axis<=0) or np.any(np.diff(axis)<=0):
            fail('波长须与光谱列逐一对应，以 nm 表示，有限、正数且严格递增')
        indices = [header.index(name) for name in columns]
        try:
            X = np.asarray([[row[index] for index in indices] for row in rows], dtype=np.float64)
        except ValueError:
            fail('光谱列含空值或非数值，请先清理或更正列配置')
        if not np.isfinite(X).all():
            fail('光谱列含 NaN 或无穷值，不会静默填补或删除样本')
        y = [row[header.index(body.target_column)] for row in rows] if body.target_column else []
        samples = [row[header.index(body.sample_column)] for row in rows] if body.sample_column else [str(i+1) for i in range(len(X))]
        if any(not value for value in y+samples):
            fail('目标值或样品编号含空值，请先补齐或取消该列选择')
        storage = guard.for_database(self.database)
        if not any(path.is_relative_to(root) for root in (storage.root, *storage.project_outputs.values())):
            storage.add_sources([path])
        return self._save_table(body.session_id, body.name.strip() or path.stem, X, y, samples,
            {'source_path':str(path), 'source_sha256':body.source_sha256, 'spectral_columns':columns,
             'target_column':body.target_column, 'sample_column':body.sample_column,
             'stage':body.stage, 'wavelengths_nm':axis.tolist(), 'history':[], 'encoding':body.encoding})

    def _record(self, identifier, table='spectral_table'):
        with connect_database(self.database) as db:
            project = self.identity(db)
            row = db.execute(f'SELECT document FROM {table} WHERE id=? AND project_id=?', (identifier,project)).fetchone()
        if row is None:
            raise projects.denied()
        return json.loads(row[0])

    def _load(self, identifier):
        record = self._record(identifier)
        path = self.paths.product_root/record['data_relative']
        if not path.is_file() or sha256(path) != record['sha256']:
            fail('项目光谱数据副本缺失或变化，请恢复文件或重新导入', 'SOURCE_CHANGED')
        with np.load(path, allow_pickle=False) as arrays:
            return record, arrays['X'].copy(), arrays['y'].copy(), arrays['sample_ids'].copy()

    @staticmethod
    def _steps(record, steps, allow_reprocess):
        if record['stage']=='preprocessed' and steps and not allow_reprocess:
            fail('该表已声明完成预处理；如需再次处理，请明确勾选确认')
        for step in steps:
            if step.op=='savgol' and (step.window>record['n_bands'] or grid_hint(record['wavelengths_nm'])
                or not np.isclose(step.delta_nm, np.diff(record['wavelengths_nm'])[0])):
                fail('SG 窗口不得超过波段数，并须使用等间距波长及一致的 delta_nm')
            if step.op=='absorbance' and record['stage']!='reflectance':
                fail('吸光度变换需要声明为反射率的数据，不能把 DN 或未知预处理结果当作反射率')
        return SpectralPipeline(steps)

    def preprocess(self, body):
        with connect_database(self.database) as db:
            self.identity(db, body.session_id)
        record, X, y, samples = self._load(body.table_id)
        if not body.steps:
            fail('请选择预处理步骤')
        if any(step.op not in TABLE_STANDALONE for step in body.steps):
            fail('独立预处理仅支持逐条光谱变换；MSC、中心化、标准化、PCA 或波段选择请放在建模步骤中，按训练集拟合')
        pipeline = self._steps(record, body.steps, body.allow_reprocess)
        output = pipeline.fit_transform(X)
        if not np.isfinite(output).all():
            fail('预处理结果包含非有限值')
        document = {key:record[key] for key in ('source_path','source_sha256','spectral_columns','target_column','sample_column','wavelengths_nm','history','encoding')}
        document.update(parent_table_id=record['id'], stage='preprocessed',
                        history=record['history']+[{ 'steps':[step.model_dump() for step in body.steps]}])
        return self._save_table(body.session_id, body.name.strip() or record['name']+' · 预处理', output, y, samples, document)

    def train(self, body):
        from sklearn.model_selection import GroupShuffleSplit, train_test_split
        from sklearn.preprocessing import LabelEncoder
        from sklearn.metrics import accuracy_score, f1_score, mean_absolute_error, mean_squared_error, r2_score
        from sklearn.cross_decomposition import PLSRegression
        from sklearn.ensemble import RandomForestRegressor
        from sklearn.svm import SVR
        from spectrumagent.experiments.classifiers import make_estimator, fit_estimator
        with connect_database(self.database) as db:
            self.identity(db, body.session_id)
        record, X, labels, samples = self._load(body.table_id)
        if not len(labels):
            fail('建模需要目标值或类别标签，请重新导入并指定目标列')
        if len(X)<8:
            fail('留出建模至少需要 8 条样本')
        if not record['sample_grouped'] and not body.independent_rows:
            fail('请指定样品编号列，或明确确认每行是独立样品；重复测量不能随机拆到训练集和测试集')
        encoder = None
        if body.task=='classification':
            encoder = LabelEncoder().fit(labels)
            y = encoder.transform(labels)
            if len(encoder.classes_)<2:
                fail('分类建模至少需要两个类别')
        else:
            try:
                y = labels.astype(float)
            except ValueError:
                fail('回归目标列必须全部为有限数值')
            if not np.isfinite(y).all():
                fail('回归目标值含 NaN 或无穷值')
        try:
            if record['sample_grouped']:
                train, test = next(GroupShuffleSplit(n_splits=1,test_size=body.test_fraction,random_state=body.seed).split(X,y,groups=samples))
            else:
                train, test = train_test_split(np.arange(len(X)),test_size=body.test_fraction,random_state=body.seed,
                                              stratify=y if encoder is not None else None)
        except ValueError:
            fail('样品分组或类别数量不足以完成当前留出划分，请核对样品编号及测试比例')
        if len(test)<2 or len(train)<3 or encoder is not None and len(np.unique(y[train]))!=len(encoder.classes_):
            fail('当前划分的训练类别不完整或样本不足，请调整种子、测试比例或样品分组')
        pipeline = self._steps(record, body.steps, body.allow_reprocess)
        A = pipeline.fit_transform(X[train], y[train], default_components=body.n_components)
        B = pipeline.transform(X[test])
        if body.model=='pls':
            maximum = min(len(train)-1,A.shape[1],int(np.linalg.matrix_rank(A-A.mean(axis=0))))
            if body.n_components>maximum:
                fail(f'潜变量数量超过训练集允许范围，当前最多为 {maximum}')
        kind = 'plsda' if body.model=='pls' else body.model
        if encoder is not None:
            params = ({'n_components':body.n_components,'scale':True,'max_iter':1000} if kind=='plsda' else
                      {'kernel':'rbf','C':body.C} if kind=='svm' else {'n_estimators':body.n_estimators,'random_state':body.seed})
            estimator = make_estimator(kind,params)
            fit_estimator(estimator,kind,A,y[train],np.arange(len(encoder.classes_)))
        else:
            estimator = (PLSRegression(n_components=body.n_components,scale=True,max_iter=1000) if body.model=='pls' else
                         SVR(C=body.C) if body.model=='svm' else RandomForestRegressor(n_estimators=body.n_estimators,random_state=body.seed,n_jobs=1))
            estimator.fit(A,y[train])
        bundle = {'pipeline':pipeline,'estimator':estimator,'task':body.task,'kind':kind,
                  'classes':encoder.classes_ if encoder is not None else None,
                  'wavelengths_nm':record['wavelengths_nm'],'stage':record['stage'],'history':record['history']}
        calibration, prediction = self._predict(bundle,A,processed=True), self._predict(bundle,B,processed=True)
        truth = labels if encoder is not None else y
        def metrics(actual,predicted):
            if encoder is not None:
                return {'accuracy':float(accuracy_score(actual,predicted)),'macro_f1':float(f1_score(actual,predicted,labels=encoder.classes_,zero_division=0,average='macro'))}
            return {'rmse':float(np.sqrt(mean_squared_error(actual,predicted))), 'mae':float(mean_absolute_error(actual,predicted)),
                    'r2':float(r2_score(actual,predicted)) if np.var(actual)>0 else None}
        identifier = str(uuid4())
        folder = self.paths.product_root/'spectra'/'runs'/identifier
        guard.mkdir(folder,parents=True,exist_ok=True)
        model_path = folder/'model.joblib'
        with guard.temporary_directory(dir=folder,prefix='.model-') as temp:
            temporary = Path(temp)/'model.joblib'
            joblib.dump(bundle,guard.resolve_write(temporary,kind='SPECTRAL_MODEL'))
            guard.replace(temporary,model_path)
        with guard.resolve_write(folder/'predictions.csv',kind='SPECTRAL_PREDICTIONS').open('w',encoding='utf-8-sig',newline='') as stream:
            writer=csv.writer(stream); writer.writerow(['sample_index','sample_id','split','target','prediction'])
            for indices, predicted, role in ((train,calibration,'train'),(test,prediction,'test')):
                writer.writerows([int(index)+1,samples[index],role,truth[index],value] for index,value in zip(indices,predicted))
        document={'id':identifier,'kind':'model','table_id':record['id'],'name':body.name.strip() or record['name']+' · '+body.model,
                  'task':body.task,'model':body.model,'config':body.model_dump(),'table_sha256':record['sha256'],
                  'input_stage':record['stage'],'input_history':record['history'], 'wavelengths_nm':record['wavelengths_nm'],
                  'train_indices':train.tolist(),'test_indices':test.tolist(),'train_sample_ids':samples[train].tolist(),
                  'test_sample_ids':samples[test].tolist(),'n_train':len(train),'n_test':len(test),
                  'evaluation':'fixed_group_holdout' if record['sample_grouped'] else 'fixed_row_holdout',
                  'metrics':{'train':metrics(truth[train],calibration),'test':metrics(truth[test],prediction)},
                  'model_relative':f'spectra/runs/{identifier}/model.joblib','model_sha256':sha256(model_path),
                  'output_relative':f'spectra/runs/{identifier}', 'created_at':now()}
        return self._save_run(body.session_id,record['id'],document,folder)

    @staticmethod
    def _predict(bundle,X,processed=False):
        from spectrumagent.experiments.classifiers import responses_for
        features = X if processed else bundle['pipeline'].transform(X)
        if bundle['task']=='classification':
            classes=bundle['classes']
            return classes[np.argmax(responses_for(bundle['estimator'],bundle['kind'],features,np.arange(len(classes))),axis=1)]
        result=np.asarray(bundle['estimator'].predict(features)).reshape(-1)
        if not np.isfinite(result).all():
            fail('模型预测包含非有限值')
        return result

    def _save_run(self,session_id,table_id,document,folder):
        with connect_database(self.database) as db:
            project=self.identity(db,session_id)
            db.execute('INSERT INTO spectral_table_run VALUES(?,?,?,?,?,?)',
                       (document['id'],project,session_id,table_id,json.dumps(document,ensure_ascii=False,allow_nan=False),document['created_at']))
        atomic_json(folder/'result.json',document)
        return document

    def predict(self,body):
        with connect_database(self.database) as db:
            self.identity(db,body.session_id)
        model=self._record(body.run_id,'spectral_table_run')
        if model['kind']!='model':
            fail('请选择已训练的光谱表模型')
        record,X,_,samples=self._load(body.table_id)
        if record['wavelengths_nm']!=model['wavelengths_nm'] or record['stage']!=model['input_stage'] or record['history']!=model['input_history']:
            fail('待预测表的波长轴、数据阶段或已执行预处理与模型训练输入不一致')
        path=self.paths.product_root/model['model_relative']
        if not path.is_file() or sha256(path)!=model['model_sha256']:
            fail('模型文件缺失或已变化','SOURCE_CHANGED')
        predicted=self._predict(joblib.load(path),X)
        identifier=str(uuid4()); folder=self.paths.product_root/'spectra'/'runs'/identifier
        guard.mkdir(folder,parents=True,exist_ok=True)
        with guard.resolve_write(folder/'predictions.csv',kind='SPECTRAL_PREDICTIONS').open('w',encoding='utf-8-sig',newline='') as stream:
            writer=csv.writer(stream); writer.writerow(['sample_index','sample_id','prediction'])
            writer.writerows([i+1,sample,value] for i,(sample,value) in enumerate(zip(samples,predicted)))
        return self._save_run(body.session_id,record['id'],{'id':identifier,'kind':'prediction','table_id':record['id'],
            'model_id':model['id'],'name':record['name']+' · 预测','n_samples':len(X),
            'output_relative':f'spectra/runs/{identifier}','created_at':now()},folder)
