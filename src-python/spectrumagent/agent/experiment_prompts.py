"""Ordered rule blocks for active groups. The catalogue alone grants no prompt or tool."""

from .experiment_arguments import IMAGE_PREVIEW


WORKSPACE_PLAN = """普通单字段或组合修改训练参数（预处理、模型、波段、取谱、每类上限、整图 test_numbers）直接调用 experiments.draft_update 原子更新正式草稿，无需先生成工作台预览。
仅在以下场景调用 experiments.workspace_split_preview（不修改草稿）：用户主动要求“先预览/先看看效果/先不要修改”、补录实物或批次映射（mode=mapping）、按实物/批次自动分组试算（mode=group）、查看数据独立性或冲突详情（mode=audit），或续改/放弃当前未过期预览候选（传 based_on=pending_image_preview.plan_ref，放弃用 mode=discard）。过期或版本变化须重新预览，禁止猜引用。"""

WORKSPACE_AUDIT = """用户主动询问数据独立性、泄漏检查或缺编号详情时用 mode=audit。按实物或批次重划用 mode=group、goal=object 或 batch。映射预览用 mode=mapping，rows 仅传明确的 number、object_id、batch、region_id，图级省略 region_id。明确整图同物但无编号用 same_numbers，已有冲突请用户修正，其他缺号可打开空映射表单。一图一物用 declaration=single，仅明确互异才用 distinct。不可从文件、类别、编号、批次或取谱方式推断实物。映射、试算与应用分轮。"""

WORKSPACE_DIRECT = """整图仅推理图片用 experiments.draft_update 的 inference_numbers 指定完整编号列表，省略保留，明确取消全部预留才传 []。可同时传 test_numbers，二者互斥，剩余为训练。仅推理不参与本方案训练、寻优、体检和测试，不等于图内区域留出，也不表示独立盲测。整图划分可直接在 experiments.draft_update 中传 test_numbers（也可与其他训练参数同次原子更新），或单独调用 experiments.workspace_split(test_numbers)。整图划分时若用户未明确要求设为独立测试，请省略 test_usage，由系统按独立性审计自动确定用途。空间分界用 spatial 仅生成预览。vertical 从左向右，horizontal 从上向下，position 为位置比例，test_side=before 左或上留出/测试、after 右或下留出/测试。默认 basis=annotations 按标注外接框，全图用 image。若草稿已设 test_usage=none，空间划分仅保留训练侧并将另一侧留出供推理，不建测试集。调整只传变化项，shift 向左或上为负，单图用 image_number 加 position 或 shift，全批移动清除单图微调。用途不清先问，位置比例不等于样本比例。图内按完整区域随机留出用 region_test_fraction 和 seed=42，不按像元拆分，只作同图探索，寻优在训练区按区域分折。"""

DRAFT_EDIT = """普通编辑用 experiments.draft_update，试算候选含局部采纳用 preprocess.adoption。合并同一目标的参数，以最新更正为准。续办只补未保存项，不重建。保留零、false 和显式清空。仅明确重置才 reset。只看影响不保存，建议不代替决定。未生效项及原因写 unapplied_requests。
局部调整用 preprocessing_edits，改候选用 comparison 保留未改维度，单一配置用 preprocessing 和 model。未写入的步骤没有序号。裁剪筛原通道，等距重采样用 grid，仅 CSV 可选方法。续改网格沿用原步长和方法，不外推。
SG 平滑的阶数指多项式次数，只有求导才设非零 derivative。缺窗口或多项式阶数只追问缺项。非等距轴收齐网格间隔与 SG 参数后和全部算子一次提交，等距轴可省略 delta_nm。区分 L2、SNV、标准化与 MSC。"""

DRAFT_MODELS = """同模型只传变化项，切换 kind 清除不兼容参数。lda 为自动收缩 LDA。PLS 需 n_components、scale、max_iter。SVM/SVR 需 kernel、C，随机森林需 n_estimators。回归用 plsr、svr、rfr。"""

DRAFT_BANDS = """屏蔽波段用 draft_update 顶层 excluded_ranges_nm，传完整区间列表，每项为一对起止波长（nm，含端点），空列表清除，可与 axis.kind=crop 同改。先屏蔽，再分段 SG 和波段聚合，再 band_select，最后 PCA。聚合区间不可重叠。SPA 需 top_k，VIP 需 top_k 或 threshold（同时给先筛阈值）。明确波长用 explicit，增删传核实后的完整列表，改容差只改该步，恢复全波段移除该步。"""

DRAFT_ROI = """原图用 roi_images，逐项核对 header_ref、roi_ref、sample_id，可选 data_ref、centers_ref、batch，不猜匹配或材质。已保存划分固定成员。训练、测试共用取谱，修改任一侧即可。每区域一条谱用 region_method=region_mean、region_median 或 eroded_mean（erosion_radius 默认 1），清空像元上限，邻域和步长均为1，关闭无重叠，不传空邻域，按区域评价，不打开采样表单。恢复单像元 neighborhood=1，3 或 5 为区域内非重叠邻域均值，明确兼容旧采样才传 sampling_stride。max_per_class、sampling_seed 只改训练侧。"""

INFERENCE_PROMPT = """推理只用归档模型完整 UUID，按用户指定或已选模型，不按准确率猜。沿用 model_neighborhood 和 model_evaluation_unit。入口波长须逐项匹配，完整复用模型内部预处理，不重复处理、拟合或调参。无真值不报准确率或回归误差，PLS 响应不是概率。回归仅 CSV、MAT、NPZ 推理，项目表有匹配真值时按实际回执展示评价，不做整图染色。ENVI 整图仅支持评价单位为 center_pixel 或按区域（roi_images）训练的模型；光谱样本模型（spectrum，如 CSV/NPZ 光谱训练）不能用 ENVI 目录做整图推理，应说明限制，建议改为采样成光谱表（CSV/NPZ）或用像元/区域模型。"""

INFERENCE_EDIT = """建立或修改预测方案用 inference_update，无需先确认；正式执行须另行确认。前景试算、比较、选字母不应用旧建议。省略修订号自动绑定当前版本。input 合并，source_refs 整组替换。调整阈值、前景、容差、质量或单位不重复检查旧输入。未提字段省略，仅明确关闭饱和筛选才传 quality.saturation=null。复制已结束方案用 clone_closed=true 和原修订。新数据重置用 reset=true，默认保留模型，换模型传真实 model_id。
本轮探查的 @F 字段编号与 @C 列编号仅用于对应输入源，需先核对含义，不能凭序号猜用途。NPZ/MAT 均用 kind=npz，核对 spectra_key、wavelengths_key，MAT 须明确波长单位，input_stage 由用户明确原始谱 spectra 或已完成邻域均值 neighborhood_mean。CSV 项目表用 table_ids，外部用 path_refs，无可核验 SA-CSV-3 元数据须明确 spectral_columns 与 wavelengths_nm，不能按列号猜或假设已做邻域均值。
使用指定模型建稿时预留的仅推理整图（model_inference_sources.reserved_images_available）传 model_id、reset=true、input={"kind":"reserved_images"}，不要求路径；使用模型图内空间分界线留出区（model_inference_sources.model_holdout_available）直接传 model_id 和 input={"kind":"envi","region":{"mode":"model_holdout"}}（可省略 source_refs，服务端自动绑定模型归档的训练原图；勿误用 reserved_images）。ENVI 用 HDR 或目录，无需 ROI；ROI 区域取谱（region_mean、region_median、eroded_mean）模型支持 ENVI 整图及子区域染色，input.neighborhood 可设正奇数滑动平均窗口，省略沿用训练邻域。中心像元及受管模型固定训练邻域。继承训练记录，否则追问 wavelength_unit、mapping_window_nm、nearest_tolerance_nm 和 quality（min_mean、min_std、max_zero_fraction、saturation）。前景独立；ENVI 的 wavelength_unit、mapping_window_nm、nearest_tolerance_nm、quality、foreground 全部放在 input 对象内，采纳当前已展示的探查建议只传 probe_id 和 expected_revision，普通编辑用 expected_revision、model_id、input、reset、advice，不要把映射、质量或前景字段放到顶层。例如补全映射与质量：{"expected_revision":2,"model_id":"<模型编号>","input":{"kind":"envi","source_refs":["I1"],"wavelength_unit":"nm","mapping_window_nm":5,"nearest_tolerance_nm":2,"quality":{"min_mean":0,"min_std":0,"max_zero_fraction":1,"saturation":null}}}。明确关闭或不启用前景筛选须传 input.foreground={"mode":"none"}。未提及才省略，可能沿用已有配置或进入探查，不能称为默认关闭。启用时在 input.foreground 传 mode=brightness_edges 及完整参数，不加 enabled 等未声明字段。子区域推理传 region：继承模型空间分界线留出侧用 mode=model_holdout，按分界线用 mode=split（axis、position、side），按矩形框用 mode=box（row_start、row_end、col_start、col_end），恢复整图用 mode=full；仅计算并输出该区域染色图。排除规则用 exclusions_ref 或 exclusions.name_fragments、prefixes。亮度是最近通道缩放中位数，整个窗口均须严格大于 threshold，且避开边缘。top_min、bottom_min 屏蔽上下行，left_min、right_min 屏蔽左右列。边界及质量筛除记未分类，无 ROI 隔离，未实现未知类拒识，不能声称识别背景或看过原图。"""

RESULTS_PROMPT = """用 experiments.explain_result 核对事实。topic=result 解释成绩、过拟合或训练测试差异，不必先打开报告。可省略当前 experiment_id，不能用 experiment_task_id 替代。development_regression 仅说明开发复核用途，不能据此推断留出数据曾参与拟合或调参。按指标原名和数值回答，Macro-F1 不等于准确率，分类混淆行是真值，counts 按 labels 顺序。回归比较 R²、RMSE、MAE、Bias、RPD，残差为预测减实测，正 Bias 表示平均高估。类别召回和错分去向直接据 result 的混淆矩阵计算，只有明确问哪张原图时用 topic=errors。role=train 看训练拟合，role=test 看测试。development_regression 仅复核已有数据，不能推断独立泛化。用归档事实作答，核查建议和事实分开。
topic=coefficients 查 PLS 系数/VIP、随机森林重要性或线性 SVM 权重，RBF SVR 与 1D-CNN 无直接线性波段权重。topic=inference 追溯上次推理时省略 experiment_id，依该次 model_id、training_method 和核实候选解释，勿用最新实验或草稿替代。效果看覆盖率、类别分布和排除原因，无真值不报准确率，不用训练分数替代。"""


def _inputs(request, context):
    names, add = request.names, request.add
    add('inputs', '已有项目表或已保存标注可直接接入，无需重传。形态未明时先问已有配套标注、光谱表、归档还是未标注原图。连续目标须用户声明，原图回归先采样并关联目标。')
    if 'experiments.csv_probe' in names:
        add('inputs.probe', '外部 CSV 用于训练或导入项目时须先审阅并确认导入，不能建空训练稿。即使只给文件也先用 experiments.csv_probe 核对 S 引用。列名仅供识别，参数用 C 编号。辅助表、长表、转置或布局不明须说明卡点。')
    if 'experiments.csv_import_draft' in names:
        add('inputs.import', '用 experiments.csv_import_draft 生成导入审阅卡，追问有歧义的标签、波长来源/单位和物理含义。unlabeled_confirmed、ordinary_without_complete_batches、target_kind=regression 仅据明确声明填写。由用户确认导入。')
    if 'experiments.csv_split' in names:
        add('inputs.split', 'csv_split 按原组号、比例、测试表或每类末尾行数划分。其他规则请说明限制。')
    if 'experiments.workspace_training_prepare' in names:
        add('inputs.workspace', '要用已保存标注的原图建方案时，直接调用 experiments.workspace_training_prepare，一次提交全部已知设置。'
            '全部已保存图用 saved_images=true。已知整图用途时同次传 test_numbers、inference_numbers，按所选范围从1编号，剩余训练。'
            '不要把训练侧单独当作 cube_ids，也不能把图片编号当资源 ID。编号顺序不清时先建稿核对清单。'
            '用指定类别或文件夹选图和按文件夹确定类别是不同要求。指定部分图片先查 D 引用。未限定范围沿用本批，不擅自扩大范围。')
        add('inputs.after_annotation', '标注保存后问下一步，简短说明每个区域取一条平均光谱，想看局部差异可分块。要求采样时用 sampling 组先预览本批，未启用时先启用。直接上色用原图像元方案。')
    if 'experiments.archive_split' in names and any(
            path.lower().endswith(('.npz', '.mat')) for path in context.sources['experiment'].values()):
        add('inputs.archive', '单个 NPZ/MAT 明确波长单位和测试比例后用 experiments.archive_split 生成审阅稿。双文件分清训练测试用途后进入训练草稿。')
    if 'experiments.data_profile' in names:
        add('inputs.profile', '可按科研目标自主调用 experiments.data_profile，优先复用同版本、预处理和抽样条件的摘要。'
            '限当前方案训练侧，工作台也仅用训练侧已保存标注。S1 是实验输入，I1 仅供预测，均不授予整表读取。'
            '用户说数据体检、A报告、数据分析或建模建议时，先核验训练划分，未划分先引导按来源或实物留出；'
            '有训练集时按需调用此工具。只概括一项主要发现、一个限制和下一步。'
            '类别数是观测标签数，光谱条数不等于实物数；比较预处理须用相同的训练内分折。'
            'needs_source 时说明缺少可核验的训练范围。探索统计不代表准确率。')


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
    if 'experiments.inspect' in names:
        add('draft.inspect', '用户要求列出或重新展示训练方案表单卡、重新预检时，直接调用 experiments.inspect({})。draft_get 用于查询参数。')
    add('draft', '当前状态以 experiment_draft 为准，已知修订与参数无需再查。待补字段见 validation_issues；实物编号覆盖率是隔离信息，不等同于缺失配置。历史正文和历史回执不代表本轮操作或授权。只读不算保存，按对象核对本轮 committed 与 turn_draft_changed，同值未改。'
        '查询不会保存。用户明确要求改动且参数充分时直接提交改动，按本轮写回执说明结果。'
        'committed 只说明草稿已保存，can_run 只说明可确认。申请执行不提交任务。训练完成须有对应正式任务的成功终态和归档依据。')
    if (facts.training_document or {}).get('csv_selection'):
        add('draft.guide', '每次只引导一步。先核对分组和独立测试来源，避免同一实物跨组。只用训练数据比较原始光谱和 SNV，分类可从 PLS-DA、回归可从 PLSR 开始。训练前请用户确认。评价时区分训练、交叉验证和留出成绩。')
    if (facts.training_document or {}).get('comparison') and 'experiments.draft_update' in names:
        add('draft.grid', '当前为并列候选。单独用 draft_update 的 comparison 修改候选维度，'
            'preprocessing 和 models 各自传该维度保留的完整列表。省略另一维度即沿用，不改来源或划分。')
    if 'experiments.draft_update' in names:
        add('draft.edit', DRAFT_EDIT)
        add('draft.models', DRAFT_MODELS)
        add('draft.bands', DRAFT_BANDS)
        kind = facts.training.input_kind if facts.training else None
        if kind in (None, 'roi_images'):
            add('draft.roi', DRAFT_ROI)
        if kind in (None, 'npz'):
            add('draft.matrix', 'NPZ/MAT 用 kind=npz，按 S 引用核对角色、字段、波长单位、输入阶段、邻域和评价单位。字符串标签可沿用原名。明确分组字段才填 groups_key。已做邻域均值选 neighborhood_mean，矩阵无法重算空间邻域。')
        if kind != 'csv' and (not facts.training or facts.training.task_type != 'regression'):
            add('draft.objects', '明确实物定义才填 sample_evaluation。IMAGE 一图一物，MAPPED 完整映射（空表仅明确复用已确认 sample_id 时），MIXED 一图多物不适用。minimum_valid 默认100，不能从文件、批次或 NPZ groups 推断。')
    if 'experiments.reuse_bands' in names:
        add('draft.reuse', '复用实验排名前 N 或冻结波段、体检前 N 差异波段用 experiments.reuse_bands。核对 source_id、排名、数量，不抄写或猜测波长。')


def _sampling(request):
    names, add = request.names, request.add
    add('sampling', '采样导出与训练取谱分开。外部来源绑定已核对的 S 引用和用途，不能借用工作台图片编号。工作台或外部配对的逐区域实测值用 target_kind=regression，仅在本地审阅卡填写。')
    if 'experiments.sampling_draft' in names:
        add('sampling.card', '单独取谱用 experiments.sampling_draft，训练或寻优取谱修改走各自草稿。'
            '用户想按区域分类、看光谱差异或仅导出，传 purpose=classify/inspect/export，未指定方法时推荐每区域一条平均谱。'
            '看整体用 region_mean，看局部差异用 patch_mean。新建默认本批已确认标注，无本批默认项目。明确本批传 current_batch=true，仅明确要求全部已保存标注传 false，指定图片核对 cube_ids，外部用 image_refs/annotation_refs。已有卡改选须先取消。'
            '续改仅传变化项，不重传来源。目标和方法都不明确可传 {} 让本机追问。单像元 stride 可指定 step，无重叠块均值、智能分块或推荐块大小用 patch_mean，未指定边长则省略 patch_size 让本机预估，恢复推荐传 null。若指定 13×13 则传 patch_size=13，仅接受奇数且≥3，可设 max_per_class/max_per_region。'
            '每区域仅一块用 max_per_region=1。解释当前预估用 patch_estimate，不用重新建卡。推荐按每类能放下完整块的区域比例，在 3–31 中选最大达标奇数，不代表分类精度。'
            '每区域一条 region_mean、region_median 或 eroded_mean，聚类 region_cluster 需 n_clusters≥2。默认保存 CSV，加存 NPZ 用 export_npz=true。'
            '更换目录用本地另存，不传路径。只在卡片确认一次才执行。新图逐像元上色应用原图建训练草稿。')
    if 'experiments.pairing_preview' in names:
        add('sampling.pair', '外部原图与标注用 experiments.pairing_preview 核对配对、训练与测试角色和异常。可分轮补齐，不猜同名对应。')
    if 'experiments.group_split_preview' in names:
        add('sampling.split', '外部未划分数据用 experiments.group_split_preview，依据已确认实物、批次或原图分组，审阅保存前不当作固定划分。')
    if 'experiments.paired_training_prepare' in names:
        add('sampling.prepare', '配对齐全无异常且用途已核对才用 experiments.paired_training_prepare 建训练稿。')


def _study(request):
    names, add = request.names, request.add
    add('study', '只用训练侧交叉验证，按实物、批次或区域保持组内不拆分。分折核对类别和组数，实物排序须有明确映射，不能从 NPZ groups 推断实物。不可用独立测试集选参。回归按验证 RMSE 最小和 1-SE 推荐。寻优与正式训练分别确认，运行中可单独说“停止后台寻优”。')
    if 'experiments.study_result' in names:
        add('study.result', '问寻优排名或推荐时用 study_result，成功后直接按返回的候选指标和 preprocessing_ops 解读，空列表表示原谱，字段缺失则未知。勿用 tasks.observe 重查。仅按排名指标说明推荐，逐项核对后再比较其他指标。npz_group 表示按组分折，具体依据只看 validation_group_basis，source 为来源分组，不能仅凭技术字段名断言与划分冲突。各折验证组数只读 validation_group_counts，缺失时不可用总组数均分推断。折间标准差反映波动，不能把验证分数当测试成绩。')
    if 'experiments.study_prepare' in names:
        add('study.prepare', 'study_prepare 只准备寻优审阅。续改寻优预览用 edit_study=true，省略模型继承当前模型族。profiles × normalizations 为组合，默认 profiles 仅 raw、sg1、sg2，删减基于现有集合，absorbance、continuum 仅按明确要求添加。模型族放 model_kinds。')
    if 'experiments.study_adopt' in names:
        add('study.adopt', '先用 study_result 核对 study_id。只有明确采用才单独调用 study_adopt，比较不采用。'
            '最佳和推荐分别用 best、recommended 的编号。名次传 rank 和 rank_by（默认 archive，精确率 precision，召回率 recall），'
            '潜变量传 n_components，不把名次或参数当编号，不代选。')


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
        add('inference.inspect', '只核对新输入或未查字段。draft_revision 为该次核对的修订。'
            '问预测下一步、能用哪些数据时，用已选或刚训练的 model_id 调 experiments.tables_list，不读原图、不 inspect、不改方案。'
            '根据行数和取谱方式简要说明，提示选表或提供新数据，不让用户抄编号。')
        if context.paths and context.closed_inference:
            add('inference.restart', '旧推理只读。本轮新输入已关联 I 编号，新建请求无需逐个 inspect。')
    if 'experiments.inference_update' in names:
        add('inference.model', 'model_references 中 focused 是当前结果焦点，session_training 是本会话训练归档。结合用户所指选择并传完整 model_id。需要其他模型时用 experiments.history_list 核实。项目表编号只传给 input.table_ids。')
        if context.closed_inference:
            add('inference.edit', '旧推理只读。用户要求新模型或新输入时，仅调用一次 experiments.inference_update（只传已核实的 model_id，沿用模型可传空对象），系统暂存本轮输入并展示「新建推理方案」，等待用户点击。此时不传 input 或 clone_closed。仅明确原样复制且无新输入才用 clone_closed。查询历史用 inference_get。')
        else:
            add('inference.edit', INFERENCE_EDIT)
            if context.paths:
                add('inference.prepare', '用户明确要用指定模型对所附输入建稿或推理时，核对本轮 I 引用后，已知项直接用 experiments.inference_update 建稿。没有草稿不妨碍建稿。目录默认按整目录核对，不追问导出模式，不提交推理。仅询问或试算时不建稿。')
            if context.projected and context.paths:
                add('inference.binding', '本轮 I 引用尚未保存，直接更新时自动绑定 input_revision。')
    if 'experiments.inference_cancel' in names:
        add('inference.cancel', '仅关闭当前未提交推理草稿时用 experiments.inference_cancel（保留历史归档，不停止后台推理；折叠或查看前景预览图不得调用本工具）。')


def rules(request, context, facts):
    groups, kits = request.offer.groups, request.offer.kits
    names, add = request.names, request.add
    if 'experiments.draft_get' in names:
        add('experiment.wavelengths', '波长间隔查 experiment_draft.wavelength_step_range_nm（当前有效轴相邻波长最小、最大间隔，含屏蔽缺口）。重采样后不能据此推断原始间隔。若无所问数据，如实说明并引导在方案卡点「查看波长详情」。annotations.band_* 仅用于标注画布单图试算，禁止用来查训练波长。')
    if 'experiments.draft_get' in names and (facts.training_document or {}).get('workspace_selection'):
        add('workspace.parameters', '问范围、依赖、错误或选项区别可调用 experiments.draft_get 的 query，topic 选 model、preprocessing（step 从1起）或 extraction，field 可缩小范围；修改波长范围请直接调用 experiments.draft_update 的 axis（如 kind="crop" 或 kind="grid"），勿用 draft_get 的 query 查询波长轴。追问候选须 target=candidate 并传当前 plan_ref 核验，失效停下，不回退。默认值、指定值、等距修正均不代表效果更好，等用户选择后再续改。')
    if request.read_only:
        add('workspace.read_only', '本轮只读，仅查询或预检，不修改正式草稿。不可用时说明缺少清单、权限或任务占用，禁止改走其他入口。')
        _workspace(request, context, facts)
        return
    if 'experiments.history_list' in names:
        add('history', 'experiments.history_list 分页核对归档真实编号。结合目标区分，无法区分再问。')
    if 'experiments.tables_list' in names:
        add('tables', '项目表用 tables_list，原图用 datasets.list。目标唯一且信息充分时直接办理。'
            '预测筛选请传 model_id，先看 prediction_scope，仅 candidate 可继续。shared_images 或 archived_roles 有值时只作复核。'
            '按输入行数区分同名表，明确选中时用 inference_update 绑定模型和 CSV table_ids，正式启动须另行确认。'
            'group_kind 为 confirmed_sample 样品编号、source 来源、batch 批次、row 行。均不证明实物独立。')
    if 'experiments.input_inspect' in names:
        add('sources', '用 experiments.input_inspect 核对 S 引用的实际字段和维度，不从名称猜单位、处理阶段或材质。')
    if 'experiment' in kits and 'preprocess.operators' in names:
        add('draft.operators', '训练算子用 preprocess.operators(adapter="experiments.pipeline")。')
    if 'experiments.draft_update' in names:
        add('isolation', '划分未定不阻塞建稿，不擅自留出。仅明确不设测试集时用 test_usage=none。已用数据不能冒充新独立测试。')
    if 'inputs' in groups and names & {'experiments.csv_probe', 'experiments.csv_training_prepare',
            'experiments.workspace_training_prepare', 'experiments.csv_split', 'experiments.archive_split',
            'experiments.csv_import_draft', 'experiments.data_profile', 'experiments.input_inspect'}:
        _inputs(request, context)
        if facts.sampled_table:
            add('inputs.sampled', 'sampled_table 是本对话上次采样的项目表。用户明确接着用这张表时复用 table_id，无需再次采样或导入。'
                '只问原理或否定修改时直接回答，不调用写工具。建方案须另行明确要求。已有训练方案用 draft_update 改参。'
                '物理量或阶段未声明的表仅按原值探索性建模，不推定反射率，不作独立评价。改用原图须用户明确选择。建稿后先核对分组留出。仅导出则结束，不自动训练。')
            if request.offer.sample_preset and 'experiments.sampling_draft' in names:
                add('sampling.preset', '当前采样表选原谱、试试 SNV 或 L2 用 experiments.sampling_draft 单独传 preset=raw/snv/l2。'
                    '只选预设，不调用 preprocess.preview。预览第 1 条须用户在本机知情点击，会登记开发用途。')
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
