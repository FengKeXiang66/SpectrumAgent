# N03 / N07b 光谱提取

实施前最小测试清单（不设数量目标）：

- 六种方法对独立手算值和 N01 共享矩阵；块大小不改变结果及顺序。
- 最终 RegionMap 的覆盖、擦除、不确定、孔洞、中心并列、全图步长、腐蚀不足；支持集合与计数。
- NaN/Inf、uint64 原像元精度、精确偶数中位数、启用/禁用质量过滤、大批次及空输出。
- 真实保存标注→N02 缺项/回答→原生用户操作→N07a 原任务→CsvStore 发布/重读/下载；重试复用。
- 固定标注/源变更、读取期间写入竞争、计算后未发布及完整发布后核对；不重提取。

## 复用与新增接口

| 已有能力 | 本单接线 | 后续责任 |
|---|---|---|
| DatasetRegistry 原读取器、保存快照、RegionMap replay | `extraction.inputs.frozen` 固定版本和实际部件；`kernel.selections/compute` 选择与分块原值计算 | N06a 提供选择源及已保存版本的正常控件 |
| N01 严格模型、SA-CSV-3 codec、统计/指纹/支持校验 | `extraction.result.bundle` 生成完整 Bundle；没有第二套 CSV 编码 | 派生处理继续使用同一契约 |
| N02 Registry/DraftService、条件字段、自然语言待审回答 | 六个 `spectral.extraction.<method>:1` Provider | N06a 自动保存不透明操作引用及展示令牌；不要求用户输入 ID/修订/JSON |
| N07a business_operation、submission、原子认领、授权/事件/核对 | 六个真实 Adapter；原任务身份贯穿发布与恢复 | 复用原任务，不另建计算账本 |
| N04a 原生操作绑定、项目/会话边界、发布凭据、CsvStore | 复用 csv_intake_source/user_operation/review/request；绑定 kind=spectral-extraction，Caller.channel=native-extraction | N04b/N05 读取指定 CSV；本单不开放这些计算入口 |

公开服务为 `app.state.extraction`，方法 `prepare/review/accept_answer/commit/query/resume/cancel_draft`。认证 HTTP 路由前缀 `/api/v1/agent/extractions`，包含 `methods`、`prepare`、`execute`、`review`、`accept-answer`、`commit`、`task`、`reconcile`、`cancel-draft`。`execute` 复用当前原生用户动作，完整配置直接走受理；缺项返回草稿。不增加第二次执行批准。模型没有提取执行工具，也不能创建授权。

请求携带已选 `cube_id/annotation_version_id`、方法、名称、实际参数和客户端请求键。服务从会话与当前可信项目建立 Caller，不接收模型自报项目、摘要或核验标记。`prepare` 产生不透明 operation_ref 和修订/意图绑定令牌；原生传输负责携带，`commit` 再核验。ready 不创建任务；自然语言经原 N02 `draft.propose` 形成待核验参数，原生接受当前展示回答后才写入 user 来源。

作用域与初始意图派生稳定请求引用；更换随机客户端键仍指向原操作，同键不同意图冲突。明确独立新意图使用 `new_import_intent`；未决任务仍受活动草稿约束。并发准备可返回 `CSV_PREPARE_CONFLICT`，以原请求重读，不能换键制造新任务。初始绑定和客户端键同事务保存；参数更新使用 N02 修订检查并保留已接受回答。

## 方法与输出

实现身份为 `spectral.extract.<method> / extraction.image / 1`；共享目录登记真实实现，但原配方、实验、分类编辑器及 Agent 发布列表不增加提取控件。

| method | 用户科学参数 | 选择与行语义 |
|---|---|---|
| specified_pixels | 有序 coordinates(source_id,row,col) | 保持指定顺序；重复、越界、最终无效点拒绝；每点一行 |
| region_center | 无 | 每个最终区域距几何质心最近的实际像元；整数缩放的平方距离，row/col 解并列；每区域一点 |
| stride | 正整数 step | 与原图 (0,0) 网格相交；row%step=col%step=0；按来源选择顺序、row、col 输出 |
| region_mean | 无 | 最终区域整体均值，固定行序逐像元 float64 累加；区域聚合行 |
| region_median | 无 | 每特征整体精确排序；偶数取中间两值均值，整数排序/相加不先转浮点；区域聚合行 |
| eroded_mean | 正整数 radius、minimum_retained_pixels；可选明确质量规则 | 各最终区域独立，一次正方形腐蚀，图外无效，保留孔洞；过滤后不足失败，无回退 |

固定协议常量由程序填充，不追问。eroded_mean 的质量默认明确 disabled；enabled 执行 N01 的 `finite_spectrum` 和原始 band_index 的 `band_range`（闭区间，可缺一侧），all 合取，最多32规则。其余方法不默认过滤；NaN/Inf 按实际运算传播，Inf 不计作 NaN。块大小不改变均值累加次序、中位数集合或选点顺序。

所有方法先重放保存 JSON，核对保存标签图，再以最终有效标签与最终 RegionMap 归属的交集选点，避免覆盖、擦除、不确定区域产生重复统计。无有效输出明确拒绝；聚合按来源选择顺序和区域文档顺序。完全被覆盖的区域不制造空行。孔洞属于无效区域，不填补。

源数值只从 `registry.readable(raw=True)` 的 `read_region` 读取，绝不使用 experiments.inputs.image_samples、快照 spectra.npz、B01 或 preprocess run。像元 preserve 原 dtype；聚合 computed/float64；仅明确请求才 float32_lossy。值阶段和物理量保持 unknown，不把 raw 读取方式等同于物理 DN/反射率证明。原 HDR 实际波长按现有读取器表达，否则未知轴，不自动重采样。

外部 ROI 保存仍走既有快照事务；源含非有限值而历史反射率均值无法生成时，完整 JSON、标签图和像元审计记录照常保存，辅助 spectra.npz 为空、不产生 sample_spectrum 均值训练行；原 NON_FINITE_SPECTRA 原因在版本 params 和质量响应中明确保留。有限来源保持历史摘要，分割/质量数值接口的有限值约束不放宽。提取仍从原来源保留全部 NaN/Inf，绝不拿缺失的摘要代替原谱。

row_id 由固定源部件内容、方法参数、区域和实际像元（聚合为空）确定；原任务重试不重编号。像元保存0基真实坐标；聚合 row/col=null。support/evidence 来自真实参与集合，记录原区域数、筛选数、参与数与规范支持摘要。sample_id 全部为空，本单不建立物件映射。

target_kind 必须显式为 classification/regression/none。分类保存标注 code 字符串及名称，不把数字类别解释成回归。回归显式映射 `source_id:region_id`，逐一覆盖实际输出区域，缺目标明确 null；有限 float64，超出可精确转换范围的整数拒绝。无目标不伪造标签。

批次只接受本次用户明确声明的逐来源采集批次，不从目录、文件名、时间推断；未提供保留 null，N02 要求明确普通数据保存确认。批次声明与用户来源保存在任务及 Bundle 证据；没有服务代选。grouping_basis 仅 unknown/source/batch，非 unknown 要求明确 grouping_scope_id；batch 分组须完整批次，不证明物理样品独立。本单没有自动样品分组或训练划分。

## 一致输入、发布与恢复

固定绑定保存版本 ID、snapshot_ref、annotation.json 实际 SHA、源 header/data 和四个快照部件的实际 SHA。执行和恢复不选 latest。准备、预览、受理及执行前分别核验实际内容；执行期间持有 SessionStore/快照发布锁和 Windows 只读共享句柄，拒绝普通文件 API 的并发写入、截断、替换与删除，直到统一发布结束。计算后发布前、退出前再验 DB 绑定、代际和全部部件摘要。

这是 Windows 文件共享语义及单进程快照代际的保证，非跨平台分布式快照；不支持的平台明确 `EXTRACTION_LOCK_UNAVAILABLE`。不承诺抵御特权绕过、驱动/硬件修改或预先存在的可写内存映射的恶意 ABA。独立进程普通 r+b 原位写在读前和计算后两个窗口实际验证被拒绝。未改写旧快照协议，也未迁移历史记录。

结果只经 `CsvStore.validate/publish` 发布，权威文件、登记、内容核验、下载、缓存及 R1 路径全部复用 N04a。原始提取是新根产物，不伪造 data_model 父引用；来源实际部件与指定标注作为 SourceEvidence。原始源和保存快照需继续可用；N04a 严格读取会拒绝来源内容变化或不可用，本单没有新增源文件长期归档能力。

计算后无发布凭据的中断保持原任务待核对，不重算。完整原发布目录按原不可变计划全面核验并登记/复用，不能仅凭目录存在判成功。部分暂存没有完整证据时亦保留待核对；N03 不调用 N04a 的重建 Bundle 恢复路径重新计算。任务原错误代码和事件保留；资源、算法、输入变化不会变成“缺参追问”。N07a 对开始后的异常保守保留 needs_reconciliation，查询和核对均不重提取。

## 批量处理与资源使用

不按影像数量、总像元量、波段数、标注操作数量或来源文件大小拒绝提取。可全选已保存标注的影像，固定同一轮的明确保存版本，合并输出 CSV。多源仍须相同原 dtype/特征数/波长，不做隐式对齐。NPZ 在加载前核对实际载荷长度、CRC、非 object 类型和与影像一致的标签图布局；四部件只作冻结证据，光谱值不从快照 NPZ 计算。

原像元按行连续区间分块读取，不整块加载来源 cube；8MiB 是读取块大小，64MiB 是中位数转用磁盘临时矩阵的阈值，都不限制输入规模。精确中位数按波段排序，保持整体精确统计，不改为分块中位数或近似值；完成和异常退出均清理临时矩阵。快照摘要逐块核验，不再同时载入四部件或重复解压标签图。最终选点、区域图、支持证据和 CSV Bundle 仍会占用内存，实际容量由本机内存和磁盘决定，不宣称任意规模都可恒定内存运行。

CSV 存储、预处理和原生下载同步移除行数、特征值数量、证据体积及文件体积的固定门槛。所有行、波段、类别和支持证据完整保留，不截断、不抽样；输入改变、输出不可用或实际内存／磁盘不足仍按真实错误处理，保留任务证据，不回退目录或自动重算。

验证及限制见 [本单验收](../acceptance/n03-n07b-20261209.md)。下一单 N06a 负责提取阶段交互入口；本单不含界面、预处理、建模或外部模型服务验收。

## N06a 提取阶段入口

助手的“当前阶段 · 光谱提取”使用六种方法的自然语言提示词；输入选择来自认证的 `inputs` 接口，自动绑定所选已保存版本。`current` 只恢复本会话的原草稿／任务，不创建或重算。提取卡片通过既有会话消息发送自然语言并自动携带草稿身份、修订；用户无需填写内部 ID 或 JSON。回答只形成 N02 proposal，用户接受后仍须明确执行；既有原任务直接查询／核对。

新草稿采用六个 Provider 的字段版本 2，增加可核验的 method 意图字段，拒绝提示词与选择方法的矛盾；版本 1 定义及恢复保持原样。`accept-answer` 的可选 `adopt_suggestions` 仅在用户点击接受当前展示回答与建议时使用，按原修订检查接受实际展示的活动建议。没有开放模型执行工具。修改输入、方法或提示词使原执行绑定停用，重新发送时取消原未执行草稿并核验新意图。项目／会话／输入代际隔离响应；执行发送后只查询原操作，不更换键自动重提取。

结果继续使用 CsvStore 和既有安全下载通道；`spectral-tables/read` 增加最多前五行的实际重读预览，保留行身份、目标与批次，数值以 N01 编码字符串传输，避免 JavaScript 损失大整数精度。提取成功通知当前项目表格列表刷新。不新增提取算法、文件发布、授权或任务账本。验证范围见 [N06a 验收](../acceptance/n06a-20261209.md)。

## N06b 主输入框统一

后续界面将输入选择和六种方法移至现有工作侧栏，提取组件只保留草稿审阅、参数接受、明确执行、原任务与结果操作；自然语言及分轮补参统一使用主对话输入框。修改选择后须明确取消原未执行草稿并重新绑定；已有任务保留原引用。提取成功可使用该 CSV 进入侧栏无拟合预处理。既有 N06a 后端协议不变；本轮功能未运行验收，范围见 [N06b 记录](../acceptance/n06b-20261209.md)。
