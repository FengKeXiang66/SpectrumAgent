# 导出期区域归属契约

region_map 是只在导出期派生的来源描述，不是新的标注真值。现有 label_map、raster_rule_version=1、冲突规则和已保存文件全部保持原状；本单不实现重放器。

## 输入与输出

输入为一个 source_id、已冻结 annotation 文档/快照摘要、H×W，以及按 document["regions"] 原顺序排列的区域。每条区域显式提供 op、region_id 与已验证几何。历史文档省略 op 时，现有 v1 读取器有默认 add 的兼容行为；不得把未知操作直接当 add。契约测试只使用已显式声明 op 的向量。

输出为 H×W 整数 region_map 与 region_index。未知值固定为 -1；非负值是 region_index 的索引。region_index 按 add 首次出现的文档顺序登记，条目为 `(source_id, region_id)`。erase/uncertain 不创建归属条目。该索引只在本次派生结果内有效，不能当作 sample_id 或跨导出的稳定 ID。

RegionMap 是输出结构模型，与 RegionMapPolicy 的重放规则声明分开；所有字段必填，strict、extra=forbid。

| 字段 | 类型 | 含义与校验 | 示例 |
| --- | --- | --- | --- |
| kind | 常量 region_map | 输出描述类型 | region_map |
| array_ref | RelPath | 项目内单个 H×W 整数数组的引用；只校验路径结构，不加载数组 | exports/region_map.npy |
| region_index | RegionIndexEntry[] | 列表位置即数组中的非负索引；组合键不重复；允许 [] 表示没有归属条目 | 下列字段 |
| region_index[].source_id | ID | 与 region_id 共同确定区域；禁止跨源误合并 | image-A |
| region_index[].region_id | ID | 同源冻结文档内的区域编号；跨源可以重复 | r-0001 |

数组未知值仍固定为 -1；region_index=[] 时所有像素只能为 -1。实际数组形状、整数类型、索引范围、文档顺序与快照归属由未来生产者核验，结构模型不读取文件或实现重放。模型既不携带 sample_id，也不修改 label_map 或 raster_rule_version。

## 重放规则

1. 初始化每个像素为 -1。
2. 严格按 document["regions"] 顺序处理，不能按类别、时间字符串或 region_id 排序。
3. 仅 op=="add" 对覆盖像素写入该区域的 region_index；同类别区域也必须区分。
4. op=="erase" 与 op=="uncertain" 均清空覆盖像素，写 -1。
5. 重叠时后者覆盖；被擦除后再 add 可以重新获得归属。
6. 区域移除或几何修改后，必须从当前已冻结文档重新派生，不能拿旧图局部补丁当作结果。
7. 源文档无法解释某些已标像素时，它们的区域归属保持 -1，记录来源缺口；不由连通域或类别反推虚构区域。

几何覆盖沿用已有规则：polygon 使用像素中心、even-odd 与精确边界包含；pixel_set 使用逐行 RLE。重放器只能复用其覆盖定义，不能修改 rasterize 的 label_map 生成逻辑或把 region_map 回写为 label_map。实际导出的像素范围仍由所选标注快照和导出范围决定；region_map 不扩大已确认范围。

## 可手算的顺序向量

源 A，图形 1×3。以下覆盖坐标已经解析，不测试几何引擎。

| 步骤 | op | region_id | 覆盖列 | 结果 |
| --- | --- | --- | --- | --- |
| 1 | add | r-0001 | 0,1 | [0,0,-1] |
| 2 | add | r-0002 | 1,2 | [0,1,1] |
| 3 | erase | r-0003 | 1 | [0,-1,1] |
| 4 | uncertain | r-0004 | 2 | [0,-1,-1] |
| 5 | add | r-0005 | 1 | [0,2,-1] |

region_index=[(A,r-0001),(A,r-0002),(A,r-0005)]。交换步骤 3 和 5 后结果不同。源 B 的 r-0001 与源 A 的 r-0001 是不同键；同源重复 region_id 的文档拒绝派生，不能悄悄合并。

## region→sample 的载体方案

下列是可选产品方案，不改变现有 draft，不在本单选择或实现存储载体。无论采用何种界面，都必须将映射绑定 source_id、文档快照与 region_id，并由用户确认真实样品含义。

| 方案 | 实现成本 | 误用风险 | 与现有 draft 耦合 |
| --- | --- | --- | --- |
| 标注工作台逐区域勾选 | 高：区域选择、批量归并与修改后的映射检查 | 低至中：能看图，但容易把一笔区域误当一个实物 | 高；应外置映射，不能把 sample_id 强塞进现有 Region |
| 表格面板批量映射 | 中：区域摘要、筛选、批量赋值和校验 | 中：离开画布容易误认；需显示来源、预览与区域数量 | 低；引用冻结文档即可 |
| 外部 CSV 映射 | 低至中：字段映射、预览、完整性与快照校验 | 较高：跨源同名 region、过期映射或 Excel 自动转换 | 最低；不改 draft，导入确认后才有样品语义 |

推荐表格批量映射作为首个交互载体，外部 CSV 作为同一映射契约的批量入口；工作台作为后续可视化入口。该建议不等于本单已经确定产品载体。任何缺失映射都保留 sample_id=null；不通过区域、超像素、同类别或坐标自动补齐。
