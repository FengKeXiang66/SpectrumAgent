# CSV 数据集 v3 契约（N01）

本文件冻结 N03 与 N04a 共用的数据方言和纯函数。模型及 codec 只处理调用方提供的值；不找路径、不读写文件/数据库/网络/时钟、不迁移、不发布、不生成任务，也不执行提取或数值处理。新服务尚未接入本包。

## 版本、入口与兼容

`schema_v3.py::DataModelV3` 是独立的二维 CSV 数据集模型，根 `kind="data_model_v3"`、严格整数 `schema_version=3`。所有模型 strict、extra=forbid；所有字段必填，包括可空字段。标识为 NFC、1–160 字符、无控制字符、无首尾空白；未知身份用 null，不能用字面值 `unknown` 冒充标识。分类代码不属于此标识域。

统一数据入口为 `contracts.versions.parse_data_document(dict | str | bytes)`：只按明确整数 2/3 和对应 kind 分派，拒绝 bool、浮点版本、字符串版本、未知版本、动作 kind、重复 JSON 键及 JSON 非有限数。字节输入只接受无 BOM 的 UTF-8。v2 原模型、JSON Schema、身份和指纹函数全部保持原字节/规则；v2 读取与既有导出继续使用原入口，不把旧 CSV 喂给 v3 codec 后猜测升级。

`schema_v3.schema.json` 只描述 v3 数据；v2 数据/动作的 Schema 不扩展为 v3。父引用用 kind 判别联合类型，将 v2/3/legacy 与各自版本绑定。JSON Schema 表达结构、必填、枚举及范围；数组内容、摘要、坐标、分组等跨字段规则仍须执行 Pydantic 与 codec。JSON Schema 标准的 integer 不能区分 JSON 数字 `3` 和 `3.0` 的数学值；实际入口按解析后的严格类型拒绝 `3.0`，不能仅凭 Schema 声称完成严格版本分派。

显式更新 Schema，测试只读比较，禁止测试自动刷新期望：

```powershell
E:/SpectrumAgent/.venv/Scripts/python.exe scripts/update_contract_v3_schema.py
```

## 顶层结构与内容身份

| 字段 | 冻结含义 |
|---|---|
| identity | project_id / artifact_id / snapshot_id / data_fingerprint / origin=native_v3；全部明确，无生成默认值 |
| creation | extraction / external_csv / derived；derived 必须有 parents，根输入显式 [] |
| parents | 显式父产物引用列表，不能拿自身 artifact_id/snapshot_id 当血缘；拒绝重复父项、自引用、声明的跨项目父项 |
| protocol_ref | null 或 {protocol_id, protocol_version:正整数, sha256}；引用结构，不执行协议 |
| shape_kind | spectral_table 或 feature_table，不支持 cube CSV |
| matrix | 复用 v2 的 X、shape=[N,B]、source_dtype、storage_dtype、value_origin、precision；N/B 正整数 |
| targets / rows / spatial | 见下文；长度必须与 N 一致，不隐式填补或删行 |
| axis / values / processing / fitting | 复用不变的 v2 纯类型及轴/变换摘要规则；不修改已有指纹算法 |
| missing | 完整的逐行、逐列 NaN 统计与独立 Inf 数；v3 表格只允许 embedded，不允许缺统计 |
| csv | profile=SA-CSV-3、按序 feature_columns、实际规范 CSV 字节 sha256；不携带业务保存路径 |
| batch_declaration | 采集批次来源声明及修订，见下文 |
| extraction / sources / region_map_policy / support | 原观测提取声明及来源/支持证据；外部表未知提取时显式 null / [] / null / [null…] |

v3 的 `data_fingerprint` 为 `fingerprint({"profile":"SA-DATASET-3","content":metadata去除整个identity})`。fingerprint 直接复用 SA-CJSON-1；其余顶层内容全部参与，包括 CSV SHA、轴、处理链、目标、行/批次、声明修订、父项、协议引用及提取证据。此摘要不把分配的产物 ID 当作内容，不证明真实文件存在、身份有权访问或声明来自可信人。生产者必须先完成真实内容核验。大整数矩阵/目标不放进元数据 JSON Number，而在 CSV 中精确编码；元数据中的跨语言计数/参数仍遵守原安全整数规则。

父项结构：共同字段 project_id、artifact_id、snapshot_id（可空）、data_fingerprint（可空）、content_sha256（完整父文档/旧载体字节）。`data_model_v2` 配整数 2，可明确保留历史身份缺口；`data_model_v3` 配整数 3，snapshot_id/data_fingerprint 必须非空；`legacy_dataset` 配 null 版本和 null 快照/指纹，不伪造旧 NPZ 的原生身份。引用值和相同项目只是纯结构检查；真实归属、父文件字节及引用链存在性由 N04a 核验。旧文件不原地转换或回填。

协议内容由调用方显式传给 `verify_protocol_reference(ref, payload)`：检查 payload.protocol_id/protocol_version 与引用一致，并用 SA-CJSON-1 验证整个 payload 摘要。协议正文作为不解释的 JSON 内容参与摘要，不把未识别的开放世界字段执行为配置。protocol_ref 的三个字段是封闭结构；协议变化生成新协议/派生产物，不能改写已发布源 CSV。

## SA-CSV-3 字节与列协议

编码固定为 UTF-8、无 BOM、逗号分隔、双引号转义（内部 `"` 写成 `""`）、最小必要引用、LF 换行且最后一行也有 LF。拒绝 CRLF、空白附加行、额外/重复/重排列、不必要的引号及非规范数值文本。外部 CSV 的其他方言由 N04a 映射确认后另存规范副本，不能宽松解析后继续声称原字节符合本协议。

仓库 `.gitattributes` 将共享 `tests/fixtures/csv-v3/*.csv` 固定为 text/eol=lf，防止 Windows core.autocrlf 改变样例字节及 SHA。模型/codec 不修复或改写调用方的换行。

列顺序固定为：

```text
row_id,source_id,region_id,sample_id,batch_id,group_id,row,col,y,f000001,f000002,…
```

特征列从 1 开始、六位十进制编号，1≤B≤999999。特征语义来自同序 axis；不得把波长/PC 显示名称直接当 CSV 列名，也不能将前九列混入 X。CSV header、B、feature_columns、轴顺序与数值矩阵必须完全一致，不自动排序或近似对齐。

| 列 | 类型与空值 |
|---|---|
| row_id | 非空观测标识，数据集内唯一；稳定观测与物理样品是不同概念，模型不生成 ID |
| source_id | 非空来源标识；保留不同来源，不用当前 CSV 文件名自动替代 |
| region_id | 区域标识或空字段=null；v3 不使用 v2 的 -1 作为 CSV 区域标识，不改 v2 的 -1 规则 |
| sample_id | 用户确认的真实样品标识或 null；不能由行号、区域号或同类别推定 |
| batch_id | 采集批次标识或空字段=null；不填字符串 unknown |
| group_id | 按明确 basis 派生的标识或 null，见下文 |
| row / col | 0 基原图坐标的规范非负整数，成对出现；区域聚合必须都为空，不能伪造中心坐标 |
| y | 类型由 targets 指定；空字段表示缺目标或明确无目标，二者由 targets.kind 区分 |
| f… | 按 matrix.storage_dtype 解释的数值；空特征单元格非法，不自动当 NaN |

spatial 始终显式提供 coordinate_base=0、逐行 rows/cols 和 source_shapes。已知坐标须落在所属来源形状内。提取表必须有来源形状、区域与支持证据；外部表可明确未知坐标。波长轴使用 v2 的正、严格递增波长和单位；component 使用同序名称/单位且无波长；unknown 只有实测 B，axis_sha256=null，不构成预测兼容凭据。已知轴必须有正确摘要。PCA 得分同名不证明冻结状态相同。

## 数值精度、目标与统计

整数支持 uint8/16/32/64、int8/16/32/64，规范十进制，无 +、前导零、负零或指数，按类型检查范围；解析直接调用 int，不经 float。共享夹具覆盖 2^53+1、uint64 最大值及 int64 两端。所有 y 整数使用 int64 范围；分类整数代码也必须规范编码。

浮点支持源 float16/32/64。有限值使用 Python float 的可往返 repr 文本，保留 -0.0；非有限值只允许精确 token `NaN`、`Inf`、`-Inf`。codec 不做类型转换，浮点列须传入 Python float；float16/32 输入必须已经是该存储类型可精确表示的值，例如 float32 的 0.1 存储值写成 `0.10000000149011612`。不接受 0.1 后静默舍入，也不把大整数先转 float。外部映射/明确损失转换由业务层完成并留证。

原值 preserve 要求 source_dtype=storage_dtype；计算结果按生产约定默认 float64，但元数据仍须显式填写 precision=float64/storage_dtype=float64，不能省略。float32_lossy 只能显式声明并使用 float32。聚合结果为 computed，不能借源 uint16 宣称 preserve。CSV 不保留 NaN 的底层 payload 或容器二进制布局，只保留声明的数值含义/类型。

targets.kind 为 classification / regression / none，不猜任务：

- classification：dtype=integer 或 utf8，完整代码→显示名 classes，unit=null。UTF-8 类别代码非空、NFC、无控制字符，逗号/引号按 CSV 规则转义。字面类别 `"NaN"`、`"unknown"` 只有在 classes 明确登记时才是已知类别，不解释为数值 NaN 或未来未知类。
- regression：dtype=integer 或 float64，classes={}，unit 可空；非空目标必须有限。NaN/Inf 不能偷偷变成目标缺失。
- none：dtype=none、classes={}、unit=null、missing_count=0；所有 y 必须空。
- 有目标但缺目标：y 空，对应 Python None，准确计入 targets.missing_count。保留这些行；训练受理的排除/补参策略不在 N01 实现。

NaN 计入 row_missing_counts/column_missing_counts、rows_with_missing、max_row_missing、all_missing_columns；Inf 两个符号只计 infinity_count，不计 NaN。所有统计按实际存储数值计算，不能沿用转换前统计。整数存储不允许非零 NaN/Inf 统计。`decode_csv` 必须核对实际值与完整统计；纯元数据模型只检查结构和可能的跨字段一致性。

## 批次、分组与声明证据

batch_ids 与每条观测同行，空 CSV batch_id↔JSON null。batch_id 的含义固定为采集批次，与现有 ImageMember.batch 对齐；不混用生产批次、任务/导出批次，不按目录、文件时间或导入时刻推断。

batch_declaration 固定 kind=acquisition、declaration_source=user/verified_metadata、declaration_id、正整数 revision、evidence_sha256、严格布尔 ordinary_without_complete_batches_confirmed。只要相关数据集中有空批次，最后一项必须 true，表示调用方已经明确声明按普通数据保存；全部批次完整时该项为 false。N01 不产生追问、不验证这是谁点击的，N02/N04a 必须保证真实交互与可信声明。

`verify_batch_declaration(doc, evidence)` 的 evidence 是封闭对象：kind、declaration_id、revision、declaration_source、ordinary_without_complete_batches_confirmed、row_ids、source_ids、batch_ids。逐字段与 doc 一致，SA-CJSON-1 摘要等于 evidence_sha256。摘要核对不证明用户声明或元数据本身可信，可信来源由业务层确认。

| grouping_basis | group_id 派生 | grouping_scope_id |
|---|---|---|
| source | `source:<source_id>`，所有 source 必须已知 | 非空、冻结的实验命名空间 |
| sample | `sample:<sample_id>`，所有 sample 已知且 sample_mapping_status=user_confirmed | 同上 |
| batch | `batch:<batch_id>`，所有相关 batch 必须已知 | 同上 |
| unknown | 所有 group_id=null | 必须 null |

实际分组键为 `(grouping_scope_id, group_id)`，不能跨实验直接比较裸 group_id。采集批次分组不证明真实物件独立；sample 不能由区域号冒充。源数据若缺批次可以按明确选择保存普通数据；`require_complete_batches(doc, selected_row_ids)` 只验证调用方选中行的批次完整性并返回映射，不选择训练/测试集、不判断类别闭集、不创建或受理实验。N05 仍必须从真实输入重新检查、冻结划分及协议。补批次可以复用原光谱值生成有 parents 的新 CSV/元数据；旧字节不变，不要求重新运行提取。

## 六种提取声明

身份为 `(schema_version=3, definition_version=1, method)`。canonical_id 固定为 `spectral.extract.<method>`，adapter 固定 `extraction.image`；implementation 字段显式 null 表示仅有声明/缺实现证据，非空时三层身份必须匹配且 implementation_version 已知。N01 的合成夹具用 null，不伪造已部署内核。N03 发布真实结果前须登记并核验真实实现，不能以模型接受 null 宣称执行完成。

| method / 参数模型 | 参数与行语义 |
|---|---|
| specified_pixels / SpecifiedParams | 有序 coordinates[{source_id,row,col}]；duplicate_policy=reject，invalid_policy=reject；每个指定有效像元一行，顺序必须一致 |
| region_center / CenterParams | distance=squared_euclidean_to_geometric_centroid；tie_break=row_then_col；selection_domain=final_valid_region；每区域一个有效像元 |
| stride / StrideParams | 正整数 step，origin_row=origin_col=0，grid_scope=original_image；每个有效交集像元一行，row%step=0 且 col%step=0，分块/ROI 不重置原点 |
| region_mean / MeanParams | accumulation_dtype=float64，nonfinite_policy=propagate；最终有效区域全部支持像元逐特征均值，每区域一行，不隐式过滤 |
| region_median / MedianParams | statistic=exact_global_median，even_count=mean_of_middle_two，nonfinite_policy=propagate；不能用分块中位数替代整体中位数 |
| eroded_mean / ErodedParams | 正整数 radius，正方形 (2r+1) 结构元、iterations=1、outside_image=invalid、各最终区域独立且保留孔洞；minimum_retained_pixels≥1，insufficient_policy=fail_region_no_fallback；参与像元逐特征均值 |

前三者 row_semantics=pixel、真实 row/col、参与像元数 1；后三者 row_semantics=region_aggregate、row/col 都为 null、value_origin=computed。区域中心/三个区域聚合方法每个 source+region 只有一行；像元方法拒绝重复坐标。全局步长网格不保证移动物体相位相同，不代表配准。

eroded_mean 的 quality_filter 必须明确：`{mode:"disabled"}` 是首版默认约定，但字段不省略、不自动启用；enabled 必须有非空 rules 和 combination=all。封闭规则为 finite_spectrum，或 band_range{band_index,minimum,maximum}（至少一界、界有限且顺序合法，按原来源特征编号）。保留原始/筛选后/参与数量，参与数须达到最少保留数，空/不足不能回退普通均值。结构声明不验证实际腐蚀、质量过滤或光谱纯度；相关算法在 N03。DataModelV3 是结果声明，不能把源图小于结构元却声称有保留像元的结果密封。

提取来源固定 source_id、source_parts（逻辑部件名→字节/规范内容 SHA）、原来源 feature_count、annotation_version_id、annotation_sha256、raster_rule_version=1，并使用原 RegionMapPolicy 的顺序/擦除/不确定/后加覆盖声明。提取 creation 不允许隐式预处理；source feature_count 必须等于输出 B。派生 CSV 可保留原观测提取证据，但不能将原提取参数误当作这次预处理。

support 与观测同行，声明 original_pixels≥filtered_pixels≥participating_pixels>0 和 support_sha256；不超过来源像素总数。均值/中位数三个计数相等；腐蚀均值的筛选后集合即参与集合。支持摘要定义：

```text
fingerprint({profile:"SA-SUPPORT-1", source_id, region_id,
             coordinate_base:0, pixels:[[row,col],…]})
```

pixels 由调用方提供，按 row/col 严格递增、无重复，既不排序修复也不生成像元。`support_fingerprint` 只做声明与摘要；`verify_support(doc,evidence)` 检查封闭行对象 row_id/source_id/region_id/pixels 的顺序、摘要、参与计数、边界和单像元坐标。它不能代替标注重放/真实有效区域检查、中心选择、腐蚀或统计计算，N03 必须用真实源和最终有效标注核验。

## 共用接口与业务边界

| 模块/接口 | N03 与 N04a 共用职责 |
|---|---|
| schema_v3.DataModelV3 / export_schema | 完整元数据结构及跨字段声明校验；Schema 生成返回值，不执行 IO |
| versions.parse_data_document | v2/v3 明确分派；禁止猜版本或原地升级 |
| csv_v3.encode_csv(X,y,*,matrix,targets,rows,spatial) | 调用方已确定存储数值和行信息；返回规范 bytes，不转换 dtype、不生成 ID |
| csv_v3.decode_csv(bytes,metadata) | 核对实际 header/行顺序/数值类型/精度/统计及 SHA；返回 CsvTable(X,y,row_info) 的内存值 |
| csv_v3.number_text / parse_number / missing_statistics | 共用数值编码与统计，不各写一套 CSV 方言 |
| schema_v3.dataset_fingerprint / support_fingerprint | 规范内容摘要；输入必须由业务层真实核验 |
| verify_protocol_reference / verify_batch_declaration / verify_support | 对调用方给出的完整证据值验证一致性；不加载外部对象，不作授权 |
| require_complete_batches | 明确选择行的纯批次前置检查，不是训练受理 |

调用顺序：准备合法 matrix/targets/rows/spatial → encode_csv 得 bytes → 计算实际 CSV SHA 和 missing_statistics → 填完整元数据/父引用/声明 → dataset_fingerprint → DataModelV3.model_validate → decode_csv 复核。若提供批次/协议/支持原文，再执行对应 verify 函数。codec 会重新验证传入模型的 dump，不能用后来修改过的 Pydantic 实例绕过校验。

N03 负责从源影像/已保存标注读取真实值、生成稳定观测 ID、区域归属/源变化核验、算法与资源预算、注册上述参数类型、真实实现身份及真实支持证据。N04a 负责项目路径/链接/权限、来源/父项真实摘要、CSV 权威存储与缓存、映射确认、大小/内存预算、原子发布、账本与恢复。N02 负责不完整参数草稿/追问。它们不得各自维护不同列方言；必须复用本模块与共享夹具。完整结果模型不是不完整草稿，也不是业务受理凭证。

本单没有修改 app/API、数据库、现有导出、训练、动作服务或界面。v2 的旧身份/指纹与 Schema 由固定 N00 SHA 和兼容测试约束；旧文件只读，显式新版本通过 parents 连接。
