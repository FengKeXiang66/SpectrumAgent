# 一等算子动作契约

此文件定义 v2 动作值契约；T00 仅提交纯模型。T04 的服务实现、HTTP 接口、真实适配范围及恢复边界见 [动作协议实施说明](../operator-actions.md)。现有 ui-actions.ts 与 scope.py 保持原样，没有开放模型工具代替显式动作提交。实现必须使用共用业务服务、作用域检查、写守卫与任务记录，不用自然语言捕获伪造授权，也不拿 OPEN_ACCESS 作为绕过理由。

## 客户端公共字段

所有字段必填；可空字段也必须显式传 null。对象均 strict、extra=forbid。

| 字段 | 类型 | 含义/必填规则 |
| --- | --- | --- |
| kind | 三种封闭动作枚举之一 | 不能以任意字符串指定操作 |
| card_id | ID | 服务端签发的当前卡片引用 |
| idempotency_key | 8–128 字符的 ASCII 键 | 服务端签发，卡片上固定；重复点击重用，不逐次随机生成 |
| plan_id | ID | 目标方案；加入动作也绑定已有草稿 |
| plan_revision | 非负安全整数 | 用户实际查看的修订号，不接受字符串或 bool |
| inputs | 非空 InputSnapshot[] | 完整固定输入列表，顺序也被签名，不悄悄补“最新” |
| inputs[].resource_id | ID | 数据资源引用，每个请求内不重复 |
| inputs[].snapshot_id | ID | 所选不可变快照 |
| inputs[].data_fingerprint | SHA256 | 该快照的真实内容摘要，服务端核验 |

客户端不得指定 tool、tool_name、handler，也不得提供可信服务端状态、权限或任意调用地址。步骤只携带 canonical_id、adapter、implementation_version 和参数；服务端根据封闭能力目录解析实现，校验参数 schema 与当前数据能力，不把这些字符串当 Python 导入路径。

## 三个动作

| 动作 kind | 特有字段（全部必填） | 结果/幂等效果 |
| --- | --- | --- |
| operator_add_to_plan | steps:非空 TransformStep[]；insert_at:非负整数，范围由当前方案校验 | 仅更新草稿，成功后修订增加；不创建计算任务；相同键返回原修订回执 |
| operator_execute_once | variant:PlanVariant | 对固定输入执行这一份方案，生成新结果；相同键返回原任务回执 |
| operator_compare_plans | variants:至少两份且 variant_id 不重复；split_id:ID或null；seed:非负安全整数 | 所有分支用同一 inputs；涉及训练评价时 split_id 必须存在并实际使用；不将前一分支结果串到后一分支 |

PlanVariant 字段全部必填：variant_id:ID；baseline:严格 bool；recipe_version_id:ID或null；steps:TransformStep[]。baseline=true 只允许 steps=[] 且 recipe_version_id=null，表示不添加用户处理步骤；baseline=false 必须至少有一个步骤。执行一次和比较方案共用这一规则；加入方案仍要求非空步骤，不能用空步骤追加基线。有已保存配方时，steps 必须与服务端版本完全一致；未保存草稿以卡片核验的完整定义为依据，不能在执行时暗选其他版本。每个步骤的 operation、params、fit_state、fitted_state_sha256、fitted_state_ref 定义见 data-model-v2.md；拟合前草稿可使用 unfitted，不伪造冻结参数。

“原始 vs SNV”比较使用同一 inputs 的两个分支：原始分支 baseline=true、steps=[]、recipe_version_id=null；SNV 分支 baseline=false，steps 中显式提供 SNV。baseline 及完整分支定义均进入意图摘要，变更后必须重新签发卡片。baseline 不跳过影像运行的 B01 前置条件；表格基线不执行 B01。“原始”表示卡片绑定输入不添加用户处理，并不把已预处理输入的阶段改写为 raw_dn。

三种动作都不自动继续后续训练、预测或其他算子。比较动作必须由服务端创建固定分支及成员清单；seed 不能代替真实保存的 split。纯预处理比较的 split_id 可为 null。

## 服务端卡片和纯校验对象

ActionCard 必填字段：kind=operator_action_card、project_id、session_id、card_id、idempotency_key、intent_sha256、issued_at_ms、expires_at_ms。时间使用非负且不超过 2^53−1 的 UTC epoch 毫秒，expires_at_ms 必须大于 issued_at_ms。身份和键来自服务器，不能信任客户端回传的卡片内容。

intent_sha256 是动作 model_dump 排除 idempotency_key 后的 SA-CJSON-1 摘要，包括 kind、card_id、方案 ID/修订、完整 inputs、算子身份、参数、分支和比较约定。提示词不参与这个摘要，也不承担授权职责。提示词编辑与参数冲突时应生成重新核验的草稿和卡片，不能默选其中一份。

SubmissionCheck 是仅供服务端和契约测试使用的值对象，不是公开客户端请求。字段全部必填：kind=operator_submission_check、action:三种动作之一、card:可信 ActionCard、server_project_id、server_session_id、current_intent_sha256、now_ms、prior:PriorReceipt或null。current_intent_sha256 由服务端根据当前资源、参数、方案修订重新核验；不能复制客户端字段充当检查。

PriorReceipt 全部必填：idempotency_key、intent_sha256、receipt_id、task_id（加入方案时 null）。该记录必须在同一项目/会话命名空间内由服务端读取。SubmissionCheck.disposition 为 new 或 replay，只是一个纯判断，不实际占用幂等键，不构成并发去重实现。

## 校验与提交顺序

1. 解析封闭动作结构，拒绝多余字段和任意工具/handler；不将验证错误回显为执行参数。
2. 从受信任会话确定项目；检查资源归属、会话作用域及当前操作是否开放。所有成员先检查，再允许任何一项写入。
3. 从服务端恢复卡片，核对 card_id、固定 idempotency_key、project_id 和 session_id。
4. 核对时间窗口 `issued_at_ms <= now_ms < expires_at_ms`；边界相等即过期。过期动作包括重复提交都拒绝新受理，旧结果可以通过已有回执查询读取。
5. 重验输入快照/内容、方案修订、步骤/参数及成员范围；重算 intent 并与卡片、当前状态比较。任何变化都视为过期定义，不自动切“最新”重跑。
6. 校验算子适用形态、阶段、轴、缺失值能力、拟合规则、B01、输出根可用性和现有业务确认要求。加入方案另外核验 insert_at；训练比较核验冻结 split。
7. 在 `(project_id, session_id, idempotency_key)` 上原子登记 intent 与回执：不存在则登记一次；相同 intent 返回原回执/执行中状态；不同 intent 拒绝。必须先持久化去重记录再提交任务；不能“先运行后记键”。
8. 调用已有业务服务，按固定输入执行，保存真实 task/run/结果引用。进程中断后从同一回执恢复查询，不把重试变成新任务。

同一张卡片的两个并发点击即使都通过前置纯校验，也只能由步骤 7 产生一次业务提交。原子存储、跨进程恢复和受理状态转换由 T04 共用服务实施；纯 SubmissionCheck 不承担这些保证。

## 错误码

| 错误码 | 条件 | 后续行为 |
| --- | --- | --- |
| ACTION_INVALID | 字段缺失、类型错误、额外字段、重复输入/分支 | 修正表单；无写入 |
| ACTION_SCOPE_MISMATCH | 项目/会话/成员不属于当前范围 | 回到正确项目；不泄露其他项目资源细节 |
| ACTION_CARD_MISMATCH | 卡片引用或固定键不一致 | 获取新卡片 |
| ACTION_EXPIRED | 当前时间不在有效窗口 | 拒绝受理；可只读查询旧回执 |
| ACTION_STALE | 当前快照、修订、参数或签名变化 | 展示差异并生成新卡片 |
| ACTION_IDEMPOTENCY_CONFLICT | 同键对应不同 intent | 拒绝，不覆盖原记录 |
| ACTION_REQUIREMENT_UNMET | 算子前置条件、插入位置或 split 不满足 | 说明具体缺项，不替用户换算子 |
| ACTION_OUTPUT_UNAVAILABLE | 已配置项目输出位置不可写/不可用 | 保留配置并报错，不静默切回本机目录 |
| ACTION_EXECUTION_FAILED | 受理后业务失败 | 保留原回执和失败成员；不自动重复成功项 |

前六类的结构与卡片一致性由模型验证覆盖；实际认证、资源哈希、算子语义和原子去重由共用业务层执行，不能把 Pydantic 验证通过称为任务成功。

## 执行证据与保存位置

在用户指定项目根中使用服务端生成且校验过的 UUID 建目录：`actions/<action_uuid>/intent.json`、`receipt.json`、`events.jsonl`。intent 保存动作、服务端作用域、卡片、输入指纹、方案修订、算子身份和实际参数；receipt 保存幂等键、状态、任务/run/新产物引用；events 保存真实阶段、错误与中断恢复信息。idempotency_key 和客户端任意 ID 不直接拼接 Windows 路径。

实际大产物继续使用项目共用目录；`conversations/<session_id>/context.json` 仅保存动作与产物引用、对话内容，不复制大型数据。加入方案保存草稿变更证据，执行保存真实任务证据，比较保存同源分支、固定划分与每项结果。T04 实施上述目录及事务账本；尚无真实冻结 split 适配的训练比较仍明确拒绝。
