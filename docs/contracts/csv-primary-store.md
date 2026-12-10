# CSV 权威存储（N04a）

新主体流程中的数据集是不可变的 `data.csv`、完整 `metadata.json`（DataModelV3）及 `evidence.json`。CSV 方言、数值编码、行列顺序、空值、NaN/Inf、分组和身份规则完全复用 [N01](data-model-v3.md) 与 `contracts.csv_v3`；不改 v2/v3 Schema、指纹协议或共享夹具。NPZ 仅为可弃缓存。旧 NPZ 保持只读。

## 复用与责任

| 已有能力 | N04a 补齐 | 后续阶段责任 |
|---|---|---|
| N01 严格模型、版本分派、编解码、统计及声明证据校验 | 实际文件、登记、来源、父载体及状态内容联合核验 | 核验真实源影像/标注、科学语义和计算前置条件 |
| N02 字段提供者、来源、修订和持久草稿 | 真实 `csv.primary_intake` 提供者、映射/批次追问、原生接受回答 | N03/N04b/N05 注册各自科学参数；不能把 ready 当授权 |
| N07a `business_operation` / submission、认领、事件与证据 | 真实 CSV 适配器、原生用户授权、同任务资源发布凭据 | 各阶段注册实际输入/结果核验及保守恢复 |
| `spectral_table` / `spectral_table_run`、WriteGuard、项目路径和生命周期 | 新 v3 登记投影、历史只读与显式另存、位置迁移 | 复用统一存储，不另建 CSV 方言或任务账本 |

替换原 `_save_table -> data.npz`、`_load -> np.load` 的主载体路径。旧 `import_csv` 写入口明确拒绝，不能绕过受理链。旧 preprocess/train/predict 表格入口对新 CSV 返回 `CSV_STAGE_NOT_ADAPTED`，对旧 NPZ 返回 `CSV_LEGACY_READONLY`，在拟合/计算前拒绝。目录的 `spectral_tables.*` 执行能力也明确关闭。影像业务、已有结果读取、v2 导出仍走原协议。

## 接口

`csv_store.store.CsvStore(paths)`：

- `validate(Bundle(csv, metadata, evidence, original=None)) -> (DataModelV3, CsvTable)`：实际内容核验，无产物发布。
- `publish(context, bundle, name) -> tasks.Result`：可信阶段入口；context 必须对应数据库中已认领的 N07a 原任务、意图及作用域，artifact_id 固定为原 task_id。阶段必须先完成自己的输入核验与授权，不接受模型自报 context。
- `read(id, cache=True) -> Dataset`：当前项目登记、原发布凭据及实际内容联合核验；返回完整 metadata、含全部身份/坐标/y 的 `table.row_info`、类型保持的 X、证据和 cache_status。X 为只读数组。不是只返回 X/y/sample_ids。
- `download(id, fixed_filename) -> bytes`：联合核验后再次核对最终返回字节的登记摘要；不能下载未登记文件。
- `legacy(id)`：只读核验原 NPZ 与原登记，返回原记录和数组；不回填或转换。

`csv_store.intake.CsvIntake` 注册生产提供者 `csv.primary_intake:1` 与实际适配器 `dataset.csv.publish / csv.primary_store / 1`（执行路径 `csv_store.intake.publish`）。`prepare` 绑定输入和草稿；`review` 产生当前修订的透明展示及不透明绑定；`accept_answer` 由原生按钮接受已展示的 N02 建议；`commit` 才把已有明确用户操作转为授权并经 N07a 原子受理、认领、执行。`query` 只查询；`resume` 是明确请求下的原任务核对/有限发布恢复。

API 前缀 `/api/v1/agent/spectral-tables`：`inspect`、`prepare`、`import`、`review`、`accept-answer`、`cancel-draft`、`commit`、`task`、`resume`、`read`、`download`；`GET /{id}/files/{filename}` 返回核验后的冻结字节。`import` 延用现有“确认导入”用户动作，无额外重复执行确认。无缺项时准备与提交连续完成；缺项保留草稿。前端自动保存 operation_ref、review_token、draft_token；不要求用户输入 draft_id、修订或 JSON。Agent 的 `draft.propose` 只形成待审回答，脚本模型和真实外部模型都不能自行确认来源或授权。

原生请求的 Caller 从认证、持久会话归属及项目中间件构造，不采信请求中的 project/principal/verified 声明。输入路径、文件摘要、元数据/证据摘要持久绑定；映射与批次事实进入 N02，有效参数及来源进入 N07a 意图。作用域及原修订不符、源内容变化均拒绝，不查找最新替代对象。

## 文件与登记

指定项目根下：

```text
spectra/<task_uuid>/data.csv
spectra/<task_uuid>/metadata.json
spectra/<task_uuid>/evidence.json
spectra/<task_uuid>/original.csv        # 外部/规范 CSV 导入保留原字节
spectra/.staging/<task_uuid>/...        # 未登记暂存，不进列表
cache/csv-v3/<task_uuid>/arrays.npz     # 仅 X，可删除
cache/csv-v3/<task_uuid>/manifest.json
```

严格 v3 不含存储路径。SQLite `spectral_table.document` 是项目/会话业务登记，记录相对位置及各实际文件摘要、数据指纹、任务/意图和显示信息；`csv_publication` 是绑定原任务的不可更新/删除资源凭据，保存完整文件清单和原登记快照，不是第二套任务状态账本。执行状态、认领和事件仍由 N07a 原账本负责。`csv_intake_*` 与 `csv_user_operation` 保存固定来源、请求关联、审阅及授权。项目 JSON 是派生备份，聊天不携带完整私有授权及发布凭据。

完整轴信息只从 metadata 读取。为历史显示保留的 `wavelengths_nm` 投影只在明确 nm 轴时填写；um、特征及未知轴不会被这个旧字段误标成 nm。预览摘要与预览行绑定同一次读取的字节；预览后内容变化在准备/提交时拒绝。

每次派生/补充声明必须是新任务、新产物和显式 parents。已登记的本地规范 CSV 另存，自动绑定实际原 metadata 字节摘要、snapshot_id、data_fingerprint 为 v3 父项；不会给原身份做别名。历史另存绑定 `legacy_dataset` 父项和实际 NPZ SHA。外来 v2/v3 父项必须在当前项目可读取并核验真实内容；不伪造父对象、跨项目改名或填补缺失载体。CSV SHA、父文档 SHA、data_fingerprint 分别校验，不能互代。

## 实际核验及证据

读取先比对业务登记和不可变发布凭据，再核对每个文件的实际 SHA/长度，`parse_data_document` 严格分派，`decode_csv` 核验实际列、顺序、行身份、轴、目标、数值类型、数据指纹和统计。所有共享夹具的独立逐值/逐行期望用于回归。

产物目录必须与原凭据的封闭文件清单相符，额外未登记文件也拒绝。已有发布凭据不代替数据库中的真实执行意图校验。外部缺失标记不得包含 Inf/Infinity；正负无穷值不转成 NaN。

`evidence.json` 封闭顶层为 batch/support/protocol/sources/provenance，可加 states：

- batch/support/protocol 是 N01 冻结的原声明证据；分别调用原校验接口。protocol_ref 只是引用，不是授权或开放世界执行。
- sources 每项为 source_id、part、profile、path、payload；实际字节文件采用 `bytes`，嵌入规范内容采用 `sa-cjson-1`。核对全部 source_parts、annotation_sha256。仅存“已校验”标志不成立。
- states 以原 fitted_state_ref（无引用时 `sha256:<digest>`）为键，值是 profile/payload。`bytes` 为严格 base64 原字节，或 `sa-cjson-1` 嵌入内容；核对冻结变换摘要及 fitting.state_refs。不反序列化/执行状态，存储核验不证明科学拟合正确。
- provenance 保留原 CSV 摘要、外部映射、原规范元数据/身份等；独立于严格 v3 模型。原 CSV 副本必须匹配来源摘要。

父 v3 递归核验完整权威产物；父 v2 校验原 meta 和全部 manifest 文件；父 legacy 核验原 NPZ。循环或超过 32 层拒绝。外部 `verified_metadata` 批次不能自证可信，须逐 row_id/source_id 与真实本地 v3 父行批次相符；冲突拒绝。用户声明仍保留来源/修订，不把导入文件当服务端可信事实。

## 原子发布、幂等与恢复

幂等引用由服务端从项目、会话、固定来源及映射等语义生成，重试更换随机客户端键仍复用原任务；同客户端键换意图冲突。普通批次缺失回答可在原草稿上补齐。明确选择“另建一份数据集”才允许新的导入意图，不能由自动重试勾选。查询不创建任务、不签发授权。

| 窗口 | 行为 |
|---|---|
| 受理前 / 受理后未开始 | N07a 原子事务；证明未开始时可明确继续原任务 |
| 已标记开始但无发布凭据 | 待核对；不自动重跑，也拒绝用“恢复”重算 |
| 已存凭据 / 部分暂存 | 未登记、不进列表；明确恢复须重新核验原草稿/输入/授权，只补齐与原凭据完全一致的前缀及缺失内容 |
| 完整暂存到目录发布 | 同文件系统目录原子 rename；不覆盖既有最终目录；并发由 SQLite 写锁串行保护 |
| 目录已发布但未登记 | 核对完整文件、原凭据和父项后登记原身份；目录存在本身不构成成功 |
| 登记后 / 结果或终态投影中断 | 核对原登记及内容后由原 N07a 任务补记结果；查询始终能找回原回执 |

文件逐项 fsync 后发布；这是进程退出恢复协议，不声称完成硬件掉电/磁盘损坏试验。异常保留现场，不删除未决状态。项目迁移和会话归档继续由 N07a 原未决任务约束拦截。迁移复制原字节并保留旧位置；首次配置位置时仅复制当前项目拥有的历史表和结果，不转格式或回填原记录。配置输出位置不可用即失败，不静默回退。

## 缓存及资源上限

缓存格式 `SA-CSV-NPZ-CACHE-1` 绑定 CSV 实际 SHA、metadata 原字节 SHA、data_fingerprint、shape、dtype；manifest 另存 NPZ 自身 SHA。安全 ZIP/NPY 布局、成员数、无 object/pickle、分配大小和逐字节 X 均核验。缓存缺失、损坏、过期或布局错误，只从已联合核验 CSV 重建；从不以缓存修复 CSV。缓存命中也先核验权威文件。缓存目录写入失败明确报错，可用 `read(cache=False)` 做无缓存读取；不切换默认目录。

CSV、元数据、证据、NPZ 缓存与来源核验不再设置固定行数、特征值数量、来源项数、文件体积或父深度门槛；父引用循环仍拒绝。来源摘要分块核验，同一路径在一次验证中只读取一次。NPZ 核对实际解压载荷、CRC、数组布局和非 object 类型，防止伪造尺寸导致错误分配。原生二进制下载不设固定体积上限；诊断 JSON/base64 入口仍只用于小文件，大文件使用原生二进制入口。表格及证据当前仍整体加载，实际容量受本机内存和磁盘影响。

## 外部及历史数据

外部 CSV 必须用户明确特征、目标类型/编码、实际样品列、采集批次列、轴语义和精度。保留原字节，经确认另存 N01 规范副本；UTF-8 或显式 GB18030，不自动推断。空 sample/batch 保留 null，row_id 仅为观测身份；不按行号、类别、区域、文件名、目录或时间生成实物样品/批次。未知轴不伪装为波长，分量轴保持显式定义。分类代码不转回归，回归值按声明类型解析；整数直接 int，不经过 float。float32 必须显式 lossy，默认 float64；NaN 与正负 Inf 分别保留、统计，不填补、不删行，不代表算法可处理。

缺批次时 N02 追问并要求用户明确暂按普通数据保存；服务与模型不勾选同意。规范导入中的原确认也不能代替本次用户操作。旧 NPZ 无启动/首次读转换，无历史 v3 身份回填。读取投影为 legacy_readonly，保留检查、原文件下载及已有结果。明确另存时核对原摘要并生成新 v3；旧行号 sample_ids 不能自动确认实物身份，缺样品/批次保持未知，原记录/文件不改。

## 后续接入

N03/N07b 在真实阶段适配器中核验影像及已保存标注，生成符合 N01 的 Bundle，补齐实际源/支持证据后调用 publish；本单六种声明夹具不代表实现提取。N04b/N07c 调用 read 绑定指定 CSV、metadata SHA、fingerprint 和完整行信息，输出新 Bundle 并以真实父文档引用连接；需要变换状态时携带实际状态摘要证据。N05/N07d 另行绑定划分、训练配置/拟合范围和模型结果；不能从内部缓存构造计算身份。三者继续用原 N02/N07a 机制，不各建文件管理、授权或任务账本。N06 后续界面自动携带这些绑定，不固化手工 ID/JSON 要求。

验证命令、开发失败、源码身份及未验收范围见本单验收记录。HTTP、SSR、Rust 传输和脚本对话验证均不代表真实 GUI 操作、外部模型或冻结发行版验收。
