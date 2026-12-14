# 共用算子目录（T03）

目录源为 `src-python/spectrumagent/operator_catalog.py`，输入适用性查询在 `operator_conditions.py`。这是现有执行路径的只读描述，没有增加算子、训练方式、动作卡片、算子面板或导入/预测入口。登记数由实际注册表和实验参数联合类型核对，不能用某个预设算子数量判断支持范围。

## 身份、版本与兼容

`canonical_id` 表达算子族，`adapter` 表达具体执行路径和实现，`implementation_version` 表达该 adapter 的实现版本；三者共同使用。同名 PCA、SNV、MSC 或 SG 不据名称视作等价。参数选择也属于身份解释：`standardize.method` 的四个身份保持 PR 1/T02 原值；实验 `savgol.derivative=0` 对应 smooth，1/2 对应 derivative；VIP/SPA 分别对应 `spectral.vip_select` / `spectral.spa_select`。

影像 `spectral.*`、`preprocess.image_run.<op>`、版本字符串 `1` 与 c15869d 完全一致。`exports.metadata.operation` 直接调用共用目录，没有第二份导出映射；影像注册表也从同一份内核定义注册。`preprocess.matrix`、建模和实验的 adapter 另有明确路径，不能以相同 canonical_id 互换冻结状态。

影像/纯矩阵/现有建模内核真实注册版本为整数 1；未知版本绝不回退到最新版。实验与表格之前没有独立的实现版本字段，目录的 `1` 是本次登记的 adapter revision，**不是向旧配置或 joblib 补写一个历史版本**。参数仍由现有 `preprocess.schema` 和 `experiments.schema` 模型校验；SciPy/sklearn 库默认行为不变。跨库版本的二进制/数值保证没有扩大，实验模型已有的环境版本校验继续有效。

没有重写历史 report、calibration、recipe、冻结状态或产物，没有修改任何指纹算法。由 c15869d 真实内核生成的 14 组最小重放 report、14 个旧导出身份、配方/变换指纹、拟合状态摘要、轴和重放数组在 `tests/fixtures/operator-identities-c15869d.json` 中作为只读比较依据。这些是包含 B01/steps/轴的数学重放夹具，不是完整的历史 run 归档；文件来自未修改的 T02 独立检出，不是用新目录生成的新期望。完整 run 与导出实例的接线另由 PR 1/T02 回归验证。

## 执行入口与五项能力

表中的数量按不同 op 统计，standardize 方法和实验 SG/VIP/SPA 变体在接口中另行展开。此次查询共 103 条变体描述：四组影像内核 adapter 各 16 条、三组实验内核 adapter 各 13 条；这个数字是现状枚举结果，不是限制或验收目标。

“保存完整结果”专指**持久化完整变换后矩阵/立方体**；样本曲线、输入 prepared.npz、预测及完整拟合模型不等于完整变换矩阵。“建模”专指当前 adapter 是否提供训练路径；可以在其他训练 adapter 使用同族算子，不代表可以拿探索性拟合结果替代训练折 calibration。

| adapter / 现有入口 | 实现与执行 | 可入可执行方案 | 保存完整结果 | 冻结重放 | 当前建模 |
|---|---|---|---|---|---|
| `preprocess.image_run` / `preprocess.run.RunEngine.run` | 注册的 13 个内核，包括自动 B01 和显式参考 MSC/EMSC | 12；B01 禁止重复加入。MSC/EMSC 仅底层配方 API 可保存，不在受控编辑/AI 清单 | 11；经 `preprocess.export.export_run`，MSC/EMSC 拒绝 | 同前，`ReportReplay`；拟合参数不重新学习 | 无；使用下面的训练 adapter |
| `preprocess.matrix` / `preprocess.registry.OperatorRegistry.run` | 同一组 13 个纯二维矩阵内核 | 13；纯 Pipeline 定义，无 run 的自动 B01 | 无发布入口 | 无冻结入口；再次 run 会拟合 | 无训练划分入口 |
| `modeling.regression` / `preprocess.fitted.fit`，由 `modeling.regression` 调用 | 10 个受控预处理内核；排除 B01、MSC/EMSC | 同前 | 不保存完整变换矩阵 | `preprocess.fitted.transform`，protocol=1 校验 | 训练折/训练分区；组件数受样本数减一及列数限制 |
| `modeling.classification` / `modeling.classification.fit_transform` | 同一影像内核，当前 run 配方不含 B01；显式参考 MSC/EMSC 可经底层配方进入 | 12；受控编辑仍只提供原来的 10 个 | 不保存完整变换矩阵 | `preprocess.fitted.transform`；显式参考逐谱校正与影像 ReportReplay 的关闭政策不同 | 当前训练折；输出必须有限。不可套用严格回归的专属 K 上限 |
| `experiments.pipeline` / `experiments.service.ExperimentModel.fit` | `SpectralPipeline` 的 10 种步骤，见下表 | 实验方案联合类型已接受这些步骤；现有分类参数表单只提供原 6 种 | 未开放：保存的 prepared.npz 是输入，processed 曲线只是代表谱 | `SpectralPipeline.transform`，归档 joblib 保留拟合对象/索引；缺状态拒绝 | 当前训练折/分区；实验配置另核对物理波长、SG 和波段选择顺序 |
| `spectral_tables.preprocess` / `SpectralTables.preprocess` | 共享实验内核，但仅开放 SNV/L2/SG/absorbance/continuum 五种逐谱步骤 | 只开放这五种 | 保存新的完整 NPZ 表及参数历史 | 未开放持久化的冻结 pipeline 重放入口 | 无；拟合型步骤放入下一行 |
| `spectral_tables.modeling` / `SpectralTables.train` | 实验的 10 种步骤 | 同前 | 保存模型/预测，没有完整变换矩阵导出 | 现有 bundle 中的 `SpectralPipeline.transform` | 训练分区拟合；整条入口另要求总样本≥8、训练≥3、测试≥2、目标及样品独立性/分组确认 |

没有实现的组合，例如影像 VIP/SPA、实验 crop、任意未知 adapter/op/version，返回 `implemented=false`，五项能力均不可用并带原因。没有通过注册内核开放新功能。

每项能力分别包含 `available`（现有路径是否开放）、`applicable`（当前明确条件的判断，true/false/null）、`reasons` 和 `pending`。null 代表信息不足或仍须运行时数值校验，不能显示为“已通过”。`plan` 只判断参数及路径是否能形成方案；窗口超过当前输入容量可以允许保存定义，同时拒绝当前输入执行。重放单独检查冻结状态，不把训练容量、VIP 标签或拟合范围重新施加到单条验证谱上。

`implemented` 不代表所有 UI/AI 都开放。`publication` 分别列出既有配方编辑、分类表单及 Agent 的发布情况。兼容接口仍保留 `ai_enabled`，它只是旧 AI 发布字段，不能作为这五项能力的总开关。`SPECTRUMAGENT_OPEN_ACCESS=0` 仍恢复原 AI 四项清单，没有改变数学内核。

## 实际数学语义和参数模型

| 算子 | 影像内核（`preprocess.schema`） | 实验/表格（`experiments.schema`） |
|---|---|---|
| B01 / reflectance | `ReflectanceParams`。HDR white+dark、scale_factor、float 且全部有限且 [0,1] 三类判据必须唯一命中；reference 已解析参考向量与 bands 等长；guard 默认 clip，可 keep/error。run 从 raw DN 自动施加一次，后续流式 pass 仍从 raw 重新执行 B01 | 不存在自动 B01 步骤。表格阶段来自显式声明，不能把 raw_dn 自动当作 reflectance |
| SNV | `SnvParams`，逐行 ddof=0，zero_std 默认 zeros，可 nan/error | `SNV`，ddof 默认1，可0/1；std≤1e-12 拒绝，不用影像零方差策略 |
| SG smooth/derivative | `SmoothParams` / `DerivativeParams`，scipy，delta 固定1，导数单位 band_index；order=1/2；polyorder<window，旧模型**不**要求 order≤polyorder；interp 窗口受当前列数限制，非有限边缘传播 NaN | `SG`，derivative=0/1/2，必须 derivative≤polyorder<window，显式正 delta_nm，默认 mode=interp。实验配置匹配等步长 nm 轴，SG 必须在 PCA/波段选择前；表格的较弱入口规则见下文 |
| 标准化/归一化 | `StandardParams`：standard 逐列 mean/std(ddof=0)，minmax 逐列 min/max，area 逐行 trapezoid(dx=1)，vector 逐行 L2。zero_std 默认 zeros，可 nan/error。纯矩阵 standard 用 std；run 分块 standard 使用 sum/squares 的 E[x²]−E[x]²，并对精确常数列置零，未合并这两种浮点算法 | `Center` / `Standard` 训练集 StandardScaler(with_std=False/True)，常数列 scale=1；`L2` 范数≤epsilon 时分母为1。不是影像 standardize 的四方法通用入口 |
| crop | `CropParams`：递增显式 source，lo<hi，**闭区间**筛列，至少命中一列。纯内核可以接受数值组件轴；受控编辑器和严格回归要求绑定当前物理波长 | 没有 crop 算子。现有实验波长网格/裁剪配置属于输入对齐，不是这个 transform adapter |
| resample | `ResampleParams`：source/target 各至少2点、有限递增，linear/CubicSpline，不外推、越界 NaN；FWHM 为 median(diff(axis)) 代理值 | 没有 resample 步骤；现有输入映射并非这个内核 |
| PCA | `PcaParams`：两遍 centered covariance(ddof=1)，numpy eigh，载荷固定符号，冻结 mean/loadings。影像/纯矩阵 K≤bands、有效谱至少2，并无 K≤样本数的限制；严格回归额外 K≤训练样本数−1 | `PCA`：sklearn PCA(svd_solver=full)，K≤min(样本数,列数)，完整 sklearn 对象冻结。不能视作同一个 adapter |
| MNF / ICA | `MnfParams` / `IcaParams`。MNF 为邻波段差分、三对角噪声重建、eigh+pinv sqrt，噪声须半正定且至少2列；ICA 为 FastICA 库默认参数，random_state默认0，样本≥max(2,K)，冻结 mean/loadings，重放不调用 fit | 没有对应步骤，不据名称补支持 |
| MSC / EMSC | `MscParams` / `EmscParams`：显式有限 reference、逐谱最小二乘；EMSC 的 t=linspace(0,1,bands)，包含 t^1..order，默认 order2；设计矩阵满列秩。NaN 行输出 NaN。ReportReplay 继续返回 EXPORT_OPERATOR_NOT_REPLAYABLE | `MSC`：训练集均值参考谱，冻结均值参考，epsilon 检查参考方差/谱斜率。没有 EMSC 步骤 |
| continuum | `ContinuumParams`：convex_hull/linear，band_index 平面上的 upper hull/端点直线；零包络及非有限行传播 NaN | `Continuum`：convex_hull/endpoints，epsilon 默认1e-12，过小包络或非有限结果拒绝；不擅自把 linear 参数名写入实验配置 |
| absorbance | 没有步骤 | `Absorbance`：−log10，clip默认true，epsilon默认1e-6；表格入口明确要求源表 stage=reflectance。实验内核没有同等阶段守卫，目录明确记录，未添加隐式裁剪或转换 |
| VIP / SPA | 没有步骤，不是 crop 的别名 | `BandSelect`：VIP 需要当前训练子集标签且至少两类，用 PLS VIP、稳定降序、threshold/top_k 后至少2列；有效成分被训练秩/样本容量限制。SPA 在中心化矩阵薄 QR 上多起点逐次投影，须选足独立列。两者冻结升序列索引，重放不学习索引 |

所有内核要求非空实数二维谱矩阵；run 外层是立方体并保持像素顺序。PCA/MNF/ICA 改为组件轴；crop/resample 改列数和轴，组件编号不因此变成物理波长。影像支持算子各自的 NaN/Inf 传播且导出统计实际存储结果；不声称所有影像步骤都拒绝 NaN。分解仅拟合全有限行，非有限行输出 NaN；standard/minmax 的非有限拟合状态不能作为可导出的完整冻结状态。严格回归、分类和实验/表格训练继续要求有限输入/结果，不自动填补。

影像旧 report.meta.unit 的 `band_index` 指导数自变量；数学导数的量纲为输入量/band_index^order。实验的自变量是 nm，量纲为输入量/nm^derivative。未声明输入物理量时不能据这个坐标单位补造输出物理单位；本次没有改写旧 unit 字段。

## 保留的入口差异和限制

表格 `_steps` 核对的是**原表** stage、列数和波长，不是步骤变换后的有效轴。SG 检查原表等间隔（grid_hint 的 rtol=1e-8/atol=1e-10）以及 `np.isclose(delta_nm, 首间隔)` 的既有默认容差；实际 scipy 仍使用当前矩阵及 interp 窗口限制。该路径没有实验 ExperimentConfig 的 PCA/波段选择顺序守卫，因此某些 PCA 后 SG 或组件列选择仍能计算，但不能由此宣称恢复物理波长意义。目录用 `table_axis_values/table_feature_count` 与当前 `axis_values/feature_count` 分开描述；没有作为本次重构更改这些旧数学/校验行为。

建模中的 PLS-DA/PLS 回归、实验的 PLS-DA/SVC/RandomForestClassifier、表格回归的 PLSRegression/SVR/RandomForestRegressor 仍在各自现有模型参数和评价协议下训练；本目录描述它们实际调用的预处理/选择步骤，不把模型选择、iPLS 窗口搜索、输入波长对齐或评价指标伪装成可加入预处理方案的步骤。没有为这些模型添加新执行路径或修改模型协议。

历史 legacy 模型读取和 calibration 重放没有增加目录 gate；“当前训练未开放 MSC/EMSC”不撤销旧模型只读兼容。影像 run 的无已标像素 fallback、T02 的空标注拒绝、旧 run 缺内容证据、既有错误边界及单后端快照竞态保护范围均保持原样。

MSC/EMSC 的关闭依据是 ReportReplay 的显式拒绝分支；即使 report.params 已包含 reference，也不能据此宣布该重放路径已开放。旧错误附带的“参考谱未随 report 落盘”文字没有在本次修改，目录没有把这段旧文字当作现状事实。

## 既有接线与接口

- `GET /api/v1/preprocess/operators` 保留原顺序、10 个对外步骤、version/ai_enabled/params_schema/约束字段，补目录身份及五项能力。
- `GET /api/v1/preprocess/operator-catalog?adapter=...` 返回所有现有 adapter（含未开放绑定）；`POST .../evaluate` 接受 adapter/op/version/params 及可选 `InputFacts`，只返回条件判断。
- `preprocess.operators` Agent 工具空参数兼容原查询；可指定 adapter/op/version 和封闭的参数查询模型、输入元数据，返回标量摘要，不返回谱矩阵、不拟合、不执行。B01 的任意 HDR 对象不在这个 Agent 查询参数壳中；完整参数查询可使用已有 HTTP 能力接口的新 evaluate 分支。
- 现有方案编辑 `preprocessing-editor` 返回共用目录投影，两个旧表单只据这些列表添加步骤；分类仍只6种，配方仍只10种。没有制作新面板。旧前后端组合可使用 `operator-surfaces.json` 的兼容投影；它由脚本生成且 --check 比对，不手写第二份身份或算子清单。
- 注册表、训练白名单、独立表格逐谱白名单、Agent 发布摘要及导出身份均引用共用目录。数学实现未移动、未替换。

所有查询仍经过现有认证和项目中间件。输入事实是调用方明确提供的、只用于说明适用性的元数据，**不是可信执行凭据**；资源作用域、授权、快照、实际数组、运行时秩/零分母/收敛状态由原服务端再检查。未提供事实及无法静态判定的数值条件留在 pending，不能据 `available=true` 跳过实际执行校验。

生成/核验前端投影：`python scripts/update_operator_surfaces.py [--check]`。历史实测结果可在清理前的 Git 提交中查阅。


## T05 后续接线

T05 提示词模板复用本目录的三层身份、参数 schema、默认值和数学说明；仅 UI/Agent 发布交集与 T04 实际动作条件通过时可核验，不能以目录查询作为授权。详见 [模板实施说明](operator-prompt-templates.md)。

## N04b1 CSV 无拟合适配

新增真实 `csv.preprocess` adapter：snv、l2、savgol（平滑／一阶／二阶）、absorbance、continuum、crop、resample。参数、科学前提、非有限值及实际内核版本见 [CSV 预处理契约](contracts/csv-preprocessing.md)。能力仅经指定 CSV、N02 和可信原生动作进入 N07a/CsvStore；目录 available 不是授权。旧 `spectral_tables.*` 计算能力仍关闭，不回退 NPZ；拟合、训练及新阶段界面未开放。上文 T03 数量与验收是历史事实，不作为本次完整回归基线。

## ENVI 标注光谱采样

在 `extraction.image` 中，原有指定像元、区域中心、步长、均值、中位数与腐蚀均值保持可用。两项新增方法以保存的标注或只读配对的外部 ENVI 和 JSON 为输入。采样草稿不执行计算，用户确认后发布 SA-CSV-3 表。

| 方法 | 取样与输出 |
| --- | --- |
| `patch_mean` | 每个最终区域的包围盒独立铺设不重叠的奇数方块（边长至少 3），整块同区域才取均值。可过滤非有限块，再依次限制每区域和每类条数。 |
| `region_cluster` | 每个区域独立做 K-Means，K 至少为 2。余弦模式剔除零范数并仅归一化分簇副本，欧氏模式使用原谱。代表谱取原谱均值或中位数，记录簇号、像元数及剔除的零范数数目。有效像元或不同谱不足时拒绝生成。 |

两种方法的随机种子默认为 42。按原图分组不代表不同原图已确认来自不同实物。通用 CSV 和标准 NPZ 可在项目表中下载。

## 统一实验任务与监督式波段选择

同一 experiments.pipeline 接受分类和单目标连续回归。分类使用 PLS-DA、SVM、RF 或可选 1D-CNN；回归使用 PLSR、SVR 或 RFR。模型选择独立于预处理算子身份，不能跨任务混用。

VIP 在每个训练折上拟合 PLS。分类响应为类别指示矩阵，回归响应为一维有限连续值。两者均复用冻结波段索引。SPA、波段聚合、标准化和其余特征变换共享已有的流水线规则。回归 PLSR、线性 SVR 与 RFR 分别报告 VIP、绝对系数和特征重要性，RBF SVR 无直接线性波段权重。
