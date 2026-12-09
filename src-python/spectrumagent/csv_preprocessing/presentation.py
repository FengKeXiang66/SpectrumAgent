"""Read-only N02 projection for the shared composer and review card."""
from spectrumagent.extraction.presentation import present as fields_projection

NAMES=dict(order='处理步骤顺序',precision='计算精度',name='输出数据集名称',
    requires_reprocess_confirmation='输入需要再次处理确认',reprocess_confirmed='明确再次处理')

def present(document,registry):
    p=fields_projection(document,registry)
    for collection in ('fields','issues','proposal'):
        for item in p[collection]:
            item['label']=NAMES.get(item['field'],item['label'])
    p['question']='\n'.join(i['label']+'：'+i['message'] for i in p['issues'] if i['field']!='$proposal')
    if document.proposal:p['question']+='\n请核对本轮更新并点击接受；尚未执行。'
    elif document.status=='ready':p['question']='输入和有序步骤已整理；请核对有效参数后明确执行。'
    elif document.status=='cancelled':p['question']='配置已取消，未执行。'
    return p
