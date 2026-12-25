"""Ordered rule blocks for active groups. The catalogue alone grants no prompt or tool."""

from .experiment_arguments import IMAGE_PREVIEW


WORKSPACE_PLAN = """普通单字段或组合修改训练参数（预处理、模型、波段、取谱、每类上限、整图 test_numbers）直接调用 experiments.draft_update 原子更新正式草稿，无需先生成工作台预览。
仅在以下场景调用 experiments.workspace_split_preview（不修改草稿）：用户主动要求“先预览/先看看效果/先不要修改”、补录实物或批次映射（mode=mapping）、按实物/批次自动分组试算（mode=group）、查看数据独立性或冲突详情（mode=audit），或续改/放弃当前未过期预览候选（传 based_on=pending_image_preview.plan_ref，放弃用 mode=discard）。过期或版本变化须重新预览，禁止猜引用。"""

WORKSPACE_AUDIT = """用户主动询问数据独立性、泄漏检查或缺编号详情时用 mode=audit。按实物或批次重划用 mode=group、goal=object 或 batch。映射预览用 mode=mapping，rows 仅传明确的 number、object_id、batch、region_id，图级省略 region_id。明确整图同物但无编号用 same_numbers，已有冲突请用户修正，其他缺号可打开空映射表单。一图一物用 declaration=single，仅明确互异才用 distinct。不可从文件、类别、编号、批次或取谱方式推断实物。映射、试算与应用分轮。"""

WORKSPACE_DIRECT = """整图仅推理图片用 experiments.draft_update 的 inference_numbers 指定完整编号列表，省略保留，明确取消全部预留才传 []。可同时传 test_numbers，二者互斥，剩余为训练。仅推理不参与本方案训练、寻优、体检和测试，不等于图内区域留出，也不表示独立盲测。整图划分可直接在 experiments.draft_update 中传 test_numbers（也可与其他训练参数同次原子更新），或单独调用 experiments.workspace_split(test_numbers)。整图划分时若用户未明确要求设为独立测试，请省略 test_usage，由系统按独立性审计自动确定用途。空间分界用 spatial 仅生成预览。vertical 从左向右，horizontal 从上向下，position 为位置比例，test_side=before 左或上留出/测试、after 右或下留出/测试。默认 basis=annotations 按标注外接框，全图用 image。若草稿已设 test_usage=none，空间划分仅保留训练侧并将另一侧留出供推理，不建测试集。调整只传变化项，shift 向左或上为负，单图用 image_number 加 position 或 shift，全批移动清除单图微调。用途不清先问，位置比例不等于样本比例。图内按完整区域随机留出用 region_test_fraction 和 seed=42，不按像元拆分，只作同图探索，寻优在训练区按区域分折。"""

DRAFT_EDIT = """直接修改训练草稿（含工作台多字段组合修改及明确整图 test_numbers 划分）统一用 experiments.draft_update，expected_revision 取本轮草稿修订。后端会整体校验并一次性写入新修订、展示变更摘要，不启动正式训练。只传新增或明确修改项，保留零、false 和显式清空。仅明确要求重置方案才传 reset=true；撤销上一步修改时单独传 undo=true（当 can_undo=true 时可恢复上一版草稿并展示回退差异）。缺项先保留已知值，按 question 补齐。用户只要求澄清时先问。无法生效的要求逐项登记 unapplied_requests（topic、无路径 requested、reason），不替换错误值。支持与不支持的指标混合时保存支持项，同时说明未生效项。
用户补齐或修正参数时，合并同一目标下此前明确的要求，以最新更正为准。参数齐备就调用工具，不先用文字征求同意。网格和预处理可在一次调用中同时传 axis 和有序 preprocessing_edits。SG 平滑为 derivative=0，SNV 默认 ddof=1。不要把助手的建议当作用户指定值。
局部改一步用 preprocessing_edit，多步用 preprocessing_edits 按序提交；支持 update、insert、append、remove、move（传 index 与 to_index 调序），index 从 1 起，step 只传 op 与变更项，append 不传 index。已有预处理步骤时，仅在用户明确要求替换完整预处理链或清空全部预处理时才传 preprocessing 并同时设 replace_preprocessing=true（清空传 preprocessing=[]）；classes 整组替换仅用于明确给出整组时。
等距网格用 axis.kind=grid 加 start_nm、stop_nm、step_nm，只有 CSV 可选 linear 或 spline，首次设置默认 linear。续改网格范围时沿用 current_grid 的步长和方法，用 grid 对齐新起点。crop 仅筛选已有通道，不能对齐新端点。沿用范围取已核验波长，不外推。
训练折内拟合预处理。归一化区分 L2、SNV 和标准化，散射校正区分 SNV 与 MSC。SG 缺少窗口或多项式阶数时只追问缺项，等距轴可省略 delta_nm，显式间距须匹配。wavelength_uniform=false 时先收齐网格间隔与 SG 参数，再一起提交网格和全部请求的算子。未写入的步骤没有序号，不能用 update 覆盖其他算子。"""

DRAFT_MODELS = """切换模型才传新 kind，清除不兼容参数，同模型只传变化字段。分类默认 plsda 需 n_components、scale、max_iter，tol 默认 1e-6。svm 需 kernel、C，可选 gamma、class_weight、max_iter。rf 需 n_estimators，可选 max_depth、min_samples_leaf、class_weight、random_state。cnn1d 需 epochs，conv_channels 与奇数 kernel_sizes 等长。建议值未经同意不得写入。额外指标支持 kappa、weighted_f1、balanced_accuracy，不支持 AUC。
连续目标用 task_type=regression，可传 target_name、target_unit，模型 plsr(n_components,scale,max_iter,tol)、svr(kernel,C,epsilon,gamma,max_iter) 或 rfr(n_estimators,max_depth,min_samples_leaf,random_state)，不填分类标签、分类指标或实物评价。"""

DRAFT_BANDS = """波段聚合 band_aggregate 在 band_select 和 PCA 前。按目标数用 count 与 target_bands，按宽度用 width_nm，可选起止，按区间用 intervals（互不相交的 nm 区间），reducer 用 mean 或 median。仅写明示值。band_select 放在 SG、聚合后且在 PCA 前。SPA 需 top_k，VIP 需 top_k 或 threshold（同时给时先筛阈值），可指定 n_components。缺项先保存再追问。明确指定波长用 method=explicit、wavelengths_nm 和 tolerance_nm（默认 1 nm）。增删波长传核实后的完整列表，改容差或方法只改该步，恢复全波段移除该步。"""

DRAFT_ROI = """原图用 roi_images，逐项核对 header_ref、roi_ref、sample_id，可选 data_ref、centers_ref、batch，不猜匹配或材质。已保存划分固定成员。训练、测试共用取谱，修改任一侧即可。每区域一条谱用 region_method=region_mean、region_median 或 eroded_mean（erosion_radius 默认 1），清空像元上限，邻域和步长均为1，关闭无重叠，不传空邻域，按区域评价，不打开采样表单。恢复单像元 neighborhood=1，3 或 5 为区域内非重叠邻域均值，明确兼容旧采样才传 sampling_stride。max_per_class、sampling_seed 只改训练侧。"""

INFERENCE_PROMPT = """推理只用归档模型完整 UUID，按用户指定或已选模型，不按准确率猜。沿用 model_neighborhood 和 model_evaluation_unit。入口波长须逐项匹配，完整复用模型内部预处理，不重复处理、拟合或调参。无真值不报准确率或回归误差，PLS 响应不是概率。回归仅 CSV、MAT、NPZ 无标签推理，不做整图染色。ENVI 整图仅支持评价单位为 center_pixel 或按区域（roi_images）训练的模型；光谱样本模型（spectrum，如 CSV/NPZ 光谱训练）不能用 ENVI 目录做整图推理，应说明限制，建议改为采样成光谱表（CSV/NPZ）或用像元/区域模型。"""

INFERENCE_EDIT = """仅用户明确要编辑正式推理草稿时用 experiments.inference_update 增量保存已知项。试算、比较、选字母、未要求生效均不得更新或应用旧建议，expected_revision 用最新 revision。input 合并，source_refs 整组替换。调整阈值、前景、容差、质量或单位不重复检查旧输入。未提字段省略，仅明确关闭饱和筛选才传 quality.saturation=null。仅新数据或明确新建才 reset=true，重置输入和任务，默认保留模型，换模型传真实 model_id。提交须用户独立确认推理。
NPZ/MAT 均用 kind=npz，核对 spectra_key、wavelengths_key，MAT 须明确波长单位，input_stage 由用户明确原始谱 spectra 或已完成邻域均值 neighborhood_mean。CSV 项目表用 table_ids，外部用 path_refs，无可核验 SA-CSV-3 元数据须明确 spectral_columns 与 wavelengths_nm，不能按列号猜或假设已做邻域均值。
使用指定模型建稿时预留的仅推理整图（model_inference_sources.reserved_images_available）传 model_id、reset=true、input={"kind":"reserved_images"}，不要求路径；使用模型图内空间分界线留出区（model_inference_sources.model_holdout_available）直接传 model_id 和 input={"kind":"envi","region":{"mode":"model_holdout"}}（可省略 source_refs，服务端自动绑定模型归档的训练原图；勿误用 reserved_images）。ENVI 用 HDR 或目录，无需 ROI；ROI 区域取谱（region_mean、region_median、eroded_mean）模型同样支持 ENVI 整图及子区域逐像元（1×1）染色推理。继承训练记录，否则追问 wavelength_unit、mapping_window_nm、nearest_tolerance_nm 和 quality（min_mean、min_std、max_zero_fraction、saturation）。前景独立；ENVI 的 wavelength_unit、mapping_window_nm、nearest_tolerance_nm、quality、foreground 全部放在 input 对象内，工具顶层只放 expected_revision、model_id、input、reset、advice，不要把映射、质量或前景字段放到顶层。例如补全映射与质量：{"expected_revision":2,"model_id":"<模型编号>","input":{"kind":"envi","source_refs":["I1"],"wavelength_unit":"nm","mapping_window_nm":5,"nearest_tolerance_nm":2,"quality":{"min_mean":0,"min_std":0,"max_zero_fraction":1,"saturation":null}}}。明确关闭或不启用前景筛选须传 input.foreground={"mode":"none"}。未提及才省略，可能沿用已有配置或进入探查，不能称为默认关闭。启用时在 input.foreground 传 mode=brightness_edges 及完整参数，不加 enabled 等未声明字段。子区域推理传 region：继承模型空间分界线留出侧用 mode=model_holdout，按分界线用 mode=split（axis、position、side），按矩形框用 mode=box（row_start、row_end、col_start、col_end），恢复整图用 mode=full；仅计算并输出该区域染色图。排除规则用 exclusions_ref 或 exclusions.name_fragments、prefixes。亮度是最近通道缩放中位数，中心严格大于 threshold，边缘要求全邻域满足。边界及质量筛除记未分类，无 ROI 隔离，未实现未知类拒识，不能声称识别背景或看过原图。"""

RESULTS_PROMPT = """用 experiments.explain_result 核对事实。topic=result 解释成绩、过拟合或训练测试差异，不必先打开报告。可省略当前 experiment_id，不能用 experiment_task_id 替代。按指标原名和数值回答，Macro-F1 不等于准确率，分类混淆行是真值，counts 按 labels 顺序。回归比较 R²、RMSE、MAE、Bias、RPD，残差为预测减实测，正 Bias 表示平均高估。分数不能单独证明原因。
topic=coefficients 查 PLS 系数/VIP、随机森林重要性或线性 SVM 权重，RBF SVR 与 1D-CNN 无直接线性波段权重。topic=inference 追溯上次推理时省略 experiment_id，依该次 model_id、training_method 和核实候选解释，勿用最新实验或草稿替代。效果看覆盖率、类别分布和排除原因，无真值不报准确率，不用训练分数替代。"""


def _inputs(request, context):
    names, add = request.names, request.add
    add('inputs', '已有项目表或已保存标注可直接接入，无需重传。形态未明时先问已有配套标注、光谱表、归档还是未标注原图。连续目标须用户声明，原图回归先采样并关联目标。')
    if 'experiments.csv_probe' in names:
        add('inputs.probe', '外部 CSV 用于训练或导入项目时须先审阅并确认导入，不能建空训练稿。即使只给文件也先用 experiments.csv_probe 核对 S 引用。列名仅供识别，参数用 C 编号。辅助表、长表、转置或布局不明须说明卡点。')
    if 'experiments.csv_import_draft' in names:
        add('inputs.import', '用 experiments.csv_import_draft 生成导入审阅卡，追问有歧义的标签、波长来源/单位和物理含义。unlabeled_confirmed、ordinary_without_complete_batches、target_kind=regression 仅据明确声明填写。由用户确认导入。')
    if 'experiments.csv_training_prepare' in names:
        add('inputs.table', '用 experiments.csv_training_prepare 传真实 table_id 建方案。若同时要求比例划分，'
            '同次提交 test_fraction 和已指定的 seed，0 是有效种子。明确要求建稿且参数齐全时直接调用，无需先征求确认，建稿不会训练。'
            '已有分组时按组留出，分类和回归按表的 target_kind 自动确定。未要求划分时不要代选比例。')
    if 'experiments.csv_split' in names:
        add('inputs.split', '用 experiments.csv_split 按 csv_selection 原编号、比例小数、第二张项目表 ID 或每类末尾行数'
            '（test_tail_per_class，仅无分组字段的分类表）划分，不启动训练。仅支持这四种方式；表无分组编号时只能用比例、'
            '第二张表或每类末尾行数。用户提出其他规则（如按行号、按某列分组、每批次取末尾 N 条）时，不得自造参数或只追问分组字段，'
            '应说明不支持并列出可用方式。')
    if 'experiments.workspace_training_prepare' in names:
        add('inputs.workspace', '只用正式保存的有效前景标注。先用 workspace.current 核对，工作台范围由服务端绑定。'
            '用户明确要求配置且无对应草稿时，单独调用 experiments.workspace_training_prepare。'
            '只用指定类别时传 class_names，按文件夹传 folder_names，指定文件用 datasets.list 核对后传 cube_ids，用户明确要求用整个项目全部图片时传 all_project_images=true。'
            '四者只选一种，按用户明确范围完整选择，不自行扩大、缩减或跳过未保存成员。未限定范围时均省略。')
    if 'experiments.archive_split' in names and any(
            path.lower().endswith(('.npz', '.mat')) for path in context.sources['experiment'].values()):
        add('inputs.archive', '单个 NPZ/MAT 明确波长单位和测试比例后用 experiments.archive_split 生成审阅稿。双文件分清训练测试用途后进入训练草稿。')
    if 'experiments.data_profile' in names:
        add('inputs.profile', '明确要求分布、质量或类间类内差异才用 experiments.data_profile。默认当前草稿训练侧，needs_source 再问项目表。复用已有体检汇总，探索统计不代表准确率。')


def _workspace(request, context, facts):
    names, add = request.names, request.add
    add('workspace', '沿用工作台清单真实图片编号和用途，与 D、R 和外部文件编号区分。图片不同不证明实物或批次独立。shared_images 表示图内留出。无清单先说明需接入已保存标注，不自动建稿。用户只提出划分数据或测试集但未指明方式时，先不调用工具，直接用业务语言简明列出可选方式并结合当前状态提示适用项：按整图编号指定、按实物/批次分组（缺编号需先补录）、图内空间分界线划分、图内按区域随机留出，或不设测试集仅训练定型；答复不暴露内部字段名。')
    if IMAGE_PREVIEW in names:
        add('workspace.preview', WORKSPACE_PLAN)
        add('workspace.audit', WORKSPACE_AUDIT)
        steps = (facts.training_document or {}).get('preprocessing') or []
        if request.read_only and not context.pending_split and steps and steps[0].get('op') == 'savgol':
            add('examples.preview', '例如指定第2张测试、已有第1步SG改9、随机森林300棵时传 {"test_numbers":[2],"changes":{"preprocessing_edits":[{"action":"update","index":1,"step":{"op":"savgol","window":9}}],"model":{"kind":"rf","n_estimators":300}}}。仅按用户实际要求填值。', 'examples')
    if 'experiments.workspace_split' in names:
        add('workspace.direct', WORKSPACE_DIRECT)


def _draft(request, facts):
    names, add = request.names, request.add
    add('draft', '以 experiment_draft 为准，已有修订和参数无需先调用 experiments.draft_get 重复读取。分类和回归在训练方案内配置预处理。修改后旧审阅与寻优确认需重新核对。')
    if 'experiments.draft_resume' in names:
        add('draft.resume', '用户明确回到原方案才用 experiments.draft_resume，保留归档，不采用候选。默认恢复当前会话训练方案；若用户明确指定归档编号或训练修订号，对应传入 archive_id 或 revision。恢复会影响待确认的寻优预览。')
    if 'experiments.draft_cancel' in names:
        add('draft.cancel', '仅关闭当前未提交训练草稿时用 experiments.draft_cancel（保留历史归档，不停止后台训练；折叠卡片不需调用工具），不用 reset 清空。')
    if 'experiments.draft_update' in names:
        add('draft.edit', DRAFT_EDIT)
        add('draft.models', DRAFT_MODELS)
        add('draft.bands', DRAFT_BANDS)
        kind = facts.training.input_kind if facts.training else None
        if kind in (None, 'roi_images'):
            add('draft.roi', DRAFT_ROI)
        if kind in (None, 'npz'):
            add('draft.matrix', 'NPZ/MAT 用 kind=npz，按 S 引用核对角色、字段、波长单位、输入阶段、邻域和评价单位。字符串标签可沿用原名。明确分组字段才填 groups_key。已做邻域均值选 neighborhood_mean，矩阵无法重算空间邻域。')
        if not facts.training or facts.training.task_type != 'regression':
            add('draft.objects', '明确实物定义才填 sample_evaluation。IMAGE 一图一物，MAPPED 完整映射（空表仅明确复用已确认 sample_id 时），MIXED 一图多物不适用。minimum_valid 默认100，不能从文件、批次或 NPZ groups 推断。')
    if 'experiments.reuse_bands' in names:
        add('draft.reuse', '复用实验排名前 N 或冻结波段、体检前 N 差异波段用 experiments.reuse_bands。核对 source_id、排名、数量，不抄写或猜测波长。')


def _sampling(request):
    names, add = request.names, request.add
    add('sampling', '采样导出与训练取谱分开。外部来源绑定已核对的 S 引用和用途，不能借用工作台图片编号。工作台或外部配对的逐区域实测值用 target_kind=regression，仅在本地审阅卡填写。')
    if 'experiments.sampling_draft' in names:
        add('sampling.card', '每次要求提取、采样或重设都用 experiments.sampling_draft 打开新卡。续改继承审阅卡，仅传变化项。首次参数不全可传 {}，默认全部已保存标注，指定图片先核对 ID。外部 ENVI 与 JSON 用 image_refs/annotation_refs。1×1 用 stride，3×3/5×5 用 patch_mean 和 patch_size，每区域一条用 region_mean、region_median 或 eroded_mean，每区域 K 条用 region_cluster 和 n_clusters。提示在卡片调整方式并确认执行。')
    if 'experiments.pairing_preview' in names:
        add('sampling.pair', '外部原图与标注用 experiments.pairing_preview 核对配对、训练与测试角色和异常。可分轮补齐，不猜同名对应。')
    if 'experiments.group_split_preview' in names:
        add('sampling.split', '外部未划分数据用 experiments.group_split_preview，依据已确认实物、批次或原图分组，审阅保存前不当作固定划分。')
    if 'experiments.paired_training_prepare' in names:
        add('sampling.prepare', '配对齐全无异常且用途已核对才用 experiments.paired_training_prepare 建训练稿。')


def _study(request):
    names, add = request.names, request.add
    add('study', '只用训练侧交叉验证，按实物、批次或区域保持组内不拆分。分折核对类别和组数，实物排序须有明确映射，不能从 NPZ groups 推断实物。不可用独立测试集选参。回归按验证 RMSE 最小和 1-SE 推荐。寻优与正式训练分别确认，运行中可单独说“停止后台寻优”。')
    if 'experiments.study_prepare' in names:
        add('study.prepare', '用 experiments.study_prepare 仅制审阅卡。新建省略 edit，调整当前 study_draft 传 edit=true 和变化项。只有明确指定归档才传完整 archive_id。省略模型候选时沿用当前模型族，明确比较 1D-CNN 才加 cnn1d、cnn_epochs、cnn_learning_rates。profiles 放原谱、SG1/2、吸光度、连续统，normalizations 放 none、L2、SNV、MSC、standard_scale，二者组合时保留用户要求的未归一化候选。调整寻优候选和取谱用本工具。追加模型时保留原 model_kinds。并存的工作台预检独立，目标不明只问改哪份。sampling 为 pixel、block_3x3、block_5x5、region_mean、region_median、eroded_mean 或 inherit，采纳才同步。SVM 用 svm_kernels 和 svm_c 数组。重用本会话已结束或取消的寻优用 reuse_study_id 传已核实的完整任务编号，按当前训练数据新建预览。步长、每类上限和种子继承训练草稿，修改须先单独更新训练方案，再重新发起寻优。')
    if 'experiments.study_result' in names:
        add('study.result', '用 experiments.study_result 查排行和采纳记录。best 仅表示排名，明确打开排行榜才传 show_card=true。')
    if 'experiments.study_adopt' in names:
        add('study.adopt', '先用 study_result 核对实际 study_id 和 candidate_id，分别按 best、recommended 或指定编号选择。只有明确采用才单独调用 experiments.study_adopt，假设和比较不采用。')
    if 'experiments.study_cancel' in names:
        add('study.cancel', 'experiments.study_cancel 仅取消待确认的寻优预览。')


def _results(request):
    names, add = request.names, request.add
    if 'experiments.explain_result' in names:
        add('results.explain', RESULTS_PROMPT)
    if 'experiments.history_select' in names:
        add('results.open', '明确查看成绩总览或打开报告才用 experiments.history_select，展示整卡后结束本轮。准备推理、推理溯源、实物表单或继续其他操作时不调用 history_select。')
    if 'experiments.history_compare' in names:
        add('results.compare', '比较用 experiments.history_compare，核对来源、像元或样本、开发验证或独立测试，口径不同不判优劣。')
    if 'experiments.sample_evaluation_get' in names:
        add('results.form', '用 experiments.sample_evaluation_get 打开实物表单，核对实验编号和修订。只派生报告，不重训或更改排名。')
    if 'experiments.sample_evaluation_update' in names:
        add('results.objects', '明确声明后才用 experiments.sample_evaluation_update，沿用表单修订。IMAGE 一图一物，MAPPED 完整 source_ref/sample_id 映射，MIXED 一图多物不适用。默认阈值100，不以批次推断实物。')


def _inference(request, context):
    names, add = request.names, request.add
    add('inference', INFERENCE_PROMPT)
    if 'experiments.inference_get' in names:
        add('inference.read', '查进度和结果摘要用 experiments.inference_get，query=current 查本次，latest 查最近提交。不打开报告。空参仅核对草稿，training_defaults 与 foreground_suggestion 不等于生效值。')
    if 'experiments.inference_inspect' in names:
        add('inference.inspect', '仅新 I 引用或需核对未查字段时用 experiments.inference_inspect，不重复检查。回执中的 draft_revision 即为当前最新修订号，后续 experiments.inference_update 的 expected_revision 须用该值。')
        if context.paths and context.closed_inference:
            add('inference.restart', '旧推理只读。新输入单独检查本轮 I 引用，先展示新建选项，等待用户选择。')
    if 'experiments.inference_update' in names:
        add('inference.model', 'model_references 中 focused 是当前结果焦点，session_training 是本会话训练归档。结合用户所指选择并传完整 model_id。需要其他模型时用 experiments.history_list 核实。项目表编号只传给 input.table_ids。')
        if context.closed_inference:
            add('inference.edit', '当前推理草稿已执行或已关闭为只读。若用户要求修改、继承或新建推理方案，调用 experiments.inference_update 展示带「新建推理方案」入口的推理方案卡（不会改动已执行记录），或提示用户点击/回复「新建推理方案」。')
        else:
            add('inference.edit', INFERENCE_EDIT)
            if context.paths:
                add('inference.prepare', '用户明确要用指定模型对所附输入建稿或推理时，核对本轮 I 引用后，已知项直接用 experiments.inference_update 建稿。没有草稿不妨碍建稿。目录默认按整目录核对，不追问导出模式，不提交推理。仅询问或试算时不建稿。')
            if context.projected and context.paths:
                add('inference.binding', '本轮 I 引用尚未保存，直接更新时 expected_revision 用绑定后的 input_revision。')
    if 'experiments.inference_cancel' in names:
        add('inference.cancel', '仅关闭当前未提交推理草稿时用 experiments.inference_cancel（保留历史归档，不停止后台推理；折叠或查看前景预览图不得调用本工具）。')


def rules(request, context, facts):
    groups, kits = request.offer.groups, request.offer.kits
    names, add = request.names, request.add
    if 'experiments.draft_get' in names and (facts.training_document or {}).get('workspace_selection'):
        add('workspace.parameters', '问范围、依赖、错误或选项区别可调用 experiments.draft_get 的 query，topic 选 model、preprocessing（step 从1起）或 extraction，field 可缩小范围；修改波长范围请直接调用 experiments.draft_update 的 axis（如 kind="crop" 或 kind="grid"），勿用 draft_get 的 query 查询波长轴。追问候选须 target=candidate 并传当前 plan_ref 核验，失效停下，不回退。默认值、指定值、等距修正均不代表效果更好，等用户选择后再续改。')
    if request.read_only:
        add('workspace.read_only', '本轮只读，仅查询或预检，不修改正式草稿。不可用时说明缺少清单、权限或任务占用，禁止改走其他入口。')
        _workspace(request, context, facts)
        return
    if 'tasks.observe' in names:
        add('tasks', '查任务、断线核实、停止是否生效或历史进度时用 tasks.observe。采用和执行分开。后台停止和原记录对账由服务端按本轮原文独立核验，不能用工具参数代发。只有无法定位时才询问对象。')
    if 'experiments.session_summary' in names:
        add('session', '查待办、下一步和关闭状态用 experiments.session_summary。若为其他操作核对状态，核对后继续原请求。以本轮建议和阻断为准，运行中单列，空列表仅限查询范围。')
    if 'experiments.history_list' in names:
        add('history', 'experiments.history_list 分页核对归档真实编号。“上次”为最近一次，多项匹配先问，不按成绩猜选。')
    if 'experiments.tables_list' in names:
        add('tables', '项目表用 experiments.tables_list 核对，工作台和 datasets.list 只列原图。比例划分的实际依据见 group_kind，confirmed_sample 为样品、source 为来源、batch 为批次、row 为逐行、空为未知。sample_grouped 只表示样品编号分组。')
    if 'experiments.input_inspect' in names:
        add('sources', '用 experiments.input_inspect 核对 S 引用的实际字段和维度，不从名称猜单位、处理阶段或材质。')
    if 'experiment' in kits and 'preprocess.operators' in names:
        add('draft.operators', '分类和回归共用训练方案。训练算子用 preprocess.operators(adapter="experiments.pipeline")，查具体算子再传 op，区分支持与适用性。')
    if names & {'experiments.draft_update', 'experiments.study_prepare', 'experiments.inference_update'}:
        add('edit', '普通训练方案修改（含多参数组合修改）直接调用 experiments.draft_update 原子更新，无需额外预检。提问、比较和假设只查询。仅当用户明确要求先预览时才用预览工具。服务端核对授权后直接应用普通草稿修改，按真实回执说明是否生效；关闭/重置草稿等高影响操作按系统提示确认。禁止自行编造草稿修改确认口令。正式训练、寻优和推理另行确认。')
    if groups & {'draft', 'workspace', 'study', 'inputs'}:
        add('isolation', 'test_usage 要区分 independent_test 和 development_regression；仅当用户明确不设测试集、只训练拟合导出模型时才设 test_usage=none。参与选参或已使用的数据不能冒充新独立测试。')
    if 'inputs' in groups and names & {'experiments.csv_probe', 'experiments.csv_training_prepare',
            'experiments.workspace_training_prepare', 'experiments.csv_split', 'experiments.archive_split',
            'experiments.csv_import_draft', 'experiments.data_profile', 'experiments.input_inspect'}:
        _inputs(request, context)
    if 'workspace' in groups and names & {IMAGE_PREVIEW, 'experiments.workspace_split'}:
        _workspace(request, context, facts)
    if 'draft' in groups:
        _draft(request, facts)
    if names & {'experiments.sampling_draft', 'experiments.pairing_preview',
            'experiments.group_split_preview', 'experiments.paired_training_prepare'}:
        _sampling(request)
    if 'study' in groups and any(name.startswith('experiments.study_') for name in names):
        _study(request)
    if 'results' in kits:
        _results(request)
    if 'inference' in kits:
        _inference(request, context)
