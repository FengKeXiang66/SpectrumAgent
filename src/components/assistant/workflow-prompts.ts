export const preprocessingPrompt=(steps:readonly string[])=>`对已确认的 CSV 依次执行${steps.length?steps.join(' → '):'所选预处理'}，保存新 CSV。缺参请询问。`;

export function modelingPrompt(parts:{task:string;model?:string;split?:string;grouping?:string;training?:string}){
  return [`使用上一步 CSV ${parts.task}`,parts.model,parts.split,parts.grouping].filter(Boolean).join('，')+'。'+
    (parts.training?'仅在训练集拟合：'+parts.training+'。':'')+'缺参请询问。先核对划分，不自动训练。';
}
