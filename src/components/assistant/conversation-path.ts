import type {AnnotationBrief,AnnotationCard,WorkflowState} from './api';

export type FlowHint={note:string; prompt?:string};
export type FlowContext={
  project?:string|null; workflow?:WorkflowState; brief?:AnnotationBrief|null; annotation?:AnnotationCard|null;
  canvas?:boolean; saved?:boolean; grouping?:boolean; analysis?:number; adopted?:boolean;
  picking?:boolean; evaluated?:boolean; sampled?:boolean; sampleMissing?:boolean; canAdopt?:boolean;
  sampleReview?:boolean; autoReview?:boolean; hasPlan?:boolean; search?:boolean; editing?:boolean;
};
export const asksForNext=(text:string)=>
  /^(?:下一步(?:呢|做什么|怎么做|该做什么|是什么)?|接下来(?:呢|做什么|怎么做|该怎么做)?|(?:我|现在|当前)?(?:做到哪(?:里|一步)?了|到哪一步了)|查看流程进度)[？?。！!]*$/.test(text.trim());

/** A hint never claims a write or chooses a model. A user can review the suggested text before sending it. */
export function flowHint(c:FlowContext):FlowHint{
  const w=c.workflow, a=c.annotation, b=c.brief, stage=w?.stage;
  const tip=(note:string,prompt?:string)=>({note,prompt});
  if(!c.project)return tip('先新建项目或打开已有项目，再添加数据。');
  if(c.editing)return tip('先应用或取消卡片里的修改，再继续。');
  if(c.canvas&&!c.saved)return tip('核对轮廓和类别。可以补画、擦除，满意后保存。','核对并保存本批');
  if(c.sampleReview||stage==='sampling_review')return c.sampleMissing
    ?tip('先补充采样条件，核对预计光谱数。')
    :tip('核对采样范围、方式和预计条数。确认后会保存光谱表。','确认采样');
  if(stage==='sampling_running'||w?.sampling==='running')return tip('正在提取光谱，完成后会显示基础体检和划分入口。');
  if(stage==='study_running')return tip('正在用训练集交叉验证。完成后再选择正式训练方案。','查看寻优进度');
  if(stage==='training_running')return tip('正在训练模型。完成后检查测试集上的表现。','查看训练进度');
  if(stage==='inference_running')return tip('预测正在运行，完成后可查看明细和导出报告。','查看预测进度');
  if(a?.kind==='mapping')return tip('核对每个文件夹对应的类别，确认后再标注。','确认设置标签');
  if(a?.kind==='automatic'){
    if(a.mapping_intake_id)return tip('请先绑定图片类别，核对标签后再标注。');
    if(a.guide&&a.issues?.length)return tip(a.note||'请核对跳过原因，换一个范围或取消。');
    if(a.guide==='scope')return tip('先选要标注的图片。','自动标注当前导入批次');
    if(a.guide==='method')return tip('选择轮廓方案，可继续调整剪边和最小区域。','自动筛选单波段阈值');
    if(a.blocked)return tip('先核对标注卡上的类别和待处理范围。');
    if(a.operation==='start')return tip('请核对标注范围、方法和剪边宽度。','确认开始自动标注');
    return tip('请核对这次标注操作的内容。');
  }
  if(a)return tip('先处理当前标签或标注卡片。');
  if(b?.task&&['queued','running','canceling'].includes(b.task.status))return tip('正在处理标注，完成后逐图核对。','查看标注进度');
  if(c.autoReview)return tip('自动标注已生成。核对并保存轮廓后再采样。','查看标注结果');
  if(c.picking)return tip('选择项目光谱表或新 CSV。请使用与模型一致的采样方式。');
  if(stage==='inference_draft_ready')return tip('核对本次输入和模型。无需重复做训练时的预处理。','确认预测');
  if(stage==='inference_draft_incomplete')return tip('输入还不完整，请根据预测卡补充数据或参数。');
  if(stage==='inference_completed')return tip(w?.inference?.envi?'已完成原图预测，可查看结果和对比报告。':'查看预测分布和明细。光谱表预测结果包中包含对应模型的 B 报告。','查看预测结果');
  if(stage==='experiment_archived'&&c.evaluated)return tip('可用未参与建模的光谱表核对预测效果，或说“导出 B 报告”。','预测新数据');
  if(stage==='experiment_archived')return tip('先看训练与测试的差距，再用新数据预测。可说“导出 B 报告”。','模型评价');
  if(c.grouping)return tip('按来源整组划分。核对测试组后确认，只用训练集生成 A 报告。','推荐划分');
  if(stage==='study_preview')return tip('核对候选、预处理和折数。寻优只用训练集。',c.hasPlan?(c.search?'确认寻优':'确认运行对比'):undefined);
  if(c.adopted)return tip('已采用候选。沿用原划分和选定的预处理，核对后正式训练。','确认开始训练');
  if(c.canAdopt)return tip('寻优已结束。先查看验证分数，再决定是否采用推荐方案。','采用推荐方案');
  if(c.analysis!==undefined)return c.analysis
    ?tip('A 报告已就绪。可说“AI 解读 A 报告”，或先比较预处理和模型。','建模与寻优')
    :tip('当前数据不足以进行分组验证，请先核对 A 报告的提示。');
  if(stage==='study_completed')return tip('查看候选的验证分数，选定方案后再正式训练。','查看寻优结果');
  if(stage==='training_draft_ready'||stage==='training_draft_incomplete')return tip('核对数据划分、预处理与模型，未确认前不会训练。','查看训练方案');
  if(c.sampled)return tip('光谱已保存。先按来源划分，再对训练集做分析，避免提前用到测试集。','划分数据集');
  if(stage==='csv_review')return tip('先核对列、波长和目标，再确认导入。');
  if(stage==='csv_imported')return tip('确认光谱列和目标。已有模型时也可直接做预测。','查看项目光谱表');
  const n=b?.imported??w?.data_intake?.imported_count??0;
  const saved=b?.saved??w?.data_intake?.ready_count??0;
  if(c.saved||n>0&&saved===n)return tip('标注已保存。先选择如何提取光谱，查看预计条数。','分块采样');
  if(n>0&&!b?.expired&&b?.mapping_record)return tip('核对每张图的类别后选择标注方案。','预览本批自动标注');
  if(n>0)return tip('按文件夹分类时，请先核对标签。也可以手动创建。','按文件夹创建标签');
  if(w?.data_intake)return tip('按导入卡片的提示核对文件和路径。');
  return tip('粘贴数据路径，或用“添加数据”选择文件夹。');
}

export function stepCommand(text:string){
  const key=text.trim().replace(/\s+/g,'').replace(/[。！!]+$/,'');
  if(/^(?:请|帮我)?按文件夹(?:创建|设置|绑定)标签$/.test(key))return 'folders';
  if(key==='确认设置标签')return 'labels';
  if(/^(?:预览本批自动标注|开始自动标注)$/.test(key))return 'preview';
  if(key==='自动筛选单波段阈值')return 'screen';
  if(key==='确认开始自动标注')return 'annotate';
  if(key==='确认采样')return 'sample';
  if(/^(?:请|帮我)?(?:划分数据集|数据集划分|划分数据|开始划分|开始数据分析|分析采样数据)$/.test(key))return 'split';
  if(/^(?:请|帮我)?(?:查看模型评价|模型评价|评价模型|模型评估)$/.test(key))return 'evaluate';
  if(/^(?:保存|导出)A(?:数据分析)?报告$/i.test(key))return 'report-a';
  if(/^(?:保存|导出)B(?:训练模型|模型训练|训练)?报告$/i.test(key))return 'report-b';
  if(/^(?:下载|导出|保存)(?:本次)?预测结果(?:包)?$/.test(key))return 'export';
}

export function trainingConsent(text:string){
  return /^(?:确认训练|确认开始训练|确认正式训练)[。！!]*$/.test(text.trim());
}
