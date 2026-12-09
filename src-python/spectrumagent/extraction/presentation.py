"""Readable projections of the existing N02 draft; no authorization or IO."""
from spectrumagent.clarification.engine import view

METHOD_NAMES=dict(specified_pixels='指定像元',region_center='区域中心像元',stride='步长采样',region_mean='区域均值',region_median='区域中位数',eroded_mean='腐蚀后均值')
LABELS=dict(method='提取方法',name='数据集名称',source_ids='所选源影像',target_kind='目标类型',regression_targets='区域回归值',target_unit='目标单位',
    grouping_basis='分组依据',grouping_scope_id='分组范围',batches='采集批次',ordinary_without_complete_batches='未知批次的普通保存确认',
    precision='精度',coordinates='指定坐标',step='采样步长',radius='腐蚀半径',minimum_retained_pixels='最少保留像元',quality_filter='质量过滤')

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
    p['question']='\n'.join(i['label']+'：'+i['message'] for i in p['issues'] if i['field']!='$proposal')
    if document.proposal:p['question']+='\n已整理本轮参数更新，请在光谱提取卡片核对并接受；尚未执行。'
    elif document.status=='ready':p['question']='输入与参数已整理，请核对光谱提取卡片并明确执行。'
    elif document.status=='cancelled':p['question']='本次配置已取消，没有执行提取。'
    return p
