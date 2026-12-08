# PR 1 导出实例协议

本实现提供已保存标注的 CSV/NPZ/MAT 导出和成功 run 的完整 ENVI 导出。预处理逐像素样本表由后续 PR 接入；现有 sample_spectra 是聚合谱，本实现不将其冒充样本表。不实现导入、历史版本界面或算子面板。

## 实例、快照和发布

新产物全部位于项目产物根的 `exports/instances/<export_id>/`。export_id 是服务端 UUID；artifact_id=export_id。每个实例另分配 `snap-<uuid>` 作为 snapshot_id，标注版本 ID 和 run_id 均只作为 manifest 来源引用，不能替代不可变快照身份。

三格式及 ENVI 都必须有权威外置 meta.json；PR 1 不内嵌副本。ExportRecord.metadata_file 指向 meta.json，ENVI 的 hdr 在 manifest.files 中登记。RegionMap 独立保存在 region_map.npz，由 manifest.region_map 描述，不进入 DataModelV2，不扩充 preprocess_artifact.kind。

data_fingerprint = 契约 fingerprint({profile:"SA-EXPORT-INPUT-1", parts:[{name,sha256},…]})。parts 按逻辑部件名排序；标注包含四个快照文件与源 header/data 的字节摘要，ENVI 包含已核验源 header/data 与冻结 report 字节摘要。它不含导出时间、容器路径或 export_id。manifest.provenance.input_parts 保存可重建清单；来源 annotation_version_id 单独保存。容器字节摘要另记在 ExportRecord.file_sha256。

快照捕获与最终核对使用 SessionStore 保存锁。比较 annotation_version_id、snapshot_ref、四文件摘要及保存代次；期间变化返回 EXPORT_SNAPSHOT_CHANGED。最终核对与目录发布处于同一保存临界区。代次只存在于单后端进程，受控保存成功提交后递增；A→B→A 测试是同进程用例。它不承诺识别多后端进程或外部程序的 ABA 修改。源文件和 report 在导出前后核验摘要。

同进程多个 SessionStore 另共享发布锁，防止最终比较与发布之间发生保存。矩阵读取按横向分块进行，16 MiB 预算按 float64 和重放中间量保守折算，不因影像很宽而读取整行；单条光谱、表格行身份元数据和 MAT 公共序列化接口仍有各自的必要内存成本。

文件先写入同根临时目录，元数据、清单及快照校验通过后发布整个 UUID 目录。失败清理本次临时目录，不替换其他实例。ENVI 导出不写业务数据库，包括 preprocess_artifact；既有文件写入审计照常执行。旧 run 下载只读旧行。旧目录、旧 MAT 文件不重写、不迁移；旧 MAT 生成和重建入口返回 LEGACY_EXPORT_READONLY。

## 数值含义与身份

标注原值的 values 固定为 stage=unknown、quantity=unknown、unit=null、scale/offset=null、declaration_source=legacy_unknown，显示“数值含义未声明”。原值读取不等于声明 raw_dn。

| ENVI 链 | values.stage / quantity | unit / scale / offset |
| --- | --- | --- |
| 仅 B01，或只追加 crop/resample | reflectance / reflectance | null / 1 / 0 |
| 包含 snv、sg_smooth、sg_derivative、standardize、continuum、pca、mnf、ica | preprocessed / transformed | null / null / null |

processing.input_values 在 B01 reference/scale 分支为 raw_dn/dn，passthrough 分支为 reflectance/reflectance。B01 params.hdr 仅保留规范化 whitereference、darkreference、scale_factor、data_type；参考文件字段只保留判据布尔值，不将文件名放入指纹。已解析 white_reference/dark_reference 数组、branch、guard 保留为有效参数。B01 fit_state=not_required，拟合摘要与引用为 null。

表格行按 row、col 升序输出，row_id=`px-{row:06d}-{col:06d}`，在 source_id 内稳定；source_id 是登记的数据源 ID。region_id 经导出期 RegionMap 查询。没有用户确认映射时 sample_id/group_id 为空，grouping_basis=unknown，不据像素或区域构造样品。

## 算子身份与指纹

adapter 完整前缀为 preprocess.image_run；implementation_version 来自对应 report 记录的 version，目前支持 1，不填补缺失版本。code_version/env 是独立审计信息。

| report op / 分支 | canonical_id（前缀 spectral.） | adapter 后缀 | fit_state | 数学状态 |
| --- | --- | --- | --- | --- |
| reflectance | reflectance | reflectance | not_required | 参数内的标定依据 |
| snv | snv | snv | not_required | 无；ddof=0 |
| sg_smooth | savgol_smooth | sg_smooth | not_required | 无 |
| sg_derivative | savgol_derivative | sg_derivative | not_required | 无；delta=1，波段索引 |
| standardize / standard | standard_scale | standardize | frozen | mean、std |
| standardize / minmax | minmax_scale | standardize | frozen | min、max |
| standardize / area | area_normalize | standardize | not_required | 无；索引间隔积分 |
| standardize / vector | vector_normalize | standardize | not_required | 无；逐行 L2 |
| crop | wavelength_crop | crop | not_required | 闭区间 source/range 参数 |
| resample | wavelength_resample | resample | not_required | source/target/method 参数 |
| pca | pca | pca | frozen | mean、loadings |
| mnf | mnf | mnf | frozen | mean、loadings |
| ica | ica | ica | frozen | mean、loadings |
| continuum | continuum_removal | continuum | not_required | convex_hull/linear 参数 |

MSC/EMSC 继续返回 EXPORT_OPERATOR_NOT_REPLAYABLE。crop 不与 VIP/SPA 合并；continuum 不并入 experiments 的方法集合。

冻结状态按 `{state_schema:"SA-FIT-1",operation,arrays:{数组名:{shape,dtype,unit,values}}}` 描述，使用 float64、未知单位 unknown；逐状态调用契约 fingerprint()。fitted_states.json 的 states 列表包含 step_index、state_sha256、state。fitted_state_ref 指向该文件，状态摘要通过步骤索引和 state_sha256 定位；整个文件字节 SHA256 另记在 manifest。耗时、计数、解释方差和 MNF 噪声协方差诊断不属于重放数学状态。

完整 transform_fingerprint 调用契约 transform_fingerprint(Processing)，内部使用 fingerprint()；不复用 fit_signature 或旧轴字节哈希。参数、步骤顺序、三层算子身份与拟合状态摘要参与；路径引用、warnings 和 declaration_source 不参与。ENVI fitting.scope 固定 exploratory，不能声称训练内拟合。

## 物理编码

| 内容 | CSV | NPZ | MAT Level-5 |
| --- | --- | --- | --- |
| 数据文件 | data.csv，UTF-8 BOM | data.npz，无 object/pickle | data.mat，SciPy savemat |
| 顺序 / 键 | row_id,source_id,region_id,sample_id,group_id,row,col,y,x_1…x_B | X,y,row,col 及五个单数 ID 键；按键名解释 | 与 NPZ 同名，不沿用旧 spectra/labels |
| X | 后 B 列 | N×B，storage dtype | N×B，storage dtype |
| y | 整数文本 | int32，长度 N | int32，N×1 |
| row/col | 0 基整数文本 | int64，长度 N | int64，N×1，仍为 0 基 |
| ID | 空字段表示未知 | Unicode，长度 N | cell 字符值，N×1 |
| 未知 region_id | 空字段还原为契约 -1 | 空字符串还原为 -1 | 空字符值还原为 -1 |
| 其余未知 ID | 空字段还原为 null | 空字符串还原为 null | 空字符值还原为 null |
| 非有限数 | NaN、+Inf、-Inf | 原生浮点值 | 原生浮点值 |
| 类别 / 轴 | 权威 meta.json | 权威 meta.json | 权威 meta.json |

空字符串不会与已知 ID 混淆：契约已知 ID 非空。整数以精确整数文本输出，不经 float 中转。浮点文本保证按声明的 storage dtype 恢复原值。三格式原值默认 preserve；float32_lossy 必须显式选择。复数源三格式统一返回 EXPORT_DTYPE_UNSUPPORTED。MAT 不支持的 float16 保留模式明确拒绝并建议 NPZ。

MAT 写前估算矩阵、字符串 cell 开销与序列化拷贝，单矩阵按 32 位长度字段检查，工作内存预算固定 512 MiB。超限返回 EXPORT_TOO_LARGE 并建议 NPZ。

ENVI 逻辑轴 H×W×K，物理为小端 BSQ。默认 float64/type 5，图像字节数 H×W×K×8；显式 float32_lossy 为 float32/type 4、H×W×K×4。PCA/MNF/ICA 后不伪造波长。CSV 请求完整立方体返回 CSV_CUBE_UNAVAILABLE；本批立方体不提供 NPZ/MAT。

## RegionMap、缺失统计和下载

RegionMap 使用已有几何覆盖规则，按 document.regions 顺序重放；add 登记并赋值，erase/uncertain 清空，后者覆盖。所有 add 条目保留，包括完全擦除者。写前检查 H×W、int32、-1 或有效索引；region_index 组合键 source_id/region_id 唯一。原 label_map 和 raster_rule_version 不变。

缺失统计在输出块扫描时按实际 storage dtype 数值计算，NaN 计缺失，无穷值单独计数；不填补、不删除行。表格 embedded 逐行计数；立方体默认 summary_only，提供逐波段、有缺失像素数、单像素最大缺失数、全缺失列和 infinity_count。显式 sidecar 使用 row_missing.npz 的 uint64 row_missing_counts，长度 H×W、行优先，元数据引用完整 NPZ 字节 SHA256。立方体 JSON 不内嵌逐像素数组。

新查询为 GET /api/v1/exports/{export_id}，下载为 GET /api/v1/exports/{export_id}/files/{filename}。服务端核验项目、UUID、固定文件名、manifest 登记、解析后路径和文件摘要。客户端只请求文件名，不提供服务端路径。Agent run_export 返回 export_id/scope/format，ResultCard 按实例清单下载；历史卡片保留旧 run 下载。Rust 流式下载保留身份校验和禁止覆盖目标文件的行为。
