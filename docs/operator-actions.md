# T04 动作协议实施说明

## 设计核对

现有 `preprocess.submissions` 在业务事务内登记 `(submission_ref, action_ref)`，保存完整参数摘要和会话归属；`business_submission` 关联会话轮次。`RunEngine` 在登记 run 后原子认领执行，完成时同事务更新 run/业务回执。`recover_interrupted` 将遗留登记/执行标为 needs_reconciliation，`check_operation` 核对已登记报告和产物，不能把文件存在直接提升为成功。现有任务派发和实验任务有各自协议，不能把实验 task_id 伪装成影像任务。`RecipeDrafts` 已有草稿修订、原子保存、固定输入确认；配方版本和标注版本均可能原 ID 覆盖内容，不能用 ID 代替快照证据。

v2 原先缺少可信卡片持久化、项目/会话/固定幂等键命名空间、动作与真实成员/业务任务的映射、动作证据 outbox，以及加入方案和回执原子提交。T04 扩展现有 SQLite 账本：动作计算任务直接使用父 `business_operation.operation_id`，成员使用同 submission 的确定性 `0.member:<ordinal>`，调用原 RunEngine。父任务 kind 为 `operator.execute_once` / `operator.compare_plans`，与 `business_submission` 通过 action UUID 对应。加入方案只在同事务修改原 recipe_draft 和修订，业务 kind 为 `operator.add_to_plan`，无计算 task_id。

## 首批适配范围

三个动作首先适配 `preprocess.image_run`：加入现有配方草稿；在显式已保存标注上运行固定方案；对同一组输入运行独立方案成员并保存各 run/指标。baseline 方案始终零用户步骤，仍经原 run 的 B01。纯预处理比较 split_id 必须 null，seed 仅作为声明保留，不声称训练评价。

表格、实验、分类和严格回归当前没有与这份影像草稿/输入确认/成员账本相连的动作适配，明确拒绝；已有独立执行入口不等于已实现动作适配。训练比较没有接入实际冻结 split，全部拒绝，不能用 seed 冒充 split。表格不施加 B01，也不借本单新增表格草稿或训练功能。目录中仍有运行时条件未解决的步骤/组合拒绝签发或受理，不把 pending 当作通过。

| 路径 | 加入方案 | 执行一次 / 比较方案 | 未开放原因 |
|---|---|---|---|
| preprocess.image_run | 12 种非 B01 步骤，完整参数、插入位置和修订合法 | 条件通过时开放 SNV、SG 两种、crop、resample、PCA、显式参考 MSC/EMSC；零用户步骤基线 | 不是无条件开放全部组合；见下文数值条件 |
| preprocess.matrix | 未开放 | 未开放 | 只有纯内存算子，无该动作的持久输入/方案和结果适配 |
| modeling.regression / modeling.classification | 未开放 | 未开放 | 没有连接现有训练方案、确认、真实冻结 split 和任务的动作适配 |
| experiments.pipeline | 未开放 | 未开放 | 实验任务/修订/输入协议与影像动作不同，未以目录 enabled 冒充适配 |
| spectral_tables.preprocess / spectral_tables.modeling | 未开放 | 未开放 | 没有连接现有表格状态、方案修订和任务账本；不补造表格基线任务 |

目录参数模型决定合法参数，使用共同身份源解析三层身份，并检查当前注册实现仍与目录相符；不维护第二套 canonical_id 映射。旧报告、冻结状态、指纹和数学实现均不改变。`fit_state` 只接受实际无需拟合或 unfitted 草稿；当前没有外部 frozen/ref 状态授权适配。

B01 及输入统计由服务端以现有有界读取逻辑核验；没有在受理前拟合任何用户步骤、创建 run 或保存处理结果。SNV 仅在第一用户步骤且实际 B01 输入有限时，用真实逐谱 ddof=0 标准差核验零方差与 zero_std 策略，明确记录 resolved_by_server；目录仍可保留 advisory null，不直接把它当 true。standardize/continuum 的运行时条件及 MNF/ICA 的可拟合性尚未在受理层解决，因此不能执行这些动作，但可加入方案。中间矩阵没有计算时，不冒用原始有限行数作为变换后的测量事实；因此例如 SNV→PCA、SG→SNV 仍明确拒绝。crop/resample 的列数/轴变化按参数重评；PCA 的首次拟合容量由真实有限谱数判断。实际执行继续由原数值内核检查，失败留在原 run/成员回执中。

## 提交、派发及恢复边界

服务端签发 UUID card_id、固定幂等键和有效期，持久化原动作定义及从实际来源读取的输入内容证据。输入 snapshot_id 是本次内容寻址的固定身份，不是标注版本 ID，也不新增历史快照存储；内容无法再读取或变化即失效，不取最新。方案绑定草稿修订和内容摘要；已保存配方另按完整有效参数验证，执行使用受理时固定的独立执行配方，避免原 ID 覆盖。

受理顺序：恢复可信卡片和作用域→时间窗口（重放也检查）→键冲突/完整意图→重新核验所有输入、修订、身份/完整参数、目录和输出根→BEGIN IMMEDIATE 内再次核验数据库状态并登记动作、原业务父任务、固定成员/执行方案、DB 事件。加入方案的草稿变更与受理同事务。数据库先提交，再将 intent/receipt/events 投影为指定项目根 actions/<服务端UUID>/ 的证据，投影完成后才可派发。

卡片有效期固定 10 分钟，时间只取服务端 UTC epoch 毫秒。客户端不能指定 TTL、项目、权限、handler 或任务地址。客户端提交作为显式执行确认，受理事务为每个分支建立独立固定执行定义及原 `recipe_execution_confirmation`，绑定实际输入指纹；不改变用户当前草稿指针或修订。执行传入原 ConfirmationContext，并让原 assert_confirmation 再核验/消费确认，不设置伪造 BatchAdmission 来绕过它。固定执行版本及其 hash 由写入边界和数据库触发器保持只读；原配方仍可编辑，已受理任务使用其副本，旧卡片重复提交则因原配方变化拒绝。

数据库为恢复真源，文件是可重建证据投影。文件发布失败明确报 ACTION_OUTPUT_UNAVAILABLE，保留已受理回执，不回退目录、不执行数值工作。查询可修复证据和核对原任务，但不派发、不新受理、不延长卡片；过期重复提交仍拒绝。派发在原子执行认领后调用原业务入口；执行调用窗口中断且无终态证据时保留 needs_reconciliation，不把它当未执行。成功成员终态不重复调用。受理后尚未派发的确定性任务可由启动恢复派发；已认领但状态未知的任务仅核对。部分比较中断后即使其他成员尚 pending，也不会自动续算；目前没有“重新执行不确定成员”的公共接口。

事件先写数据库并按序号投影 JSONL，投影过程与其他进程通过 SQLite 写事务串行，避免旧回执覆盖新状态或事件交错。对话 context 仅保存动作/任务/证据引用；大产物仍走项目共享 preprocessed 目录。目录迁移、项目忙状态、作用域、写守卫继续参与，不改变原有确认/数值边界。

accepted、running 和 needs_reconciliation 均阻止项目位置迁移/移除及会话归档；状态不确定不能视为闲置。当前无强制清除不确定动作的公共接口，应先恢复原业务证据并核对；缺失证据无法解决时会持续阻塞这些生命周期操作，这是本阶段的明确限制。

跨进程保证只涉及 SQLite 受理唯一性、执行认领和证据投影序列；既有标注发布锁仍为单后端进程，不能声称防止外部写入/多进程 ABA。具体实测、故障点及未开放组合在验收记录补充。

## 状态与恢复

| 中断窗口 | 数据库事实 / 恢复行为 |
|---|---|
| 受理事务前或事务回滚 | 没有动作回执、计算任务或草稿变更；有效卡片可重新提交 |
| 受理已提交、文件证据未完成 | 原 accepted 回执及成员已在 DB；按 card_id 可找回；文件恢复后才可派发 |
| 受理完成、尚未认领 | accepted/registered；启动恢复可派发原 task_id |
| 认领后、调用窗口中断 | running 或 needs_reconciliation；原子认领不会重新获取，不假定未执行 |
| 原业务已成功、成员回执未发布 | 核对原 business_operation 终态、run、登记文件摘要、配方及源/标注内容证据；符合才提升同一成员，无新 run |
| 部分成员成功后中断 | 保留成功/失败及 pending 成员，父 needs_reconciliation；不重算成功，不为 pending 填造 run_id |
| 业务或明确前置检查失败 | 保存 failed 成员、错误及已存在的 operation/run 引用，其他独立成员可继续；最终父 failed |
| 成员已终态、文件回执未发布 | DB 终态不回滚；查询可重建同一 receipt.json/events.jsonl |

已有成功回执是已验证的历史执行事实，不保证之后人为删除的源/产物仍存在；run_id 像原 business_operation 一样保留真实引用，不增加新历史快照功能。未终态、缺文件或证据不匹配的任务不能仅凭文件存在提升成功。未知状态不提供自动重新执行保证，允许真实 needs_reconciliation 持续存在。

## 服务接口与类型

前缀：`/api/v1/agent/sessions/{session_id}/operator-actions`。沿用本机 Bearer 认证和会话项目绑定，不通过 LLM 工具、自然语言或 OPEN_ACCESS 授权。

| 方法 / 路径 | 请求与效果 |
|---|---|
| POST `/cards` | 封闭 CardProposal：kind、plan_id/revision、显式 cube_id＋annotation_version_id 列表，以及对应 steps/variant/variants；服务端补全参数、签发固定 key 和 InputSnapshot，返回 IssuedAction |
| GET `/cards/{card_id}` | 恢复可信卡片及原动作；保留原时间，不刷新有效期 |
| POST 前缀本身 | 封闭 v2 UiActionV2，使用返回的完整 action；先原子受理，再后台派发，返回 ActionReceipt |
| GET `/cards/{card_id}/receipt` | 响应丢失后按卡片找回已受理回执；尚无受理则 ACTION_RECEIPT_NOT_FOUND/404 |
| GET `/{receipt_id}` | 独立查询、核对和证据重建，不执行工作 |
| GET `/tasks/{task_id}` | 按真实父 business_operation.operation_id 查询同一回执，不接受其他会话或项目任务 |

发行请求不接受 card_id、idempotency_key、信任状态或过期时间。输入 InputSnapshot 的 snapshot_id 为 `snap-<内容摘要>`，绑定注册来源、文件字节摘要、显式标注四部件、确认修订、形状/轴等；可覆盖的 annotation_version_id 单独保留，只作原业务引用。没有内容证据就不签发，没有“最新”回退。参数/分支/输入顺序变化必须重新签发；同键不同意图拒绝覆盖；加入方案自身产生的 +1 修订作为原回执效果处理，此后其他修订仍使旧卡片失效。

响应模型及 TypeScript DTO 见 `actions/schema.py`、`src/components/preprocess/operator-action-types.ts`；完整类型在生成的 OpenAPI。动作校验错误不回显原参数。ACTION_RESULT_MISMATCH 表示业务已结束但内容证据不匹配，保留 needs_reconciliation；RECIPE_EXECUTION_READ_ONLY 保护动作执行副本，旧配方编辑协议保持不变。

T04 不增加提示词、动作卡片 UI、算子面板、算法、导入、训练划分或预测入口。T05/T06 可以消费这些接口，但仍须处理未支持组合、过期/失效与不确定状态。


## T05 后续接线

T05 只生成/核验/讨论固定单步意图，发送走零工具模型通道，不签卡片、不创建任务或消费确认。具体方案/修订和数值执行仍由本协议签发/受理，未扩展动作适配。详见 [模板实施说明](operator-prompt-templates.md)。
