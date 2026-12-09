"""Freeze row IDs once; execution validates and consumes them without a new split."""
import numpy as np
from sklearn.model_selection import GroupShuffleSplit,train_test_split
from spectrumagent.csv_store.store import fail
from spectrumagent.csv_preprocessing.service import content
from spectrumagent.tasks.service import digest

CONFIG=('task','model','split_mode','grouping','seed','test_fraction','train_batches','test_batches','independent_rows_confirmed','n_components','C','n_estimators')

def config(values):
    return {k:values[k] for k in CONFIG if k in values}

def checked_data(data,values):
    m=data.metadata;X=data.X;ys=data.table.y;rows=m.rows
    if m.targets.kind not in ('classification','regression') or values['task']!=m.targets.kind:
        fail('监督任务必须与 CSV 明确目标类型一致；无目标不能训练','CSV_MODEL_TARGET')
    missing=[rid for rid,y in zip(rows.row_ids,ys) if y is None]
    if missing:fail('缺目标行阻止受理；本轮不支持排除或填补（列出前50条）','CSV_MODEL_MISSING_TARGET',missing_count=len(missing),row_ids=missing[:50])
    if not np.isfinite(X).all():fail('这些模型要求有限特征；不填补或删除 NaN/Inf','CSV_MODEL_NONFINITE')
    if X.dtype.kind in 'iu' and any(int(float(v))!=int(v) for v in X.flat):
        fail('整数特征不能精确表示为 float64，拒绝隐式有损转换','CSV_MODEL_PRECISION')
    if values['model']=='rf':
        with np.errstate(over='ignore'):tree_X=X.astype(np.float32)
        if not np.isfinite(tree_X).all():fail('随机森林内部 float32 特征范围不足','CSV_MODEL_PRECISION')
        if X.dtype.kind in 'iu' and any(int(a)!=int(b) for a,b in zip(X.flat,tree_X.flat)):
            fail('随机森林内部 float32 转换不能精确保留这些整数特征','CSV_MODEL_PRECISION')
    if m.processing.state!='known' or m.fitting.scope!='none' or any(s.fit_state!='not_required' for s in m.processing.steps):
        fail('上游拟合范围或处理历史未知/不兼容；不能作为无泄漏固定留出评价。确认不能消除已发生的泄漏','CSV_MODEL_FIT_SCOPE')
    if len(X)<5:fail('至少需要3条训练和2条测试观测','CSV_MODEL_CAPACITY')
    if values['task']=='regression':
        if any(type(y) is int and int(float(y))!=y for y in ys):fail('回归整数目标不能精确转换到 float64','CSV_MODEL_PRECISION')
        if not np.isfinite(np.asarray(ys,dtype=np.float64)).all():fail('回归目标必须有限','CSV_MODEL_TARGET')
    if values['grouping']=='sample' and (rows.sample_mapping_status!='user_confirmed' or any(s is None for s in rows.sample_ids)):
        fail('按实物分组要求完整、已确认的 sample_id','CSV_MODEL_GROUPING')
    if values['grouping']=='source' and any(s is None for s in rows.source_ids):
        fail('按来源保守分组要求完整 source_id；不证明不同来源的实物独立','CSV_MODEL_GROUPING')
    if values['grouping']=='independent':
        known=[s for s in rows.sample_ids if s is not None]
        if (values.get('independent_rows_confirmed') is not True or len(known)!=len(set(known)) or m.sources or m.extraction is not None or
            m.spatial.source_shapes or any(v is not None for v in m.spatial.rows)):
            fail('逐行划分需要适用表格的明确独立声明，不能绕过已知重复样品或影像像元/区域依赖','CSV_MODEL_GROUPING')
    return X,ys

def groups(data,values):
    # Connect rows sharing confirmed samples, plus sources for conservative mode.
    rows=data.metadata.rows;parent=list(range(len(rows.row_ids)))
    def root(i):
        while parent[i]!=i:parent[i]=parent[parent[i]];i=parent[i]
        return i
    seen={}
    for i in range(len(parent)):
        keys=[]
        if rows.sample_ids[i] is not None:keys.append(('sample',rows.sample_ids[i]))
        if values['grouping']=='source':keys.append(('source',rows.source_ids[i]))
        for k in keys:
            if k in seen:parent[root(i)]=root(seen[k])
            else:seen[k]=i
    return np.array([root(i) for i in range(len(parent))])

def freeze(data,values,*,check_model_capacity=True):
    X,y=checked_data(data,values);idx=np.arange(len(X));rows=data.metadata.rows
    try:
        if values['split_mode']=='batch':
            a,b=values['train_batches'],values['test_batches'];batches=rows.batch_ids
            if (any(v is None for v in batches) or len(a)!=len(set(a)) or len(b)!=len(set(b)) or
                set(a)&set(b) or set(a)|set(b)!=set(batches)):
                fail('批次须完整、两侧无重复/交集且覆盖全部参与行；不自动删除冲突观测','CSV_MODEL_BATCH')
            train=np.array([i for i,v in enumerate(batches) if v in a]);test=np.array([i for i,v in enumerate(batches) if v in b])
        elif values['grouping']=='independent':
            train,test=train_test_split(idx,test_size=values['test_fraction'],random_state=values['seed'],
                stratify=[str(v) for v in y] if values['task']=='classification' else None)
        else:
            train,test=next(GroupShuffleSplit(n_splits=1,test_size=values['test_fraction'],random_state=values['seed']).split(X,groups=groups(data,values)))
    except ValueError as error:fail('当前分组/类别容量无法完成留出：'+str(error),'CSV_MODEL_SPLIT')
    plan=dict(profile='csv-fixed-split/1',config_sha256=digest(config(values)),configuration=config(values),input=content(data),
        rule='explicit_batch_membership' if values['split_mode']=='batch' else 'stratified_row_holdout' if values['grouping']=='independent' and values['task']=='classification' else 'row_holdout' if values['grouping']=='independent' else 'group_shuffle_holdout',
        train_row_ids=[rows.row_ids[int(i)] for i in sorted(train)],test_row_ids=[rows.row_ids[int(i)] for i in sorted(test)],
        grouping=values['grouping'],evaluation='closed_set_holdout' if values['task']=='classification' else 'regression_holdout',
        grouping_scope=dict(snapshot_id=data.metadata.identity.snapshot_id,declared_basis=rows.grouping_basis,declared_scope_id=rows.grouping_scope_id,known_sample_closure=True),
        independence='explicit_row_declaration' if values['grouping']=='independent' else 'sample_mapping' if values['grouping']=='sample' else 'conservative_source_not_physical_independence',
        excluded=[],seed=values['seed'],split_mode=values['split_mode'])
    validate(data,values,plan,check_model_capacity=check_model_capacity)
    return plan

def validate(data,values,plan,*,check_model_capacity=True):
    X,y=checked_data(data,values);ids=data.metadata.rows.row_ids
    if plan.get('profile')!='csv-fixed-split/1' or plan.get('grouping')!=values['grouping'] or plan.get('seed')!=values['seed'] or plan.get('split_mode')!=values['split_mode'] or plan.get('excluded')!=[]:
        fail('冻结划分协议、依据或种子不符；本轮不支持排除观测','CSV_MODEL_SPLIT_STALE')
    if plan.get('config_sha256')!=digest(config(values)) or plan.get('configuration')!=config(values) or plan.get('input')!=content(data):fail('冻结划分的配置或实际输入已变化','CSV_MODEL_SPLIT_STALE')
    a,b=plan['train_row_ids'],plan['test_row_ids']
    if len(set(ids))!=len(ids) or len(set(a))!=len(a) or len(set(b))!=len(b) or set(a)&set(b) or set(a)|set(b)!=set(ids):
        fail('划分行身份重复、交叉、遗漏或不属于原 CSV','CSV_MODEL_SPLIT')
    if len(a)<3 or len(b)<2:fail('至少需要3条训练和2条测试观测','CSV_MODEL_CAPACITY')
    mapping={v:i for i,v in enumerate(ids)};train=np.array([mapping[v] for v in a]);test=np.array([mapping[v] for v in b])
    g=groups(data,values)
    if set(g[train])&set(g[test]):fail('已知同一实物或保守来源跨越训练/测试；不能自动删除冲突行','CSV_MODEL_GROUP_LEAK')
    if values['split_mode']=='batch':
        batches=data.metadata.rows.batch_ids
        if any(v is None for v in batches) or set(values['train_batches'])&set(values['test_batches']) or any(batches[i] not in values['train_batches'] for i in train) or any(batches[i] not in values['test_batches'] for i in test):
            fail('冻结批次划分与真实采集批次不符','CSV_MODEL_BATCH')
    if values['task']=='classification':
        classes={y[i] for i in train};unseen={y[i] for i in test}-classes
        if len(classes)<2 or unseen:fail('训练需至少两类，测试类别必须全部属于训练类；本轮仅闭集评价','CSV_MODEL_CLOSED_SET',unseen_classes=[str(v) for v in unseen])
    if check_model_capacity and values['model']=='pls':
        A=np.asarray(X[train],dtype=np.float64)
        maximum=min(len(train)-1,X.shape[1],int(np.linalg.matrix_rank(A-A.mean(axis=0))))
        if values['n_components']>maximum:fail(f'PLS 潜变量超过训练特征允许范围，最多 {maximum}','CSV_MODEL_COMPONENTS')
    return train,test
