# 特征轴、变换身份与预测兼容

本文件规定可验证的身份值，不实现读取器、PCA、重采样或预测。SHA256 只是内容凭据，不是权限凭据，也不证明客户端声明真实；未来服务端必须根据实际冻结产物核验。

## 轴枚举与归一化

| axis_kind | 必有信息 | 必空信息 | 含义 |
| --- | --- | --- | --- |
| wavelength | feature_count、严格递增的正波长、明确单位 | names、units | 每列是同一顺序的物理波长 |
| component | 有序且 NFC 后不重复的 names、逐列 units | wavelengths、wavelength_unit | PCA/MNF/ICA 等分量；PC1 不代表波长 |
| feature | 有序且 NFC 后不重复的 names、逐列 units | wavelengths、wavelength_unit | 已定义的普通特征 |
| unknown | 实测 feature_count | 轴定义和 axis_sha256 | 信息不足，不能作为预测兼容证据 |

四类轴都必须显式选择 fingerprint_policy；已知轴的密封产物必须提供经验证的 axis_sha256，unknown 必须 null。单位 unknown 是明示的单位缺口，不允许服务端借相同缺口自动建立物理对应；预测前由用户或已冻结特征定义核对语义。

波长单位接受 nm、um、µm、μm；后三者以精确十进制乘 1000 归一化到 nm。保留列顺序，不排序、不去重、不插值、不用 allclose 放行。无法精确对应时必须选择明确映射或显式重采样步骤。读入顺序需要调整时，数组与所有轴定义必须同步显式变换并形成新产物。

ID/名称不做大小写转换，不删除首尾空格；协议中的 ID 应已是 NFC。未知值不能用空字符串、零或 PC 序号伪装物理含义。

## SA-CJSON-1 规范化 JSON

fingerprint(value) = SHA256(UTF8(canonical_json(value)))，输出 64 位小写十六进制，不带 BOM、空格或换行。

1. 对象键必须为字符串；键和值中的字符串均按 Unicode NFC 归一化。拒绝归一化后重复的键与不成对代理字符。键按 UTF-8 字节序递增排列。
2. 数组顺序不变。null、true、false 使用 JSON 字面量，bool 不当数字处理。
3. 字符串使用 JSON 必要转义，非 ASCII 字符直接写 UTF-8，不做 ensure_ascii 转义；斜杠不额外转义。
4. 有限数以最短可往返十进制表示为输入，再展开为无指数的普通十进制；删除小数部分尾零与多余小数点；负零归一化为 0。1 与 1.0 的 JSON 数值身份相同。
5. 禁止 NaN、Infinity、非 JSON 类型；整数绝对值超过 2^53−1 拒绝进入此跨语言协议。大整数矩阵数据以独立二进制部件摘要参与身份，不能经 JSON Number 转换。
6. Node 对数值的最短表示与 Python str(float) 如有差异，生产者必须依据共同向量拒绝该值或使用协议升级；不得各自更改编码。当前验收覆盖键序、Unicode、负零、1/1.0 与普通指数数值，不声称实现通用 RFC 8785。

例如两个键序不同的对象均得到 `{"a":1,"b":2}`；UTF-8 字节 SHA256 为 `43258cff783fe7036d8a43033f830adfc60ec037382473548ac742b888292777`。矩阵容器字节哈希不使用此文本数值编码。

## axis_sha256 的完整原文

对 Axis 先验证，再构造且只构造以下对象，使用 SA-CJSON-1 计算摘要；axis_sha256 自身不参与：

```json
{
  "profile": "SA-AXIS-1",
  "axis_kind": "wavelength",
  "feature_count": 2,
  "wavelengths_nm": ["1000", "1010"],
  "names": null,
  "units": null,
  "fingerprint_policy": "definition_only",
  "implementation": null
}
```

wavelengths_nm 使用归一化后的十进制字符串，避免单位换算引入二进制小数误差；不保留 nm/μm 的原始拼写。component/feature 的 wavelengths_nm 为 null，names/units 保持有序列表。feature_count 始终参与。数据文件名、来源表、行数、当前样品、生成时间、显示标题与容器都不参与。

fingerprint_policy 的两个候选均有完整定义，调用方必须显式选择，模型不默认替用户拍板：

| 策略 | implementation 字段 | 后果 |
| --- | --- | --- |
| definition_only | 必须 null | 同一轴定义跨实现版本可保持相同摘要；必须同时比较变换指纹，不能单看轴 |
| implementation_bound | 必须为 canonical_id/adapter/implementation_version | 实现升级即改变轴摘要，保守但会拒绝轴定义实际未变的合法输入 |

推荐 definition_only 描述列语义，把实现版本固定放入 transform_fingerprint。这样实现升级不会污染纯轴语义，同时不会因遗漏变换版本而静默兼容。此处保留两个选项，没有设置默认策略；两种 policy 的摘要也不相同。

## transform_fingerprint 的组成

SHA256 的原文是：

```text
{
  profile: "SA-TRANSFORM-1",
  path: Processing.path,
  input_values: {stage, quantity, unit, scale, offset},
  b01: null 或实际 B01 步骤,
  steps: 按执行顺序排列的完整步骤
}
```

每个步骤包含 operation 三层身份、全部有效 params、fit_state、fitted_state_sha256；B01 额外包含实际 branch。fitted_state_ref 是可移动的位置，不参与摘要。输入的 warnings/declaration_source 不影响数学变换，不参与摘要。拟合参考谱、均值/标准差、载荷、波段索引、填补器状态等必须包含在冻结状态摘要内；状态文件应携带自己的结构版本、数组形状、类型、单位与内容摘要。无法证明冻结状态相同就不宣称相同特征空间。

known 链只允许 not_required 或 frozen 步骤。unfitted 只用于草稿，unknown 用于证据缺失；两者不能密封为 known 运行链。空的已知处理链也有明确指纹；unknown 链的指纹必须 null，两个 null 绝不代表兼容。

训练成员指纹保存在 fitting 中；来源表 ID、当前数据指纹和样品行数不参与变换身份。由训练产物确认的实际冻结状态摘要参与，因此两个不同训练集偶然使用同样参数名但生成不同载荷时会被区分。

## 预测兼容判定表

| 输入/模型 | 必须检查 | 允许 | 拒绝 |
| --- | --- | --- | --- |
| 波长光谱表 | axis_kind、归一化后列数/顺序/波长、policy、输入尺度约定对应的变换指纹 | 新样品、新来源表；等价 nm/μm 表示 | 自动重排、近似波长放行、未知尺度冒充反射率 |
| 普通特征表 | feature、有序特征定义与单位、确认过的映射、变换指纹 | 不同文件/行数，语义相同的输入 | 仅按列数相同、未确认的同名列判兼容 |
| PCA 得分表 | component、分量顺序、生成它的冻结均值/载荷/上游链与实现版本 | 新样品通过同一冻结 PCA 得到的得分 | 相同 PC1/PC2 名称但不同拟合状态 |
| 带预处理模型 | 模型要求的入口轴与入口变换指纹；保存的内部预处理状态完整 | 以新原始样品进入同一冻结管线 | 将已预处理输入再做一遍；在预测输入重新 fit |

PredictionCompatibility 是服务端对“声明是否相容”的纯验证模型，不读取模型文件。它只比较轴与变换，不包含 source table/data_fingerprint 比较。实际服务仍需独立检查作用域、输入文件哈希与模型完整性；这些检查不能变成“新来源必须等于训练来源”。

## MAT 逻辑维度与验收夹具选项

MAT v7/v7.3 读取器先按各自文件编码恢复逻辑维度，然后导入映射决定 sample_axis 和 feature_axis，再形成 N×B。不能对所有 h5py 返回值一律 `.T`；方阵、无轴信息或长度同时匹配时要求显式轴声明。字符、cell、struct 与引用不能套用数值数组转置规则。该流程只写在契约中，本单不增加 reader 或依赖。

| 夹具方案 | 优点 | 风险与覆盖边界 |
| --- | --- | --- |
| 提交 MATLAB 实际保存的 v7、v7.3 小型二进制夹具 | CI 只读，无 MATLAB 依赖；可以证明实际编码与维度行为 | 需要可追溯生成脚本、MATLAB 版本、授权来源、SHA256、预期逻辑值；后续更改需重新生成 |
| CI/开发机用 Octave 生成并标注差异 | 容易复现数值 v7 夹具，减少人工二进制更新 | 不能把 Octave HDF5 称为 MATLAB v7.3；字符串/cell/struct 和元数据布局存在差异，无法独立完成 v7.3 验收 |

推荐真实二进制作为兼容基准，Octave 作为 v7 数值补充。两个方案保留供产品选择，本单不提交二进制或生成器。必测向量是非方阵、方阵、行/列向量、中文标签、分量轴与普通 HDF5 冒充 MAT 的拒绝案例。预期结果必须写逐元素逻辑值，不能只比 shape。

[MathWorks MAT 版本说明](https://www.mathworks.com/help/matlab/import_export/mat-file-versions.html)确认 v7.3 基于 HDF5。[GNU Octave 官方说明](https://docs.octave.org/latest/Simple-File-I_002fO.html)明确当前不能保存 MATLAB v7.3，不能用生成普通 HDF5 代替这一验收证据。
