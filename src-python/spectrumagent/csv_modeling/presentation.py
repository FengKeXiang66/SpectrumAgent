from spectrumagent.extraction.presentation import present as project, question
from spectrumagent.tasks.service import digest

NAMES=dict(name='模型名称',task='任务',model='模型',split_mode='留出方式',grouping='分组依据',seed='随机种子',
    search_model_mode='模型参数方式',search_folds='交叉验证折数',search_preprocessing='候选预处理链',search_models='候选模型',search_components='PLS 潜变量候选值',search_C='SVM/SVR C 候选值',search_trees='随机森林树数候选值',
    test_fraction='测试比例',train_batches='训练采集批次',test_batches='测试采集批次',independent_rows_confirmed='逐行独立声明',
    n_components='PLS 潜变量数',C='SVM/SVR C',n_estimators='随机森林树数',frozen_split='实际冻结划分')

def label(field):
    if field=='training_order':return '仅在训练集拟合的处理顺序'
    import re
    if match:=re.fullmatch(r't(\d+)_(pca|msc)_(n_components|epsilon)',field):
        return f'训练链第{int(match[1])+1}步 '+('PCA 分量数（非 PLS 潜变量数）' if match[2]=='pca' else 'MSC epsilon')
    return NAMES.get(field,field)

def present(document,registry):
    p=project(document,registry)
    frozen=document.parameters.get('frozen_split')
    summary=None
    if frozen and isinstance(frozen.value,dict) and {'train_row_ids','test_row_ids','grouping','independence','excluded'}<=set(frozen.value):
        v=frozen.value
        summary=dict(train_rows=len(v['train_row_ids']),test_rows=len(v['test_row_ids']),sha256=digest(v),
            grouping=v['grouping'],independence=v['independence'],excluded=v['excluded'])
    p['parameters'].pop('frozen_split',None)
    for kind in ('fields','issues','proposal'):
        for item in p[kind]:
            item['label']=label(item['field'])
            if kind=='fields' and item['field']=='frozen_split':item['value']=summary
    p['question']=question(document,p['issues'],pending='本轮回答已整理，请核对卡片中的更新并点击“接受以上回答与建议”。尚未训练。',
        ready='实际输入、参数及划分已整理，请核对后明确训练。',cancelled='草稿已取消；原任务和历史结果保留。',exclude=('frozen_split',))
    if not p['question']:p['question']='参数已整理，等待实际输入与划分核验；不会自动训练。'
    p['split_summary']=summary
    p['configuration_version']=document.field_version
    if document.field_version==2:
        p['fit_scope']='train'
        p['fit_note']='按冻结训练行逐步拟合，测试行仅 transform；当前审阅尚未拟合。PCA 实际秩/MSC 退化及模型容量在执行时核验；无交叉验证或 train_fold。'
    elif document.field_version==3:
        p['fit_scope']='train_fold'
        p['fit_note']='只在冻结训练集内交叉验证；每折独立拟合处理链和模型，留出测试集不参与选优。选定后在完整训练集拟合，仅评价一次测试集。'
        if summary:summary['folds']=[dict(train_rows=len(f['train_row_ids']),validation_rows=len(f['validation_row_ids'])) for f in frozen.value['folds']]
        values={f['field']:f['value'] for f in p['fields'] if f['verification'] not in ('stale','proposed')}
        def sequence(name):return values[name] if isinstance(values.get(name),list) else []
        count=len(sequence('search_preprocessing'))*sum(len(sequence({'pls':'search_components','svm':'search_C','rf':'search_trees'}[model])) for model in sequence('search_models') if model in ('pls','svm','rf'))
        p['search_summary']=dict(candidate_count=count,folds=values.get('search_folds'),selection_scope='outer_training_folds_only')
    return p
