# CSV 基础监督建模（N05a / N07d 基础）

服务 `app.state.csv_modeling`，Provider `csv.modeling:1`，适配器 `dataset.csv.supervised_holdout / csv.modeling / 1`，执行路径 `csv_modeling.train`。复用 N02、CsvIntake 的原生操作/审阅/请求记录、N07a business_operation 和追加事件；模型登记复用 `spectral_table_run`，文件位于指定项目的 `spectra/runs/{原任务 UUID}`。没有第二套任务或模型管理系统。

## N06c 接口

认证前缀 `/api/v1/agent/csv-modeling`：

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | methods | 分类 PLS-DA/SVM/RF、回归 PLS/SVR/RF 与当前能力 |
| POST | inputs | 当前项目 CSV 列表、当前会话已登记 CSV 模型；列表不代替受理核验 |
| POST | prepare | 固定 table_id、名称、部分 parameters、原 client_request_id；不授权 |
| POST | current / review | 找回活动草稿/原任务、读取参数来源/待接受更新、冻结划分摘要及内容身份 |
| POST | accept-answer | 原生用户接受当前展示的 N02 更新；可明确 adopt_suggestions |
| POST | commit | 使用原 operation_ref 和 review_token 明确执行；不另加批准 |
| POST | task / reconcile | 查询或核对原任务；不训练、不换任务 |
| POST | cancel-draft | 沿用原生修订/token 检查；未决任务不能靠取消清除 |
| POST | result | 以 session_id、run_id 读取经实际核验的模型记录、指标、日志、划分及前5行字符串预览 |
| GET | sessions/{session_id}/runs/{run_id}/files/{filename} | 固定清单产物的实际核验下载 |

prepare 形状：`{session_id, client_request_id, table_id, name, parameters, new_modeling_intent?}`。parameters 可部分提供：task(classification/regression)、model(pls/svm/rf)、split_mode(holdout/batch)、grouping(sample/source/independent)、seed；holdout 需要 test_fraction，batch 需要 train_batches/test_batches；independent 需要明确 independent_rows_confirmed；PLS 需要 n_components、SVM/SVR 需要 C、RF 需要 n_estimators。未提供与显式 null 不合并：前者缺项，后者进入 N02 非法值核验。没有附加预处理参数。

普通自然语言使用既有会话发送，自动绑定草稿身份与修订，形成 `draft.propose`，不是授权。`frozen_split` 由可信服务产生，不向模型开放修改，也不把完整行清单外发给模型。N06c 在现有侧栏、主输入框和共用审阅区接入建模阶段，自动携带传输绑定、原请求键和 review token；用户不手输 ID/JSON。复用 `csv-modeling-api.ts` 和 Rust 固定传输 `csv_modeling / csv_model_download`。

侧栏模型名称及可选任务/划分/分组从 methods 取得，数据集和当前会话模型从既有服务读取。点击选项只填入可编辑提示词；缺参由 N02 追问，用户在共用审阅区接受展示的更新。逐行独立声明不默认勾选，接受相关建议前须本人明确声明。训练前展示实际 frozen_split 两侧观测数量、分组/独立性说明及规范摘要；组比例不等于观测比例。输入、模型或划分选项改变时原绑定停用，未执行草稿明确取消后重新绑定；仅编辑主输入文字可发送局部更新，清除文字后须重新核验才能恢复执行。执行始终是原生“明确训练”动作，不把 ready 或 AI 建议当授权。

成功回执后 result 读取经核验的真实评价、训练内部拟合记录、只读划分和前5条字符串结果；六个固定文件沿用安全下载。保留原任务查询/核对与 result_error，没有重训按钮或新预测入口。current 只恢复活动记录，inputs 只列出当前会话获准读取的 CSV 模型；不更改 session_id 获取其他会话模型，也不宣称完整任务历史。

同作用域相同初始意图复用原操作，随机换键不会自动产生另一训练；同键不同意图冲突。参数/输入/修订变化须重新审阅。只有明确发起另一个独立建模意图才使用 new_modeling_intent；它不能绕过未决草稿或任务。查询、刷新、启动恢复不隐式训练。原任务注册但有“尚未开始”证据时，用户可明确 commit 继续原任务。

## 输入和冻结划分

CsvStore.read(cache=False) 核验实际 CSV、metadata、evidence、snapshot_id、data_fingerprint 和完整父图。原始文件、缓存和 NPZ 都不作为模型身份。执行期间沿用 Windows readonly_pin 锁定直接 CSV 权威文件，训练前后重验内容及父链；不宣称给整个来源图提供分布式快照或防特权 ABA。

目标类型须与明确任务一致；无目标、任一缺目标行及特征 NaN/Inf 均拒绝，不删行、不填补、不提供排除能力。缺目标错误列出总数和前50个 row_id。整数不能精确转换为 float64 时拒绝；RF 内部还要求整数能精确转换为 sklearn 树使用的 float32，溢出亦拒绝。原 CSV 不改写。浮点 RF 内部转换按原 sklearn 行为，并记录内部 dtype。

当前及真实上游父文档必须有已知、无拟合的处理历史。exploratory、unknown、train/train_fold 或冻结拟合步骤在本基础版本都拒绝；不接受确认消除泄漏，不遗忘祖先拟合历史。历史 legacy 父载体没有可验证拟合范围，暂不用于此独立评价。相同行身份的上游已确认 sample_id 不得在子声明中丢失或改变后绕过重复实物检查。兼容拟合型处理与指定划分的接线留给后续实施。

受理前将实际 train/test row_id 清单、完整配置/摘要、输入身份、规则、分组范围、种子和空排除记录冻结到 N02 的 deterministic 参数；审阅摘要展示实际两侧数量与摘要，commit 再绑定原修订。执行仅消费清单，不调用划分 RNG。

- 普通逐行留出只用于无已知影像/空间依赖、无已知重复实物且用户明确声明观测独立的适用表格；分类使用原类别代码字符串分层，回归普通随机留出。
- 按 sample 分组要求完整确认映射；source 要求完整来源，并与全部已知 sample_id 求连通闭包，用 GroupShuffleSplit 按组比例留出。组比例不等同最终行比例；不重抽种子“修复”类别容量。按来源保守划分不证明不同来源实物独立。
- 跨批次要求每行 batch_id 完整，显式两侧批次不重复、不相交且覆盖所有行。实际已知实物（以及 source 模式保守来源）跨两侧时拒绝，不自动删观测。
- 冻结清单必须无重复、无交集、无遗漏，至少3条训练/2条测试观测；分类训练至少两类，测试类必须属于训练类。PLS 潜变量不能超过训练样本/特征/中心化秩限制。类别不满足闭集范围时拒绝，不作开放世界处理。

## 训练与证据

分类构造、拟合和响应复用 experiments.classifiers；回归复用既有 sklearn PLSRegression、SVR、RandomForestRegressor 及既有指标算法。没有复制旧 NPZ train 流程。LabelEncoder 仅在训练行拟合，整数类别不经浮点中转；PLS 内部训练侧缩放/中心化、SVM/SVR 的实际 gamma、模型参数、库版本、实现摘要均记录。没有额外可配置预处理。

固定文件：model.joblib（只保存/下载，不加载不可信模型）、split.json、evaluation.json、predictions.csv、training.json、result.json。预测结果是本模型协议的业务产物，不是新的 SA-CSV-3 数据集；不改全项目旧 predictions.csv 兼容方案。逐行保留 row/source/region/sample/batch/group 身份，未知 sample 为空。分类代码、分数列与训练编码对应；PLS 响应/SVM margin 不称概率，RF 分数沿用原定义及未校准说明。训练/测试指标分开。

训练完成后，先在原任务追加不可变产物摘要凭据，再在指定项目位置暂存/原子发布，核验实际全部字节后登记同一 task_id 的模型。文件与读取/下载复用 WriteGuard、safe_path 和原安全下载通道；没有默认路径回退。读取/下载期间锁定原产物文件、与原追加凭据和登记逐一比对；文件存在本身不是成功依据。

开始执行后的异常保留原错误及 needs_reconciliation。无完整原凭据/原产物时继续待核对，不重训；发布后登记或终态前中断可核验原全部文件后登记/完成原任务。数据库终态与派生证据投影分开；原回执可查询。若成功回执之后结果文件不可用，task 返回原回执和 result_error，不伪造可读模型；result/download 仍严格报错。

继承 CSV 有界整表读取。基础训练预算：最多1万训练行，SVM最多3000行，RF训练行×树数最多200万；分类最多256类、行×类分数最多200万、RF训练行×树数×类最多400万。划分4MiB、模型64MiB、其他单个结果32MiB。限制不是整个进程的严格峰值内存保证，不宣称流式训练。

N05a 未运行训练、自动测试、Rust/类型/构建或 UI 验收，历史记录见 [N05a](../acceptance/n05a-n07d-20261209.md)。N06c 的源码接线、实际 Git 检查和待人工检查项见 [N06c](../acceptance/n06c-20261209.md)；源码交付不构成功能验收。
