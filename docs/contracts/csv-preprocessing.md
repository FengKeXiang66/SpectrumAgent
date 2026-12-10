# CSV 无拟合预处理（N04b1 / N07c）

真实入口为 `app.state.csv_preprocessing`（`CsvPreprocessing`）。复用 N02 DraftService、N07a business_operation/授权/认领/事件及 N04a CsvIntake 的用户操作记录、CsvStore；没有新账本、文件发布器或拟合框架。旧 `spectral_tables.preprocess/modeling` 保持关闭，旧 NPZ 保持只读。

认证 HTTP 前缀 `/api/v1/agent/csv-preprocessing`：GET `methods`；POST `prepare/execute/current/review/accept-answer/commit/task/reconcile/cancel-draft`。Rust 固定传输 `op=csv_preprocessing`，仅上述路由；不按固定请求体积拒绝合法配置。Caller 从真实会话归属和认证桌面作用域建立，不接受请求中的项目、授权、核验标志或摘要。

`Prepare` 绑定已登记 `table_id`、名称、可缺项的有序 `steps=[{op,params}]`、precision、可空 reprocess_confirmed、原 client_request_id 及明确的新意图标记 new_processing_intent。`prepare` 不授权；`execute` 延用已有明确用户执行动作，完整配置直接受理，缺项返回草稿，不额外加一次批准。`commit` 使用原 review_token。查询和 current 不创建任务。N06b 应自动携带操作引用、草稿身份、修订和展示令牌；这些是传输绑定，不是要求用户手工填写 ID 或 JSON。

## 参数与身份

Provider 为 `csv.preprocessing:1`；任务适配器为 `dataset.csv.preprocess / csv.preprocessing / 1`，执行路径 `csv_preprocessing.execute`。每步身份为下表 canonical_id、`csv.preprocess.<op>`、实现版本 `1`；版本指本表格适配规则，不改旧影像／实验身份。

| op | canonical_id | 复用实现及边界 |
|---|---|---|
| snv | spectral.snv | SpectralPipeline._step；逐行，ddof 默认1，可为0/1，std<=1e-12 拒绝 |
| l2 | spectral.vector_normalize | 同上；范数<=epsilon 时分母为1，不把近零行改成别的光谱 |
| savgol | spectral.savgol_smooth / spectral.savgol_derivative | 同上／scipy；derivative=0/1/2，窗口奇数，derivative<=polyorder<window，窗口不超过当前特征数 |
| absorbance | spectral.absorbance | 同上；明确的当前 reflectance 数值，epsilon/clip 沿用原模型；不将 DN/未知/归一化值解释成反射率 |
| continuum | spectral.continuum_removal | 同上；**band_index** 上 upper hull 或 endpoints，绝非按物理波长重写几何；abs(baseline)<=epsilon 或非有限结果拒绝 |
| crop | spectral.wavelength_crop | 原 crop.crop，range 为 **nm 闭区间且 lo<hi**，source 来自当前真实轴；裁列不经 float64，保留所选原值／dtype及原波长单位 |
| resample | spectral.wavelength_resample | 原 resample.resample；target 为 **nm**、严格递增且至少两点，linear/spline；不外推，越界NaN；spline 非有限来源行输出NaN；输出轴为nm |

`order` 是有序 op 列表，最多12步；第0步参数注册为 `s0_<op>_<name>`，依次递增。缺少实际必需参数时 N02 汇总追问，不放宽执行模型。已有参数模型的可选默认值以 deterministic 来源展示；自然语言更新只形成 proposal，必须通过原生 accept-answer 接受；建议值另需用户明确采用。只有当前活动步骤的有效字段进入任务快照，旧步骤参数留在历史草稿，不混入执行。参数、顺序或修订变化使旧展示／授权绑定失效。

crop/resample 的公开参数模型不含 source，传入伪造 source 轴被拒绝；实际计算仍使用原 CropParams/ResampleParams 校验。nm、um、µm、μm 明确换算；未知、feature、component 轴不能伪装成物理波长。SG 按**当前**波长转 nm 后核验等间距和 delta_nm（rtol=1e-8、atol=1e-10），并随前序裁剪／重采样更新轴。目录能力查询只作条件说明，不构成科学核验或授权，也不发布模型执行工具。

## 输入、产物与恢复

从 `CsvStore.read(cache=False)` 取得完整类型化 X/y、行身份、轴、支持与声明证据。固定 CSV、metadata、evidence 实际摘要、snapshot_id 和 data_fingerprint；读取核验递归父项和来源。受理、实际计算前及计算后再次核验；执行期间复用 Windows readonly_pin，持有直接输入原发布清单内全部权威文件的只读共享句柄直至发布完成。该保证针对直接 CSV 载体的普通文件写入／替换；递归来源／父项由 CsvStore 重验，不声称整个来源图已取得分布式快照或抵御特权 ABA。

输出只通过 `CsvStore.validate/publish`，不覆盖原产物。parents 指向实际输入 v3，分别保存原 metadata 字节摘要、snapshot_id、data_fingerprint；不把 CSV SHA 与父文档摘要互代。完整行顺序、row_id、来源、区域、sample_id、batch_id、group_id、坐标及目标复制保持，不填补、不删行、不重新编号。

新元数据更新实际列数、轴摘要、数值含义、dtype/precision 和独立 NaN/Inf 统计。仅裁剪且未选择有损转换时保留父 dtype/precision；计算使用 float64，不能精确表示的整数拒绝隐式转换；float32_lossy 须明确声明。crop 可保留非有限值，resample 按原实现传播；逐谱实现要求有限输入／输出。流程末尾没有统一有限值拒绝，因此重采样的合法越界 NaN 可以发布；后续 SNV 等会指出自身不支持该输入。

保留父 processing 的已有步骤、B01、状态、拟合引用／实际内容及 fitting scope；新步骤仅标记 not_required，不宣称整个历史从未拟合。历史 processing 未知仍未知、无可比指纹；已有 B01 时保留 image_run 历史路径及 B01，绝不再次运行 B01。原 processing/fitting/provenance 同时保留于证据，完整父文档可追溯。组件轴逐行处理后仍为组件轴。protocol_ref 保留为引用，不用于授权。

输入已处理、拟合过或历史未知时，N02 要求明确 reprocess_confirmed；模型不能代替用户确认或改写已核验历史。相同作用域／请求意图复用原任务；换随机请求键不制造另一任务，同键不同意图冲突。再次有意运行相同输入／配置才使用新的明确新意图。执行开始后的异常依原协议保留待核对；reconcile 仅核验原完整发布凭据／目录并登记或找回结果，**不重新计算、不重建缺失 Bundle**。未发布或证据不完整则继续待核对。证明未开始的原 registered 任务可由用户明确 commit 继续。

不再按固定行数、特征数、特征值数量或 CSV／证据大小拒绝输入及输出。实际结果仍经完整发布校验，保留全部行、波段和来源信息。表格当前仍整体加载，容量由本机内存和磁盘决定；输出位置错误、文件改变和算法失败保留真实分类，不变成缺参。

不接入中心化、全表标准化、PCA、MSC、VIP/SPA、填补、训练或 N06b 界面；影像、实验、旧结果读取、v2/v3 契约和身份规则不变。验证与限制见 [验收](../acceptance/n04b1-n07c-20261209.md)。

## N06b 侧栏接线

现有 S01 引导侧栏选择指定 CSV、添加/删除/调整有序步骤，统一主输入框发送自然语言及补参；N02 提议需原生接受，ready 仍不授权。`current/review/task` 增加活动字段/来源、待接受更新与固定输入内容身份的可读投影。真实输入或步骤核验失败的 `input_error` 保留原错误，返回的草稿 token 仅用于回答接受/取消，不提供执行授权。任务与下载复用原服务；原请求重读/查询不更换幂等键或重算。界面实现和未运行的验证见 [N06b 记录](../acceptance/n06b-20261209.md)。

### 自动寻优候选配置（2026-12-10）

第5步新增“手动配置／自动寻优”。手动方式仍执行已确认链并另存CSV。自动方式在本步只固定候选链，可选保留输入、SNV、L2或当前手动链；对话中确认后，将原CSV与候选配置交给第6步。在训练集内比较后将最佳链与模型共同保存，不在全表上用标签选方案、不先拟合整个CSV、不另存全表拟合结果。交接配置按项目及对话保存，刷新保留，不允许回退改变上一步。详情见[CSV建模v3](csv-modeling.md)。
