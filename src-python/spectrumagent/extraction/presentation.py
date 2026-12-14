"""Readable projections of the existing N02 draft; no authorization or IO."""
from spectrumagent.clarification.engine import view

METHOD_NAMES=dict(patch_mean='无重叠邻域均值',region_cluster='区域聚类',specified_pixels='指定像元',region_center='区域中心像元',stride='步长采样',region_mean='区域均值',region_median='区域中位数',eroded_mean='腐蚀后均值')
LABELS=dict(method='提取方法',name='数据集名称',source_ids='所选源影像',target_kind='目标类型',regression_targets='区域回归值',target_unit='目标单位',
    grouping_basis='分组依据',grouping_scope_id='分组范围',batches='采集批次',ordinary_without_complete_batches='未知批次的普通保存确认',
    precision='精度',coordinates='指定坐标',step='采样步长',radius='腐蚀半径',minimum_retained_pixels='最少保留像元',quality_filter='质量过滤')

def unanswered(document,issues):
    """Display pending answers separately; never alter issues, status or authority."""
    answered={c.field for c in document.proposal.changes if c.action in ('set','suggest')} if document.proposal else set()
    blocked={i['field'] for i in issues if i['category'] in ('invalid','conflict','stale','ambiguous')}
    return [i for i in issues if i['field']!='$proposal' and
            not (i['category']=='missing' and i['field'] in answered-blocked)]


def question(document,issues,*,pending,ready,cancelled,exclude=()):
    remaining=[i for i in unanswered(document,issues) if i['field'] not in exclude]
    text='\n'.join(i['label']+'：'+i['message'] for i in remaining)
    if document.proposal:
        return pending+('\n仍需补充：\n'+text if text else '')
    if document.status=='ready':return ready
    if document.status=='cancelled':return cancelled
    return text


def present(document,registry):
    p=view(document,registry)
    p['issues']=[{**i,'label':LABELS.get(i['field'],'输入' if i['field'].startswith('$') else i['field'])} for i in p['issues']]
    p['proposal']=[dict(**c.model_dump(exclude_unset=True),label=LABELS.get(c.field,c.field)) for c in document.proposal.changes] if document.proposal else []
    _,fields=registry.get(document.provider_id,document.field_version)
    values={};display=[]
    for field in fields:
        parameter=document.parameters.get(field.name)
        if not parameter or any(k not in values for k in field.dependencies) or not field.active(values):continue
        if parameter.verification not in ('stale','proposed'):
            try:
                value=field.adapter.validate_python(parameter.value,strict=True)
                if field.validate(value,values) is None:values[field.name]=value
            except ValueError:pass
        if field.name!='source_ids':display.append(dict(field=field.name,label=LABELS.get(field.name,field.name),value=parameter.value,verification=parameter.verification,source=parameter.source))
    p['fields']=display
    p['question']=question(document,p['issues'],pending='本轮回答已整理，请核对卡片中的更新并点击“接受以上回答与建议”。接受后才会更新配置，尚未执行。',
        ready='输入与参数已整理，请核对光谱提取卡片并明确执行。',cancelled='本次配置已取消，没有执行提取。')
    return p
