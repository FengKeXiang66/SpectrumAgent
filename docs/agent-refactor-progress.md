# SpectrumAgent 对话重构进度

## 第六轮交付 · 6.0–6.4

**用户可见变化**　在线聊天不再先用任务控制正则解释自然语言。四组原先每对模型请求 0/1，改后八句均带完整脱敏用户消息进入主循环。真实网关能解释早停和转述，查进度会核对空任务。后台控制由模型建议，独立用户动作批准。合成寻优在否定、转述及查进度后仍运行，确认后即使断流、重放也只收到一次停止信号，最终 cancelled。中断算子只核对原记录。导入讨论不再取消、重启批次或进入改名。保留离线命令、输入源解析、带编号的 UI 协议、配对分组与波长确认、既有直接停止按钮和归档。

**代码入口**（相对 src-python/spectrumagent）

- 聊天沿 agent/session_history.py 的 SessionHistory.execute → state.py 的 message → workflow.generate。主模型按会话事实和 tools.enable_kit 发现工具、解释和续做。进度与停止提议沿 tasks.observe → task_query → task_control，前端 AssistantBar 只显示当前操作。task_control_service 复核实时请求、归属、证据和幂等。
- 保存从 experiment_authorization.Edit 到 experiments/conversation.py 的 persist_edit，再到 experiment_receipts。试算采纳走 preprocess_adoption.commit → preprocess_targets.persist。服务根据原试算、来源和修订写入训练草稿、影像配方或独立表配置。普通自由编辑不记采纳。
- 正式执行沿 ui_actions → router.confirmation_route → experiments 下 tasks/study 的 submit_action 或 inference_dialogue.confirm_action。模型参数不能代替授权。分步编辑不发训练、寻优或推理确认。

**验收**　日志在 .runtime/round6-dev。最终 570 个完整节点与收集清单逐项比对，零遗漏、零多出。主回归 521/521。模型规划及任务控制 62、编辑 32、单循环 92、UI 动作和请求恢复 47、采纳与恢复 21、CSV 30、ENVI 5、历史三模块 111、含 ROI 的当前契约 11、导入 48、配对分组与实验任务 29、跨项目及工具策略 33。额外 A01 审批两模块 20/49，合计 541 通过、29 失败。用 git archive 导出 c7cd4c3 到隔离目录复跑 A01，49 项状态和 29 处失败行完全一致，见 a01-delta.json。旧卡片措辞、已移除的 claim 接口、旧审批与步骤预期等仍待单独梳理，未修改这两套测试。

TypeScript、Node 249、Rust 143、OpenAPI、1128 条 SQL 清单及 git diff --check 通过。Rust 首轮内存不足，单作业重跑成功。真实 Chrome 页面配模拟 IPC 验证任务确认与对账、切页返回、停止回复、停止推理和恢复导入。未运行原生 Tauri 窗口。脚本估算输入减少 9.54%，最终 cost6 与 costFinal JSON 完全一致，末次并行耗时 156.80 秒。真实 26 次计量见 6.3。网关样本小，仍可能多查或重做试算，未在真实网关上停止运行任务。

**Git**　从 master 的 c7cd4c3 继续，6.1、6.2、6.3 为 02c4625、bdcb9ce、1336861。本节随 6.4 本地提交，合计领先本地 origin/master 九个提交。保留未跟踪的 docs/end-to-end-ux-review.md，未推送。

## 第六轮 6.4 · 分步计划和验收记录

6.3 提交 1336861。四个目录的配对回归补上主模型真实选择 input_inspect 后，发现检查结果中的扩展名触发出站保护，第二个来源无法绑定。删去回执中的文件扩展名和重复指令，保留原出站检查和 S/I 引用。pair3 的配对、分组和实验任务 29 项通过。首批高并发时出现内存不足、试算候选缺失及 12 张自动标注只有 11 张就绪，单独重跑 adopt2 20 项、envi2 5 项均通过，未认定三者有相同根因。

项目隔离复测还发现完整计划与已放行子句不能逐字相等，旧夹具提前建稿且绕过请求日志。改成从四张已标注图片开始，先建空配置、再划分，按原请求 ID 投影第一步，后续参数不回放进当前步骤。新计划的建稿、划分、普通草稿更新分别绑定原输入与已放行步骤，写前复核计划，保留“不填默认值”。去掉按测试集或保存措辞判断完成的正则及每轮开始的额外草稿读取，以同请求保存后读回的修订和原步骤规则为准。plan4 的分步、普通改参两项通过。正式提交和高影响取消不继承分步编辑授权。已有未记录来源请求 ID 的旧计划没有回填。

单循环测试改查实际工具描述、真实批次动作、关闭提议与确认、尝试画布操作时的排除范围拒绝。loop3 全 92 项通过。band3 进程在修改期间混载新旧 StepRequest，8 项报 AttributeError，另起进程全量复验。control4 全 14 项通过，含过期、换项目、执行者退出模拟、真实合成算子中断后只对账且运行表仍为一条。Chrome 模拟 IPC 的 browser2–4 通过停止回复、直接停止推理、只对账和恢复导入，双击停止各请求一次。以上均未增加真实网关请求。

## 第六轮 6.3 · 工具和上下文成本

6.2 提交 bdcb9ce。沿 request_cost → ToolOffer.snapshot → experiment_prompts → preprocess_intent 查实际发出的定义。第五轮 cost0 → cost6 的 794 增量来自 draft.edit 744 和 schema 50。本轮按用例、请求序号、工具去重，详见 .runtime/round6-dev/cost{0,1}-scenes.json。六种同轮配置和五种故障续办里，draft_update 第 3–5 次请求各出现 10/10/4 次，参数估算 72648 → 67224。preprocess.operators 第 2–5 次各 11/11/10/3 次，34650 → 21700。enable_kit 和 tasks.observe 各 28 次，分别 13440 → 12068 和 11592 → 10556。

移除重复的字面量类型、可空枚举包装、套件与任务说明、试算和采纳的重复候选。只在无影像、画布、配方或相应缓存的全局光谱候选场景省去影像试算分支，候选来自已展示的组和方案。保留 tools.enable_kit、算子适配器、顺序、作用域、字段校验和后端原始模型。实际业务回执足够时沿用直接呈现，预览或查询后仍可解释、修正。没有按用户措辞选工具。

| 隔离测试 | 完成 | 输入/输出 | 模型请求 | 工具执行 | 总耗时秒 |
| --- | --- | --- | --- | --- | --- |
| agent_cost_benchmark.py 改前 cost0 | 11/11 | 302800/1061 | 47 | 38 | 78.39 |
| 同脚本 costFinal | 11/11 | 273909/1061 | 47 | 38 | 120.37 |
| 真实采纳 live1 压缩前 | 2/2 | 117886/2757 | 6 | 5 | 130.66 |
| 真实采纳 live2 初压缩 | 1/2 | 105592/2311 | 6 | 3 | 148.68 |
| 真实采纳 live3 去重复投影后 | 2/2 | 96240/1871 | 6 | 3 | 119.22 |
| 真实空会话意图 intent | 5/5 | 24789/1967 | 8 | 6 | 126.79 |

脚本为本地估算，schema 163549 → 142242，其他定义 31426 → 30222，规则 39273 → 32918，其中 draft.edit 7944 → 6240。总输入减少 28891（9.54%）。前后均 43 次工具请求，重复 1 次，故障续办 5 次，额外补充 0。脚本轮次和输出未下降，并行回归时耗时增加。真实采纳按相同脚本准备隔离训练草稿，再由模型自选工具，直接和插话共 6 条用户消息，额外补充 0。live2 直接采纳误作再次试算，未保存。live3 两例都从已展示 B 仅采纳第 1 步 window，版本 2 → 3 一次，旧审阅失效，SG 7/2 和 SNV 保留。只看、引用、否定及“好”未保存。最终少两次试算，模型请求数不变。空会话早停和引用直接解释，进度和停止查真实空列表，SG 顺序多查会话、任务和草稿，无控制写入。小样本不能证明稳定降轮次或提速。

原网关 DeepSeek-V4-Flash 实测逐次输入/输出，详细用时见 .runtime/round6-dev/provider.json。26 次 HTTP 200，共 344507/8906，合计 353413，供应商调用累计 389.751 秒，超时和缺计量均为 0。live0 读取配置受限，未发请求，不计入用量。

- live1　19972/769，20074/301，19231/373，19293/262，19333/530，19983/522
- live2　17923/602，18037/72，17042/462，17323/143，17335/538，17932/494
- intent　2973/472，2974/130，3252/117，2978/178，2978/282，3464/547，2969/147，3201/94
- live3　16350/107，16464/200，15603/297，15755/31，15709/372，16359/864

## 第六轮 6.2 · 已导入批次的插话

6.1 提交 02c4625。intake0 每项各导入两张合成 ENVI，12 项中 5 项失败。“导入失败的原因是什么？”把 imported 替换成 need_images。“重试导入？”和“继续上次导入？”改换批次。“取消导入？”取消当前批次。“标签改成红色有什么影响”进入本地改名。否定、转述、配对预览、分组和波长对照未复现，保留原绑定协议和正式确认。

已有批次时，在线无路径的新导入、取消、继续、重试和改名自然语言交给主循环。卡片取消仍走 intake_cancel，重试登记失败项用 intake_retry_failed，已取消批次可用 intake_resume。继续导入选择新目录。服务按动作区分原批次与失败来源，删除从回复正文搜索“失败”决定范围的逻辑。labels.plan 的 rename_from 和单个新名称只能预览，核验原文和标签，再与回执同事务保存预览。旧标签编号、引用计数和独立确认仍复核。保留离线命令、带来源的导入和显式卡片。

intake1 42 通过、4 失败。三处本地查询或建稿和一处取消使用空响应在线模型测试离线入口，改为显式离线。新改名初测先漏展开套件，随后发现预览不能早于发布事务入库，已修正。more3 复测上述五项通过，more2 的批次动作通过。没有单独测量这一阶段的成本，未为导入发送真实网关请求。

## 第六轮 6.1 · 在线任务选择和用户授权

移除在线 message 对 task_commands 的调用、无编号自动标注停止和通用停止短句分流。离线 Command 与本地查询保留。tasks.observe 复用原会话历史、页码、序号和任务范围，propose_stop 与 reconcile 只作检查并给出操作。单独请求操作卡直接结束。唯一可操作对象才产生随机卡号。用户点击后，按相邻已展示回执、租约、项目、任务键、原始 UI 载荷摘要及执行侧证据复核，断流按 accepted/signal/checked 记录读回。对账只进入原服务的 reconcile。普通读、停止回复、原任务卡停止、关闭方案仍各自独立。

red 复现四次拦截，另一个进度对照因脚本输出替换查询结果失败，改用空结束让服务展示实际结果。green2 为八句和规划共 56 项通过。real1 三项通过，含多项反序、无任务、禁传确认和合成寻优。运行中查进度及插话无控制记录，错误动作和旧卡无效，正确点击后断流，同请求重放及再次提交只有一次 cancel、一次 signal，最终 cancelled。browser1 在 Chrome 模拟桌面 IPC 挂载真实页面，确认卡切页返回、草稿保留、发送绑定动作和撤下按钮通过。未点原生窗口。cost0 11/11、47 次模型、43 次工具请求、38 次执行、估算输入/输出 302800/1061，78.39 秒。此阶段未单独测净降幅。

## 第六轮 6.0 · 接手和复现

原工作区 master 为 c7cd4c3，领先本地 origin/master 五个提交，暂存区空。保留未跟踪的 docs/end-to-end-ux-review.md。开工记录和本轮日志在 .runtime/round6-dev/。routes0 用独立空会话复现四组 0/1，否定、转述、早停概念和复合请求都在模型前被拦。8 项只证明无任务和确认，不能证明答对。recheck 单独复测闭合推理复制和 CSV 同请求配置，两项通过。此阶段未删业务逻辑，真实网关 0 次。

## 第五轮 5.5 · 保存、断流回执与当前卡片

5.4 本地提交 `99d6b643c878e69c674017420d8b4ea639c8ff8c`。本节对应本地提交 `refactor(agent): share draft persistence and render only current receipts`。各次提交完整 SHA 见 `.runtime/round5-dev/commits.txt`，115 份备份再次比对 SHA-256 全部匹配。所有回归均在原工作区运行，分组提交前后未创建新工作树，未推送。

- 普通编辑、撤销、工作台训练变更和试算写入共用 ExperimentDialogue.persist_edit。调用者先校验对象、来源和参数，同一事务按旧修订更新，保存上版文档、撤销旧审阅、寻优预览和有关确认。普通改稿在提交时同步登记实际修订。删除三处重复更新，保留各自的业务校验。独立配方和 CSV 仍走原保存路径。
- draft_actions.training_receipt 统一未改变、部分未生效和成功保存的呈现。拒绝的补丁不能换发审阅。恢复先查真实采纳记录。普通改名和局部采纳从第 2 版到第 3 版，在写入后关闭流，同 ID 重放及显式恢复均本地读回，新增模型请求 0，实际写入各 1 次，无确认、训练或寻优。drops3 两项通过。删除无调用的旧续问授权。待配置目标只保留确实停在准备版本的请求。
- 前端 draftAccess 集中区分当前、可见和可确认，历史推理可以只读展示。引导跳转原卡，波长建议、前景探查和正式确认不再靠引导填入口令。仍可编辑自然语言示例，标注启动发送结构化对象。TypeScript 无错误，Node 7 个文件 47/47（并行 Vite 出现端口占用提示），Rust 离线库测试 131/131。隔离应用 OpenAPI 与快照一致，资源清单更新并复核 1127 条 SQL。未操作桌面窗口，未做整库全量测试。

### 回归与成本

完整历史三模块 finalHistory 111/111，无跳过。loop2 覆盖 model_planning、experiment_edit_review、single_loop_agent、ui_actions、request_recovery、preprocess_adoption 和 agent_recovery_chain，232 通过、1 失败。旧例把“新建推理方案”当本地命令，补上闭合方案复制并改为验证模型选择和历史运行后 clone2 通过。chain2 的 CSV 和 ENVI 模块共 33 通过、1 失败。查库确认准备回执为第 1 版，同请求编辑后实际已到第 2 版。增加准备回执和最新读回的双重断言，csvfix 编辑和超时 2/2。两套长回归修正后按涉及范围复测，未整组再跑。

最终源码另跑 finalFocused 85/85，覆盖模型规划、恢复、工具发现、采纳、闭合推理复制、寻优取消、空待办和标注短答。chainFinal 的 CSV 与 ENVI 分类、回归归档预测 4/4，改前 154.59 秒，改后 178.77 秒。两次均用脚本模型驱动真实业务服务。roi2Final 的当前契约和 SG＋SNV 多轮直接保存共 12/12。原图 ROI 首次配置仅请求模型 1 次，覆盖局部修改、无变化、撤销、无效范围不落库。16 张参与训练、2 张预留推理，分别确认后真实运行，重复确认读回同一任务，导出包包含两份预测。

改前 cost0 和最后 cost6 均为同一脚本模型任务，6 项准备与配置、5 项故障恢复。中间 costFinal 因上述旧修订断言 10/11，costAfter、cost5、cost6 均恢复到 11/11。数字为本地估算，含测试进程开销。

| 对照 | 成功 | 预设故障续问 | 预设外追加用户轮次 | 模型请求 | 工具请求 / 执行 | 输入 / 输出估算 Token | 耗时 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| cost0 | 11/11 | 5 | 0 | 47 | 43 / 38 | 302006 / 1061 | 88.21 秒 |
| cost6 | 11/11 | 5 | 0 | 47 | 43 / 38 | 302800 / 1061 | 101.14 秒 |

两次重复请求指标均为 1。输入增加 794，末次与其他测试并行，cost5 耗时 84.98 秒，没有证据说明成本或时间下降。固定脚本无法量化开放对话节省的轮次。本阶段新增真实请求 0 次、0 Token。全轮真实用量及超时见 5.1、5.3。真实网关只覆盖合成训练试算后的自然语言，影像配方、独立 CSV、跨域短答与恢复使用脚本模型。未把配对协议、分组确认、带版本的波长采纳或画布写入的原授权逻辑改成模型自授权。

## 第五轮 5.4 · 工具发现和插话

5.3 本地提交 `6fbf8d8aa449b48aa28eac4520c5ff16aaa6ff64`。工具目录的 ToolOffer.for_turn 统一根据当前对象、已展开组、读结果、试算可用性和修正状态生成实际可见工具。移除 workflow 循环内的重复筛选。保留跨域发现入口、只读范围和同一写入中预备或纠错时的约束。single_loop 继续校验参数和引用，tool_policy 继续检查执行权限。准备工作不能代签执行确认。

在线自然语言不再先由标注规划器按批量、画布操作和原句选路。先把工作区、待办和展示过的试算事实交给模型，拿到工具选择后才针对画布动作核验对应授权。非画布查询可插话。画布写入仍受原用户授权和拒绝语义约束，保留离线命令、路径协议和结构化操作。没有把工具选择本身当成授权。

model3 中 74 通过、7 个工具组测试失败。修正旧 CORE_TOOLS 引用、会话和分组夹具，修复配方插话先走画布的问题后，kit3 全部 12 项通过，包括切换后保留草稿、同轮展开和下一轮不继承。short1 4/4，自动标注用实际 ENVI 待办，SAM、波段和并存场景用缓存夹具叠加真实训练试算。短答各进入脚本模型 1 次，无工具执行、自动批准或启动。缓存夹具没有运行 SAM 模型。本阶段新增真实网关调用 0 次、0 Token。

## 第五轮 5.3 · 任务定位、前景与正式确认

5.1、5.2 的首批迁移已本地提交 `048f1a3a7b9d6e407dea6d0264c5b49fb5c7e730`。随后针对网关实测修正普通编辑和候选采纳的参数说明，采纳组和来源按实际可用候选展示。原网关 DeepSeek-V4-Flash 的实验共 29 次请求，28 次计量，输入 512628、输出 10271，共 522899 Token。1 次传输超时无用量，未按零计。续表仍按每次输入/输出记录。

- live5 19957/98、20071/211、19119/418、19303/57、19283/229
- live6 19990/352
- live7 19994/230、20101/298、19222/476、19516/70、19489/329

live5 已正确 inspect，四个只读轮次不变，末轮仍以普通编辑替代采纳。live6 在展示后直接采纳，live7 经回看、转述、否定和“好”后再采纳。后两次均实际选择 preprocess.adoption，training、B、第 2 版、fields、step 1、仅 window。读回第 3 版，窗口 7、二阶、保留 SNV，旧审阅失效，无任务。live7 前四轮只有第一次执行只读 inspect，后面三次直接回答。试算准备由脚本完成，真实模型只处理后续消息。样本有限，不能保证每次模型都正确理解或保留候选来源。race1 3/3 在模型调用期间切项目、修改合成训练文件或并发保存，均拒绝采纳。

寻优不再从原句提取编号或默取最新任务。模型明确传两个 ID，原卡选择最高分时也须绑定真实 Study。rank1 2/2 用合成 CSV 回归实际计算出 best=18、recommended=17，分别应用并验证空参、缺一项、错任务和错误候选未写入。study8 8/9，唯一失败为摘要增加了修订号，study9 按实际版本复测通过。非默认项目测试增加桌面未切换时拒绝、提交后切回仍在原项目执行的对照。study6 中单图仅训练→寻优→子区域推理通过。

在线前景候选选择进入主模型，只有已展示且邻接、未过期、绑定对象的真实确认可走本地确认分支。已展示探查可用 inference_update 携 probe_id 和 expected_revision 沿用，服务复核来源并拒绝旧值。闭合推理方案支持 clone_closed 显式复制，不能用 reset 改已提交方案，带新输入的待办仍需当前卡片。clone2 经模型展开 inference 并复制通过，旧运行保持成功，新版无运行 ID。普通波长裁剪和草稿取消不再由在线原句直接执行，route1 5/5。保留离线命令、正式确认、原卡选择和文件引用协议。

### 历史失败的迁移依据

按交接清单原节点编号记录。hist2 和 hist3 各跑完整三个模块，均 111 通过（原 109 项及新增的独立进程、模型探查路径）。无跳过。原 44 项的处理如下。

- 1–3 保留不完整波段筛选与切换清理，补全后只可审阅。4 批量追加保序。18 模型切换和 20 原图隐式输入检查均区分可审阅和可运行。27 存档输入、28 隐藏留出后的寻优、29 聚合步长与清理使用各自就绪状态。
- 5、6 同轮指标说明与未生效项，7 多轮局部补丁，8 过期审阅、否定和模型越权，10 目录内冲突，19 HTTP 检查输入后改稿均使用实际工具组、请求与反馈。19 修复输入检查登记引用后仍沿用旧绑定的问题，登记前核对原快照。9 保留孤立确认无效和另一对象真实审阅。25、26 保留未确认拒绝，再走确认与推理。
- 11 修复导出对 HTML 图片引用缺失的漏检，报告和包按实际归档检查，保留坏引用负例。12 重试不得重复写入，13 归档后重训须修改。14–16 单步骤编辑及明确整体替换，17 两步骤组合，21–24 不同 SG 轴间距，均从会话核对真实修订和配置。
- 30 绑定寻优预览取消，31、32 不同问法重审训练，33 用真实推荐 ID 复用分组结果，34 核查跨模型参数、分折和训练确认。35 同进程第二实例不抢任务，另测旧记录维护恢复，独立子进程真实拟合时退出，下一进程独占启动后为 interrupted，版本不变，无训练。
- 36、37 按展示过的探查 ID 和版本采纳或微调，保留失效、缺证据和重新确认。41 保留任务受理、进度节流、终态和上界提示。42 分开验证无变化、无效参数、有效改案、波长裁剪及寻优和训练各自确认。
- 38、39 取谱限额和中心来源，40 不均衡样本、划分和排除，43、44 非重叠与默认值均增加多图单类对照，保留同图多类拒绝及原标注语义。

## 第五轮 5.2 · 请求恢复

删除 continuation 短语匹配和按措辞重绑旧请求。新的自然语言消息各有独立请求 ID，主模型可见脱敏目标、失败阶段、停止标志、核实的修订或未知状态。recover_request_id 仍在本地按原租约与范围查证，禁止代签和重放。saved_reads 保留原绑定和只读工具。

recover1 的 request_recovery、model_planning、agent_recovery_chain 共 58/58。旧探针四种情况模型调用数 0/1/1/0，新会话同义续问、改写和否定各 1，显式查超时 0。前者脚本结束时逐一比对数据库、确认、采纳和任务无变化。另一次主模型选择 csv_split，训练 44、测试 4，增加一版，同 ID 重放无新增。saved_reads 的正常只读续答实测 1 次。无真实网关调用。尚需普通改稿在提交后、回执发送前的覆盖。

## 第五轮 5.1 · 从试算到按字段保存

改前通过 SessionHistory.execute 重现。最早两个探针先暴露 CSV 冻结快照漏掉物理量声明的问题，统一采用归档定义后，probe2 自由编辑由 1 到 2，试算成功，整组与局部采纳仍未写入。现已删除在线按原句判建稿、替换、窗口、字母、短答、紧邻回复和答复摘要的采纳门控。普通编辑使用 draft_update。preprocess.preview 的 inspect/prepare 只读，preprocess.adoption 根据实际展示过的组、来源、候选、修订及范围保存。服务端复核会话、有效期、来源文件、用途和差异，再读回核对。局部组合明确标为未单独试算。仅空比较请求无权替换候选，真正的改案失败仍阻止旧组被套用。

adopt4 脚本模型 8/8，drop1 保存后断流 1/1。训练 SG 5/2 → 7/2，保留 SNV，修订 2 → 3，旧审阅失效，撤销恢复 5/2 到第 4 版。无变化不增版。插话和短答进入模型，错误来源、错误组、过期和旧版未保存。断流重放零模型调用，一条采纳记录，无训练或寻优。影像配方与独立 CSV 分别实写，CSV 有其他编辑占用时拒绝覆盖。

DeepSeek-V4-Flash 原网关，合成数据。以下按调用顺序列供应商输入/输出 Token，明细见 logs/liveN.log。live1、3、4 四个只读轮次均未改变配置或启动任务，但有空比较和无关查询。末轮模型选了普通编辑，未通过采纳来源断言。live3、4 读回 7/2。live2 超时中止。已校正普通编辑与候选采纳的工具描述冲突，继续验证。

- live1 19713/405、19813/197、14489/684、14840/249、14922/318
- live2 19755/231、传输超时未计量
- live3 19873/445、15338/722、15959/262、14503/1233、14820/289、14948/402
- live4 19887/167、19873/720、19151/448、19232/351、19467/380

## 第五轮 5.0 · 原工作区存档和对照

按修订版任务书在 master 开工。本地 HEAD、origin/master、远端 master 均为 c6c7c521bcb7fff8719bfa981ea358cb160ceebf。暂存为空。已在 `.runtime/round5-dev/` 保存 status、refs、748473 字节 before.patch、115 份原件和 sha256 清单。反向补丁检查和逐文件核对通过。显式暂存 114 项，核对暂存差异后本地提交 `7e5bccfc75bf745517b7d06af13b908d1a478ea1`。更早的 docs/end-to-end-ux-review.md 备份后保留未跟踪。未改业务逻辑。

隔离合成项目，以下日志在同目录 logs/，数据库分目录放在 db/。history0 三模块 65 通过、44 失败，完整节点集合与 failures-44.json 一致。chain0 的 CSV 及 ENVI 分类和回归 4/4。cost0 的脚本模型任务 11/11，47 次请求、43 次工具请求、38 次实际执行，估算输入 302006、输出 1061，耗时 88.21 秒。预设 5 次故障续问，22 个有效方案修订。真实网关 0 次、0 Token。基准未覆盖试算采纳。

## 2026-12-26 实际优化第四轮 · 保留输入、缩短标注交接、核实任务状态

在主目录 `E:\SpectrumAgent` 的 `master` 上继续。开工只读核对 HEAD、origin/master 和远端 master，均为 `c6c7c521bcb7fff8719bfa981ea358cb160ceebf`。开工时 74 个修改、3 个未跟踪，暂存为空。下文证据目录为 `.runtime/round4-c6c7c52/`。`before/` 完整保留 77 个文件，另有 `before.patch`（507613 字节，含二进制差异）、`status.txt` 与 `hashes.txt`。交付前复核副本 SHA-256，77 项全部一致，工作区仍保留原 77 项。未新建工作树，未暂存、提交、推送或重置。

### 本轮实现和操作变化

| 任务 | 用户可以直接做什么 | 状态与边界 |
| --- | --- | --- |
| 4.1 输入保护 | 在完整对话与常驻对话条之间切换，保留正文、附件路径和选区。切换对话、项目再回来，无须重新输入。发送中可写下一条，失败后有新输入时可以轮换未发送草稿。 | `useSession` 按项目和会话保存窗口内草稿，首次建会话继承对应缓冲。回执只处理原请求，切换后旧响应不能替换新输入。选择文件取消不改附件。恢复内容、示例及组件卸载会解除本地命令授权。 |
| 4.2 动态首页 | 只突出一项主要操作，其余入口放在“更多操作”。显示实际保存进度、继续编辑、任务、模型或结果。CSV 根据是否有目标进入建模或预测。 | 读取项目图片概况、光谱表、当前训练草稿和项目结果。区分读取中、失败、空项目。候选模型和结果取结果页前 50 条，完整历史仍从项目结果查找。首页任务入口显示队列或运行状态，具体进度在任务详情。 |
| 4.3 操作入口 | 从引导直接打开数据、标注、模型、训练选择或定位原卡。数据管理直接接入已有标注和配方编辑。已选自动标注范围沿用结构化预览。省去填词后再发消息的步骤。 | 新操作 `attach_annotations` 与 `intake_preview_chosen` 经前端、Rust 和 Python 传递，保留项目、会话与批次核验。普通示例明确标为填入，可撤销或保留原文。旧版分割批次只有父回执时仍提供显式重试示例，有现稿时禁用。正式执行继续检查对应票据。 |
| 4.4 标注到训练 | 在 12 张中直接使用已保存的 10 张，或定位另外 2 张。无需重复选择这 10 张。已成功保存项移出重试范围。 | 画布与选择器共用分批读取及已保存判定，区分修改、待核查和失败。提交前重读所选图片状态和版本，按原顺序发送 `annotation_complete`。用户明确选全部时，后端不会静默缩小范围。已有方案时另建会话，保留旧方案。 |
| 4.5 回归采样 | 修改步长、取谱方式或重新打开卡片后，能匹配的区域保留实测值。单位改动可核对并沿用，避免误删整批值。 | 在窗口内按项目、会话及来源类型隔离。后端依据来源标识、源文件内容和路径、有效像元及类别构造区域引用，工作台另带区域 ID，外部轮廓不依赖排列序号。变更项标记核对，旧卡无稳定引用时只恢复同一票据。执行仍校验当前审阅票据，未提交值不进入模型或持久化存储。 |
| 4.6 任务反馈 | 关闭待执行方案、停止回复、停止训练、停止寻优、停止推理分别操作。点击立即禁用，区分请求中、已请求与最终停止。上翻历史时保持位置。 | 沿用原任务 ID 和轮询。寻优新增 `fold_stage`，展示候选、预处理或拟合、折次和起止时间计算的耗时。确认停止后清除过时错误，不用模拟百分比。 |
| 4.7 信息层级 | 项目及数据删除收进次级入口，保留影响预览与确认。精简侧栏、模型历史、训练与推理卡，折叠诊断、原始参数等详情，移除设置页不可用占位。 | 维持现有样式及科研参数、单位、结果和导出能力。 |
| 4.8 删减重复逻辑 | 操作按钮默认不动草稿。全页和常驻输入共用提交与选区处理。 | 删除逐处传递的 `preserveComposer`、重复清空和重复入口。操作条与正文共用卡片有效性结果。沿用现有会话、目录、结果和任务服务，未改 Agent 主循环或引入新调度器。 |

### 验收证据

浏览器使用本机 Chrome、Playwright 和 Vite，挂载实际 S01、useSession、常驻输入条、数据管理、标注总览、项目结果及相关卡片。测试导航外壳、文件选择器、IPC 和多数状态响应由隔离夹具提供。截图文件均在证据目录内。原生 Tauri 窗口、操作系统文件对话框、原生拖放、关闭和重启未验收。恢复限当前软件窗口，刷新、退出或重启后不保证保留。

| 场景 | 实际验证 |
| --- | --- |
| 1–3 输入与隔离 | `browser10.log` 验证两附件、取消选择、反向选区、数据管理/标注/项目结果与常驻输入条切回、A/B 对话与项目隔离，失败不覆盖后续编辑，成功清理。见 `restored.png` 和 `panel-数据管理.png` 等。 |
| 4 首页 | `homes.log` 浏览器逐项检查空项目、有目标和无目标 CSV、未标注、部分保存、可训练、已有方案、模型、预测结果及运行任务。检查 1366×768 与 1024×680 的关键页面，保留 `before.png`、`after.png`、`small.png`、`picker.png`。前后截图使用开发外壳，不作像素差异对照。 |
| 5 标注交接 | `extra3.log`、`handoff.png` 核查第 11、12 张，双击仅发送一次前 10 张的准确 ID。Python 独立验证 12 张全选被拒、10 张按序建稿。 |
| 6 实测值 | 浏览器核对 0、负小数、单位、改步长换票、换页和跨项目，换单位后必须核对。拆分、合并、标注重排、源内容及同名不同目录用 Python 和 Node 验证。见 `measurements.png`。 |
| 7 真实寻优 | `test_bridge.py` 用隔离合成数据启动真实 72 候选、3 折寻优，在首折预处理暂停以稳定触发取消。通过文件桥接真实任务状态与停止回执，去数据管理搜索另一张样品后返回，检查草稿和焦点。后端先 running 且 cancel_requested，释放检查点后 cancelled。见 `bridgec.log`、`livec.log`、`during-study.png` 和 `real-running.png`、`real-stopping.png`、`real-stopped.png`。 |
| 8–9 生命周期与重复操作 | 浏览器检查关闭推理方案、双击确认推理、停止推理、停止回复、上翻后追加消息、批量保存部分失败后只重试失败一张。见 `saves2.log`、`retry.png`、`extra3.log`。训练重复提交用后端同请求回放验证，寻优同时覆盖回放和浏览器双击停止。已完成结果及导出由接口和组件测试覆盖。 |
| 10 完整链路 | `ten2.log` 合成 ENVI 与配对标注，10 张分为 6 训、3 测、1 仅推理，确认训练、归档、预留原图、核对并关闭前景筛选、确认推理、核验 ZIP 中结果与 PNG。`chains.log`、`envi5.log` 覆盖 CSV 分类与回归、模型选择、归档会话、预测、HTML/CSV/ZIP 及原图取谱。完整链路以 Python 业务测试为据，未在原生窗口从头点到尾。 |

### 回归与历史问题

- Node 开工 248 通过，最终 `node --test --test-concurrency=1 tests/*.test.mjs` 为 **249 通过、0 失败**，环境变量 `SPECTRUMAGENT_TEST_PYTHON` 指向项目虚拟环境。清理测试资源、关闭不需要的 HMR，串行避免并发 Vite 服务争用 24678 端口。`node6.log` 自然退出，未用强制结束。包括静态渲染、会话交互模拟、源码契约等，浏览器另记。
- Python 用项目 `.venv`、`PYTHONPATH=src-python`、隔离临时目录。开工启动的 10 文件基线 `beforepy.log` 为 221 通过、31 失败，运行与开发有重叠。最终按 15 个文件分组并计入定向复测，按节点去重为 **327 通过、44 项既有失败、0 项新增失败**。`collected.log` 列出 371 个节点。并非一次运行全仓 Python 或 371 项全部通过。临时桥接用例另计 1 通过。
- 指定 8 文件共 **187 通过**。采样 25、选择与工作台训练 24、实验任务 8、请求恢复 4、ENVI 4、CSV 30、单循环 92。补充 UI 操作与自动标注 46、推理与方案生命周期 29 通过。日志见 `sampling.log`、`sampling2.log`、`training.log`、`ten2.log`、`chains.log`、`envi5.log`、`loop0/1/2.log`、`fixes.log`、`uifinal.log`、`autoFinal.log`。
- 复测说明：采样初测 2 项新增失败来自工作台区域索引不含类别，改从对应标注记录读取后全套通过。子集推理初次遇到前景待核对，测试显式提交选择后通过。新增接入预览测试先激活测试会话再核验旧批次。单循环开工失败的 `test_active_draft_metadata_reads_only_sqlite` 和 `test_skip_confirmation_prompt_refuses_without_tools` 校验的是旧系统提示，更新为第三轮现行原文，保留不得打开数据、不得调用工具或启动任务等断言。没有修改提示或降低授权要求。
- `test_experiment_conversation.py` 24 失败和 `test_band_aggregation.py` 5 失败，合计 38 通过、29 失败。`history.log` 的完整失败节点集合与开工组和第三轮 `original.log` 均相同。补充 `test_experiment_study.py` 为 27 通过、15 失败，`study.log` 与使用开工前 Python 模块副本的 `compare.log` 失败节点完全一致。可见旧场景期待的工具步骤缺失、编辑授权不满足等，尚未逐项修复。比对清单见 `failures.json`。
- `tsc --noEmit`、Vite 生产构建、OpenAPI 快照、SQL 清单 1130 条、Git 差异检查通过。Rust `cargo test --manifest-path src-tauri/Cargo.toml --offline --locked` 共 143 通过、0 失败。Python 有 Starlette 测试客户端弃用提示。Git 有换行转换和全局忽略文件访问警告。
- 使用脚本模型、离线动作与隔离合成数据。真实网关请求 0 次，输入和输出 Token 均为 0，未改供应商或网关配置。科研模型训练、寻优和推理实际运行，与在线大模型调用分开计数。

### 文件清单

以下按开工副本逐文件比较，共 62 个修改，含本记录和生成清单。本轮无新增受版本控制的源码文件。前三轮的未跟踪文件仍保留，测试夹具、截图、日志与备份仅在本地证据目录。累计工作区 112 个修改、3 个未跟踪。

| 目录 | 变更文件 |
| --- | --- |
| `docs/` | `agent-refactor-progress.md`、`project-scope-inventory.md` |
| `src-python/spectrumagent/agent/` | `annotation_actions.py`、`data_intake.py`、`ui_actions.py` |
| `src-python/spectrumagent/api/` | `openapi.json` |
| `src-python/spectrumagent/experiments/` | `study.py` |
| `src-python/spectrumagent/extraction/` | `sampling.py` |
| `src-tauri/src/` | `agent_ui_action.rs` |
| `src/` | `App.tsx` |
| `src/components/annotation/` | `AnnotationOverview.tsx`、`AnnotationWorkbench.tsx`、`SaveDialog.tsx` |
| `src/components/assistant/` | `ActiveActionDock.tsx`、`AnnotationReviewCard.tsx`、`AssistantBar.tsx`、`AutoChatResults.tsx`、`AutomaticTaskCard.tsx`、`BatchPrepareCard.tsx`、`Composer.tsx`、`ExperimentHistory.tsx`、`ExperimentTaskCard.tsx`、`InferenceDraftCard.tsx`、`InferenceTaskCard.tsx`、`MessageInput.tsx`、`OperatorPromptTemplate.tsx`、`PreprocessingEditorCard.tsx`、`ProjectManager.tsx`、`ProjectWelcome.tsx`、`RegressionPlanCard.tsx`、`SamplingCard.tsx`、`SessionScope.tsx`、`StudyCard.tsx`、`TrainingSelection.tsx`、`WorkflowGuidePanel.tsx`、`api.ts`、`assistant.css`、`ui-actions.ts`、`useSession.ts`、`workflow-guide.ts` |
| `src/components/datasets/` | `DatasetPanel.tsx` |
| `src/components/modeling/` | `TrainingTaskDock.tsx` |
| `src/components/project-results/` | `RebuildPanel.tsx` |
| `src/screens/` | `S01.tsx`、`S11.tsx` |
| `tests/` | `a01-local-admin.test.mjs`、`annotation-completion.test.mjs`、`assistant-catalog.test.mjs`、`assistant-intake-layout.test.mjs`、`chat-drop.test.mjs`、`inference-draft-lifecycle.test.mjs`、`project-guidance.test.mjs`、`sampling.test.mjs`、`session-switch.test.mjs`、`study_ranking.test.mjs`、`test_single_loop_agent.py`、`test_spectral_sampling.py`、`test_training_selection.py`、`test_ui_actions.py`、`training-selection.test.mjs`、`ui-actions.test.mjs`、`workflow-guide.test.mjs` |

### 边界与第五轮入口

重点补验原生 Tauri 文件选择与拖放、窗口关闭、真实引擎断线及大项目高频切换。跨窗口和跨重启没有恢复承诺。超大图回归核对增加一次按块遍历有效像元，尚无大数据性能基准。标注精确交接依赖正式保存版本，来源不明的旧采样票据不能跨版本推断。设置、任务中心和模型历史尚未逐一通过桌面点击验收。

第五轮先用本轮两条完整链路和第三轮成本脚本固定对照。由 `agent/workflow.py::current_offer` 对照循环中重复的工具筛选，逐步归入 `tool_catalog.py` 与 `tool_policy.py`。再梳理 `state.py`、`ui_actions.py`、`request_recovery.py` 的按钮、自然续问和按请求编号恢复。随后对照 `experiment_receipts.py`、`draft_actions.py` 与前端 `draftAccess`，最后再合并工作台、CSV 和普通更新的保存、修订与审阅失效逻辑。保留独立确认、撤销语义、来源与训练/寻优输入差异。先查清上述 44 个历史失败，避免将旧夹具期望转成新的业务门控。

## 2026-12-26 实际优化第三轮 · 一次配置、连续改参和真实回执

在主目录 `master` 接续两轮未提交成果。开工只读核对 HEAD、origin/master 和远端 master，均为 `c6c7c521bcb7fff8719bfa981ea358cb160ceebf`。53 个修改、3 个未跟踪，暂存为空。开工二进制差异、56 份文件副本、清单和校验值保存在 `.runtime/round3-c6c7c52/` 的 `before.patch`、`backup/`、`status.txt`、`sha256.txt`。交付前复核副本哈希，原 56 项均保留。旧树只对照行为和测试，未另建工作树，未提交、推送、重置。

### 1. 本轮改动入口

以下后端路径相对 `src-python/spectrumagent/`。

| 功能 | 文件与实际行为 |
| --- | --- |
| 参数定义和投影 | `agent/tools/experiments.py`、`agent/tools/experiment_inputs.py`、`agent/tool_catalog.py`、`agent/experiment_arguments.py`、`agent/experiment_prompts.py`、`agent/workflow_messages.py`。单步和多步均用有序列表，SG 导数为 0–2 的整数。表格方案不再展示原图成员和图片角色字段，按任务收起不适用字段。同步 `api/openapi.json` |
| 保存、回执和恢复 | `agent/workflow.py`、`agent/experiment_authorization.py`、`agent/experiment_context.py`、`agent/experiment_receipts.py`、`agent/draft_actions.py`。继续校验会话、来源、授权、修订和真实读回。无变更不显示历史差异 |
| 原图与波长 | `agent/training_handoff.py`、`experiments/workspace_training.py`、`experiments/conversation.py`、`experiments/csv_training.py`。复用范围与标注核对。初始设置先在内存中合并并校验，再写入一次。保留原图原轴，CSV 扩大范围与撤销重新校验冻结快照、项目与表身份 |
| 界面和索引 | `src/components/assistant/` 下的 `AssistantBar.tsx`、`ActiveActionDock.tsx`、`WorkflowGuidePanel.tsx` 调整训练方案入口与提示。更新 `docs/project-scope-inventory.md` |
| 验收 | `tests/` 下修改 `test_agent_current_contract.py`、`test_agent_live_planning.py`、`test_experiment_edit_review.py`、`test_request_recovery.py`、`test_single_loop_agent.py`、`test_workspace_training.py`、`active-action-dock.test.mjs`、`assistant-catalog.test.mjs` |

### 2. 删除的重复逻辑和历史限制

- `DraftUpdate` 入口只把旧 `preprocessing_edit` 转成一项 `preprocessing_edits`，两种有效写法混传拒绝。后续授权、应用、CSV 校验共用列表。完整链用 `preprocessing`，明确覆盖或清空仍走 `replace_preprocessing`。删除目录对中文描述的替换、隐藏单步能力和重复的 SG 字段改写。
- 删除因模型先输出确认文字而强制走 `experiment.edit_review` 的条件。保留一次补交结构化调用的机会，不能从文字抽取参数执行。主动重置、放弃、预览、正式提交仍受原约束。
- 同一原始轴裁剪无需先建网格。表格网格沿用既有重采样方法，同轴同方法不制造新修订。旧版没有可验证原快照的表格不能凭空恢复已删通道。

### 3. 用户操作变化

明确普通改参含先查后改、先文字后补工具，额外保存确认均为 0 次。此前补调分支需要再确认 1 次。18 图原句复测从一条请求直接得到配置卡，不用先建空方案或再补发消息。撤销仍通过现有方案编辑入口。正式训练、寻优、推理分别核对一次。重复使用已完成任务的同一确认只返回原任务，旧审阅不能批准新修订。

### 4. 模型如何继续原任务

有可用标注且无现有方案时直接提供原图准备工具。按当前对象选择能力，缺定义时仍可展开。对于查询拆开的修改和查到尚无方案的可建稿场景，允许同轮再规划一次。只读与执行分开，丢弃的写操作须由模型重新选择，不自动重放。已有真实操作结果时直接展示卡片。错误参数和错误工具仍由现有模型依据回执纠正。没有增加意图正则、分类器或按句子匹配的固定脚本。

### 5. 同任务成本对照

`scripts/agent_cost_benchmark.py` 与 `agent/request_cost.py` 口径不变，比较 `before.json` 和 `final.json`。六项同轮配置加五项故障恢复。数字来自脚本模型和本地估算。写入只计训练方案的有效修订，由 11 项均读回建稿 1、配置 2 核算。额外消息按预设故障后的用户续办计，另有 5 次本地恢复动作。耗时为含夹具的 pytest 整批墙钟时间，存在并发负载差异。

| 指标 | 开工前 | 最终 |
| --- | ---: | ---: |
| 任务完成 | 11/11 | 11/11 |
| 模型请求总数 / 每任务均值 | 47 / 4.27 | 47 / 4.27 |
| 工具请求 / 实际调度 | 43 / 38 | 43 / 38 |
| 平均每请求输入 Token | 6,848.85 | 6,425.66 |
| 总输入 Token | 321,896 | 302,006 |
| 总输出 Token | 1,061 | 1,061 |
| 用户额外消息 / 有效方案写入 | 5 / 22 | 5 / 22 |
| 总耗时 / 每任务平均秒 | 85.79 / 7.80 | 80.91 / 7.36 |

输入减少 19,890，约 6.18%。中间版本 `after.json` 为 300,499，补充恢复和 SG 阶数指引后以最终值为准。相同脚本下请求数没有下降。没有开工前同场景的供应商账单，不能据此推算线上节省比例。

### 6. 原网关逐次计量

使用桌面原网关 `deepseek-ai/DeepSeek-V4-Flash`，仅隔离合成项目。共 40 次 HTTP 200，供应商输入 642,612、输出 16,930、合计 659,542 Token，单次平均输入 16,065.30。审计延迟累计 519,652 ms。首次沙箱凭据不可用，未发出请求。第一批 `live2.log` 的 34 次包含两项未完成的用例，第二批 `live3.log` 的 6 次复测两项均通过。故障注入与确认按钮不计费。工具列记录模型请求，省略 `experiments.` 前缀。执行和保存以事件及数据库为准。表内确认后的任务均由测试发起独立 UI 动作。

<details>
<summary>逐次请求、工具和业务结果（含被拒及失败）</summary>

| 次 | 场景 | HTTP | 输入 | 输出 | 合计 | ms | 请求工具 | 回执或结果 |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | --- | --- |
| 1 | CSV 分类 | 200 | 3369 | 239 | 3608 | 9163 | tables_list、session_summary | 查表和会话，无写入 |
| 2 | CSV 分类 | 200 | 6100 | 243 | 6343 | 6250 | csv_training_prepare | 按来源分组，32 训 16 测，修订 1 |
| 3 | CSV 分类 | 200 | 15276 | 382 | 15658 | 11001 | draft_update | 修订 2 保存 SG 和 SNV，确认后训练归档 |
| 4 | CSV 分类 | 200 | 14205 | 86 | 14291 | 4224 | tables_list、inference_get | 查新表与推理状态 |
| 5 | CSV 分类 | 200 | 20254 | 458 | 20712 | 15535 | explain_result | 参数无效被拒，未执行，随后改调检查工具 |
| 6 | CSV 分类 | 200 | 20314 | 251 | 20565 | 7271 | inference_inspect、history_list | 检查输入和历史模型 |
| 7 | CSV 分类 | 200 | 21158 | 821 | 21979 | 22999 | inference_update | 沿用归档模型，审阅后预测并导出 48 行 |
| 8 | CSV 回归 | 200 | 3367 | 249 | 3616 | 6856 | tools.enable_kit、tables_list、session_summary | 展开能力，查表和会话 |
| 9 | CSV 回归 | 200 | 6127 | 387 | 6514 | 9766 | csv_training_prepare | 回归划分 32 训 16 测，修订 1 |
| 10 | CSV 回归 | 200 | 15577 | 287 | 15864 | 7917 | draft_update | 修订 2 保存 SG 和 SNV，确认后训练归档 |
| 11 | CSV 回归 | 200 | 14573 | 49 | 14622 | 3384 | tables_list | 查询无目标值新表 |
| 12 | CSV 回归 | 200 | 20496 | 366 | 20862 | 11756 | inference_get | 读取推理状态 |
| 13 | CSV 回归 | 200 | 20951 | 599 | 21550 | 16946 | inference_update | 沿用回归模型，审阅后预测并导出 48 行 |
| 14 | 网格原句 | 200 | 14478 | 568 | 15046 | 15078 | preprocess.operators、preprocess.operators | 读取两个算子 |
| 15 | 网格原句 | 200 | 18860 | 595 | 19455 | 17530 | — | 文字回复，未写入 |
| 16 | 网格原句 | 200 | 18705 | 1788 | 20493 | 50159 | draft_update | 修订 2 同时保存网格、SG、SNV |
| 17 | 网格原句 | 200 | 20047 | 274 | 20321 | 10191 | draft_update | 修订 3 更新范围，121 点 |
| 18 | 网格口语 | 200 | 14456 | 872 | 15328 | 23729 | preprocess.operators、preprocess.operators | 请求两个算子 |
| 19 | 网格口语 | 200 | 14619 | 271 | 14890 | 9501 | preprocess.operators、preprocess.operators | 补调后该轮共读回两个算子，无写入 |
| 20 | 网格口语 | 200 | 18707 | 1056 | 19763 | 32049 | — | 文字回复，未写入 |
| 21 | 网格口语 | 200 | 18907 | 660 | 19567 | 21466 | — | 补参数后仍未写入 |
| 22 | 网格口语 | 200 | 19109 | 246 | 19355 | 8124 | draft_update | 修订 2 一次保存组合，121 点 |
| 23 | 插话纠正 | 200 | 14480 | 1105 | 15585 | 30123 | draft_update | 修订 2 保存网格、SG、SNV |
| 24 | 插话纠正 | 200 | 15844 | 100 | 15944 | 4949 | workspace.current | 插话查工作台 |
| 25 | 插话纠正 | 200 | 15891 | 526 | 16417 | 23944 | datasets.list | 继续核对图片 |
| 26 | 插话纠正 | 200 | 16472 | 75 | 16547 | 4390 | — | 只读回答，记录不变 |
| 27 | 插话纠正 | 200 | 16197 | 138 | 16335 | 4325 | draft_update | 采用最后给出的窗口 7，修订 3 |
| 28 | 超时恢复 | 200 | 15430 | 380 | 15810 | 14020 | — | 恢复未完成，误把二阶平滑当求导，停在修订 1 |
| 29 | 参数恢复 | 200 | 15620 | 443 | 16063 | 14086 | draft_update | 恢复并保存 SG、SNV，修订 2 |
| 30 | 错工具恢复 | 200 | 15413 | 318 | 15731 | 8637 | draft_update | 恢复并保存 SG、SNV，修订 2 |
| 31 | 纯文字恢复 | 200 | 15411 | 212 | 15623 | 5915 | draft_update | 恢复并保存 SG、SNV，修订 2 |
| 32 | 假完成恢复 | 200 | 15408 | 335 | 15743 | 9323 | draft_update | 恢复并保存 SG、SNV，修订 2 |
| 33 | ROI 初测 | 200 | 10053 | 418 | 10471 | 9691 | workspace_training_prepare | 显式模型与 no_defaults 同传，校验失败，零方案 |
| 34 | 查后改 | 200 | 14583 | 358 | 14941 | 10202 | draft_update | 已有上下文可读，直接移除 SNV 并加 SG 7/2，修订 3 |
| 35 | 超时复测 | 200 | 14688 | 237 | 14925 | 9868 | draft_update | 复测补齐 SG、SNV，修订 2 |
| 36 | ROI 复测 | 200 | 9978 | 328 | 10306 | 8873 | workspace_training_prepare | 一次保存 18 图完整方案，修订 1 |
| 37 | 单参 | 200 | 22198 | 113 | 22311 | 4714 | draft_update | 只改潜变量为 4，修订 2 |
| 38 | 口语 PLS | 200 | 23895 | 500 | 24395 | 13997 | draft_update | 口语改回 3，修订 3 |
| 39 | SVM 预览 | 200 | 25640 | 199 | 25839 | 7573 | draft_get | 只读当前配置 |
| 40 | SVM 预览 | 200 | 25756 | 398 | 26154 | 14127 | — | 回答 SVM 影响，修订仍为 3 |

</details>

### 7. 实际落库和验收边界

- **真实模型，场景 1、2、4、6**。ROI 复测用原句。首次调用得到 `experiment_dialogue` 修订 1，18 张已保存标注，按文件夹核对 pe、pet，区域均值、按区域评价、每类无上限，PLS-DA 潜变量 3。合成传感器原轴为 1000–1700 nm，间距 50 nm，保留 1100–1600 nm 的 11 个通道。没有擅选无测试模式，没有启动训练或寻优。修订 2 只把潜变量改为 4。口语改回 3 后修订 3 的文档与首版相同。SVM 预览只查不写，整条记录不变。
- **真实模型，场景 3、5、7**。原句三轮中，第二轮已保存中间组合，第三轮按新范围增量更新。口语组在第三轮一次写入。最终轴均为 1000–1600 nm、步长 5、121 点，SG 窗口 5、多项式 2 阶、导数 0、间隔 5，后接 SNV。查后改用已提供的当前方案直接去掉 SNV 并保存 SG 7/2/0，未额外调用读取工具。插话查工作台不写入，纠正后只把窗口改为 7。另用脚本验证未补完参数时插话、取回原目标与最新更正，以及显式无测试后 `_config` 的 121 点实际输入。寻优仍用 `training_only=True`，正式只拟合用 `test_usage='none'`。
- **混合验证，场景 8、9**。在已建方案后脚本注入超时、参数错误、错工具、纯文字和假完成，先本地恢复，再由真实模型续办。最终均保留原划分且修订 1→2，未重建或训练。另用脚本和真实本地服务验证保存前传输失败不写入、保存后断流、同请求重放、全新 Python 进程打开同一库恢复、训练与寻优受理后断流不重复提交。没有人为切断生产网关。
- **真实业务，场景 10**。脚本模型驱动 ROI 标注导入、配置，将 18 图中的 2 张预留，仅用 16 张正式拟合。归档读回 11 个原始通道、区域均值、潜变量 3、无测试集及非空模型文件。重复确认返回同一任务。预留图沿用该模型，必要时用现有操作关闭前景筛选，预测 ZIP 含两份 NPZ 和一致的结果编号。CSV 分类与回归由真实模型规划，按来源留出三分之一，种子 0，32 训 16 测。正式归档后核对同一模型，预测新表并读回 48 行。以上确认由测试提交真实 UI 动作，实际运行后端任务并检查文件，没有人工操作桌面。
- **负例**。数量不符、目录类别不符、参数非法、范围无可用通道均未留下默认方案。相同参数不增版。普通撤销可恢复前一版，损坏的 CSV 快照拒绝恢复。旧审阅不能提交新版本。多模型同目标、物理量差异、更换测试表、无真值结果等沿用前两轮的业务回归。

### 8. 测试与验证范围

- 当前虚拟环境分批运行并定向复测失败项。指定的 11 个离线 Python 文件共 212 项通过，另有 `test_a03_experiment_submission.py` 受理后断流 2 项通过。分组为单循环 92、当前契约 11、编辑 32、ENVI/CSV/恢复两组共 43、训练选择/恢复与划分/工作台/只训练和区域推理共 34。修正旧夹具时改为真实会话日志授权、按保存的候选 ID 采用、独立确认，以及按结构化回执断言。不以硬编码口令建方案。结果为开发期间分批合计，未在最终文件上整批重跑。
- `test_agent_live_planning.py` 选择 12/19 项，首批 10 通过、2 失败，失败两项复测通过，逐次计量见上。其余 7 项、完整 Python 仓库、真实用户项目、桌面人工视觉检查、真实网络断开和操作系统级强杀未验。
- 额外跑 `test_experiment_conversation.py` 和 `test_band_aggregation.py` 有 38 通过、29 失败。用开工备份还原对应生产模块做同组对照，失败节点集合相同，涉及历史对话授权夹具、部分参数保存和就绪断言等。保留失败记录 `edit2.log`、`original.log`，未为这两组放宽授权或宣称全库通过。
- Node 首次运行有两个测试进程未自然退出。结束本轮残留进程后以 `node --test --test-force-exit --test-concurrency=4 tests/*.test.mjs` 全量复跑 248/248，零跳过。TypeScript、Vite 生产构建、Rust 离线锁定测试 143/143、OpenAPI 和资源清单（1,130 条 SQL）校验及 `git diff --check` 通过。资源清单有 Git 换行格式提示。

### 9. 已知风险

模型仍可能重复查算子、漏传数量或把平滑阶数理解为求导，结构化数量校验依赖模型传入 `expected_count`。真实首批已出现两种失败，已修正原图基础参数冲突并明确 SG 阶数含义，复测不代表任意表述都稳定。显式选择模型时使用该模型基础参数再应用用户设置，`no_defaults` 单独用于只接入数据。文件夹类别必须能与标注核对，不会静默重标。不同原轴仍需原有对齐参数。无效首稿可能产生未被方案引用的临时掩膜，未做全盘清理。长 ROI 对话单次输入仍可超过 25,000 Token。强制退出的 Node 测试仍需排查句柄生命周期。

### 10. 第四轮从哪里接手

先只读核对并备份三轮合并后的未提交工作区。按 `.runtime/delivery-simplification-0d30425/implementation-plan-c6c7c52.md` 第四轮，从 `src/components/assistant/AssistantBar.tsx` 附件和 `useSession.ts` 正文、光标开始，按项目和会话保住同窗口未发内容。先跑 `tests/session-switch.test.mjs`、`tests/chat-drop.test.mjs`，确认切回恢复、跨项目隔离、结果不抢输入。再处理 `ProjectWelcome.tsx` 当前任务主操作、`AutoChatResults.tsx` 已保存和未核查图片交接、`SamplingCard.tsx` 实测值与确认分离、关闭方案和停止任务的差别。复用 `TrainingSelection.tsx`，不因只保存了部分图片就缩小用户指定的全批范围。

## 2026-12-26 实际优化第二轮 · 选模型、核对光谱与解释结果

在主目录 `master` 接续第一轮。开工只读核对 HEAD、origin/master 和远端 master，均为 `c6c7c521bcb7fff8719bfa981ea358cb160ceebf`。当时 33 个已修改、3 个未跟踪，无暂存。开工差异和 36 个文件原件保存在 `.runtime/round2-c6c7c52/round1.patch` 与 `before/`。没有拉取覆盖、另建工作树、提交、推送或重置。以下仅记录第二轮增量。

### 使用路径与根因

1. **从项目光谱表预测**。原先倒序遍历归档，首个波长和组织方式匹配的模型就会被选中。现在按项目检查全部候选，按目标、名称、类型和编号稳定排列。唯一候选且物理量可核实时直接出方案。多候选在同一张卡内按“判断样品类别”和“预测目标（单位）”分组，一次点击即可选定具体模型。名称相近时可对照模型类型、短编号、评价来源和效果。无候选时说明原因，可点“更换输入”。从聊天结果、历史模型或项目结果开始时沿用所选模型，不按时间重选。无需输入 UUID 或补发消息，正式运行仍确认一次。
2. **核对训练表、测试表和预测输入**。`csv_store/chat_import.py` 和 `store.py` 已保留原始声明，信息在冻结训练输入时丢失。沿现有快照保存物理量、数值阶段、数值单位、缩放与偏移、源波长单位、已有处理步骤及变换指纹。实际波长用 nm 核对，另保留输入组织方式、拟合管线和回归目标单位。训练摘要与核对卡都显示双表差异，可直接更换测试表，保留训练表和模型参数，旧修订失效。预测时已知冲突退出自动候选，手动指定则展示差异和换表入口。无静默转换，遇到已声明吸光度又要求做吸光度变换时拒绝重复处理。旧模型缺声明显示“未记录，无法核实”，仍能查看和手选。
3. **查看和导出结果**。原来任务排队时缺少类型，界面又复用分类文案。现在提交时保存任务类型，类型未知显示“训练任务”。训练拟合、寻优交叉验证、开发验证、独立测试和新数据预测按实际依据标注。分类展示类别和统计，有匹配真值才给评价与混淆矩阵。回归展示目标、单位、预测分布，存在实测值时给出残差（预测减实测）。新数据评价注明实际参与条数和独立性未核实。光谱表和矩阵预测可查看 HTML，ZIP 内的报告、结果 JSON、逐文件 CSV 与 NPZ 对应同一次运行，回归另含汇总 predictions.csv。

### 文件与合并项

下表后端相对 `src-python/spectrumagent/`，前端组件相对 `src/components/`。

| 文件 | 实际改动和删减 |
| --- | --- |
| `experiments/csv_training.py`、`schema.py`、`conversation.py`、`study.py` | 复用现有清单和可选的光谱声明。训练、寻优、归档和预测共用光谱摘要与差异比较。删除双表摘要各自拼接的分支。 |
| `experiments/archive.py`、`csv_inference.py`、`inference_dialogue.py`、`inference_presentation.py` | 合并业务目标、效果摘要、候选筛选和排序。去掉按时间翻页取首个模型，方案展示复用已读元数据。候选留在未选模型的草稿，执行配置不带候选。 |
| `experiments/tasks.py`、`results.py`、`report.py`、`inference.py`、`inference_report.py`、`project_results.py`、`spectral_viewer.py` | 统一任务命名、评价来源、回归指标文字和混淆矩阵。复用现有指标计算与归档核验，汇总回归 CSV 不再重读预测 NPZ。逐条浏览支持实测值及残差。 |
| `agent/experiment_flow.py`、`experiment_prompts.py`、`inference_flow.py`、`tools/experiments.py`、`ui_actions.py`、`api/openapi.json`、`src-tauri/src/agent_ui_action.rs` | 训练与预测回执按真实任务说明。给既有 csv_start_training 加可选修订号，换测试表时核对来源与修订。继续使用 inference_from_csv，不新增意图识别或确认流程。 |
| `assistant/PredictionPicker.tsx`、`AssistantBar.tsx`、`InferenceDraftCard.tsx`、`ui-actions.ts`、`api.ts` | 共用按需读取的项目表选择器，训练换测试表、预测换输入和分目标选择都复用结构化动作。 |
| `assistant/ExperimentHistory.tsx`、`ExperimentResults.tsx`、`ExperimentTaskCard.tsx`、`StudyLeaderboard.tsx`、`InferenceResultsView.tsx`、`InferenceTaskCard.tsx`、`project-results/ResultDetail.tsx` | 聊天与项目结果共用预测摘要，去掉无条件分类提示。历史效果、寻优排名和报告按实际任务显示。 |
| `docs/project-scope-inventory.md`、本文件 | 同步资源索引和交接。第一轮选择器及其测试仍是未跟踪文件，后续提交时注意纳入。 |

### 验证记录

- 在隔离项目使用合成数据真实训练并运行 PLS-DA 和 PLSR。分别先建分类和回归模型，同一无标签表都得到相同目标列表，唯一模型直接出卡，手选较早的模型未被替换。另测同目标两份 PLSR、同轴反射率与吸光度、换表后旧修订、μm 至 nm 波长对齐、缺物理量旧归档、不同目标单位及重复吸光度变换。
- 有真值测试每种任务各 48 条，从实际 ZIP 读取 CSV、NPZ、HTML 与 JSON，复算分类准确率、回归 RMSE、残差和逐文件预测均值。无匹配真值不生成预测评价。覆盖三入口回调、归档原会话后预测及导出、预留整图、空间留出、NPZ/MAT、ENVI、大包流式导出、项目结果和逐条浏览。
- Python 分批通过 **171 项，最终失败 0**。按 collect.log 去重，CSV 链路与统一工作流 54 项、推理与结果及动作 74 项、项目结果与训练选择及留出和回归工作流 31 项、交付与预测浏览 8 项、旧回归快照新数据推理 4 项。排除 1 项依赖本机真实 egg 数据的用例。修复后定向复跑，未跑整个 Python 仓库。Node 全量 **248 通过，0 失败，0 跳过**。Rust 离线锁定依赖测试 **143 通过，0 失败**。TypeScript、Vite 构建、OpenAPI、资源清单 1130 条 SQL 和 git diff --check 通过。
- 改动的测试在 `tests/` 下，包括 `test_agent_csv_chain.py`、`test_csv_unified_workflow.py`、`test_experiment_inference.py`、`test_spectral_viewer.py`、`test_experiment_delivery.py`、`model-prediction.test.mjs` 和 `regression-workflow.test.mjs`。首测暴露训练文字摘要漏掉差异，已合并摘要生成。修正旧表头断言、报告按钮的类型判断、绕过确认的浏览夹具以及取消测试模拟函数缺少 by_region 参数的问题。日志见 `.runtime/round2-c6c7c52/`，包括早期失败与复测。Starlette 测试客户端弃用警告及前端测试 WebSocket 端口 24678 占用提示未影响测试结束。
- 项目网关真实 LLM 请求 **0 次**，输入 **0**、输出 **0**、总计 **0 Token**，无逐次调用记录。使用离线脚本模型验证动作，无网关和供应商配置变更。未做桌面 GUI 人工实测或真实业务数据精度验证。

### 已知边界

- 普通物理量冲突在手动指定时仍可确认执行，科学有效性需用户判断。声明缺失或错误、未记录的预处理以及实物样品独立性无法仅由波长或字段证明。未对旧归档补写声明或重算历史指标。
- 自动评价限于项目表内声明完整且可匹配的真值。分类按类名映射，回归核对目标列名、单位和有限数值。名称与单位相同仍不能证明测量条件一致。外部单文件、矩阵和新图像不推断真值，混合输入只按匹配部分评价。大项目候选要遍历校验归档，本轮未做大规模耗时基准。

### 第三轮接手点（尚未实施）

1. 从 `agent/tools/experiments.py::DraftUpdate` 和 `tool_catalog.py::snapshot` 对齐有序 `preprocessing_edits`，入参兼容旧单项。核对提示词与工具定义，先测一次修改多个步骤。
2. 在 `agent/workflow.py` 检查 `recovering_edit`、`needs_proposal`，让明确的普通修改沿现有授权与修订保存一次。保留预览、放弃和重置语义。
3. 从 `training_handoff.py` 的已选图、范围和标注出发，经 `workspace_training.py` 与 `experiments/conversation.py` 一次保存有效 ROI 初始配置，区分训练、测试、仅推理图片。
4. 区分原始轴 crop 与重采样 grid，保留原轴。用 `experiment_receipts.py`、`draft_actions.py` 和前端结果卡按真实回执展示已保存、未变和部分未生效。

## 2026-12-26 实际优化第一轮 · 模型预测与结果导出

本节是实施计划 `implementation-plan-c6c7c52.md` 的 1.1–1.4，独立于下方 12 月 24–25 日的对话重构轮次。开工只读核对主目录 master、origin/master 和 GitHub master，三者均为 `c6c7c521bcb7fff8719bfa981ea358cb160ceebf`。保留原有未跟踪的 `docs/end-to-end-ux-review.md`。直接在主目录修改，未迁入旧工作树整份文件，未提交、推送或重置。

### 用户路径和实际改动

1. 聊天训练结果、历史与模型、项目结果都用同一结果组件。点“用此模型预测新数据”，选项目 CSV，就能核对沿用已拟合预处理和波长要求的方案。选表前关闭或取消文件对话框不会提交动作。选表后无需再输入模型编号、补发消息、选择模型或回到来源聊天。保留一次正式确认。
2. 新文件和目录继续支持 CSV、NPZ、MAT 及适用模型的 ENVI。文件对话框单次可选 1–20 个文件，目录应使用同类数据。矩阵沿用常规字段 `X` 和 `wavelengths_nm` 作为初值，仍由输入检查核对。缺少映射或波长时需要补齐。预留图片从实验读取，空间留出从模型归档绑定原图和区域，均不要求手填路径。
3. 结果页共享效果查看、HTML 报告和报告与指标 ZIP。含逐样本输出的预测 ZIP 从对应预测结果导出，ENVI 结果还提供报告。无活动对话时，查看项目结果无需恢复来源对话，准备预测或实际保存文件时复用现有全局会话初始化。历史列表依赖有效会话，等项目和会话状态就绪后再初始化。

| 位置 | 修改和删减 |
| --- | --- |
| `src/components/assistant/ExperimentResults.tsx`、新增 `PredictionPicker.tsx`、`SpectralTablesPanel.tsx`、`assistant.css` | 把操作移到结果顶部。按需加载项目 CSV，复用光谱表列表接口和标签。读取时核对实验身份，显式发送模型号与表号，删除项目视图隐藏导出的条件和两套导出分支。 |
| 同目录 `AssistantBar.tsx`、`ExperimentTaskCard.tsx`、`ExperimentHistory.tsx`、`useSession.ts`、`src/screens/S01.tsx` | 删除模型专用的预填句子、`prepareInference` 和逐层传递的 `onInfer`。附件随会话保留，页面卸载与创建首个全局会话不清空输入。实际切换会话、项目或引擎时清理附件。恢复会话后复核当前选择，避免延迟响应串项目。 |
| `src/components/project-results/ResultDetail.tsx`、`src/components/assistant/InferenceTaskCard.tsx` | 复用归档实验导出和预测导出组件。选定数据才进入对话，使用当前项目的有效会话。去掉回归结果上的分类提示。 |
| `src/components/assistant/api.ts`、`ui-actions.ts`、`src-tauri/src/agent_ui_action.rs`、`src-python/spectrumagent/agent/ui_actions.py`、`agent/inference_flow.py` | 复用 `inference_from_csv`、`inference_from_reserve`，补齐文件和空间留出的结构化动作。合并入口分发和方案展示，沿用现有权限与确认。未新增意图解析、模型调用或 Agent 流程。 |
| `src-python/spectrumagent/experiments/archive.py`、`results.py`、`inference_dialogue.py` | 复用空间留出统计及原图核验。指定模型时校验归档身份，跳过候选排序。将三处重复的方案写入统一到 `replace_document`，保留归属、快照、修订、运行中保护及旧确认失效。查看已提交结果时仅清除该次同修订的待重开请求。 |
| 同目录 `inference.py`、`inference_report.py` | 旧结果导出时状态检查和读取结果曾重复读清单、配置。一次读取中合并核验，打包复用该次已校验的配置字节，保留模型身份、摘要、文件清单核验及大文件流式写入。 |
| `src-python/spectrumagent/api/openapi.json`、`docs/project-scope-inventory.md`、本文件 | 更新动作契约、SQL 资源清单和交接记录。 |

### 验收证据与失败排查

- 前端三个入口原先缺少直接选表按钮，新用例在修改前均失败。新增 `tests/model-prediction.test.mjs` 用不同的实验号和模型号断言各入口真实回调，三处发出同一组模型号、表号，导出绑定同一实验号。覆盖取消、切项目后迟到的文件选择、预留图和留出区。更新 `tests/ui-actions.test.mjs` 禁止恢复预填句子，`tests/session-switch.test.mjs` 验证无会话时只建一次并保留文字、附件。原 `tests/project-guidance.test.mjs` 仍要求旧版单一标注入口及两页相同的提示，已按现有自动、手动入口分别验证，保留两页可发送和欢迎页快捷键提示断言。
- `tests/test_agent_csv_chain.py` 先训练分类模型，再加入同波长的更新回归模型，归档来源对话。通过项目详情、会话请求、数据库和 HTTP 下载核对所选模型摘要、表号、指标、HTML、ZIP 配置和预测 CSV 原始字节。打开方案产生 0 条用户文本、0 次 LLM 请求、0 个任务。错修订无效，正确确认后用相同和不同请求号重放，数据库仍只有 1 个成功任务。交换表和模型、跨项目操作均被拒绝。
- `tests/test_project_results.py` 旧夹具直接提交缺少正式授权，已保留未授权拒绝断言，再走文件选取、审阅和正式确认。`tests/test_experiment_inference.py`、`tests/test_train_only_and_region_inference.py`、`tests/test_ui_actions.py` 覆盖运行中保护、两张原图八个空间区域、ENVI 文件和非法动作。
- `tests/test_inference_draft_lifecycle.py` 旧脚本仅展开工具就期待绑定输入，改为实际检查输入。回归暴露了“查看上次结果”后仍保留重开请求的问题，已修复。`tests/test_inference_report.py` 旧夹具缺少真实模型和归属，Windows 长路径也漏计读取次数。补足归档证据、统一统计路径后，修复了重复读取，保留篡改检测与读取次数断言。

| 最终检查 | 结果 |
| --- | --- |
| Python 虚拟环境，隔离项目、合成数据，日志在 `.runtime/round1-c6c7c52/` | 108 通过。CSV 链路 26、推理和实验结果 30、项目结果与训练选择及大包导出 23、报告与生命周期及动作 29。按相关性筛掉 24 项，未跑全库。Starlette 提示测试客户端依赖将弃用。 |
| Node 全部 `tests/*.test.mjs`、TypeScript `--noEmit`、Vite 生产构建 | 246 通过，无跳过。类型检查和构建通过。并行测试有开发 WebSocket 端口 24678 占用提示，测试退出码 0。 |
| Rust `cargo test --offline --locked --manifest-path src-tauri/Cargo.toml` | 131 + 11 + 1 共 143 通过。 |
| `scripts/update_api_schema.py --check`、`scripts/audit_project_resources.py --check`、`git diff --check` | 通过，资源清单核对 1130 条 SQL。 |

**模型用量与边界**　本轮真实大模型请求 0 次，输入 0、输出 0、合计 0 Token。没有逐次账单，未更改网关或配置。用脚本模型统计请求，实际训练并执行的是合成光谱数据上的业务模型。三入口由组件回调、会话测试、Rust 契约和 Python 实际执行分层验证。未启动原生桌面窗口逐一手点保存对话框，未使用真实项目数据。

### 下一轮从哪里开始

- 从 `experiments/inference_dialogue.py::prepare_csv` **未指定模型**的分支开始。表格优先入口仍可能受模型排序影响。唯一适用才自动选择，多目标或多模型时展示目标、单位、模型名与效果。保留本轮已选模型优先的回归。
- 沿 `csv_store/chat_import.py` → `experiments/csv_training.py` → `archive.py::model_metadata` → `csv_inference.py` 传递光谱物理量、单位与阶段。当前同轴不能保证反射率和吸光度一致，未解决手选组合的物理量冲突，旧资产缺声明需明确提示。
- 统一 `inference_dialogue.py`、`project_results.py`、`ResultDetail.tsx` 的分类和回归说明，验证创建顺序、有无真值和旧模型。跨会话分别恢复输入、训练改参、ROI 一次性配置和 Agent 主循环精简留给后续轮次。

第二轮更新于 2026-12-25，详见文末。首轮记录于 2026-12-24。接手基线为 master 的 af2398c，另有 20 个已修改文件和三份未跟踪的立项、评审及修复文档。上一轮的工作与本轮修改都保留在本地。接手时先看工作区差异和 [在线规划说明](agent-model-planning.md)。

## P0 调用链核对

1. SessionHistory.execute 持久化原始输入、请求身份和中断状态。StateMachine.message 绑定项目、活动会话、操作对象和卡片。授权校验依赖真实请求，直接调用 machine.message 的历史测试缺少请求控制对象。
2. state、router、task_commands 先处理显式确认、任务停止与对账。data_intake 还处理本地路径、表单和离线导入。training_handoff.intent、preprocess_intent、sam_intent、foreground_intent 的一般意图入口已主要限于离线或带对象的控制，试算和采用时仍有参数证据校验。task_intent.hint 不是普通在线请求的前置分类器。
3. annotation_planner 为主循环创建带版本的候选上下文。annotation_dialogue 与 automatic_dialogue 校验对象、生成预览并单独处理确认。automatic_chat 仍接收部分桌面文本快捷命令。画布授权、批次范围和参考样本条件仍有原文判断。
4. workflow.generate 每轮刷新事实，通过 SingleLoop、ExperimentContext、ToolOffer 和 tool_policy 选择可见工具。模型调用 tools.enable_kit 展开更多定义。query_plan 分离只读批次，调用前 Scope 和 Edit 校验权限、对象、版本。experiment_receipts 负责卡片及结果。conversation 和 session_history 负责历史投影及回放，llm 是模型网关。

### 本轮已处理

- 模型提交比本轮已绑定版本更大的草稿版本号时，记录版本冲突和最新修订，允许一次只更正版本号的工具重试。旧修订、并发改稿、额外改名、提案确认等仍受原校验保护。工具未展开时先返回套件和实际修订，再由模型重新选择。
- 新增或整组指定 SG 时，工具在复核前将省略的导数阶数明确为 0。局部更新沿用原阶数。真实网关复现过仅回归调用省略导数阶数的情况，后端此前保存了不完整草稿。窗口、拟合阶数和波长间距保留原校验。
- 根据真实工作台选择与可查看修订投影 experiments.draft_get。项目表和其他非工作台草稿只展示空参数读取，避免模型拿工作台参数咨询工具查 CSV。工作台保留 query，工具注册和服务层权限不变。版本号纠错期间只提供原编辑工具。

- 在线建标签不再把逗号后的其他要求当标签。模型选择 labels.plan，服务检查名称来自原文、对象和确认卡。离线、空表单及带 intake_id 的动作保留。
- 可先读数据集目录、工作台、算子，再独立预览标注或试算。暂存本轮查询状态，避免提前覆盖待验证的会话快照。混合批次不重放写入，单独参数咨询仍为只读。
- 纯文本回复不再凭空给出任务成功状态。未执行写入时检查模型输出中的本地确认口令和部分无依据的完成声明。该检查只作用于输出，不能证明任意自然语言声明都正确。草稿补调仍只允许生成提案。
- 移除没有调用方的固定句式编辑器。波段候选在 Rust、TS、Python 统一为 A、B、C。
- 修复同批展开套件和查询时展开请求被丢弃的问题。只处理原始可见范围内校验通过的发现调用，扩展后的工具下一轮生效。增加冷启动项目表清单，区分光谱表和工作台原图。将预处理算子查询加入混合查询批次，沿用套件的默认适配器。只读核实后不接收顺带关闭训练草稿、取消寻优或丢弃工作台候选。
- CSV 非等距轴上 SG 缺参时不再只写入 SNV。上下文增加等距标志和当前网格。已重采样数据续改范围时，如果 crop 产生的首通道偏离请求起点，在写入前反馈实测端点，模型可重选同范围 grid 或坚持原通道裁剪。仅允许这个范围的同一步长、方法和其他参数，拒绝附带改名等无关操作。没有授权任何训练。
- 推理回执明确区分字段齐全和可执行性已核验。历史敏感字段若碰巧含长编号，仍交给已有网关拒绝并记账。测试覆盖两种出域模式和旧会话回放。
- 仅在当前项目有光谱表或对应工具组已展开时展示表清单。成功读取后展示建稿等关联工具，模型自行决定下一步。按已核验的 CSV 元数据计算实际分组依据，沿用训练服务的优先级。样品、来源、批次、逐行和无法核实分别返回 confirmed_sample、source、batch、row、空值。模型只能看到分组类型，无法看到成员身份列。
- 已打开归档且尚无训练文档时直接展示编辑工具。增加归档解释、恢复、修改、重新确认训练、推理历史恢复验证。保留项目数据库重启后能读回结果。删除临时测试库并用其他项目启动时拒绝读取原项目结果，不能用旧文件替代归属证明。
- 无图片选择且旧范围过期时，项目级标签的预览、发布、确认统一校验作用域，避免旧图片范围拦截。若有选择仍绑定原选择。直接导入和先预览两种入口各用 11 张图验证，确认标签后无像素写入。工具名纠错与预览参数纠错分开计次。
- 推理在线入口不再根据“刚才”“上次”等词自行指定最近的归档。model_references 分开提供焦点和本会话训练归档，需要其他模型时可查 history_list。实际归档核对通过的显式 UUID 仍可绑定。此前旧默认项目允许部分历史编号进入归属检查，仅检查归属无法区分模型与表，现在还会核对成功归档。模型混用表编号和模型编号时，在创建草稿前反馈具体字段，允许纠正。已提交推理再给新文件时，按新草稿独立编号，避免 I1 仍指向历史输入。

### 仍需处理

- 标注映射、自动方案、SAM 带入和画布模式仍有本地措辞依赖。逐个分离模型选参和后端范围校验，保留拒绝、越权及过期回执负例。桌面快捷命令应逐步改成带对象的 ui_action。
- 专用编辑器、归档恢复及部分预览仍会提前结束。多目标请求需要继续验证跨卡片恢复。不能把上一批被丢弃的写入或上次会话的确认当作新授权。
- 工具发现和前端能力尚未完全对齐。手工核查、正式保存、训练和推理确认保留用户操作。继续检查分组详情、重新选择旧草稿、导出及异常恢复的模型入口。

## P1 业务与 P2 验证

项目 CSV 支持由同一次 csv_training_prepare 提交表编号、测试比例及随机种子，复用原有按组划分、用途记录和快照检查。写入事务重新验证授权，写入后回读活动修订。新增 tests/test_agent_csv_chain.py 覆盖分类与回归，合成表 48 行，32 行训练、16 行测试。核对分组互斥、种子 0、重放幂等性、SG 和 SNV、人工确认、训练任务、归档和新表 48 条预测。这里使用脚本模型、真实工具和临时项目，未使用公司试点数据。

真实模型使用桌面已配置的 DeepSeek-V4-Flash 和临时合成项目。tests/test_agent_live_planning.py 仅在显式设置 SPECTRUM_AGENT_LIVE_ROOT 时运行，通过项目网关读取桌面配置，不在项目内保存密钥。校验最终草稿中 1000–1600 nm 共 121 个通道、步长 5 nm、SG 窗口 5 二阶、SNV 以及未启动训练。模型有随机性，以下各轮在不同修订上运行，不能合并为完成率。

| 记录 | 结果与后续 |
| --- | --- |
| live24b | 原句和口语改写首次均通过 |
| live24c | 分类、回归建稿通过，两个三轮对话失败。核实到 SG 被静默丢弃、后续错改 SNV，以及裁剪后起点偏差 |
| live24d | 两组三轮仍失败。一组未提交有效变更，一组起点为 1000.5 nm |
| live24e | 修改网格回执后，两组三轮及回归建稿通过。分类请求将展开套件和工作台查询同批提交，原逻辑丢弃展开请求，未找到表 |
| live24f | 两组三轮及分类通过。回归查询后只要求文字确认，未建稿 |
| live24g | 两组三轮及回归通过。分类把 sample_grouped=false 当成没有来源组。由此补齐清单 group_kind |
| live24h | 分类、回归和插话纠正三项通过。插话查询工作台时不改草稿，含错别字的更正从 9 改为 7，保留其他配置。此批尚未补充分组字段 |
| live24i | 补充分组依据后五项全部通过，含两种三轮改参、分类和回归建稿、插话纠正。合成项目，无正式训练 |
| live24j | 真实训练后的分类、回归推理规划两项通过。模型自行查表和配置推理，只生成可确认卡，没有启动推理 |
| live24k | 同一会话从查表、建稿到推理导出，分类通过。回归的 SG 步骤缺 derivative，测试在训练前终止 |
| live24l | 修复 SG 默认值后两项均通过。分类、回归分别按来源分组，种子 0，32 行训练、16 行测试，使用各自训练归档对新表预测。读取导出 ZIP 核对运行编号及各 48 条非空预测 |
| live24m | 口语改写、插话纠正通过。原句第三轮错误调用工作台专用 draft_get(query) 和 tasks.observe，未修改 CSV 范围，实际起点仍为 900.5 nm |
| live24n | 收窄非工作台草稿查询定义后，原句、口语改写、插话纠正三项通过。最终网格逐点检查，插话时无写入，纠正后只有窗口变成 7。未启动训练 |

完整链路用例 test_live_csv_roundtrip 由真实模型选择查表、建稿、改稿和准备推理的工具。测试程序在核对版本和复核令牌后分别模拟确认训练与确认推理，导出调用业务服务。数据由测试夹具发布到临时项目，未覆盖自然语言导入、用户实际点击桌面界面或自然语言触发导出。

## 分批回归

- finalagent24a 八个后端模块共 154 通过、1 失败。新增 SG 默认值用例没有先划分数据，草稿正确保留为缺项状态，未产生训练确认。补上真实划分后 revision24d 的 12 项通过，含一阶导续改、版本纠正、并发改稿与恢复归档。
- inference24restart2 六项通过。messages24e 复测 15 项通过，覆盖历史归档、训练与推理草稿、ENVI 和 NPZ 输入绑定、只读元数据、确认提示和跳过确认的拒绝。仍有未复测的旧入口。
- finalagent24b 模型规划、草稿复核和 CSV 分类回归链路 87 项通过。此批早于最后的工作台查询定义调整。workspace24b 工作台及版本纠错 8 通过、1 失败，寻优测试错误地按结构化返回值解包了普通返回值。workspace24c 修正后发现旧测试仍期望寻优期间只展示旧核心工具，当前审批状态允许查看任务和结果。

- workspace24d 在收窄工具定义后 15 项通过。覆盖工作台与 CSV 查询参数差异、12 张图按编号划分、未指定范围时先追问再建稿、寻优预览失效及取消、按预览编号确认并等待寻优成功、归档与推理状态保留、并发更新和网格续改。寻优工作线程在测试内等待工具清单采集完毕再继续，避免完成速度影响断言。最新 OpenAPI 隔离应用快照和 git diff --check 均通过。
- p0final24 覆盖模型规划、编辑复核、CSV 链路、分组、工具策略、自动标注，共 97 项通过。此批在最后一轮套件混合查询修改之前运行。
- p0egress24final 两种模式的网关子进程契约及纯文本回复相关测试共 11 项通过。OpenAPI 隔离应用快照检查通过。
- Rust 离线测试 128、11、1 三组通过。Node 定向 47 项通过，较大范围运行 221 通过、12 失败，仍需逐项比对桌面交互契约。
- 早期广范围 Python 运行存在旧工具组、确认、会话绑定和界面文案断言失败。尚未全绿，不能把所有失败归类为历史问题。已逐步将直接调用旧入口的测试改为真实会话及带版本的确认，并保留拒绝绕行的负例。
- p0chat24r 旧主循环和标签联合回归早期 71 通过、32 失败。后续复测通过其中的标签、冷启动、推理、归档、版本纠错、工作台划分和寻优等用例。未重跑整批，不能据此推算当前剩余失败数。待查工作台建稿的旧二次确认、实物评价、模型网关短编号、标签管理、旧寻优候选采用及接入选择等。
- p0last24 主流程和相关模块 101 通过、1 失败。p0extra24 推理与导出链路 33 通过、1 失败。两批失败为同一个归档再训练用例，已按当前卡片上的“确认训练”复测通过。p0labels24final 包含该用例、标签两条导入路径和错选工具重规划，26 通过。p0groups24 表元数据、建稿、完整训练推理与 ZIP 导出 12 通过，两类预测 CSV 均与原产物逐字节一致。
- p0status24 发现、只读请求、纠错、超时、无依据成功及确认等 23 项通过。inference24roles 归档与项目表选择、错误编号纠正、NPZ 继承和再训练 7 项通过。

## 接手顺序

1. 使用项目虚拟环境联合复测 tests/test_single_loop_agent.py 与 tests/test_chat_labels.py，按业务状态核对剩余失败。模型规划与 CSV 的定向基线为 tests/test_model_planning.py、tests/test_experiment_edit_review.py、tests/test_agent_csv_chain.py。日志按上表名称存于本机 .runtime 目录。
2. 真实模型需要能解密已授权的桌面设置。仅向网关发送临时合成数据的安全投影。对 tests/test_agent_live_planning.py 多次复跑，按每轮工具选择、草稿修订、参数和任务状态记录结果。具体分组与网格值必须读业务存储，不凭助手的文案判断通过。
3. 继续处理旧入口对带路径的多目标请求的截断、自动标注的措辞依赖、任务打断后的多草稿恢复和跨模块执行。优先扩展塑料高光谱分类与涤棉回归的真实数据验证，后续再扩展算法和正式验收。

运行 Python 测试时设置 PYTHONPATH 为 src-python 和 backend，每次指定新的临时目录。前端算子目录检查需设置 SPECTRUMAGENT_TEST_PYTHON 为项目虚拟环境解释器。不要把不同范围或重复运行的测试数量相加。

## P3 与 P4

暂未进行算法扩展或新增正式门禁。真实试点、NAS、独立离线包、全部指标溯源、正式测试隔离及适用域拒用仍待核验。

## 2026-12-25 第二轮接手与实测

以 af2398c 上的未提交工作区为起点，保留本地修改。以下日志均在 .runtime 下，分批结果有交集，不能相加。

| 范围 | 接手复测 | 修改后 |
| --- | --- | --- |
| 指定的十个 Python 模块 | r2base.log，207 通过、16 失败，失败均在 test_single_loop_agent.py | 分批复测见下文 |
| Node | r2node.log，221 通过、12 失败 | r2nativeallnode.log，233 通过、无跳过。并发曾遇 Vite 缓存目录 ENOTEMPTY，串行复核 |
| TypeScript | r2ts.log，退出 0 | r2measuredts.log，无诊断 |
| Cargo 离线测试 | r2rust.log，三个测试组分别通过 128、11、1 | r2nativerust.log，三个测试组分别通过 129、11、1 |
| 同请求查表、建稿、配置与重放 | 新增覆盖 | r2multi3.log，5 通过，含读回、超时、过期修订和重复建稿 |
| 合成 ENVI 塑料分类与涤棉回归 | 新增覆盖 | r2imgstudy.log，两例通过，含寻优、采用候选、训练、归档、推理及 ZIP 内容核对 |

### 工具与交互核对

| 桌面功能 | AI 入口和实际执行证据 | 边界 |
| --- | --- | --- |
| 导入、建标签、按文件夹映射 | data_intake、labels.plan、mapping.plan，合成目录 12 幅图 | 测试使用本地导入和确认，未证明全程在线自主导入 |
| 自动标注及复核 | automatic.plan、automatic.task，annotation_card 带 review_ref，三端校验范围、算法、极性、剪边 | 启动前不保存，复核后用服务提交并核对 12 条版本，未人工目视逐像素判读 |
| 光谱提取及项目表 | experiments.sampling_draft 与 sampling_confirm，5×5 块均值，96 行 32 波段 | 工作台回归可在确认卡按区域填写实测值并直接发布。另保留 CSV 再导入对照，尚不支持外部配对逐区填值 |
| 数据划分与预处理 | experiments.tables_list、csv_training_prepare、draft_get、draft_update，核对来源互斥、SG、SNV、VIP | 已核实建稿后可选继续配置，正式训练仍需确认 |
| 寻优、训练与归档 | study_prepare、候选采用、结构化训练确认，读取实际任务和归档 | 测试中确认由程序模拟，建稿不自动训练 |
| 推理与导出 | 新表 48 行，推理卡确认、后台任务、服务导出 ZIP，核对 run_id 与预测列 | 服务导出尚不等于 AI 自主导出或桌面文件选择 |

### 本地处理审查

- A、B 自然语言意图和参数。移除自动标注在线卡片控制短语分流，在线输入由主模型规划，离线仍可处理本地控制。保留的历史规则包括导入路径与模式、标注范围指代、SAM 试算引用及 request_recovery 中的续做短语，仍需逐步迁移。
- C 流程。将建稿后立即结束改为由模型请求继续，当前只支持已核实的 CSV 和工作台训练草稿。读回后可再改参数，禁止在同一授权内重建或训练。其他模块尚未全部连通。
- D、E 格式与安全。保留对象 ID、版本、工作区、确认令牌、枚举、类型、范围、请求重放与路径投影检查。自动标注按钮改传结构化动作。前端编辑器绑定活动卡和修订，过期卡不可执行。
- Node 使用渲染及模拟交互，Cargo 校验桥接，Python 校验接口和服务。没有将这些结果计作真实桌面操作。

### 回归根因与后续复测

- 原 16 个失败在 r2orig16.log 单独复测，10 通过、6 失败。r2originlatest.log 再测同一组为 11 通过、5 失败。r2finalsingle.log 整个单循环模块为 77 通过、5 失败。此前 r2singlefinal.log 的整个单循环模块为 73 通过、9 失败，之后修正了三个标签夹具。未将分批结果推算为全量通过数。
- 业务缺陷涉及工作台真实状态投影、无变化请求的未应用项、寻优建议和取消边界、未完成导入抢占后续消息。修正后以回执和实际状态核对。夹具补齐第二轮模型响应、真实预览修订和候选标识。未将孤立令牌恢复为有效授权。
- 单循环剩余 5 项。冷启动和普通工具组两例要求旧系统提示词、旧工具全集。工作台建稿两例要求先单独回复固定确认语，当前已授权请求直接建立可编辑草稿，正式训练另需确认。实物评价表单在单独的结果工具组内仅展示当前表单能力，相关用例现已通过。网关一例要求未展示的工具直接执行且不产生拒绝回执，当前先拒绝、展开再重选。保留原断言和这些失败。
- 其余九模块 r2restfinal.log 为 145 通过、1 失败。新增读回断言曾误置于相邻混合发现用例，导致 next_step 未定义，r2csvfinal.log 同样记录此问题。已移回对应测试。r2recheck.log 中混合发现、连续执行和模型上下文共 12 通过。 r2sgschema.log 中完整 CSV 链和五类恢复共 30 通过。
- 前端修复涉及工作流快捷操作、草稿编辑位置、活动卡授权、推理按钮和导入状态。Node 中途一次 232/233，原因是 TypeScript 将条件必填半径误作传输层必填字段。现让界面按钮约束剪边参数，传输层与 Python 保持一致。Rust 增加枚举、半径边界和错误类型检查。r2schema.log 的 OpenAPI 快照一致。
- r2imgfinal.log 加入指标核验后发现分类夹具没有请求可选的 weighted_f1。补齐草稿参数，保留原指标断言。r2imgverified.log 两例通过，验证模型文件、测试指标、归档 VIP 工具结果、推理及导出内容。寻优比较候选，采用后预处理可能随获选方案改变。

### 多轮执行与恢复

- continue_planning 由主模型在建稿动作中声明。建稿后重新读取数据库绑定本次修订，查询和写入混发时只执行获准查询，写入需重新提出。支持多算子批量查阅、已读去重、无调用回复再核对一次、错误参数一次纠正。过期修订、重建、越权或重复动作均不能代替用户确认。
- CSV 与工作台都在建稿事务内记录 agent_request_progress。recover_request_id 只核实既有草稿，不重新建稿或启动后台任务。压缩时从同一会话日志投影有限长度的历史用户目标，要求原请求未停止、工作区范围一致、活动草稿修订不变且空闲，不恢复令牌。后续编辑须走新请求授权。尚未实现任意任务图的持久化、自动续跑或跨会话恢复。
- r2live2 至 r2live7 使用已有 DeepSeek-V4-Flash 网关和独立合成项目。下表中的通过数按用例记录。网关调用和 token 按 llm_call 实际记录，各次调用独立。r2live1 无法读取沙箱外凭据，未调用模型。

| 日志 | 内容 | 通过/执行 | 调用 | token |
| --- | --- | ---: | ---: | ---: |
| r2live2 | 标准与口语 SG＋SNV 三轮、插话、否定、错字和改参 | 3/3 | 11 | 211341 |
| r2live3 | 两种组合表达及塑料图片，建稿后读回被拦截 | 0/3 | 18 | 211287 |
| r2live4 | 允许本次修订读回后，仍有重复查询 | 1/2 | 8 | 101617 |
| r2live5 | 混合读写、批量查询或仅文字导致配置未完成 | 0/3 | 17 | 208464 |
| r2live6 | 组合请求，口语表达只返回文字 | 1/2 | 9 | 117204 |
| r2live7 | 组合请求，标准表达曾只返回文字，经核实重试后实际更新 | 2/2 | 10 | 135813 |
| r2liveimg | 塑料图像，历史工作台查询影响保存状态判断 | 0/1 | 4 | 42712 |
| r2livefresh | 塑料图像，已能获取新状态，标注查询传入无效参数后未继续采样 | 0/1 | 10 | 110874 |
| r2livefaults | 先注入故障，再由真实网关接手恢复，逐项检查数据库 | 3/5 | 5 | 109136 |
| r2liveSGfields | 仅复测两次失败，网关两次均返回 HTTP 402 | 0/2 | 2 | 未返回 |

- 上表按独立请求记录。92 次有用量，合计 1,248,448 token。另两次 HTTP 402 未获得用量，已停止外部调用，不推算费用。仅使用隔离合成数据和已有桌面配置。
- 同一组合请求的两种表述在 r2live3 至 r2live7 共 4/10，最后一批 2/2，跨版本有波动。塑料图像四次尝试均未走完全链路，包含本地导入和模拟确认。后续已修复历史状态、标注回执计数和错误参数反馈，尚无最新版本在线通过证据。
- r2livefaults 中超时、错误参数、纯文字三项恢复成功。错工具后将平滑写为二阶导数，虚假完成后把二阶理解成求导而追问多项式阶数。已在工具字段中区分 polyorder 与 derivative，未用文本规则改写模型参数。脚本故障不代表真实故障发生率。

### 最新验证与边界

- r2uiwhole.log 中 UI 动作、自动标注、标签及主循环规划 108 通过。r2control.log 中 9 项针对混合写入和取消的测试通过。缺少后台任务引用的普通在线话语交回主模型，含任务指代、待选择任务、停止和对账的本地安全校验仍在。修改和取消同批提出时整批拒绝。
- 导入预览按钮改传 intake_preview_auto / intake_preview_folders，校验当前批次。自动标注操作、采样、草稿和推理分别沿用绑定当前对象的审阅入口。当前仍有导入路径、历史恢复、SAM 及波段试算的本地判断。
- 标注历史查询只提示重查，最新回执提供已保存、未保存和修改数量。混合查询的无效参数回执指出出错工具，保留成功结果，不向模型回显未授权参数。r2finalplan.log 中规划、当前契约、恢复和当时两条 ENVI 链共 56 通过。
- 采样增加 target_kind=regression。模型只开卡，逐区域数值及单位随本地 sampling_confirm 送到提取服务。不向模型发放测量字段。后端核对审阅令牌、固定标注和全部区域键，拒绝缺项、外部键、错误类型和重复提交。修改采样方案后需重新填值。已有分类表仍照常发布。
- r2measureapi.log 确认 OpenAPI 快照一致。r2measurednode.log 覆盖零值、小数、空值和无穷值，Rust 验证数值和令牌原样送达固定本机接口。前端渲染和模拟操作、Tauri 转发、Python HTTP、数据库断言及真实网关分别记录。尚未进行真实桌面点击、关闭重启或人工标注目视核查。
- r2nativeimg.log 共 8 项通过。三条 ENVI 链分别覆盖塑料分类、涤棉 CSV 关联对照和工作台涤棉直接回归。后者核对 12 个来源、96 条实测值、32 个波段、单位、划分互斥、寻优、正式训练、归档模型、VIP、48 条新预测和 ZIP。其余五项为脚本故障恢复，验证无重复建稿、无训练、划分不变及编辑修订递增。该批没有真实网关流量。
- 新增采样回归范围。r2measured.log 首次 15 通过、6 失败，含新增测试缺少 Path 导入、旧模块导入和直接提交推理。已补导入，外部图片用例先验证未审阅时拒绝，再通过实际审阅确认完成推理。r2samplingwhole.log 单独测采样模块 18 通过、3 失败。后续 r2samplingnew.log 定向复测 2 通过、3 失败。本地 HTTP 回归卡和带草稿的重开实测通过，后者检查了修订保留、令牌更新、区域键和值字段不出现在模型请求中。
- 采样模块剩余三项分别断言空会话恰好五个工具、核心提示必须含固定重开口令、仅有训练草稿时直接投递采样工具只需一次模型调用。当前提供受限只读发现、按组展开采样，未恢复旧的固定提示或隐式授权。原断言仍在。与上面单循环模块的失败分列，未宣称十模块最终联合全绿。
- 现阶段未覆盖外部配对图像直接录入连续目标、未提交实测值跨页面恢复、自动点击确认或真实桌面进程重启。正式保存和训练依然需要用户核查。未进行 P3 或 P4 扩展。
