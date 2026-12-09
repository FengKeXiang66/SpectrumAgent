"""Reuse sklearn and the existing classifier fit/response implementation, train rows only."""
import csv
from io import BytesIO,StringIO
import platform
import warnings
from pathlib import Path
from hashlib import sha256
import joblib
import numpy as np
import scipy
import sklearn
from sklearn.preprocessing import LabelEncoder
from sklearn.cross_decomposition import PLSRegression
from sklearn.ensemble import RandomForestRegressor
from sklearn.svm import SVR
from sklearn.metrics import accuracy_score,f1_score,mean_absolute_error,mean_squared_error,r2_score
from spectrumagent.experiments.classifiers import make_estimator,fit_estimator,responses_for,SCORE_DEFINITIONS,SCORE_NOTES
from spectrumagent.csv_store.store import json_bytes,fail
from .training_split import validate
from .training_models import config,compile_steps
from .training_state import TrainingPipeline,snapshot,restore

MAX_MODEL=64*1024*1024
MAX_RESULT=32*1024*1024

def fit(data,values,context):
    """Fit only the frozen training rows; transform test rows without refitting."""
    plan=values['frozen_split'];train,test=validate(data,values,plan)
    X=np.asarray(data.X,dtype=np.float64);raw=data.table.y
    task,model=values['task'],values['model'];seed=values['seed']
    kind='plsda' if model=='pls' else model
    params=dict(n_components=values['n_components'],scale=True,max_iter=1000) if model=='pls' else (
        dict(kernel='rbf',C=values['C'],gamma='scale') if model=='svm' else dict(n_estimators=values['n_estimators'],random_state=seed))
    encoder=None;classes=None;scores={};predicted={}
    # Tokens preserve categorical integer identity without passing through float.
    tokens=np.array([str(y) for y in raw],dtype=str)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        pipeline=TrainingPipeline(compile_steps(values))
        training_y=tokens[train] if task=='classification' else np.asarray([raw[i] for i in train],dtype=np.float64)
        train_X=pipeline.fit_transform(X[train],training_y)
        test_X=pipeline.transform(X[test])
        matrices={'train':train_X,'test':test_X}
        if model=='pls':
            maximum=min(len(train)-1,train_X.shape[1],int(np.linalg.matrix_rank(train_X-train_X.mean(axis=0))))
            if values['n_components']>maximum:fail(f'PLS 潜变量超过处理后训练矩阵容量，最多 {maximum}','CSV_MODEL_COMPONENTS')
        if model=='rf':
            with np.errstate(over='ignore'):
                if any(not np.isfinite(v.astype(np.float32)).all() for v in matrices.values()):fail('处理后的特征超过随机森林内部 float32 范围','CSV_MODEL_PRECISION')
        frozen=snapshot(pipeline,data,plan,context)
        replay=restore(frozen)
        for role,indices in (('train',train),('test',test)):
            if not np.allclose(replay.transform(X[indices]),matrices[role],rtol=1e-12,atol=1e-12):fail('冻结状态重放与实际处理不一致','CSV_MODEL_STATE')
        if task=='classification':
            encoder=LabelEncoder().fit(tokens[train]);classes=encoder.classes_.tolist()
            estimator=make_estimator(kind,params)
            fit_estimator(estimator,kind,train_X,encoder.transform(tokens[train]),np.arange(len(classes)))
            for role,indices in (('train',train),('test',test)):
                scores[role]=responses_for(estimator,kind,matrices[role],np.arange(len(classes)))
                predicted[role]=encoder.inverse_transform(np.argmax(scores[role],axis=1))
        else:
            estimator=PLSRegression(**params) if model=='pls' else SVR(**params) if model=='svm' else RandomForestRegressor(**params,n_jobs=1)
            estimator.fit(train_X,np.array([raw[i] for i in train],dtype=np.float64))
            for role,indices in (('train',train),('test',test)):
                predicted[role]=np.asarray(estimator.predict(matrices[role]),dtype=np.float64).reshape(-1)
                if not np.isfinite(predicted[role]).all():fail('模型预测包含 NaN/Inf','CSV_MODEL_NONFINITE_RESULT')
    metrics={}
    for role,indices in (('train',train),('test',test)):
        actual=tokens[indices] if task=='classification' else np.asarray([raw[i] for i in indices],dtype=np.float64)
        pred=predicted[role]
        metrics[role]=dict(accuracy=float(accuracy_score(actual,pred)),macro_f1=float(f1_score(actual,pred,labels=classes,average='macro',zero_division=0))) if task=='classification' else dict(
            rmse=float(np.sqrt(mean_squared_error(actual,pred))),mae=float(mean_absolute_error(actual,pred)),r2=float(r2_score(actual,pred)) if np.var(actual)>0 else None)
    definition=SCORE_DEFINITIONS[kind] if task=='classification' else 'regression_point_prediction'
    evaluation=dict(protocol='csv-model/2',task=task,metrics=metrics,classes=classes,target_dtype=data.metadata.targets.dtype,target_unit=data.metadata.targets.unit,
        score_columns=[dict(column='score_'+str(i),class_code=c) for i,c in enumerate(classes or [])],
        class_names=data.metadata.targets.classes,score_definition=definition,score_note=SCORE_NOTES[definition] if task=='classification' else '连续回归预测，不是类别概率。',
        evaluation=plan['evaluation'],independence=plan['independence'])
    log=dict(config=config(values),actual_estimator_parameters=estimator.get_params(),implementation_version='2',
        estimator_class=type(estimator).__module__+'.'+type(estimator).__qualname__,fit_input_dtype='float64',
        estimator_internal_dtype='float32 (sklearn trees; CSV is unchanged)' if model=='rf' else 'float64',
        actual_gamma=float(estimator._gamma) if model=='svm' else None,
        fit_scope='training_rows_only',training_row_ids=plan['train_row_ids'],label_encoder_fit_scope='training_rows_only' if encoder is not None else None,
        internal_fit=dict(scale=True,centering=True,description='PLS 在训练行内部拟合均值、标准差及潜变量；不是无拟合变换') if model=='pls' else dict(description='仅训练行拟合分类器/回归器；显式处理链另记'),
        warnings=[dict(category=w.category.__name__,message=str(w.message)) for w in caught],
        implementation_sha256={p.name:sha256(p.read_bytes()).hexdigest() for p in [Path(__file__),Path(__file__).with_name('split.py'),Path(__file__).with_name('training_split.py'),Path(__file__).with_name('training_models.py'),Path(__file__).parents[1]/'experiments/classifiers.py',Path(__file__).parents[1]/'experiments/pipeline.py',Path(__file__).with_name('training_state.py')]},
        environment=dict(python=platform.python_version(),numpy=np.__version__,scipy=scipy.__version__,sklearn=sklearn.__version__,joblib=joblib.__version__))
    stream=StringIO(newline='');writer=csv.writer(stream,lineterminator='\r\n')
    writer.writerow(['row_id','source_id','region_id','sample_id','batch_id','group_id','split','target','prediction']+(['score_'+str(i) for i in range(len(classes))] if classes else []))
    rows=data.metadata.rows
    for role,indices in (('train',train),('test',test)):
        for j,i in enumerate(indices):
            writer.writerow([rows.row_ids[i],rows.source_ids[i],rows.region_ids[i],rows.sample_ids[i],rows.batch_ids[i],rows.group_ids[i],role,
                str(raw[i]),str(predicted[role][j])]+(scores[role][j].tolist() if classes else []))
    log['preprocessing']={k:frozen[k] for k in ('profile','fit_scope','input_n_features','output_n_features','input_axis','output_axis','train_row_ids_sha256','split_id','state_sha256','transform_fingerprint')}
    log['preprocessing']['steps']=[dict(operation=v['operation'],parameters=v['parameters'],state_sha256=v['state_sha256']) for v in frozen['steps']]
    output=BytesIO();joblib.dump(dict(protocol='csv-model/2',estimator=estimator,label_encoder=encoder,task=task,model=model,classes=classes,
        input=plan['input'],axis=frozen['output_axis'],input_axis=frozen['input_axis'],split=plan,pipeline=pipeline,frozen_preprocessing=frozen,training=log),output,compress=3)
    files={'model.joblib':output.getvalue(),'split.json':json_bytes(plan),'evaluation.json':json_bytes(evaluation),
        'predictions.csv':stream.getvalue().encode('utf-8-sig'),'training.json':json_bytes(log),'preprocessing.json':json_bytes(frozen)}
    if len(files['model.joblib'])>MAX_MODEL or any(len(v)>MAX_RESULT for k,v in files.items() if k!='model.joblib'):
        fail('模型/结果超过64MiB/32MiB的发布上限','CSV_MODEL_RESOURCE_LIMIT')
    return files,evaluation,log
