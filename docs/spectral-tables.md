# CSV 光谱表

智能助手提供“CSV 光谱表 · 导入、预处理、分类／回归建模”入口。CSV 不登记为影像、不虚构空间尺寸，不要求先做图像标注。当前支持每行一个样本、每列一个波长，首行为列名；用户明确选择光谱列、标签／连续目标值列和样品编号列。

支持 UTF-8（含 BOM）与 GB18030／GBK 编码、逗号分隔。读取预览后再次确认源文件摘要，导入保存 float64 光谱、字符串目标值与样品编号、以 nm 表示的真实波长。光谱列可由数值波长列名识别，支持 nm／μm；非波长列名须填写逐列对应的 nm 波长列表。拒绝重复列名、列宽不符、缺失光谱、非数值、NaN／无穷值以及不递增波长，不猜测波长或静默删样本。上限为 256 MB、一千万单元格。

导入时明确声明原始 DN、反射率或已完成预处理。无标签数据可以独立预处理或使用已有表模型预测；有标签／目标值则可以直接建模。已预处理输入默认不再做变换，再次处理需明确确认。CSV 原文件保持只读，项目保存独立 NPZ 副本，后续计算不依赖原 CSV 仍然存在。

独立预处理提供 SNV、L2、SG 平滑／导数，生成新表并保留父表与步骤历史。SG 验证窗口、等间距波长及导数步长。MSC、中心化、标准化和 PCA 在建模时配置，只在训练部分拟合；预测复用冻结参数。底层变换复用现有 `SpectralPipeline`，分类估计器复用现有分类实现。

建模明确选择分类／回归：PLS-DA／PLS 回归、SVM／SVR、随机森林。一次固定留出评价，不自动寻优、不冒称独立外部验证。提供样品编号时按编号分组，重复测量保持在同一侧；未提供时须确认每行是独立样品。分类按类别分层进行逐行划分；分组划分若缺少训练类别则拒绝并要求调整。训练、测试索引与样品编号、参数、训练内拟合的模型、评价和逐样本预测均保存。预测验证波长轴、输入阶段、已执行预处理历史和模型文件摘要。

项目目录：

- `spectra/<table_id>/data.npz`：`X`、`y`、`sample_ids`、`wavelengths_nm`。
- `spectra/<table_id>/metadata.json`：来源摘要、列映射、数值阶段、父表及处理历史。
- `spectra/runs/<run_id>/model.joblib`：本项目生成的模型及冻结预处理（仅建模记录）。
- `spectra/runs/<run_id>/result.json`：参数、留出划分、指标、输入及模型摘要。
- `spectra/runs/<run_id>/predictions.csv`：逐样本预测，`sample_index` 从 1 开始表示导入后样本顺序。

SQLite 的 `spectral_table`、`spectral_table_run` 同时关联项目和创建操作的会话；项目清单和会话上下文包含相应持久化记录，同项目其他会话共享表和模型。列表及表／模型编号直取都按当前项目限制；删除预览包含表和建模／预测记录数量。运行中的原生请求由项目活动租约保护，不能与项目删除并行。

验证：`python -m pytest -q tests/test_spectral_tables.py --basetemp=.tmp-spectral-tables`、`node --test tests/spectral-tables.test.mjs`。Rust 固定路由用例为 `spectral_table_routes_have_a_fixed_operation_allowlist`。
