"""Joint preprocessing/model search. Only outer-training rows enter CV."""
from dataclasses import replace
from io import BytesIO
import warnings
import joblib
import numpy as np
from sklearn.preprocessing import LabelEncoder
from sklearn.cross_decomposition import PLSRegression
from sklearn.ensemble import RandomForestRegressor
from sklearn.svm import SVR
from sklearn.metrics import f1_score,accuracy_score,mean_squared_error,mean_absolute_error
from spectrumagent.data import DataError
from spectrumagent.csv_store.store import fail,json_bytes
from spectrumagent.tasks.service import digest
from spectrumagent.csv_preprocessing.models import REQUEST_MODELS,key
from spectrumagent.csv_preprocessing.engine import compile_plan
from spectrumagent.experiments.pipeline import SpectralPipeline
from spectrumagent.experiments.classifiers import make_estimator,fit_estimator,responses_for
from .training_state import TrainingPipeline
from .training_models import compile_steps
from . import search_split,training_split,engine_v2
from .search_models import chosen

def preprocessing(metadata,chain):
    p={'order':[]}
    for i,raw in enumerate(chain):
        op=raw['op'];model=REQUEST_MODELS[op];args=raw.get('params',{})
        if 'op' in model.model_fields:args={**args,'op':op}
        try:params=model.model_validate(args).model_dump(mode='json')
        except ValueError as error:fail('候选预处理参数不完整或无效：'+str(error),'CSV_SEARCH_PARAMETERS')
        p['order'].append(op)
        p.update({key(i,op,k):v for k,v in params.items() if k not in ('source','op')})
    return compile_plan(metadata,p)

def apply_plan(X,plan):
    X=np.asarray(X,dtype=np.float64)
    for op,step,args,axis,values in plan:
        if op=='crop':
            from spectrumagent.preprocess.operators.crop import crop
            X,_=crop(X,args)
        elif op=='resample':
            from spectrumagent.preprocess.operators.resample import resample
            X,_=resample(X,args)
        else:X,_=SpectralPipeline._step(X,step)
    if not np.isfinite(X).all():fail('候选预处理产生非有限值','CSV_SEARCH_NONFINITE')
    return X

def transform(data,chain,indices):
    # Never transform candidate holdout rows while choosing a winner.
    plan=preprocessing(data.metadata,chain)
    return apply_plan(data.X[indices],plan),plan

class SearchPipeline:
    """Complete immutable preprocessing path saved with the selected model."""
    def __init__(self,plan,fitted):self.plan,self.fitted=plan,fitted
    def transform(self,X):return self.fitted.transform(apply_plan(X,self.plan))

def candidates(values):
    for chain in values['search_preprocessing']:
        for model in values['search_models']:
            field,grid=('n_components',values['search_components']) if model=='pls' else ('C',values['search_C']) if model=='svm' else ('n_estimators',values['search_trees'])
            for value in grid:
                yield dict(preprocessing=chain,model_parameters={'model':model,field:value})

def estimator(values,X,y):
    model=values['model'];kind='plsda' if model=='pls' else model
    if model=='pls':
        maximum=min(len(X)-1,X.shape[1],int(np.linalg.matrix_rank(X-X.mean(axis=0))))
        if values['n_components']>maximum:fail(f'PLS 候选超过该训练折容量 {maximum}','CSV_MODEL_COMPONENTS')
        params=dict(n_components=values['n_components'],scale=True,max_iter=1000)
    elif model=='svm':params=dict(kernel='rbf',C=values['C'],gamma='scale')
    else:
        params=dict(n_estimators=values['n_estimators'],random_state=values['seed'])
        with np.errstate(over='ignore'):
            if not np.isfinite(X.astype(np.float32)).all():fail('随机森林候选超出 float32 范围','CSV_MODEL_PRECISION')
    if values['task']=='classification':
        encoder=LabelEncoder().fit(y);labels=np.arange(len(encoder.classes_))
        fitted=make_estimator(kind,params);fit_estimator(fitted,kind,X,encoder.transform(y),labels)
        return lambda A:encoder.inverse_transform(np.argmax(responses_for(fitted,kind,A,labels),axis=1))
    fitted=PLSRegression(**params) if model=='pls' else SVR(**params) if model=='svm' else RandomForestRegressor(**params,n_jobs=1)
    fitted.fit(X,y)
    return lambda A:np.asarray(fitted.predict(A),dtype=np.float64).reshape(-1)

def winner_values(values,report):
    v=chosen(values,report['candidates'][report['best']])
    # Rebind the selected configuration to exactly the original outer partition.
    p=dict(values['frozen_split']);p.pop('folds',None)
    p.update(profile='csv-fixed-split/2',configuration=training_split.config(v),config_sha256=digest(training_split.config(v)))
    v['frozen_split']=p
    return v

def fit(data,values,context):
    train,test=search_split.validate(data,values,values['frozen_split'])
    ids=data.metadata.rows.row_ids;lookup={rid:i for i,rid in enumerate(ids)}
    local={int(i):j for j,i in enumerate(train)}
    classification=values['task']=='classification'
    y=np.array([str(data.table.y[i]) for i in train]) if classification else np.array([data.table.y[i] for i in train],dtype=np.float64)
    report=dict(protocol='csv-search/1',metric='macro_f1' if classification else 'rmse',direction='maximize' if classification else 'minimize',
        selection_scope='outer_training_folds_only',test_used_for_selection=False,input=values['frozen_split']['input'],
        train_row_ids=values['frozen_split']['train_row_ids'],test_row_ids=values['frozen_split']['test_row_ids'],
        folds=values['frozen_split']['folds'],candidates=[],best=None,tie_break='first_declared_candidate')
    for candidate in candidates(values):
        row=dict(candidate,id=len(report['candidates']),fold_scores=[],score=None,error=None,warnings=[])
        try:
            if candidate['model_parameters']['model']=='rf' and not candidate['preprocessing'] and data.X.dtype.kind in 'iu':
                with np.errstate(over='ignore'):converted=data.X[train].astype(np.float32)
                if any(not np.isfinite(b) or int(a)!=int(b) for a,b in zip(data.X[train].flat,converted.flat)):
                    fail('随机森林内部 float32 不能精确保留训练整数','CSV_MODEL_PRECISION')
            X,_=transform(data,candidate['preprocessing'],train);v=chosen(values,candidate)
            for fold in report['folds']:
                a=np.array([local[lookup[rid]] for rid in fold['train_row_ids']]);b=np.array([local[lookup[rid]] for rid in fold['validation_row_ids']])
                with warnings.catch_warnings(record=True) as caught:
                    warnings.simplefilter('always')
                    pipe=TrainingPipeline(compile_steps(v))
                    A=pipe.fit_transform(X[a],y[a]);B=pipe.transform(X[b])
                    predict=estimator(v,A,y[a]);pred=predict(B)
                    if classification:
                        metrics=dict(macro_f1=float(f1_score(y[b],pred,labels=sorted(set(y)),average='macro',zero_division=0)),accuracy=float(accuracy_score(y[b],pred)))
                    else:
                        if not np.isfinite(pred).all():fail('候选预测非有限','CSV_SEARCH_NONFINITE')
                        metrics=dict(rmse=float(np.sqrt(mean_squared_error(y[b],pred))),mae=float(mean_absolute_error(y[b],pred)))
                    row['fold_scores'].append(metrics)
                    row['warnings'].extend(str(w.message) for w in caught)
            row['score']=float(np.mean([v[report['metric']] for v in row['fold_scores']]))
            if not np.isfinite(row['score']):fail('候选评分非有限','CSV_SEARCH_NONFINITE')
        except (DataError,ValueError,ArithmeticError) as error:
            row['error']=error.as_dict() if isinstance(error,DataError) else dict(error=type(error).__name__,detail=str(error))
            row['score']=None
        report['candidates'].append(row)
    good=[r for r in report['candidates'] if r['error'] is None]
    if not good:fail('全部寻优候选失败，请修改范围或输入；没有训练最终模型','CSV_SEARCH_NO_CANDIDATE',candidates=report['candidates'])
    best=sorted(good,key=lambda r:(-r['score'] if classification else r['score'],r['id']))[0]
    report['best']=best['id'];v=winner_values(values,report)
    if v['model']=='rf' and not best['preprocessing']:
        from .split import checked_data
        checked_data(data,v)
    X,plan=transform(data,best['preprocessing'],np.arange(len(data.X)))
    # This in-memory view is never published as a full-table fitted CSV.
    metadata=data.metadata.model_copy(update={'axis':plan[-1][3] if plan else data.metadata.axis,
        'values':plan[-1][4] if plan else data.metadata.values})
    transformed=replace(data,X=X,metadata=metadata)
    files,evaluation,training=engine_v2.fit(transformed,v,context)
    report['selected_parameters']=best['model_parameters'];report['selected_preprocessing']=best['preprocessing']
    report['sha256']=digest(report)
    training.update(search=dict(best=report['best'],metric=report['metric'],score=best['score'],report_sha256=report['sha256'],
        preprocessing=best['preprocessing'],model_parameters=best['model_parameters']),search_configuration={k:v for k,v in values.items() if k.startswith('search_')})
    from pathlib import Path
    from hashlib import sha256
    training['implementation_sha256'].update({p.name:sha256(p.read_bytes()).hexdigest() for p in
        [Path(__file__),Path(__file__).with_name('search_split.py'),Path(__file__).with_name('search_models.py')]})
    # Store the stateless chain with the fitted pipeline; future consumers cannot
    # mistake the selected estimator for a model over untransformed features.
    model=joblib.load(BytesIO(files['model.joblib']));model.update(protocol='csv-model/3',
        stateless_preprocessing=best['preprocessing'],original_axis=data.metadata.axis.model_dump(mode='json'),search=report,training=training)
    model['pipeline']=SearchPipeline(plan,model['pipeline']);model['input_axis']=model['original_axis']
    output=BytesIO();joblib.dump(model,output,compress=3)
    files.update({'model.joblib':output.getvalue(),'training.json':json_bytes(training),'search.json':json_bytes(report)})
    evaluation['protocol']='csv-model/3';files['evaluation.json']=json_bytes(evaluation)
    return files,evaluation,training
