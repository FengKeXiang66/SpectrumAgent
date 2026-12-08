# N02 统一缺参追问与对话草稿

本机制只保存部分配置、逐字段来源、待补事项和核验状态，不是 DataModelV3、执行请求或任务账本。`configuration-draft/1` 独立于数据版本与动作版本；v2/v3 完整模型、身份及旧协议不变。

## 复用与接入

| 既有机制 | N02 处理 |
|---|---|
| experiments.conversation 的局部 merge、revision、missing_count/question、实验确认 | 保持旧入口、旧字段和确认语义；不迁移、不双写为统一草稿；该服务仍负责已有实验与回归流程 |
| Agent context.pending_clarify 与 workflow | 沿用事件名字与返回结构，统一草稿投影带 kind=configuration_draft/draft_id/revision；参数权威值来自数据库，不从旧 context 摘要恢复 |
| StateMachine.message 与 ScopedToolRegistry | 仅在可信服务已建立活动统一草稿时路由到 clarification_flow；无活动草稿则沿用原路由；统一草稿回答不推进旧 step_plan、不消费普通文字批准对应的旧确认卡 |
| SessionHistory 的请求租约、事件、重复请求重放 | 直接复用；草稿不另建对话日志；POST messages 的自然语言提议及回复走原 SSE 和 history |
| SessionService.detail | 活动统一草稿增加 configuration_draft 投影，供重启恢复；历史实验卡与 pending 保留 |
| T05 提示词模板、实验/配方/推理草稿 | 保持历史入口。未改成统一草稿，也不把旧 DraftIssue/DataError 全部归为缺参 |

生产注册表初始为空，没有测试字段或 `draft.propose` 公共执行工具。N02 不把已有实验参数伪装成新流程已接入；N03/N04/N05 应在各自业务入口注册字段并创建统一草稿。显式旧确认卡 API 仍属于原业务域，使用原授权规则；统一草稿的 ready 不提供任何批准凭据。

## 严格草稿与来源

`Draft` 保存 scope(project_id/session_id/draft_id)、revision、provider_id、field_version、operation 的完整 OperationIdentity、inputs、parameters、issues、proposal、problem、status 和 data_verification。每个 InputRef 固定 reference_id/kind/content_sha256/validity，不以目录或“最新对象”替换。数据真实核验标记固定为 not_performed；绑定摘要不是语义证明。

parameters 的键缺失表示未提供；键存在且 value=null 表示显式 null，由对应字段类型决定是否合法。每个 Parameter 单独保存 JSON 值、source、evidence 和 verification。user→accepted；trusted_metadata→verified_metadata；deterministic→derived；model_suggestion→proposed；user_accepted_default→accepted。stale 保留旧值和原来源但使其失效。accepted 表示回答来源已确认，不保证字段合法，是否合法看 issues 和重新校验。建议不能自升为 accepted/verified_metadata。

服务端可信调用者可以提交 user/trusted_metadata/deterministic，必须附来源证据；不得直接把模型返回字典传入可信 source 接口。自然语言工具结构没有 source、scope、operation 或 handler 字段。实际可信元数据的读取和核验、确定性推导的正确性由注册业务负责。

## 字段提供者接口

`Registry.register(Provider(provider_id, version, fields, conflicts))` 只接受启动代码显式构造的对象；同身份版本不可重复注册。字段依赖必须存在且无环；未知 provider/version 拒绝，无字符串导入。旧版本应继续注册以便读取旧草稿；升级必须显式更新 field_version，不能启动时偷偷改写。

`Field(name, annotation, question, required, dependencies, active, validate, invalidate_on, explanation, suggestion, has_suggestion, priority)`：

- annotation 使用既有 Pydantic TypeAdapter 严格校验，支持 N01 参数模型；不做 int/float/string 的宽松转换。validate(value, accepted_dependencies) 返回约束说明或 None。
- dependencies 是拓扑依赖；上游无合法已接受值时先问上游，active(values) 决定当前适用性。priority 越小越优先，问题汇总不重复询问已知合法字段。
- invalidate_on 可为 inputs/operation/definition/dependencies；依赖失效按拓扑传递，保留原值供核对。所有变化均重新做类型/合法性/冲突校验；没有被规则判失效且仍合法的信息保留。inactive 字段也保留在草稿中，但不能直接展平成业务执行参数。
- conflicts(values) 返回结构化 Issue，必须标明字段、category=conflict 与约束；回调必须纯函数，无文件/数据库/网络/时钟访问。提供者由可信代码实现，不是安全沙箱中的任意插件。
- suggestion 仅作解释；模型提议 action=suggest 或可信服务显式保存后仍是 proposed。只有用户明确接受当前修订展示的建议才变成 user_accepted_default，不能静默选科学参数。

纯接口 `evaluate` 重算 issues/status；`transition` 合并更新并检查 scope/revision；`view` 返回 question/missing_count/issue_count/pending_clarify；`configuration_values` 仅在 ready 时提供当前有效且适用的配置，排除 inactive 历史值。它仍不能代替完整业务模型、真实数据、资源、授权或执行前置检查。

后续业务注册流程：在可信启动位置向 `app.state.agent_tools.clarification_drafts.registry` 注册版本化 Provider → 由已校验项目/会话和固定输入创建草稿 → 使用当前 scope/revision 记录局部回答或已核验元数据 → 从 ready 草稿取得配置 → 业务层再次核验完整执行模型、源/标注/父引用和资源 → 另经业务受理及授权。N03 注册六种提取方法参数、依赖、单位和失效规则；N04 注册 CSV 映射/预处理字段；N05 注册模型/评价字段。N01 的 ErodedParams 已通过独立测试提供者接入校验，但未注册为生产可执行功能。

## 更新、状态与自然语言

可信 `Patch(scope, expected_revision, changes)` 使用逐字段 set/clear/suggest，set/suggest 必须携带 value（可显式 null），clear 不含 value。未出现的字段保留。重复字段、未知字段和额外字段拒绝；从旧定义移除的字段只能明确清除或由业务显式迁移。修改输入、操作、定义版本或参数会重验受影响字段，旧待核验语义提议随绑定变化失效。固定输入 stale 时要求重新核验或选择，不自动找最新文件。

自然语言无需完整 JSON。活动草稿的对话模型仅得到字段说明和允许出域的参数值，提供单次内部 `draft.propose` 工具；复用既有工具 Schema 引用展开和网关便携名称映射，不放宽出域检查。解析结果保存为 Proposal(changes, utterance, pending_user_review)，不立刻写为有效参数；提议的类型/合法性/冲突可提前反馈，但不因此视为已接受。分轮提议按字段合并，同字段明确修改/清除覆盖旧提议，其他提议和已知参数保留。展示逐字段值后，用户回复 `确认草稿更新 <draft_id> 修订 <revision>` 才记录为用户已核对的回答。suggest 经此仍是未接受建议；回复 `采用建议 <field> 草稿 <draft_id> 修订 <revision>` 才明确接受该值。`解释 <field>` 展示定义与未接受建议；`取消当前草稿` 只展示当前对象，回复 `取消草稿 <draft_id> 修订 <revision>` 才取消。自然语言也可使用 `草稿 <draft_id> 修订 <revision>：<本轮回答>` 明确绑定；旧身份或修订拒绝。未带绑定的普通自然语言只可形成待核验提议，不能直接成为有效回答；接受操作必须同时携带身份和修订，避免新草稿复用修订号时接纳旧回答。普通“确认执行/批准执行/好”等词不会批准旧卡或接受科学参数。

| 状态 | 含义/后继 |
|---|---|
| needs_input | 未提供/指代不清；局部回答后重验 |
| invalid | 类型/合法性/冲突问题；改正具体字段 |
| stale | 固定输入或字段依据失效；重新核验或明确选择 |
| pending_review | 存在未核对提议或未接受建议；明确核对后重验 |
| ready | 本机制完整；尚未验证真实数据、取得授权或执行；修改仍可回到以上状态 |
| resource_error / execution_failed / uncertain | 保留原资源问题/原任务错误/原任务未知状态，不自动重算；由可信调用者核对后明确清除问题再重验 |
| cancelled | 终态；活动指针解除，旧修订和值保留；新草稿新身份，旧回答不能进入新草稿 |

所有草稿更新由 BEGIN IMMEDIATE + 作用域/活动身份/expected_revision + UPDATE CAS 串行检查，失败事务回滚。对话提议提交也比较读前修订，模型返回迟到结果不覆盖并发回答。注册业务必须从可信会话绑定构造 Scope，不能将不受信请求中的项目/会话作为调用身份。

## 异常与持久化职责

Problem 的 category 分别为 missing/ambiguous/invalid/conflict/input_changed/resource/execution_failed/uncertain；带 code/detail/fields/task_ref/original_error，recovery 给出明确后续动作。`problem_from_error(error, category=..., task_ref=...)` 由业务显式分类，保留 DataError 原 code/context 或原异常类型/详情；不按“任何异常”猜为缺参。execution_failed/uncertain 强制原任务引用，后者 recovery=query_original_task；本单不创建计算任务、不实现查询调度或重试。资源错误和执行错误即使伴随缺项也保持独立状态，missing_count 仅统计真正 missing。

既有受 guard 保护的项目数据库是权威记录。configuration_draft 保存完整草稿快照和修订，configuration_draft_active 保存项目/会话的活动身份；都在同一事务，原取消草稿保留。数据库使用现有 connect_database/persist_committed 的持久体系，指定位置不可用则明确报 DRAFT_STORAGE_UNAVAILABLE 或保留既有 guard 错误；没有 JSON 镜像、默认目录回退或第二套草稿文件。模型和纯引擎不访问数据库。

SessionHistory/agent_session_event 负责用户对话及显示重放，不负责语义真值；context.pending_clarify 不是参数权威来源。重启 load 恢复原修订、参数来源、issues、提议及输入绑定；present 重算当前规则投影但不偷偷写盘。若数据库已提交后 persist_committed 失败，保存结果可能不确定，必须先读取原数据库核对修订，不能将失败响应当作“未写入”而重做。

当前没有新阶段界面、生产业务字段、提取/CSV 存储/数值适配/训练/开放世界或 N07 任务底座。共享测试使用独立 test-only 提供者和脚本模型；真实 HTTP/SSE、SQLite、guard、SessionHistory 被实际调用，但没有真实外部模型服务验收。
