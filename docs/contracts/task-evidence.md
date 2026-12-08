# N07a 共用受理、幂等与证据协议

协议 `business-task/1` 独立于数据 v2/v3 与影像动作 v2。没有新的生产数值入口、HTTP 执行端点、Agent 工具或阶段字段。启动注册表和授权策略均为空；缺少任一必要适配器或授权时明确拒绝。测试业务只在 tests 中注册。

## 已有能力与补齐边界

| 范围 | 已有能力 | N07a 最小补齐 / 后续责任 |
|---|---|---|
| 任务权威记录 | preprocess.submissions.business_operation：submission/action 唯一身份、registered/running/succeeded/failed/needs_reconciliation、原子认领、终态回执 | 沿用原任务身份、状态、claim_in_transaction、begin、finish；不另建状态账本 |
| 动作与证据 | T04 operator_action/member/event、指定项目输出、DB 优先 UUID 证据投影；R1 safe_path | 保留旧影像动作；共用其路径、原子投影及进程存活检查；新增以原 operation_id 为外键的固定意图和追加事件，不复制任务状态 |
| 参数与会话 | N02 草稿、修订/来源/有效配置、会话归属；原请求重放与旧确认 | 从 configuration_values 取得有效字段，仅绑定原草稿；不消费旧确认、protocol_ref 或 ready 作为授权 |
| 真实业务 | 既有影像/实验任务各自的业务核验 | 后续阶段实现输入语义、完整模型、实际产物、发布/结果核对、授权依据接线；本单不用测试适配器替代 |

## 受控接口与可信边界

入口位于 `spectrumagent.tasks`。`TaskProtocol(paths, drafts, registry, authorizer=..., fault=...)` 复用既有受守卫保护的数据库和项目保存位置。Registry 只能显式 register(Adapter(...))，按完整 OperationIdentity 查找；未知身份拒绝，不从字符串导入 handler。

`Caller(project_id, session_id, principal, channel)` 只由经过认证的服务端路由/会话上下文构造。服务重新校验当前项目、真实会话归属、归档状态；principal/channel 参与固定意图和查询隔离。它不是接受模型声称身份的认证器：可信接线方必须验证原用户身份，不能把模型字典包装为 Caller。

`Request(draft_id, revision, execution_ref)` 是闭合且严格的传输绑定；额外 scope、摘要、已核验标记、handler、protocol_ref 等拒绝。execution_ref 是可信授权体系保存的用户执行事件或原授权引用，同时是幂等引用；必须跨请求、超时、重启保持原值，不提供随机默认值。单纯换成新 UUID 会因不存在匹配原授权而拒绝。再次有意运行相同配置，需要用户产生新的明确执行意图和授权记录，不是请求重试。

`preview(caller,draft_id,revision)` 只形成可供可信界面/授权层审阅的固定意图和服务端摘要，不创建任务或授权。`admit(caller,request)` 重新从数据库读取活动草稿，检查身份/修订并重算完整性，排除 inactive/stale 历史参数，记录每个有效值及原来源；拒绝不完整/待核验提议。字段定义版本、算子 canonical_id/adapter/implementation_version、执行路径、核验版本、可信作用域、输出根、原输入声明与适配器实际证据都参与规范 JSON SHA-256。调用方摘要不参与判定。

`authorizer(db,caller,execution_ref,intent_sha256) -> Authorization` 必须是可信启动代码安装的策略，从原用户执行记录或既有有效授权读取、核验作用域、撤销/过期、固定意图摘要及引用，返回 source/evidence。无策略拒绝。通用层再次比较返回绑定，但无法证明一个故意撒谎的可信策略正确；不得把模型返回 Authorization 或来源文字当作策略。确认必须发生在完整意图审阅之后。授权接线和适配器同时缺省关闭，不注册伪生产能力。

N02 的 `ready` 和 `data_verification=not_performed` 保持原义。执行意图另存输入声明和 `InputEvidence(reference_id,kind,content_sha256,size_bytes,verifier,evidence)`；必须与原声明同序同身份同摘要，不能漏项/重复。`stage_adapter_verified` 仅表示已经调用已注册的可信实际核验器，不会反写 N02 草稿或把摘要相等当作科学语义验证。

未来 N06 的普通界面动作和对话上下文应自动携带草稿身份、修订及原执行事件引用。用户通过自然语言和确认操作完成审阅，不需要手工输入 draft_id/revision 或完整 JSON。N02 文本绑定命令是当前机制/诊断入口，不是新阶段产品交互要求；本单不实现界面。

## 阶段适配器

`Adapter(operation, execution_path, verification_version, verify_inputs, execute, verify_result, reconcile)` 的回调都是受信任代码，不能由模型选择实现或覆盖注册。execution_path 是审计身份，不是动态导入路径。版本必须反映实现/核验规则变化，同完整身份禁止重复注册。

| 回调 | 责任 |
|---|---|
| verify_inputs(intent) → 同序 InputEvidence 列表 | 读取实际输入、检查项目与会话资源范围、内容身份、完整业务模型与科学前置条件，返回稳定、可重验的实际证据；不能返回每次变化的时间/随机标记。通用层校验声明对应、完整性与固定摘要，但不替阶段层验证真实语义 |
| execute(context) → Result | 只在已提交认领和 execution_started 后调用。context 带原 task_id、intent_sha256、固定 intent。实际读取再次校验摘要，采用受守卫/发布锁或固定字节解决 TOCTOU；输出发布不可覆盖旧产物，写原业务任务/结果身份与日志，异常保留原错误 |
| verify_result(context, Result) → 严格 True | 核对完整产物清单、实际字节摘要/大小、业务原任务、输入/参数/版本关联、显式父引用与必要业务提交记录；文件存在不是充分证据。缺文件、损坏或不一致拒绝 |
| reconcile(context) → Resolution | 只查原任务、原业务日志和产物；返回 succeeded+result、failed+原 failure，或 unknown+原因。不得执行计算或以“找不到文件”证明没开始；副作用后的未确认状态不能自动恢复成 registered |

Result 的 outputs 逐项固定 reference_id/kind/content_sha256/size_bytes/parents，summary 仅 JSON；父引用必须显式列出，适配器验证它们实际指向输入/父产物。Resolution 必须包含核对依据，成功必须有 Result，失败必须有原错误结构。未确定结果保留原任务，不能通过新任务掩盖。

N03/N07b：注册提取字段与六种实际内核适配，绑定源影像和保存标注的真实内容、批次/区域支持证据；接 N04a 共用发布入口，不能在适配器里另建 CSV 管理。N04/N07c：绑定实际指定 CSV＋v3 元数据及摘要、有效父产物、预处理完整参数/拟合状态；输出通过 N04a 发布并显式记录父引用。N05/N07d：绑定固定训练/验证/测试行清单、样品/批次协议、随机性、训练配置/实现版本/拟合范围和模型/评价产物；阶段层验证真实数据和闭集条件。本单不实现这些回调或业务字段。

## 原子性与状态映射

受理使用同一 BEGIN IMMEDIATE 事务读取草稿/授权、核验输入、调用 submissions.begin、保存 business_operation_intent 和 admitted 事件。提交前再次检查输入/授权；先持久化再允许执行。submission_ref 为项目/会话/execution_ref 的服务端摘要，action_ref=0；绑定表同时唯一约束项目/会话/执行引用。

同域同引用同固定意图返回原任务；不同草稿/修订/参数/身份/实现/输入意图明确冲突或过期，不偷偷更新原记录。同域键对应的内容 SHA 由服务计算，未复用相同引用的原授权不能视为重试。受理提交后投影/响应失败不回滚任务，按原引用找回。`query(caller,task_id)`、`by_reference(caller,execution_ref)` 只读数据库，不创建任务、不核对、不执行，也不依赖输出目录可用。

原回执重放不消费或续期授权；撤销不抹去受理事实。尚未开始的原任务 dispatch 仍重新检查授权，撤销后不能执行。草稿/输入已改变或位置不可用时，使用只读 by_reference/query 找回原回执，不靠重新提交制造新任务。

| 原状态 | 证据及后继 |
|---|---|
| registered | 已受理、尚未开始；可显式 dispatch 原任务；重新校验草稿、输入、适配器版本、授权及输出位置 |
| running、无 execution_started | 已认领；原执行者确认死亡且没有开始事件时，reconcile 用原 executor CAS 释放为 registered，追加证明事件；恢复本身不派发 |
| running、有 execution_started | 已越过调用边界。即使进程在实际调用前退出，也保守认定可能已产生副作用；原执行者仍活着时不夺取认领 |
| needs_reconciliation | 保留原错误/原任务/部分产物；dispatch 只返回状态，不再 execute；查询和显式 reconcile 检查原证据 |
| succeeded / failed | 由可信结果或原业务失败证据确认，finish 与 completed 事件同事务；终态不改写或重跑 |

认领沿用 business_operation 的跨进程 UPDATE registered→running，并在同事务追加 claimed。第二个事务在再次校验后提交 execution_started，随后才调用业务。执行前核验失败只在证明无开始事件且仍持有原认领时释放，记录原错误。执行后异常进入待核对，不能将任意异常直接当作无副作用失败。结果真实核验后先持久化 result_verified，再完成终态：二者之间中断可重新核对同一结果。完成后文件投影失败仍保留权威终态。

recover() 不调 execute，不自动 dispatch、不生成新引用。它识别死亡执行者，释放可证明尚未调用的原认领，或保守记录 needs_reconciliation 并在适配器可用时核对。无适配器不能确认成功。存活检查复用 T04；PID 复用/访问受限按仍可能存活处理，宁可等待核对。新的 stage.* 排除旧通用“一律未知”恢复，由上述开始事件处理；旧 operator.* 与其他历史恢复行为保持不变。没有旧记录重编号/自动回填或迁移数据协议。

## 权威存储与派生投影

SQLite business_operation 是状态/认领/终态回执唯一权威；business_operation_intent 只保存不可变绑定，business_operation_event 只追加事件，均外键关联同一 operation_id。表中不保存第二套 status/任务 ID。固定意图和事件禁止更新/删除。现有数据库/persist_committed 保持其职责；证据文件不是新的调度器或成功判据。

project(caller,task_id) 使用现有项目路径设置、WriteGuard、R1 safe_path、T04 原子 JSON/text，在指定项目 `actions/<operation_id>/intent.json、receipt.json、events.jsonl` 重建投影。跨进程投影由 BEGIN IMMEDIATE 串行化；失败返回 TASK_PROJECTION_UNAVAILABLE 并附原 task_id，不回退默认目录。可以修复原位置后单独重新 project，不必重新 admit/execute。数据库提交后的 project.json/对话同步沿用既有 best-effort 提示；不把它误判为业务未受理。

会话 context 只保存 business_task_refs，完整意图与事件不复制到聊天。整个项目输出迁移沿用既有目录复制；未决 registered/running/needs_reconciliation 共同阻止项目迁移、移入回收站和会话归档。终态允许迁移，旧输出保留作备份；新配置位置可以重建终态投影，不改原意图中的历史输出根。查询不强制清除未决记录。

资源问题保留资源错误；输入/修订失效明确要求重新核验；执行异常和 unknown 保留原任务，不混为缺参。后续阶段可将这些原错误以 N02 Problem 的明确类别投影到草稿；没有自动 DataError→missing 转换。

## 可执行验收接口

`tests/task_protocol_support.py` 独立注册测试字段/授权策略/适配器，真实读取 JSON，执行整数乘法并在项目内独立 SQLite 记录每次副作用，再发布实际 JSON 与完整结果日志。此业务故意不自行去重，重复调用会增加持久计数；通用原子受理/认领才保证一次调用。`tests/fixtures/task_protocol_process.py` 在独立解释器中重开 guard/数据库/注册表，使用屏障并发和 os._exit(73) 注入关键中断，不是模拟返回值。

检查命令：`python -m pytest -q tests/test_task_protocol.py --tb=short -ra --basetemp=<新的独立短目录>`。实际批次/环境/源码摘要/开发失败/限制见 N07a 验收记录。没有真实外部模型、UI、提取或训练服务验收。
