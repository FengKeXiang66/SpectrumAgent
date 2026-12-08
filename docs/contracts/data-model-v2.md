# 数据与执行契约 v2

本目录定义未来读写器、面板和业务服务之间的约定，不启用新功能。模型只校验调用方提供的值，不读取数组、文件、数据库或时钟。现有模块、Rust、v1 文件、label_map 和 raster_rule_version 均不接入本包。

## 核对基线与差异

核对基线为提交 `0fed041`。以下是现状与 v2 要求的差异，不是本单已经完成的功能。

后续 T03 已将现有算子注册、能力查询与导出身份接入[共用目录](../operator-catalog.md)，保留本页的历史基线盘点；没有改变下述 v2 契约或回填历史产物。

| 文件 | 当前事实 | v2 约定 |
| --- | --- | --- |
| annotation/export.py | 只选最新保存版本；目录含版本 ID；NPZ 的 X 为 float32，CSV 保留源数值；value_stage 写死 raw_dn | 明确输入快照、精度与数值含义；不覆盖修改旧格式 |
| annotation/draft.py、raster.py | region_id 为文档内编号；缺省 op 兼容 add；owner 是类别索引，不是区域归属图 | 新 region_map 输入要求显式 op；区域与样品分开 |
| preprocess/export.py | 从 report 重放 B01 和步骤，导出完整 ENVI；MSC/EMSC 重放被拒绝 | 执行链必须显示 B01；保存结果与重放能力不同 |
| preprocess/capabilities.py、recipe_drafts.py | 对外目录 10 个；AI 开放范围及草稿摘要受开关影响；不是 13 个实现全部对外可用 | canonical id、adapter、implementation_version 分开记录 |
| spectral_tables.py | 波长必填；拒绝缺失光谱；目标统一存字符串；预测比较波长、stage、history | 无波长特征轴、缺失统计、类型化目标和三层身份 |
| agent/mat.py | spectra 为 float32；顶层有 source_dtype，metadata 无统一坐标基准 | 源类型、存储类型和坐标约定一致 |
| preprocess_authorization.py、scope.py | 文本捕获依赖措辞与已展示引用；OPEN_ACCESS 会放宽部分分支，但归属与作用域仍需检查 | 一等 UI 动作建立明确授权，不拼文本，不依赖开关绕过 |
| S01.tsx、ui-actions.ts | 三个侧栏页签；无本单三种算子动作 | 本单只定义动作，不添加页签、路由或控件 |
| src-tauri/src/annotation.rs | 导出只允许 csv/npz/mat；请求格式不接受任意工具和 URL | 只读核对，不改桥接 |

具体交付为六组、八个手写文件，另用显式命令生成 `schema_v2.schema.json`，总计九个文件；测试只读比对，不生成或更新文件。

## 共同约定

所有表中的字段都必须显式提供。标注“可空”表示可以提供 JSON null，不表示可以省略；省略必填字段一律是校验错误。未知枚举用 unknown，未知标识用 null，未知区域用 -1；不得用字符串 unknown 冒充真实 ID。列表中 null 表示该位置未知，空列表表示已知没有成员，不能相互替代。

类型简写：ID 为 1–160 个无控制字符的字符串；SHA 为 64 位小写十六进制；Index 为 0–2^53−1 的严格整数；Positive 为正 Index；Number 为有限整数或浮点数，拒绝 bool。RelPath 是项目根内的 POSIX 相对引用，禁止绝对路径、盘符、反斜杠、空段、`.`、`..`。本包只检查字符串结构，实际根目录、链接与写权限由未来服务端守卫核验。

dtype 枚举为 uint8/16/32/64、int8/16/32/64、float16/32/64、unknown。所有对象 strict、extra=forbid；不把字符串数值转换为数字。JSON Schema 根是带 kind 的文档联合类型，含数据、三种动作、服务端卡片校验、预测兼容声明、区域策略与 RegionMap 输出结构；服务端声明不是客户端 HTTP 入参。

JSON Schema 表达结构、枚举、必填项和基本范围；跨字段关系由本文与 Pydantic 验证器共同规定。用 Schema 生成表单不代表已验证输入内容、冻结状态、作用域或执行条件。契约测试用独立向量检查跨字段规则，不调用业务服务。

契约变更后，在仓库根目录显式运行以下 PowerShell 命令更新 Schema，再审阅差异并运行测试。export_schema() 本身只返回值，不执行 IO；测试发现差异直接失败。

```powershell
@'
import json
import sys
from pathlib import Path
sys.path.insert(0, "src-python")
from spectrumagent.contracts import export_schema
Path("docs/contracts/schema_v2.schema.json").write_text(
    json.dumps(export_schema(), ensure_ascii=False, sort_keys=True, indent=2) + "\n",
    encoding="utf-8",
)
'@ | .\.venv\Scripts\python.exe -X utf8 -B -
```

## 1. 顶层与身份 Identity

| 名称 | 类型 | 必填 | 含义 | 示例 | 缺省/unknown 规则 |
| --- | --- | --- | --- | --- | --- |
| kind | 常量 data_model_v2 | 是 | 文档类型 | data_model_v2 | 省略报错 |
| schema_version | 常量整数 2 | 是 | 逻辑结构版本 | 2 | 省略报错，不把 v1 文件改为 v2 |
| identity | Identity | 是 | 当前产物身份 | 下表字段 | 不可空 |
| shape_kind | cube/spectral_table/feature_table | 是 | 数据形态 | spectral_table | 不根据后缀推断 |
| matrix | Matrix | 是 | 数值数组描述 | array_name=X | 不可空 |
| targets | Targets | 是 | 目标描述 | kind=regression | 无目标显式 none |
| rows | RowAlignment，可空 | 是 | 逐观测对应 | row_ids=[r1,r2] | 立方体必须 null；表格必须存在 |
| spatial | SpatialCoordinates，可空 | 是 | 原始像素坐标 | coordinate_base=0 | 非像素表为 null |
| axis | Axis | 是 | 特征轴定义 | axis_kind=component | 无定义显式 unknown |
| values | ValueSemantics | 是 | 输出数值含义 | stage=reflectance | 不可空，未知量显式表示 |
| processing | Processing | 是 | 输入含义和有效处理链 | path=table_run | 无处理用 none，历史缺失用 unknown |
| fitting | FitInformation | 是 | 拟合范围 | scope=train_fold | 历史缺失用 unknown |
| missing | MissingStatistics | 是 | 缺失与无穷值诊断 | infinity_count=0 | 未测统计为 null，不能填 0 |
| export | ExportRecord | 是 | 容器和输出凭据 | container=npz | 不可空 |
| identity.project_id | ID | 是 | 身份命名空间 | project-A | 历史只读视图使用实际所属项目 |
| identity.artifact_id | ID | 是 | 产物引用 | table-A | 缺失则不能声明完整 v2 文档 |
| identity.snapshot_id | ID，可空 | 是 | 不可变输入快照 | snapshot-A | native_v2 不可空；历史缺失 null |
| identity.data_fingerprint | SHA，可空 | 是 | 本次输入快照内容摘要 | a 重复 64 次 | native_v2 不可空；未知不伪造 |
| identity.origin | native_v2/legacy_readonly | 是 | 文档证据来源 | native_v2 | 不自动升级历史文件 |

shape_kind 与 axis.axis_kind 必须一致：spectral_table 只允许 wavelength/unknown；feature_table 只允许 component/feature/unknown；cube 允许四类轴，仍须满足对应 Axis 字段约束。未知轴不据此自动改写数据形态。

data_fingerprint 与容器 file_sha256 不同：它由生产者验证内部不可变输入快照的内容清单，清单按逻辑部件名排序并记录各部件 SHA256；不含输出容器路径或导出时间。摘要算法及清单必须随快照可查。本契约接收已核验摘要，不模拟读取大矩阵。该摘要用于绑定本次输入，不要求不同新样品有相同摘要。

## 2. 数值矩阵 Matrix

| 名称 | 类型 | 必填 | 含义 | 示例 | 缺省/unknown 规则 |
| --- | --- | --- | --- | --- | --- |
| array_name | X/cube | 是 | 逻辑数值数组名 | X | 表格 X，立方体 cube |
| shape | Positive[2或3] | 是 | 逻辑维度 | [40,200] | 必须实测，不能伪造空间尺寸 |
| source_dtype | dtype | 是 | 直接输入数组的数值类型 | uint16 | 证据缺失 unknown |
| storage_dtype | dtype | 是 | 当前存储类型 | float64 | native_v2 不允许 unknown |
| value_origin | source/computed/unknown | 是 | 原值或计算结果 | computed | 历史不能证明时 unknown |
| precision | preserve/float64/float32_lossy/unknown | 是 | 精度策略 | float64 | native_v2 必须明确 |

原值导出选择 preserve 时 source_dtype=storage_dtype，不经 float64 中转大整数；计算产物的生产默认是 float64，但必须在文档中显式记录。float32_lossy 必须由用户明确选择；不能靠容器默认值启用。CSV 的文本数值必须能按 storage_dtype 往返解析。类型转换应在输入快照与新产物之间留下记录，不改源文件。

## 3. 目标 Targets

| 名称 | 类型 | 必填 | 含义 | 示例 | 缺省/unknown 规则 |
| --- | --- | --- | --- | --- | --- |
| kind | classification/regression/none/unknown | 是 | 任务目标类型 | regression | 不凭数值外观猜类型 |
| array_name | y/null | 是 | 与 X 同行的目标数组 | y | 无目标 null |
| dtype | integer/float64/utf8/none/unknown | 是 | 目标逻辑类型 | float64 | 不统一转字符串 |
| unit | ID，可空 | 是 | 连续目标单位 | mg/g | 无单位或未知 null，界面区分来源 |
| classes | string→string | 是 | 类值的文本编码到显示名 | {"1":"PE"} | 分类必有；回归/无目标为 {} |
| missing_count | Index，可空 | 是 | 缺目标行数 | 2 | 未测 null；无目标必须 0 |

有目标数组时其长度必须为 N，读写器负责检查实际数组；本元数据模型不加载数组。缺目标行可以保留用于预处理/预测；训练前必须明确选择排除等策略并保存行清单。不自动填补目标，不静默删行。

## 4. 行对应 RowAlignment 与五层 ID

| 名称 | 类型 | 必填 | 含义 | 示例 | 缺省/unknown 规则 |
| --- | --- | --- | --- | --- | --- |
| row_ids | (ID/null)[N] | 是 | 观测稳定编号 | [row-1,row-2] | native_v2 不可含 null；历史未知 null |
| source_ids | (ID/null)[N] | 是 | 原始来源引用 | [image-A,image-A] | native_v2 不可含 null |
| region_ids | (ID/-1)[N] | 是 | 最后有效标注区域 | [r-0001,-1] | 未知必须 -1 |
| sample_ids | (ID/null)[N] | 是 | 用户确认的物理样品 | [object-A,object-A] | 未确认 null，不用行号填充 |
| group_ids | (ID/null)[N] | 是 | 冻结划分组 | [source:image-A,source:image-A] | 无分组声明全部 null |
| grouping_scope_id | ID，可空 | 是 | 实验/冻结划分命名空间 | split-A | grouping_basis=unknown 时 null |
| grouping_basis | source/sample/unknown | 是 | 分组依据 | source | 未选分组 unknown |
| sample_mapping_status | user_confirmed/unknown | 是 | 样品语义证据 | user_confirmed | 存在 sample_id 时必须已确认 |

| ID | 唯一性范围 | 稳定性与禁止行为 |
| --- | --- | --- |
| row_id | 同一项目、source_id 内唯一 | 筛选、排序与逐行变换保留；聚合产生新观测并记录来源，不重编号冒充原行 |
| source_id | 项目内唯一 | 与原始来源绑定，不取决于会话、显示名或导出位置 |
| region_id | 同一 source_id 的已冻结文档内唯一 | 跨影像允许重复；必须使用 (source_id,region_id)，并带快照证明；不是物理样品 |
| sample_id | 项目内唯一物理样品 | 同物件多视图共享；只能由用户确认映射建立 |
| group_id | grouping_scope_id 内唯一分组键 | 同组可含多行；不等于观测编号；冻结后不由当前选择重算 |

本契约将 group_id 的确定性表示写成 `source:<source_id>` 或 `sample:<sample_id>`，命名空间另存 grouping_scope_id。缺 sample_id 时 group_id 只能从 source_id 派生，或保持 unknown/null；禁止按像素、region、超像素或行号造独立组。source 不明时也不能造组。sample 分组要求全部行的样品映射明确，不通过混合降级掩盖缺失。

现有 predictions.csv 的 sample_id 在未选样品列时保存了 1-based 行号。它属于旧导出事实，不具有新的样品语义；旧文件不重写、不回填样品 ID。后续写出有两个候选：A 将旧含义改名 observation_id，并另加 row_id/sample_id；B 保留旧列兼容但新增 row_id、physical_sample_id、sample_id_kind。推荐 A 在新版本文件中使用 row_id/source_id/sample_id，sample_id 未确认时留空，兼容读取器只把旧行号视为 legacy_row_index。此处只列方案，不改当前文件。

## 5. 空间坐标 SpatialCoordinates

| 名称 | 类型 | 必填 | 含义 | 示例 | 缺省/unknown 规则 |
| --- | --- | --- | --- | --- | --- |
| coordinate_base | 常量整数 0 | 是 | rows/cols 的基准 | 0 | 不继承 MATLAB 默认基准 |
| rows | (Index/null)[N] | 是 | 原始行坐标 | [0,1] | 未知 null |
| cols | (Index/null)[N] | 是 | 原始列坐标 | [2,3] | 与 rows 成对为 null |
| source_shapes | source_id→Positive[2] | 是 | H、W 的界限 | {"image-A":[10,20]} | 有坐标的来源必有形状 |

坐标与对应 source_id 一起使用，不能跨影像混用。region_map 与 label_map 独立，规则见 region-map.md。

## 6. 特征轴 Axis

| 名称 | 类型 | 必填 | 含义 | 示例 | 缺省/unknown 规则 |
| --- | --- | --- | --- | --- | --- |
| axis_kind | wavelength/component/feature/unknown | 是 | 轴语义 | component | 无证据用 unknown |
| feature_count | Positive | 是 | 特征列数 | 2 | 必须等于 shape[-1] |
| wavelengths | Number[B]，可空 | 是 | 有序物理波长 | [1000,1010] | component/feature/unknown 必须 null |
| wavelength_unit | nm/um/µm/μm，可空 | 是 | 输入波长单位 | nm | 非 wavelength 必须 null |
| names | ID[B]，可空 | 是 | 有序分量/特征定义名 | [PC1,PC2] | component/feature 必填，其他 null |
| units | ID[B]，可空 | 是 | 每个特征的单位 | ["1","1"] | component/feature 必填；未知单位显式 unknown |
| fingerprint_policy | definition_only/implementation_bound | 是 | 轴版本策略 | definition_only | 两方案均接受，不设默认 |
| implementation | OperationIdentity，可空 | 是 | 轴版本绑定依据 | canonical_id=pca | definition_only 必须 null；另一策略必填 |
| axis_sha256 | SHA，可空 | 是 | 规范化轴摘要 | a 重复 64 次 | unknown 必须 null；native 已知轴不可空 |

数值、Unicode、顺序与摘要定义见 axis-identity.md。PCA 得分是 component，不是短波长表。

## 7. 数值含义 ValueSemantics

| 名称 | 类型 | 必填 | 含义 | 示例 | 缺省/unknown 规则 |
| --- | --- | --- | --- | --- | --- |
| stage | raw_dn/reflectance/absorbance/preprocessed/unknown | 是 | 用户声明或处理产生的阶段 | reflectance | 未声明 unknown |
| quantity | dn/reflectance/absorbance/intensity/transformed/unknown | 是 | 量的含义 | reflectance | 不能由扩展名或范围推断 |
| unit | ID，可空 | 是 | 原存储量值单位 | % | 未知 null |
| scale | Number，可空 | 是 | 到标准量值的乘数 | 0.01 | 未知 null，不默认 1；不得为 0 |
| offset | Number，可空 | 是 | 到标准量值的偏移 | 0 | 与 scale 同时已知或同时 null |
| declaration_source | user/processing/legacy_unknown | 是 | 声明证据 | user | 旧缺失信息 legacy_unknown |
| warnings | string[] | 是 | 自动推断的一致性提示 | ["范围与声明不一致"] | 无提示 []；绝不改写 stage |

公式为标准量值 = 存储值 × scale + offset；百分比反射率 50 转为 0.5。转换后输出必须记录新的 scale/offset，防止再次缩放。未知尺度不能直接宣称可执行吸光度变换。自动分析只产生 warning，不覆盖用户声明。

## 8. 处理过程 Processing、TransformStep、OperationIdentity

| 名称 | 类型 | 必填 | 含义 | 示例 | 缺省/unknown 规则 |
| --- | --- | --- | --- | --- | --- |
| path | image_run/table_run/none/unknown | 是 | 有效处理路径 | image_run | 原值未处理用 none；历史不明 unknown |
| input_values | ValueSemantics | 是 | 链入口数值约定 | stage=raw_dn | 未知字段显式保留 |
| b01 | B01，可空 | 是 | 影像固定前置步骤 | branch=scale | 已知 image_run 必有；表格必须 null |
| steps | TransformStep[] | 是 | 按执行顺序的步骤 | operation=pca | 已知无处理 []，历史不明不能声称空链已知 |
| state | known/unknown | 是 | 链证据是否完整 | known | 未知链不能计算可比摘要 |
| transform_fingerprint | SHA，可空 | 是 | 输入约定、冻结链的摘要 | b 重复 64 次 | unknown 必须 null |
| operation | OperationIdentity | 是 | 算子三层身份 | 下列三字段 | 不使用显示名作身份 |
| operation.canonical_id | ID | 是 | 明确算法语义 | spectral.snv | 缺失不猜；旧链标 unknown |
| operation.adapter | ID | 是 | 执行路径 | experiments.pipeline | 不把不同参数化当别名 |
| operation.implementation_version | ID | 是 | 具体行为版本 | 1 | 不追随最新实现 |
| params | string→JSON值 | 是 | 全部有效参数 | {"ddof":1} | 不能靠另一条路径的默认参数补齐 |
| fit_state | not_required/unfitted/frozen/unknown | 是 | 本步骤拟合状态 | frozen | 草稿允许 unfitted；已知已运行链不允许 |
| fitted_state_sha256 | SHA，可空 | 是 | 冻结参考谱、载荷等的摘要 | c 重复 64 次 | frozen 必有；其他状态必须 null |
| fitted_state_ref | RelPath，可空 | 是 | 冻结状态的可选位置 | fits/pca.json | 外部只有摘要时可 null；没有摘要不能给引用 |
| b01.branch | reference/scale/passthrough | 是 | 实际反射率分支 | passthrough | 与 TransformStep 字段共同必填 |

B01 的 fit_state 固定为 not_required，fitted_state_sha256 与 fitted_state_ref 必须显式为 null；三种 branch 均不声明训练拟合。参考数据与缩放依据记录在有效 params 中，不能冒充拟合状态。B01 在执行预览和结果中均展示；raw annotation 原值导出用 path=none，不假装执行了 B01。影像判据不唯一或缺失时拒绝相应运行并说明命中判据、缺少依据，不任意挑分支。表格路径不执行 B01。

crop 是波长范围裁剪，VIP/SPA 是特征选择；continuum 的 adapter-specific 方法集必须独立校验。SNV 的 ddof、SG 的 delta/单位、standardize 的方法必须进入有效参数。模型验证操作身份结构，不替代未来算子目录的参数语义校验。

## 9. 拟合信息 FitInformation 与缺失统计 MissingStatistics

| 名称 | 类型 | 必填 | 含义 | 示例 | 缺省/unknown 规则 |
| --- | --- | --- | --- | --- | --- |
| fitting.scope | none/train/train_fold/exploratory/unknown | 是 | 拟合范围 | train_fold | 未知不宣称训练内拟合 |
| fitting.split_id | ID，可空 | 是 | 冻结划分 | split-A | train/train_fold 必有；none/unknown 必须 null |
| fitting.fold_id | Index，可空 | 是 | 所属训练折 | 0 | 仅 train_fold 必填，其他必须 null |
| fitting.training_fingerprint | SHA，可空 | 是 | 拟合成员证据 | d 重复 64 次 | 训练拟合必有；none/unknown 必须 null；不用于要求预测来源相同 |
| fitting.state_refs | RelPath[] | 是 | 冻结状态位置 | [fits/pca.json] | none/unknown 必须 []；未知位置 [] 不等于已知无拟合 |
| missing.row_missing_storage | embedded/sidecar/summary_only/null | 是 | 逐观测计数的承载方式 | summary_only | native 表格必须 embedded；native 立方体只允许 sidecar/summary_only；历史必须 null |
| missing.row_missing_counts | Index[N]，可空 | 是 | 表格逐观测缺失数 | [0,1] | embedded 非空且长度 N；sidecar/summary_only 必须 null；历史未统计 null |
| missing.rows_with_missing | Index，可空 | 是 | 至少一个波段缺失的行/像素数 | 10 | 立方体必有且 ≤H×W；表格可 null，给出时必须与计数一致；历史未知 null |
| missing.max_row_missing | Index，可空 | 是 | 单行/像素最大缺失波段数 | 3 | 立方体必有且 ≤B；表格可 null，给出时必须与计数一致；历史未知 null |
| missing.row_missing_ref | RelPath，可空 | 是 | 逐像素计数 NPZ sidecar 引用 | exports/A/row_missing.npz | sidecar 必有；其他模式和历史必须 null |
| missing.row_missing_sha256 | SHA，可空 | 是 | sidecar 完整文件字节 SHA256 | f 重复 64 次 | sidecar 必有；其他模式和历史必须 null |
| missing.column_missing_counts | Index[B]，可空 | 是 | 逐特征缺失数 | [0,1] | 未统计 null |
| missing.all_missing_columns | Index[]，可空 | 是 | 全缺失列，0-based | [1] | 有列统计必须给出准确列表 |
| missing.infinity_count | Index，可空 | 是 | 与缺失分开的无穷值数 | 0 | 未检查 null，不能算入 NaN |
| missing.policy | 常量 preserve | 是 | 缺失原样保留 | preserve | 不默填 0 或均值 |
| missing.target_policy | 常量 no_implicit_fill_or_drop | 是 | 目标保护规则 | no_implicit_fill_or_drop | 不自动填补或删除 |

fitting.scope=unknown 时 split_id、fold_id、training_fingerprint 必须为 null，state_refs 必须为 []；不能一边宣称范围未知，一边提供该范围下的拟合证据。

表格必须提供逐行缺失计数；立方体提供逐波段计数、有缺失像素数与单像素最大缺失数三项摘要，逐像素数组仅在用户显式选择时外置保存。立方体不内嵌 O(H×W) 计数；缺失编码以数据文件为准，元数据不重复承载。

native_v2 表格使用 embedded，逐行计数必须非空、长度为 N、每项 ≤B；两项行摘要可以为 null，给出时分别等于非零计数的数量与计数最大值。native_v2 立方体使用 summary_only 或 sidecar，row_missing_counts 必须为 null；两项摘要必须存在，分别不超过 H×W 与 B。两种形态均必须提供逐波段计数、全缺失列和无穷值计数。生产者默认选择 summary_only，用户显式选择逐像素明细才使用 sidecar；契约仍要求显式声明 storage，不自动改写输入字段。

sidecar 为 NPZ，键 row_missing_counts 对应长度 N=H×W 的非负整数数组，按行优先像素顺序排列，每项 ≤B；这不等于建立独立样品。row_missing_ref 与 row_missing_sha256 必须成对提供；摘要针对完整 NPZ 文件字节，不能使用规范化 JSON 摘要替代。summary_only 不提供引用或摘要。未来读写器负责校验 sidecar 的实际格式、形状、值域与文件摘要；本契约包只校验字段，不加载或写出数组。

legacy_readonly 的 storage 固定为 null；其他统计缺失时显式提供 null，不补造或为满足新约束而重算已有文件。已知统计可以保留并接受范围与一致性校验；不能将旧描述改为 native 或通过填 0 宣称已检查。

NaN/空值是逻辑缺失；JSON 元数据不写 NaN 字面量。实际数组的缺失编码由容器读写器处理，统计必须对应有效掩码。无穷值独立诊断，不能把它伪装为正常缺失后放行。全缺失列单独报告。填补属于显式处理步骤，学习参数只能来自训练集或训练折，预测复用冻结值；目标从不自动填补。本单不实现填补器。

## 10. 导出记录 ExportRecord 与跨容器不变量

| 名称 | 类型 | 必填 | 含义 | 示例 | 缺省/unknown 规则 |
| --- | --- | --- | --- | --- | --- |
| export_id | ID | 是 | 一次导出记录 | export-A | 不复用当前同名文件充当历史记录 |
| container | csv/npz/mat/envi | 是 | 文件容器 | csv | 不决定数据阶段 |
| scope | table/full_cube | 是 | 导出对象 | table | 与 shape_kind 一致 |
| data_file | RelPath | 是 | 数据文件引用 | exports/A/data.csv | 不传任意绝对路径 |
| metadata_file | RelPath，可空 | 是 | 配套元数据 | exports/A/data.meta.json | CSV 必有；二进制内嵌时可 null |
| file_sha256 | SHA，可空 | 是 | 导出容器字节摘要 | e 重复 64 次 | 旧缺失摘要 null，不补造 |
| created_at | UTC ISO 字符串 | 是 | 记录创建时间 | 2026-12-07T10:00:00Z | 不在模型内读取时钟 |

三种表格格式承载相同逻辑结构，物理编码可以不同。CSV 必须配套元数据；NPZ/MAT 可内嵌，也可附清单。二维表不伪装成 H×W×B；立方体不提供 CSV，错误为 CSV_CUBE_UNAVAILABLE，并解释“CSV 仅支持二维表，完整立方体请选择其他容器”。ENVI 只承载立方体。

PR 1 生产者使用 exports/instances/<export_id>/，三格式和 ENVI 均提供权威外置 meta.json；artifact_id=export_id，snapshot_id 为独立 snap-UUID，来源 annotation_version_id 单独记录。具体编码、算子映射及仅覆盖单后端进程的快照代次限制见 [导出实例协议](export-v2.md)。这不改变历史 legacy_readonly 描述的缺失规则。

旧格式只能建立内存中的 legacy_readonly 描述；不迁移、不重写、不补造 ID、波长、阶段、拟合范围或精度。缺少必要形状等事实时，报告无法建立完整描述，而非猜测。

## 不变量索引

1. 五层 ID 的唯一性范围不同；region_id 必须与 source_id 组合，绝不替代 sample_id。
2. 缺少 sample_id 时仅允许 source 分组或未分组；缺来源也不能造组。
3. axis_kind=component/feature 时 wavelengths/wavelength_unit 必须 null，不伪造波长。
4. 预测兼容比较 axis_kind、规范化轴定义与 transform_fingerprint，不比较来源表、当前数据指纹或训练数据指纹。
5. 原值保留源类型；计算结果默认 float64，float32_lossy 显式选择。
6. 缺失值、全缺失列和无穷值分别诊断，不静默填补、删除或降级。
7. 自动推断只能写 warnings；模型不会改写 stage 或其他用户声明。
8. 三种表格格式逻辑等价；CSV 元数据不可缺，立方体 CSV 明确不可用。
9. 本包的验证通过不代表输入文件已核验、权限已授予、任务已受理或结果已完成。
