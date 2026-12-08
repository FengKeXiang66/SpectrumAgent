# N03 / N04a 共享只读夹具

这里的 CSV 是实际 UTF-8/LF 文件，不是 Markdown 片段。manifest.json 枚举 11 组 csv / 完整 meta.json / 独立 expected.json，另有 11 份批次声明原文、6 份参与坐标支持证据和一份协议原文。

| 名称 | 冻结覆盖 |
|---|---|
| pixels | 指定像元，跨两个采集批次，uint16 原值，整数分类，source 分组 |
| centers | 区域中心像元，逗号/双引号 Unicode 类别，batch 分组 |
| stride | 原图 (0,0)、步长 2，四个角像元；批次全空且明确普通数据，无目标 |
| means | 两个全区域均值，float64，回归含缺目标，批次部分缺失 |
| medians | 两个精确区域中位数，明确样品映射及 sample 分组 |
| eroded | 3×3 全区域、radius=1、保留中心，显式 float32_lossy；未执行生产腐蚀算法 |
| nonfinite | unknown 轴；NaN/±Inf、全缺失列、-0.0、极小/相邻 float64，int64 大整数目标和缺目标 |
| uint64 | 2^53+1 与 uint64 最大值，整数直接往返，普通特征轴 |
| components | 分量轴、已声明冻结 PCA 状态、float32 精确存储值、v2/v3 父引用、协议引用；不是实际训练产物 |
| legacy-parent | int64 两端、未知批次、旧 NPZ 只读来源引用，不伪造旧快照或数据指纹 |
| class-missing | 类别代码字面值 NaN/unknown、空目标，区分元数据未知与类别身份；X 无 NaN |

synthetic-inputs.json 明确给出两个 3×3×2 小立方体和最终有效区域坐标。A 的第一特征是逐行 1…9，第二特征是 10…90；B 两特征分别加 100。两区域均覆盖全图。均值/中位数为 A=[5,50]、B=[105,150]；中心及半径 1 腐蚀均值使用 (1,1)。这些数值、行信息和支持坐标是人工固定的独立 oracle；测试不调用提取内核生成 expected，也不运行任何生成脚本。

元数据中的 synthetic_cube 和 annotation 摘要对应这些调用方给出的规范 JSON 内容，不冒充真实 ENVI 文件。extraction.implementation=null 明确是尚无生产实现的声明夹具。N03 必须用真实数据核验内核、覆盖/擦除/孔洞和异常；此处未宣称已完成算法验收。

expected.json 的 X 和数值 y 用十进制/非有限 token 字符串保存，避免 JSON Number 或 Node 的 IEEE Number 损坏大整数；测试用独立 int/float/BigInt 解读，再逐元素、逐字段比较。row_info 显式列出所有身份、坐标和目标，不只比 shape。meta.json 不是测试的“期望矩阵”。

Schema 和夹具在测试中只读。需要改动时，先评审契约和独立向量，再显式修改文件；不得由当前被测 decoder 或提取器反算并覆盖期望。N03 与 N04a 必须直接消费这份 manifest 和共用 contracts.csv_v3 接口；不得复制后形成两份方言或两套自行更新的 oracle。
