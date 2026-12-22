# 自动标注

当前版本按[一图一类设计](design.md)工作。[操作说明](../sam-annotation.md) · [手工验收](manual-test.md) · [发布核对](checklist.md) · [独立评估](field-evaluation.md)

> 以下是旧版工程记录，仅用于追溯当时的试验和验收。新版本请按[一图一类设计](design.md)执行。旧版提示词和操作步骤已停用。

# SpectrumAgent 自动标注开发进度

最近更新于 2026-12-15。初始分析基线为 `master` 的 `0e495b7`。每次接手先核对实际分支、提交和工作区，基线仅供查阅。

**P0-A、P0-B、P0-C、P1-D、P1-E、P2-F 均已通过统筹功能验收。** 2026-12-15 第二轮独立复验关闭 FR1—FR3。真实材料精度与节时尚待验证，P1-E 偶发引擎退出单独跟踪。本地修改尚未提交。

## 2026-12-15　统一标注工作台

正式界面已改为以自动标注为主的双栏工作台。日常操作请看[新版人工测试指南](manual-test.md)。下文各阶段的等级名称和按钮文案保留作开发记录。

- 普通入口默认打开自动标注，首次只处理当前图。打开页面不启动分割。可在「类别来源」选择生成后手动指定、项目参考谱、外部标准光谱库或已有归档模型。已生成时先展开「更新推荐与生成设置」。
- 自动识别、手工绘制、点选和修正共用画布。顶部图片栏提供选图和保存，画布工具栏提供绘制、撤销、更多工具和显示设置。右栏按进度展示核查、标签、判断依据和整图操作。
- 确认保存机制沿用原实现。自动化驱动从真实 Tauri 开发版主导航进入，验证缩小窗口、参考谱和标准库入口、核查撤销、取消、确认、重启、菜单和多边形补画。隔离样品原有 7 个正式文件，取消后仍为 7 个，确认后 14 个。重启后取消多图保存及在另一图补画均未改写这 14 个文件。
- 前端 92 项、Python 137 项通过，按用例去重。缺少 SAM 时的两条回归原先要求显示等级代号，已改为核对错误码及真实工具名称，单独复跑通过。TypeScript 和 Git 差异格式检查通过。
- 开发版使用合成 ENVI 和固定掩膜，真实 SAM CPU 另行测试。小窗口的次要操作仍需在右栏滚动。WebView2 退出时仍有既有的 1412 日志，进程正常退出。未验证真实材料精度或打包版本。
- 本地验证证据保存在 `.runtime/aw-ux/run-7165c77/events.log`、`.runtime/aw-tests.log`、`.runtime/aw-reg.log`、`.runtime/aw-extra.log` 和 `.runtime/aw-hints.log`。最后一份是两条提示文案用例的复验。

## 每次接手先读

1. [最终修改清单](checklist.md) 是功能范围、保存约束与验收依据。后续以用户最新明确指示和已确认的清单修订为准。
2. 下一步建议阅读 [真实样品试评指南及提示词](field-evaluation.md)。P2-F 见文末第二轮验收和 [第一轮返修任务书](fix-p2-f.md)，原范围见 [P2-F 开工任务书](start-p2-f.md)。P1-E 记录见 [第二轮返修](fix-p1-e-2.md)、[第一轮返修](fix-p1-e.md)，原范围见 [P1-E 开工提示词](start-p1-e.md)，开发证据及复跑命令见文末。前序记录见 [P1-D 第二轮返修](fix-p1-d-2.md)、 [P1-D 第一轮返修](fix-p1-d.md) 和 [P1-D 开工提示词](start-p1-d.md)。可查阅 [P0-C 第一轮返修单](fix-p0-c.md)、[P0-C 原始任务](start-p0-c.md)、[P0-B 原始任务](start-p0-b.md)、[P0-B 第一轮返修](fix-p0-b.md)、[P0-B 第二轮返修](fix-p0-b-2.md)、[P0-A 原始任务](start-p0-a.md) 和 [P0-A 第一轮返修](fix-p0-a.md)。
3. [方案分析与实测记录](design.md) 提供四种路径、原始证据和算法取舍。与最终清单有差异时按最终清单执行。
4. 本文件记录实际完成情况。统筹对话负责确定范围、检查结果、验收和安排后续工作。开发对话负责实现、开发模式验证、更新本文件和提交交接摘要。跨对话以本机文件和代码为准，聊天记录不会自动同步。

## 全程有效的保存规则

自动生成、预填、核查、改类、批量采纳、切换页面、停止或重启都只能保留本地数据库进度。**只有用户核查并点击「确认保存」后，才允许对明确选中、符合条件的图片生成或覆盖正式标注 JSON。** 预处理、助手工具和训练不得代为保存。已有正式文件在确认前保持原样，未保存草稿不得进入训练或参考谱学习。

## 里程碑

| 阶段 | 内容 | 状态 | 进入验收的条件 |
|---|---|---|---|
| P0-A | 保存、恢复、批量操作和旧结果保护 | 已验收 | 清单 A1–A10 实现，自动标注保存边界及原有流程回归有测试证据 |
| P0-B | L2 推荐展示、风险核查、拒判和分割复用 | 已验收 | B1–B7，能识别高一致率误判、截断风险，切换推荐来源不丢核查结果 |
| P0-C | 文件夹识别、图片赋类与区域预填 | 已验收 | 同名复用、选中范围、重复应用和混合图保护通过验证 |
| P1-D | 从已确认保存的独立实物建立项目参考谱 | 已验收 | 样本来源、分组、拒判、反馈更新可追溯 |
| P1-E | 外部标准光谱库 | 已验收 | 单位、光谱物理量、覆盖、重采样和本机适用性检查通过，过期采纳被阻断，依赖恢复后批次回执与真实任务一致 |
| P2-F | 物体级评估与核查效率 | 已验收 | 样品留出、同轮廓对照、错误返查及核查统计通过，FR1—FR3 已关闭。业务效果待真实试评。 |

## P0-A 分项跟踪

编号对应 [最终修改清单第 3 节](checklist.md)。以下为 2026-12-14 第二轮统筹结论。各项验证范围及未验证事项见文末。

| 编号 | 任务 | 状态 | 实现位置和验证证据 |
|---|---|---|---|
| A1 | 分离候选、核查草稿和正式结果 | 已验收 | 复用 auto_job、annotation_draft、confirmation_state，新增核查进行中标记。workspaces.py 排除草稿与候选镜像。重开核查和项目目录测试通过。 |
| A2 | 集中校验实际保存权限、范围和内容 | 已验收 | confirmation.py 在暂存前与 SQLite 写事务内校验项目、任务、源指纹、修订、核查、标签、非空及覆盖目标。普通接口及 confirm=True、跨项目、源变化测试通过。 |
| A3 | 阻断预处理和助手隐式保存 | 已验收 | preprocess/current.py、agent/tools/current.py 取消代存，工作台提供返回核查入口。registry.py、workspace_training.py 限制当前输入。单图、助手批处理、旧图与训练准入测试通过。 |
| A4 | 统一按钮、快捷键和完成入口 | 已验收 | AnnotationWorkbench、SaveDialog 和 App 统一入口。完成仅通知本次成功图片。取消、回车、读回失败、投影失败、下一张及完成回调已验证。 |
| A5 | 区分区域与整图核查，处理空结果和异常 | 已验收 | review.py 与 AutomaticPanel 支持采纳、改类、拒绝、非目标、带原因排除、待修边、稍后处理、整图核查及无目标。空图、全部拒绝、重叠冲突测试通过。 |
| A6 | 保存前展示准确的图片和覆盖范围 | 已验收 | SaveDialog 展示文件名、有效区域及分类、忽略原因、不确定像素、新建、覆盖和异常。默认不勾选批量图片，变更选择重新核对。浏览器验证两图一新建一覆盖。 |
| A7 | 批量采纳与批量确认保存分开，按图提交 | 已验收 | decide 按候选引用一次采纳到单图草稿，submit 按明确勾选的图片逐图提交。部分失败仅重试失败项，隐藏图片不提交。前后端测试通过。 |
| A8 | 过期、重复请求及并发修改保护 | 已验收 | 服务端分配操作号并绑定项目、图片集合、修订、内容和文件状态，取消时撤销未使用摘要。并发重复、回执重查、改类、任务替换、外部文件修改测试通过。 |
| A9 | 文件与数据库一致性、失败恢复 | 已验收 | publication.py 对快照和投影校验暂存，保留备份，提交标志与正式记录、回执同事务。故障注入及重启回滚验证旧 7 文件字节、mtime_ns 和正式记录。 |
| A10 | 核查撤销和放弃本轮，保留原人工草稿 | 已验收 | 按图在 SQLite 保留最多 30 步 L2 核查与穿插的手工编辑撤销，单次批量采纳一起撤销。放弃恢复起始文档，正式保存重设起点。已有人工草稿、重启撤销、保存后改类放弃测试通过。 |

## P0-B 分项跟踪

执行范围见 [P0-B 开工提示词](start-p0-b.md) 和 [最终修改清单第 4 节](checklist.md)。状态列为 2026-12-14 第三轮统筹结论，末列为各项实现及验证摘要。BR1–BR6 返修与独立复验记录保留在文末。

| 编号 | 任务 | 状态 | 实现与证据 |
|---|---|---|---|
| B1 | 实际工作台显示推荐依据 | 已验收 | 实际 L2 面板联动选区、备选、票数、有效比例、原因、区域及周边曲线。桌面 PE 16 票、PP 0 票，组件测试覆盖手动指定和旧曲线迟到。 |
| B2 | 分离质量证据和拒判规则 | 已验收 | 轮廓、前景、光谱、类别分别判断。正常推荐、背景全票、低有效率、类别过近、混合与超出训练尺度均有隔离用例。 |
| B3 | 按风险和类别核查 | 已验收 | 七类风险、按页缩略图、联动画布、整图回看、L0 补画、横竖拆分及撤销。已测隐藏项不提交和服务端拦截高风险、待修边与稍后处理。 |
| B4 | 分割上限、过滤数量与漏检提示 | 已验收 | 展示实际搜索密度及过滤原因。0、127、128、129 输入验证上限与剩余掩膜。尺寸预警、跳过列表、后端拒绝超限均已测。 |
| B5 | 分割与分类分开复用 | 已验收 | 搜索条件与结果摘要分开，按任务恢复并验证双槽中的原始轮廓。切换归档或映射不增加分割调用，保留人工决定和撤销。已测视图、密度、权重、旧缓存、取消、失败与迟到结果。 |
| B6 | 保存来源及核查记录 | 已验收 | 正式快照、来源像素汇总与核查记录区分推荐、手选、改类、拒绝和拆分，已核对轮廓摘要、操作编号与回执，拒绝项未生成区域。 |
| B7 | 任务隔离、资源限制及无模型路径 | 已验收 | 沿用串行工作线程、取消和仅重试失败图。已测跨项目、1000/1001、缺权重或运行库时 L0 和超像素可用。 |

## P0-C 分项跟踪

执行范围见 [P0-C 开工提示词](start-p0-c.md) 和 [最终修改清单第 5 节](checklist.md)。状态为 2026-12-15 第二轮统筹结论。第一轮问题、开发返修与独立验证证据均保留在下方。

| 编号 | 任务 | 状态 | 实现及验证摘要 |
|---|---|---|---|
| C1 | 数据页按文件夹赋类预览 | 已验收 | 推荐层级、相对目录、范围、既有及拟建标签、手动映射、冲突和排除。 |
| C2 | 按有效标签 ID 复用 | 已验收 | 名称 PP、编码 L001 复用，名称和编码冲突可选，中文目录与重复应用不重复建类。 |
| C3 | 预览和应用范围一致 | 已验收 | 100 张选 5 张仅处理交集，同数量换图、源变化及跨项目时拒绝旧预览。 |
| C4 | 分开图片类别与区域预填 | 已验收 | 跨图新增标签后按原草稿确认保存。混合图和异类前景阻止目录采纳与批采，保留人工逐项判断。 |
| C5 | 批次撤销与重连差异 | 已验收 | 重复关联按最后一个有效依赖决定移除，三批六种顺序、部分重叠、重启及外部变更保护通过复验。 |

## P1-D 分项跟踪

按 [开工提示词](start-p1-d.md) 将 [最终修改清单第 6 节 D](checklist.md) 拆为以下六项。以下为 2026-12-15 第三轮统筹结论。复跑命令、验收证据和边界见文末。

| 编号 | 任务 | 状态 | 验收重点 |
|---|---|---|---|
| D1 | 参考来源与准入 | 已验收 | 只使用本项目已核查、确认保存且允许学习的区域，校验内容和标签身份。 |
| D2 | 实物分组与数据用途 | 已验收 | 实物、图片、区域、批次分别计数，保护留作独立测试的样品，未知分组明示。 |
| D3 | 提取最终有效区域光谱 | 已验收 | 同类多物体分开提取，排除覆盖、擦除、未知、背景和无效像素，避免重复去边。 |
| D4 | 匹配与拒判 | 已验收 | 按不同类别给首选、备选和距离差，处理单类、距离过远、过近、质量差与不兼容。 |
| D5 | 实际工作台与证据 | 已验收 | 参考曲线、来源、冲突和人工决定可查，过期请求和不安全批量采纳被拒绝。 |
| D6 | 固定每轮参考，主动更新 | 已验收 | 用户主动更新未核查建议，保留原决定和轮廓，禁止未经确认的预测自动参与学习。 |

## P1-E 分项跟踪

按 [外部标准光谱库任务书](start-p1-e.md) 跟踪。以下为 2026-12-15 第三轮统筹结论，详见文末。保留 [第二轮返修任务书](fix-p1-e-2.md)、 [第一轮返修](fix-p1-e.md) 和 [示例 CSV](example-standards.csv)。

| 编号 | 任务 | 状态 | 验收重点 |
|---|---|---|---|
| E1 | CSV 导入预览 | 已验收 | 示例、大小限制、错误定位和取消导入验证通过。 |
| E2 | 映射及版本 | 已验收 | 多曲线同类、排除、项目版本、文件替换、撤销与来源记录通过。 |
| E3 | 兼容与对齐 | 已验收 | ER1、ER3、ER4 通过，已核对带宽、覆盖边界、积分和单位字段。 |
| E4 | 本机核对与拒判 | 已验收 | 独立实物、测试隔离、拒判及修复带宽后的适用范围通过。 |
| E5 | 工作台与冲突 | 已验收 | ER2 通过，归档失效后拦截旧建议和目录预填，保留人工入口。 |
| E6 | 冻结与追溯 | 已验收 | ER5 通过。依赖恢复后两图就绪，原成功图只读复核，保留人工决定、草稿和正式结果。 |

## P2-F 分项跟踪

[原任务书](start-p2-f.md) 和 [第一轮返修任务书](fix-p2-f.md) 已完成第二轮独立复验。以下为当前统筹结论，文末保留各轮原始交接。

| 编号 | 范围 | 状态 | 复验结论 |
|---|---|---|---|
| F1 | 评估样品与分组 | 已验收 | FR1 同实物和同批次的规范化分组正确。FR2 缺少依据的无目标图仅限普通背景诊断。 |
| F2 | 隔离重放与依据 | 已验收 | 同轮廓对照、停止和重启正常。FR3 项目参考明细与实际选用的有效参考一致。 |
| F3 | 物体计分与核查效率 | 已验收 | FR3 依各方法覆盖类别区分未知误接收、未知拒判和普通错分。几何匹配和人工用时对照通过。 |

## 进度更新约定

- 开发对话在开始时标记“进行中”。完成后逐项记录改动和测试证据，状态用“待验收”“部分完成”或“阻塞”。只有统筹对话核查后才标记“已验收”并安排下一阶段。
- 每次交接在下方追加日期、阶段、基线及实际改动、验证命令和结果、未验证事项、风险、下一步。未提交时写“本地未提交”，不要编造提交号。
- 如果上下文中断，下一次先看状态表和最近交接，对照实际代码继续。不要重复覆盖其他对话的进度，也不要因已有分析或旧测试通过而把功能标成已完成。
- 默认只在开发模式验证，不执行打包、安装包测试或未经要求的 Git 提交与推送。用隔离测试数据，不改变用户日常项目。

## 交接记录

### 2026-12-14 · 统筹初始化

- 基线为 `0e495b7`。初始工作区干净。建立本地清单、分析文档、进度表和开工提示词。
- 旧版本已复现预处理隐式落盘、助手代保存及普通保存接口允许空结果。旧版测试只能作为回归参考，不能证明新约束已实现。
- 下一步由新开发对话执行 P0-A。首要验证是未点击“确认保存”时，新图不产生正式结果，旧图原文件的内容和修改时间均不变。


### 2026-12-14 · P0-A 开发交接

分支为 `master`，基线 `0e495b7`，本地未提交。开工时已有未跟踪的本目录四份文档，只更新了本进度表。未拉取、提交、推送、打包或发布。未进入 P0-B、P0-C、P1、P2。旧版隔离复现见 `.runtime/p0a-red` 对应的普通接口测试，两个候选均未核查时返回 200。修复后同一用例拒绝空提交、部分核查、助手代存及预处理补存。

#### 实现与文件

- `src-python/spectrumagent/annotation/` 下的 `automatic.py`、`draft.py`、`migrations.py`、新增 `review.py` 负责候选与草稿同事务更新、修订、整图状态及撤销。新增 `confirmation.py` 负责摘要、范围校验与回执，`session.py`、`projection_io.py`、新增 `publication.py` 负责统一正式提交、投影计划、备份及恢复。
- 同一 Python 包内的 `api/annotation_auto.py`、`api/annotations.py`、`api/openapi.json` 保留手工兼容入口并引入固定的 decide、summary、submit 路由。`api/registry.py`、`preprocess/current.py`、`experiments/workspace_training.py`、`agent/tools/current.py`、`agent/skill.py` 阻断隐式保存并区分当前输入。`storage/workspaces.py` 排除可变标注文档、L2 候选和提交中间记录，防止被通用项目镜像写出。
- `src-tauri/src/annotation.rs` 沿用固定路径、UUID 与请求大小限制。`src/components/annotation/` 下的 `api.ts`、`auto-api.ts`、`AnnotationWorkbench.tsx`、`AutomaticPanel.tsx`、新增 `SaveDialog.tsx`、`annotation.css` 负责交互、状态和确认。`src/App.tsx` 检查完成通知的工作区，`src/components/assistant/AssistantBar.tsx`、`useSession.ts` 提供返回核查入口。根 `README.md` 修正使用说明。
- 新增 `tests/test_annotation_publication.py`。更新 `tests/test_annotation_auto.py`、`test_current_workflow.py`、`test_workspace_persistence.py`、`annotation-auto.test.mjs`、`annotation-completion.test.mjs`、`annotation-export-ui.test.mjs`，用明确提交、撤销恢复、未保存状态和失败分支替代旧流程假设。

#### 验证与复跑

在仓库根目录用 PowerShell，设置 `$env:PYTHONPATH='src-python;tests;.'`。按下面每组文件运行 `.\.venv\Scripts\python.exe -m pytest -q --tb=short -p no:cacheprovider --basetemp .runtime/<新的唯一目录> <文件列表>`。每次选新的隔离目录，避免 pytest 清空已有目录。文件均位于 `tests/`，以下列出 Python 文件名去掉 `test_` 和 `.py` 后的部分。

| 组别与本地日志 | 验证范围 | 结果 |
|---|---|---|
| p0a-reg2.log | annotation_auto、annotation_clicks、annotation_handoff、annotation_preparation、sam_annotation、sam_edge_trim、current_workflow、manual_labels、project_storage、workspace_training、data_intake、preprocessing_editor、agent_tool_kits、workspace_persistence | 108 通过 |
| p0a-more.log | catalog_reads、project_scopes、export_v2、annotation_memory、chat_labels | 79 通过 |
| p0a-boundary.log | annotation_publication 全部 17 项，加 annotation_auto 的 test_real_http_candidates_preview_review_save_restart_and_idempotency | 18 通过，含 1 项重跑 |
| p0a-final.log、p0a-post.log | 迭代中复跑候选、批准备、SAM、重启与保存专项 | 分别 37、27 通过，不重复计数 |

- Python 各组共 204 个不同用例。初轮旧测试仍要求普通保存自动草稿、撤销后候选不可再用、未保存编辑直接待预处理，均已按新规则改为正反向验证并重跑。仅见 Starlette TestClient 依赖弃用提示。
- `node --test tests/annotation*.test.mjs tests/sam-annotation.test.mjs tests/assistant-catalog.test.mjs` 65 通过。覆盖弹窗取消、修改范围、忽略键盘触发、双击、超时重查、失败项重试、导航及助手交接。
- `cargo test --offline --manifest-path src-tauri/Cargo.toml --lib annotation::` 24 通过，开发测试配置。`node node_modules/typescript/bin/tsc --noEmit`、`.\.venv\Scripts\python.exe scripts/update_api_schema.py --check` 及 `git diff --check` 通过。日志在 `.runtime/p0a-*.log`。
- 用 Vite 临时开发页挂载实际 AutomaticPanel 与 SaveDialog，使用模拟数据和 mock IPC。浏览器点击推荐和非目标后 2/2 仍待整图核查，核查后仍未保存。取消单图摘要后提交次数为 0。批量默认零项，选择两图显示新建 1、覆盖 1，回车不提交，明确点击后提交一次。服务端使用真实 FastAPI、SQLite、合成 ENVI 与模拟掩膜分别验证。未启动完整 Tauri 桌面端联调。
- 正式文件比较覆盖内部 annotation.json、label_index.json、label_map.npz、spectra.npz 和导出 JSON、meta、manifest。模拟投影异常、写盘失败、manifest 替换失败、数据库事务中途失败及发布后未提交重启，均未改变旧结果。未在物理满盘或真实断电环境测试。

#### 兼容与风险

- 所有工作台模式经摘要发布。纯手工及 L1 的旧保存 API 仍支持非空显式保存，外部已确认 ROI 仍可导入。图片存在自动任务或草稿含 L2 来源时不能走旧接口代存。预处理与助手对纯手工草稿也不再代存。未保存编辑的目录状态改为待标注。
- 批量采纳以本图勾选推荐为单位。多图保存要求所勾选项先全部符合条件，异常图片须取消勾选或处理后再核对。确认后若发生冲突或写入失败，已成功图片保留，失败项重新核对。撤销以当前任务最近 30 步为限，未提供任意历史回滚。升级前缺少起始文档的任务拒绝猜测性放弃。
- 依赖现有单后端进程的锁与本机 SQLite。操作号和内容签名验证实际范围，人工点击由工作台事件约束，不能把持有完整本机授权的任意自编客户端视作可信人机证明。未实测千图吞吐、跨进程同时操作同一工作区、断电或真实模型精度。本期没有引入参考谱学习路径。
- 当前开发范围无已知阻塞项。请统筹复核桌面完整链路、批量异常和旧项目兼容，验收后再决定是否进入 P0-B。

### 2026-12-14 · P0-A 第一轮统筹验收

**本轮未通过，转返修。** 复核时仍为 `master / 0e495b7` 加本地未提交修改。原开发交接中“无已知阻塞项”是当时的判断，以下为新增验收结果。详见 [返修任务及复现步骤](fix-p0-a.md)。

| 返修项 | 本轮独立复现 | 影响 |
|---|---|---|
| R1 | 已保存一处，手工补画一处，调整搜索密度生成新任务，直接放弃，区域由 2 个降为 1 个 | 丢失本轮前的补画，图片再次符合训练准入条件 |
| R2 | 手工区域与已采纳区域并存，生成新任务后撤销一步，区域由 2 个降为 0 个 | 撤销越过任务边界 |
| R3 | 旧区域接口把 PP 改为 PE，重新整图核查后候选仍为 PP，摘要为 PE，显式提交成功 | 保存内容与核查记录不一致 |
| R4 | 开摘要后原地等长改写已有 JSON 并恢复修改时间，旧操作号仍可覆盖 | 旧摘要未识别外部内容变化 |
| R5 | 暂存后、发布前出现外部同名文件，二次校验拒绝或暂存异常后该文件消失 | 回滚清理了本次操作没有发布的文件 |

#### 独立验证范围

- 开发方交接为 293 个不同用例通过。统筹独立复跑其中 131 个，全部通过。另做 10 项临时探针，其中 9 项断言失败，可归为上述 5 个问题，另 1 项仅观察候选变化。临时探针未计入原回归用例数。
- Python 按开发交接命令复跑 `test_annotation_publication.py`、`test_annotation_auto.py`、`test_annotation_preparation.py`、`test_current_workflow.py`、`test_workspace_persistence.py`，42 项通过。前端用上文相同文件并设置 `--test-concurrency=1`，65 项通过。Rust 标注转发层 24 项通过。TypeScript、OpenAPI、`git diff --check` 通过。日志为 `.runtime/audit-a-j7046wp-{py,ui,rust}.log`。
- 新增探针在隔离目录中使用合成数据、真实 SQLite、FastAPI TestClient 和模拟掩膜。R1、R2 经批准备路由改变搜索密度复现，R3 经已有草稿路由复现。R4 模拟外部改写，R5 在暂存后注入文件和异常。未发现本轮已测路径在确认前发布正式 JSON。R1、R2 的原文件均未变化，损失发生在数据库草稿。R3–R5 涉及显式提交时的校验或恢复。
- 本轮只维护统筹文档和本机临时验收证据，未改动业务实现。尚未做完整 Tauri 桌面联调、真实断电、物理满盘、千图性能或多独立后端进程并发验证。未使用用户业务数据，未打包、拉取、提交或推送。
- 下一步由开发对话修复 R1–R5，补充正式回归及开发模式桌面联调，更新本表后交回统筹复验。

### 2026-12-14 · P0-A 第一轮返修交接

返修沿用 `master / 0e495b7` 上的本地开发改动。先复跑统筹 3 份隔离探针，10 项中 9 项断言失败，1 项只观察候选（`.runtime/r1-red.log`）。没有修改统筹探针。正式回归集中在 `tests/test_annotation_repairs.py`，使用临时工作区、合成 ENVI、固定掩膜、真实 SQLite 和应用路由，不依赖本机探针。首批 16 项修复前 13 失败、3 通过（`repair-red.log`），追加首次放弃后手工撤销测试也先复现了失败（`repair-discard-red.log`）。

| 项目 | 结果与实现 | 正式回归测试 |
|---|---|---|
| R1 · A10、A3 | 生成前有 2 个区域，原来放弃只剩 1 个。现在重启后放弃仍有 2 个，像素一致，恢复原候选与核查上下文。补画未保存时训练准入、预处理仍被拦截。无修改时恢复已保存状态。失败后以相同参数和修订重试保留同一起点。 | `test_discard_after_restart`、`test_retry_discard_and_undo_boundary` |
| R2 · A10 | 原来新任务首次撤销把 2 个区域清空。现在返回 409 并保留草稿。L2 期间手工编辑和核查同事务记录，撤销按任务、区域摘要、类别顺序校验，保留最近 30 步。单次批量采纳只占一步。放弃恢复前一轮历史，首次放弃保留本会话原手工撤销。 | `test_retry_discard_and_undo_boundary`、`test_mixed_undo_order_and_limit`、`test_first_discard_keeps_manual_undo`、`test_review_class_and_manual_patch` |
| R3 · A2、A5 | 原来旧接口可把 PP 改为 PE 而候选仍为 PP。现在旧接口对自动区域提示从 L2 核查面板改类，手工区域可正常改类。摘要和正式提交都核对实际标签 ID、来源和核查记录。合法改类使旧摘要失效，可撤销、重核和保存 PE。 | `test_review_class_and_manual_patch`、`test_inconsistent_region_cannot_be_confirmed` |
| R4 · A8 | 原来等长改写并还原时间可绕过覆盖校验。现在按 1 MiB 分块计算 SHA-256，绑定导出 JSON、待清理旧文件、递归快照及项目投影配置，暂存前及写事务内复核。旧操作号返回重新核对提示，外部版本保留。 | `test_equal_size_rewrite`（4 项），另有原保存专项覆盖取消、重复请求和失败重试 |
| R5 · A9 | 原来仅凭目标原先不存在就删除外部文件。现在区分暂存、准备发布和数据库已提交，结合临时文件去向、文件身份及内容判断归属，Windows 移动时拒绝覆盖突然出现的目标。已替换目标再遭改写时，原文件从备份恢复，外部版本移至同目录带操作标识的 `.conflict` 路径并报错。重启回滚保留失败回执，已提交只清理备份。 | `test_foreign_file_survives_failure`、`test_foreign_creation_between_check_and_move`、`test_restart_publication_phases`，原 `test_overwrite_atomicity_and_retry` 和 `test_restart_rolls_back_uncommitted_replacements` |

合计正式测试 317 项通过（Python 228，其中原有 204、新增 24，前端 65，Rust 24）。统筹临时探针另外 10 项通过。R1–R5 均待统筹复验。

#### 本轮文件

- `src-python/spectrumagent/annotation/automatic.py`、`review.py`、`draft.py`、`session.py` 处理真实起点、同轮重试、恢复、编辑历史、改类及发布操作号。后台任务更新与编辑共用会话锁。
- `src-python/spectrumagent/api/annotations.py` 和 `agent/tools/workflows.py` 的手工编辑统一经工作态记录，L2 期间暂停向旧手工栈追加。
- `src-python/spectrumagent/annotation/confirmation.py`、`publication.py` 和 `storage/guard.py` 负责类别校验、文件摘要、归属校验、独占移动、恢复及回执。
- `tests/test_annotation_repairs.py` 新增正式回归。`tests/test_annotation_publication.py` 的故障注入适配独占移动关键字参数，保留原断言。本轮未改动产品前端或 Rust 转发协议。

#### 复跑与桌面证据

日志位于 `.runtime/`。Python 使用仓库 `.venv`，PowerShell 设置 `$env:PYTHONPATH='src-python;tests;.'` 后以 `python -m pytest -q --tb=short -p no:cacheprovider` 调用，传入对应的 `tests/test_<名称>.py` 并为每组指定全新 `--basetemp`。以下分组去重，不重复计入中途运行的 `repair-all.log`、`repair-extra.log` 等。

| 证据 | 结果 |
|---|---|
| `repair-final.log` 与 `repair-content.log` | 前者 33 项通过，含返修 23 项和统筹探针 10 项。后者 5 项通过，细化了 4 项等长改写场景（含真正要清理的旧文件及有效改名配置），另加 1 项在检查与移动间抢先创建目标。正式返修用例共 24 项，临时探针单列。 |
| `repair-reg0.log` | annotation_publication、annotation_auto、annotation_preparation、current_workflow、workspace_persistence，42 项通过 |
| `repair-reg1.log` | manual_labels、agent_tool_kits、workspace_training、annotation_memory、annotation_clicks、annotation_handoff、sam_annotation、sam_edge_trim，49 项通过 |
| `repair-reg2.log` | project_storage、data_intake、preprocessing_editor，36 项通过 |
| `repair-more.log` | catalog_reads、chat_labels、export_v2、project_scopes，77 项通过 |
| `repair-check0.log` | `node --test --test-concurrency=1 tests/annotation*.test.mjs tests/sam-annotation.test.mjs tests/assistant-catalog.test.mjs` 65 项通过 |
| `repair-check1.log` | `cargo test --offline --manifest-path src-tauri/Cargo.toml --lib annotation::` 24 项通过 |
| 其余检查 | `node node_modules/typescript/bin/tsc --noEmit`、`.\.venv\Scripts\python.exe scripts/update_api_schema.py --check`、`git diff --check` 退出码均为 0。Python 测试有 Starlette TestClient 依赖弃用提示。 |

**桌面联调通过。** 仅使用 `cargo build --offline --manifest-path src-tauri/Cargo.toml --bin spectrum-agent` 的 debug 可执行文件和本地 Vite。开发联调脚本位于 `.runtime/repair-desk/`，从仓库根运行 `.\.venv\Scripts\python.exe .runtime/repair-desk/desktop.py`，每次新建隔离目录。最终证据在 `.runtime/repair-desk/run-de773c7/`，含 `events.log`、`verified.json`、各阶段文件 SHA-256 与 mtime_ns、WebView 日志及 `user/SpectrumAgent/logs/` 中的三次引擎身份核验。独立的 LOCALAPPDATA、APPDATA、WebView2、数据库及临时目录，合成两张 ENVI 图，固定掩膜替代 SAM 推理。主界面 Ready 后在同一 WebView 挂载产品 AutomaticPanel 和 SaveDialog，由脚本触发 React 操作和产品 API，经过真实 Tauri 转发与开发 Python 进程，未模拟 IPC。联调早期发现自定义 Vite 配置遗漏版本常量、测试按数组位置判定回执，已继承项目配置，等待主界面 Ready 并按 cube_id 核对回执，重新全程验证。

1. 新图核查、取消后正式文件 0 个，点击确认保存后 7 个。补画后将密度从 8 改成 16 重新生成，首次撤销被拒绝，旧文件原样保留。
2. 关闭重开后放弃新任务，恢复 2 个区域及原任务，旧 7 文件哈希和修改时间一致。PP 改 PE、撤销回 PP、再改 PE 并整图核查。勾选两张后使第二张草稿过期，第一张成功，第二张被拒。仅重试失败项后共 14 个文件，首张文件未被重写。
3. 再关闭重开，14 个文件哈希和修改时间一致，首图修订 9 为已保存状态，快照保留 PE 与手工 PP。数据库 2 条正式版本、4 条回执（3 次成功、1 次预期失败）、0 条待恢复发布记录。三次桌面进程均正常退出，WebView2 退出时记录 `Chrome_WidgetWin_0` 注销错误 1412，未观察到重开、文件或回执异常。

#### 边界与剩余风险

- 旧版未完成任务若缺少可靠的生成前起点，放弃操作会保留草稿并提示重新核查或生成。无法凭旧基线推断已丢失的人工补画。原有每图近期任务保留上限仍为 8，找不到必要的前序任务时拒绝恢复。纯手工栈仍只在当前会话有效，L2 混合撤销可重启恢复。
- 中断通过故障注入及重建应用验证。未做物理断电、真实满盘、多独立后端同时写入、千图散列性能、真实 SAM 权重推理和逐屏人工鼠标走查。外部冲突副本需用户核对。未读写业务项目，未打包、发布、拉取、提交或推送。
- 开发结论为 **R1–R5 待复验**。请统筹按返修单进行第二轮独立验收，P0-B 继续暂缓。

### 2026-12-14 · P0-A 第二轮统筹验收

**验收通过。** 验收对象为 `master / 0e495b7` 加现有本地修改和未跟踪新文件。第一轮的五项问题均无法按原步骤再次复现，针对修复后的预期行为已有正式测试。A1–A10 已验收，允许开发对话进入 P0-B。

| 返修项 | 独立复验结果 |
|---|---|
| R1 | 重启后放弃新任务保留原有两个区域和未保存补画，训练与预处理继续拦截。额外验证连续两轮生成后逐次重启、放弃，恢复各自的类别、区域、核查记录。旧摘要失效，重新确认才写文件。 |
| R2 | 新任务尚无操作时，撤销返回 409，原草稿不变。手工与 L2 混合撤销、批量采纳撤销、30 步边界及恢复旧任务通过。 |
| R3 | 旧接口直接修改自动区域类别被拦截。核查面板改类、撤销、重新核查和保存后，实际类别、候选及来源信息一致。手工区域仍可改类。 |
| R4 | 等长改写并还原修改时间后，原摘要被拒绝。另在现有快照中新增嵌套隐藏目录和外部文件，原操作号失效，外部文件及旧结果保留。 |
| R5 | 暂存、校验、替换和重启冲突场景均通过。额外模拟发布失败后正在恢复备份时再中断，连续两次重启后文件、回执及训练准入一致，重新确认可以保存。 |

#### 统筹实际复跑

开发交接列有 317 项正式测试。统筹本轮独立复跑其中 **155 项**，另跑 **13 项临时检查**，均通过。两组不与开发方数字相加。在仓库根目录按上文开发模式命令复跑，Python 使用独立的 `--basetemp`。下表日志均在 `.runtime/`。

| 范围 | 结果 | 日志 |
|---|---|---|
| Python 正式返修测试和第一轮三份原始探针 | 24 项正式测试、10 项原始探针通过，含 1 项观察用例 | `verify2_el83zeu_repairs.log` |
| Python 保存发布、自动候选、批准备、当前工作流、工作区持久化 | 42 项通过 | `verify2_el83zeu_reg.log` |
| 前端标注、SAM、助手目录，Rust 标注转发 | 前端 65 项、Rust 24 项通过 | `verify2_el83zeu_node.log`、`verify2_el83zeu_rust.log` |
| 本轮追加嵌套放弃、回滚中断、快照外部新增 | 3 项通过 | `verify2_el83zeu_extra.py` 和同名日志 |
| TypeScript、OpenAPI、Git 差异 | `tsc --noEmit`、`update_api_schema.py --check`、`git diff --check` 通过 | 命令退出码均为 0 |

#### 桌面复验

- 独立运行 `.\.venv\Scripts\python.exe .runtime/repair-desk/desktop.py`，新证据在 `.runtime/repair-desk/run-8b707e8/`。三次均进入 Ready，应用正常退出。真实 WebView2、产品 React 组件、Rust IPC、Python 开发进程及 SQLite 参与。脚本在应用就绪后另行挂载 AutomaticPanel 与 SaveDialog，部分操作直接调用产品 API。使用合成 ENVI 和固定分割掩膜，未执行真实 SAM 推理或从首页逐屏人工走查。
- 取消后正式文件为 0，首次确认后为 7。重新生成、重启和放弃后这 7 个文件的 SHA-256 与纳秒级修改时间一致。批量提交时第一张成功，第二张因草稿变化被拒。仅重试第二张后共 14 个文件，第一张未重写。再次启动后 14 个文件均保持不变。
- 对开发方 `run-de773c7` 和统筹 `run-8b707e8` 两份数据另用只读 SQLite 核验。均为 2 条正式版本、3 条成功回执、1 条预期冲突回执，待恢复发布和未关闭核查记录均为 0。正式文档摘要与数据库一致，首图类别为 PE 和 PP。核验脚本及结果为 `.runtime/verify2_el83zeu_desk.py` 和同名日志。
- 仍观察到 WebView2 退出时注销窗口类错误 1412，未观察到进程异常退出或数据不一致。建议继续跟踪。物理断电、真实满盘、千图性能、多独立后端同时写入仍未验证。旧任务缺少可靠起点时保留草稿并拒绝推测性回退，纯手工撤销仍限于当前会话。
- 本轮统筹仅维护进度、开工文档和本机隔离验收证据。未改业务实现，未操作真实项目，未打包、拉取、提交或推送。**下一步执行 [P0-B](start-p0-b.md)，B1–B7 尚未开工。**

### 2026-12-14 · P0-B 开发交接

**B1–B7 开发自测完成，待统筹独立验收。** 延续 master / 0e495b7 上已验收的 P0-A 本地工作区，保留原有未提交和未跟踪文件。未拉取、提交、推送、打包或发布，未执行安装包测试。仅用隔离目录、合成数据及本机已安装的模型资源，未进入 P0-C。

#### 修改范围与行为

- B1、B3 工作台位于 `src/components/annotation/`。改动 `AnnotationWorkbench.tsx`、`AutomaticPanel.tsx`、`canvas/AnnotationCanvas.tsx`、`annotation.css` 和 `auto-api.ts`。实际 reviewOnly 面板显示轮廓分、推荐与投票、备选、原因和对比曲线。接受推荐采用当前建议，左侧标签和数字键采用指定值。缩略图每页 8 项，批量采纳只提交当前页可见且合格的勾选项。按区域、图片、任务和修订隔离异步结果。撤销后等待工作台新修订的候选读取成功再开放面板，读取失败可重试。
- Python 下列文件位于 `src-python/spectrumagent/annotation/`。B1 新增 `evidence.py`，通过现有预览操作按需读缩略图和实测曲线。区域与周边 3 像素采用有限值光谱均值，最多抽取 256 个波段展示。没有可比数据时给出说明，波长单位缺失时使用波段编号。未引入类别参考谱。
- B2 修改 `auto_model.py`、`automatic.py`。保留分割 IoU 估计、稳定度、前景线索、有效像素、类别票数、平均响应与分数定义。低于 4 个有效像素、有效比例低于 50%、投票一致率低于 80%、前两类相对响应差不超过 5%、票数与响应冲突、已知模型响应偏弱等情况不给普通推荐。面积或边界覆盖达到一半、三个显示波段信号接近边界中位数时标为疑似背景。轮廓分缺失、IoU 估计低于 0.8、稳定度低于 0.85 或存在重叠均要求人工核查。
- 以上为保守的启发式阈值。仅在归档管线首步有已拟合的标准化器时额外检查输入尺度，至少半数光谱在至少半数维度偏离训练均值超过 6 个标准差时拒判。现有归档没有经验证的类别距离，明确标记不可用。投票一致率和模型响应均不能解释为正确概率。旧记录缺少批量安全依据时只允许逐项处理。
- B3 修改 `review.py`、`review_overlay.py`。后端逐项检查状态、风险、标签和占用。支持水平或竖直切线预览及拆分，每个子区至少 4 像素，子区须单独指定，父子合计不能超过 128 项。撤销拆分恢复原候选。复杂轮廓可回看整图、用 L0 补画并排除原候选。待办按全图计算，筛选不影响整图核查条件。
- B4、B5、B7 新增 `contours.py`，并修改 `automatic.py`、`preparation.py`、`../storage/workspaces.py`、前端 `BatchPreparation.tsx` 和 `preparation-api.ts`。展示过滤与上限计数，区分达到 128 和剩余未处理掩膜。最长边超过 4096 或超过 100 万像素的图在前端列出并跳过，后端独立检查。每批最多 1000 张。缺少 SAM 时提示 L0 或 L1 超像素路径。
- 每图在私有 SQLite 表中保留最近一份原始掩膜缓存，压缩预算 16 MiB，不进入工作区镜像或列表响应。按源指纹、视图、实际权重、算法版本与搜索密度复用。重新去边、扣除标注与不确定像素、检查重叠。批准备切换归档或映射时保留同一任务、已核查项与历史，只更新待推荐区域。直接显式重新生成仍可开启新一轮。旧任务或缓存不足时提示重新分割。取消、失败、迟到和权重改变不得覆盖原核查。
- B6 改动 `automatic.py`、`review.py`、`confirmation.py`、`session.py` 和 `projection_io.py`。正式快照保留区域来源和人工选择，数据库按最终像素记录来源汇总，导出元数据的 review_audit 关联操作编号、核查时间、候选决定和拒绝原因。拒绝项不产生标注区域。P0-A 的摘要校验、确认发布、按图回执及恢复继续生效。
- 契约更新 `src-python/spectrumagent/api/openapi.json`。Rust `src-tauri/src/annotation.rs` 仅增加固定路由转发测试，无新增命令。正式测试位于 `tests/test_annotation_evidence.py`、`tests/annotation-auto.test.mjs` 和 `tests/annotation-preparation.test.mjs`。原 P0-A `tests/test_annotation_publication.py`、`tests/test_annotation_repairs.py` 各调整一处模拟批量正例，显式给出正常风险和可批量标记，保留原断言。

#### 开发验证与复跑

按测试文件分组去重，共 **357 项正式测试通过**。下列日志均在 `.runtime/`，重复运行、真实 SAM 冒烟和桌面联调不计入总数。最初 `p0b-red.log` 记录新用例 12 失败、1 通过。扩展验证的 `p0b-quality.log` 复现旧任务错误命中缓存，补齐任务与缓存指纹联合校验后回归通过。

| 范围 | 通过 | 日志 |
|---|---:|---|
| Python 推荐、证据、风险、拆分、缓存、准备 | 43 | p0b-guard.log |
| Python 发布及自动标注 | 31 | p0b-last2.log |
| Python P0-A 返修、现有工作流、持久化 | 26 | p0b-last3.log |
| Python 手工、助手、训练、内存、画布、SAM | 49 | p0b-reg1.log |
| Python 项目存储、数据导入、预处理 | 36 | p0b-reg2.log |
| Python 目录读取、标签、导出、项目范围 | 77 | p0b-reg3.log |
| 前端标注、SAM、助手目录 | 70 | p0b-ui5.log |
| Rust 标注转发 | 25 | p0b-rust2.log |

Python 合计 262 项。另核实 P0-A 的发布与返修 41 项通过（p0b-confirm.log，已包含在上表）。TypeScript、OpenAPI 快照、差异检查均退出 0。曾观察到 Starlette TestClient 弃用提示、合成单类别指标警告，以及 Git 换行和用户级 ignore 读取提示。

在仓库根目录用 PowerShell 复跑，每次生成新的临时目录。桌面驱动要求本机已有开发模式调试程序，1420 端口空闲，未启动其他 SpectrumAgent 实例。

```powershell
$env:PYTHONPATH = 'src-python;tests;.'
$groups = @(
  'annotation_evidence annotation_preparation',
  'annotation_publication annotation_auto',
  'annotation_repairs current_workflow workspace_persistence',
  'manual_labels agent_tool_kits workspace_training annotation_memory annotation_clicks annotation_handoff sam_annotation sam_edge_trim',
  'project_storage data_intake preprocessing_editor',
  'catalog_reads chat_labels export_v2 project_scopes'
)
foreach ($group in $groups) {
  $tests = $group.Split(' ') | ForEach-Object { "tests/test_$_.py" }
  .\.venv\Scripts\python.exe -m pytest -q --tb=short -p no:cacheprovider @tests --basetemp ".runtime/p0b-check-$(New-Guid)"
  if ($LASTEXITCODE) { throw $group }
}
node --test --test-concurrency=1 tests/annotation*.test.mjs tests/sam-annotation.test.mjs tests/assistant-catalog.test.mjs
cargo test --offline --manifest-path src-tauri/Cargo.toml --lib annotation::tests
node node_modules/typescript/bin/tsc --noEmit
.\.venv\Scripts\python.exe scripts/update_api_schema.py --check
git diff --check
$env:OMP_NUM_THREADS = '3'
$env:MKL_NUM_THREADS = '3'
.\.venv\Scripts\python.exe -m pytest -q --tb=short -p no:cacheprovider .runtime/p0b_real.py -s --basetemp ".runtime/p0b-sam-$(New-Guid)"
.\.venv\Scripts\python.exe .runtime/p0b-desk/desktop.py
```

#### 桌面与真实分割验证

- 开发模式真实 Tauri、WebView2、Rust IPC、Python 开发进程、SQLite 和 Vite。驱动在主应用 Ready 后挂载产品 AnnotationWorkbench，然后使用 AutomaticPanel、SaveDialog 及部分直接 IPC 操作。使用合成 ENVI、隔离项目实际归档的随机森林和固定 SAM 掩膜，放弃确认框由脚本应答。未从首页逐屏人工走查。
- 早期重复联调 `run-703ffc7` 暴露撤销后立即拆分可能提交旧修订，后端拒绝且未写文件。修复面板同步时序，新增延迟读取用例。最终证据在 `.runtime/p0b-desk/run-9970130/` 的 `events.log`、各阶段文件清单和 `verified.json`。三次启动均进入 Ready 并正常退出。实际面板显示 PE 16 票、PP 0 票及 1100–1135 nm 对比曲线，接受推荐、拆分、批量采纳、撤销、整图回看、切换 L0 均走通。
- 核查、拆分、撤销和取消时快照与导出目录共 0 个 JSON/NPZ。确认后 7 个文件。重新生成、重启再放弃后 7 个文件 SHA-256 和纳秒修改时间相同。两图批量保存中首图成功，另一图在摘要生成后被修改，拦截后仅重试该图。最终 14 个文件，再启动全部一致。只读核对正式版本 2 条、待恢复发布 0 条。首图最终 PE、PP，来源归档、人工改类、非目标记录与保存操作回执可对应。
- 单独执行真实 SAM 2.1 Tiny CPU 推理（`.runtime/p0b-real3.log`），112 × 160 × 8 合成数据生成 4 个原始掩膜，过滤 1 个重复，得到 3 个候选。再次准备复用轮廓，未产生正式文件。
- 未验证真实业务识别率、千图吞吐、GPU、物理断电、实际满盘和多独立后端同时写入。1000/1001 仅验证范围边界。WebView2 退出偶见窗口类注销错误 1412，进程退出码 0，未观察到文件或数据库异常。开发自测未发现剩余阻塞项，等待统筹独立验收，P0-C 仍未开始。

### 2026-12-14 · P0-B 第一轮统筹验收

**本轮未通过，待返修后复验。** 核对对象为 `master / 0e495b7` 加本机未提交修改与新文件。开发交接中的“自测未发现剩余阻塞项”仅对应当时覆盖的用例。新增交叉操作复现了以下问题，详细步骤、定位与复验要求见 [P0-B 第一轮返修单](fix-p0-b.md)。

| 编号 | 独立复现 | 影响 |
|---|---|---|
| BR1 | 关闭模型或交换映射后，“稍后处理”“待修边”仍可按旧 PE 推荐采纳，接口返回 200 | 当前展示和可采纳建议来自不同的配置 |
| BR2 | 全部拒绝，交换类别映射，再撤销一次拒绝。旧 PE 仍允许批量采纳，草稿实际写为 PE | 即使新映射应为 PP，批量核查仍可使用过期推荐 |
| BR3 | 手工涂满一块候选，刷新后撤销覆盖。已标像素为 0，原本两块候选只剩一块。核查这一块就能取得保存操作号 | 未恢复目标可能漏标，覆盖统计过期 |
| BR4 | 先手工覆盖候选左侧一列，再以 50% 左右拆分。红线位于 0 基列 6，实际右侧子区从列 7 开始 | 预览和实际子区不同 |
| BR5 | 以密度 8 拒绝或拆分，改为 16 生成后放弃。恢复密度 8 只换映射，重新分割后当前任务只剩两个待核查项 | 原拒绝或拆分决定没有延续到当前核查列表。未证明历史数据永久丢失 |

#### 统筹复跑与补充检查

- 开发报告列出 357 项正式测试。统筹本轮独立复跑其中 **195 项，均通过**。Python 的 `annotation_evidence`、`annotation_preparation`、`annotation_auto` 共 57 项，`annotation_publication`、`annotation_repairs`、`current_workflow`、`workspace_persistence` 共 43 项，其中 P0-A 发布及返修 41 项。前端 70 项，Rust 标注转发 25 项。TypeScript、OpenAPI、Git 差异检查通过。测试命令沿用前段交接，日志为 `.runtime/check_b_722l3gf_{b,a,node,rust}.log`。
- 独立新增 12 项临时检查，11 项断言失败，1 项对照通过，归为上述 5 个问题。探针和日志为 `.runtime/check_b_722l3gf_{extra,http,cache}.py` 及同名 `.log`。其中 7 项经真实 FastAPI 路由复现全部 5 类问题。使用合成图像、可控模型输出及固定掩膜。未提交这些异常草稿，未发现绕过人工确认生成正式文件的情况。
- 另行复跑 `.runtime/p0b_real.py`，真实 SAM CPU 推理在合成图中得到 4 个原始掩膜，过滤 1 个重复掩膜，保留 3 个候选。第二次准备复用成功，无正式文件或正式版本。见 `.runtime/check_b_722l3gf_sam.log`。此项和临时探针单列，不计入 195 项。
- 用当前源码构建开发版 debug 程序后运行 `.runtime/p0b-desk/desktop.py`。独立运行目录为 `.runtime/p0b-desk/run-46407f5/`，三次进入 Ready 并正常退出。实际工作台、WebView2、Rust IPC、Python、归档随机森林和 SQLite 参与，使用固定掩膜和合成 ENVI，部分步骤由脚本直接调用接口。未从首页逐屏人工操作。三次退出均记录 WebView2 窗口类注销错误 1412，未观察到数据异常。
- 用 `.runtime/check_b_722l3gf_desk.py` 只读复核开发方和统筹两组桌面结果，见同名日志。核查、拆分撤销和取消均为 0 个正式文件，首次确认为 7 个。重新生成、重启、放弃后旧文件哈希及修改时间一致。部分失败后仅重试第二张，第一张未重写，重开后 14 个文件一致。两组各有 2 条正式版本、3 条成功回执、1 条预期冲突回执和 0 条待恢复发布记录。首图 PE、PP，改类、非目标及保存操作与回执可核对。
- 以上仅说明已测场景，不代表真实业务识别精度。未验证真实千图吞吐、GPU、物理断电、实际满盘与多个后端进程并发写入。仅维护统筹文档和临时验收证据，未修改业务实现、打包、拉取、提交、推送或使用用户真实项目。下一步由开发对话修复 BR1–BR5，复验通过后再安排 P0-C。

### 2026-12-14 · P0-B 第一轮返修开发交接

**BR1–BR5 待复验。** 基线为 master / 0e495b7 加验收时已有的本地修改与新文件。本地未提交。只在开发模式操作隔离数据，未接触业务项目，未打包、发布、拉取、提交或推送。P0-C 继续暂缓。

#### 原始探针与状态名称

先在新的隔离目录复跑统筹三份探针，修复前为 11 失败、1 通过（`.runtime/br-red.log`）。修复后 **11 通过、1 条断言仍失败**（`.runtime/br-finalprobes.log`）。三个原文件的 SHA-256 与开工时 `.runtime/br-original.sha` 一致，未改脚本和原日志。

唯一剩余断言是 `check_b_722l3gf_cache.py:36` 的 reject 分支，比较了请求动作 `reject` 和持久化状态 `rejected`。后端现有契约、TypeScript 类型和 P0-A 回归均使用 `rejected`。日志实际为拒绝前后均保持 `['rejected','pending']`，同一任务，仅分割 2 次。拆分分支也保留父子项。另存的 `.runtime/br-cache-status.py` 按契约比较状态，并核对原决定、子项、任务编号和分割次数，2 项均通过。建议统筹复验时按动作和结果状态分别断言。

#### 分项实现与测试

正式新增用例位于 `tests/test_annotation_refresh.py`。以下 Python 文件位于 `src-python/spectrumagent/annotation/`，前端位于 `src/components/annotation/`。

| 项目 | 修改与验证 | 正式用例 |
|---|---|---|
| BR1 待复验 | `automatic.py`、`auto_model.py`、`review.py`、`AutomaticPanel.tsx`。保留稍后处理、待修边状态与时间，按当前归档和映射刷新。读取、单项及批量采纳检查来源，失效建议清除旧票数。停用可手选。HTTP 旧 PE 请求从 200 变为 400，历史采纳不变。 | `test_deferred_source`、`test_mismatched_stored_source_is_not_actionable` |
| BR2 待复验 | `automatic.py`、`review.py`。即使候选为空、全拒绝、全采纳或已拆分，也记录生效配置。配置变更进入摘要签名，不改变单纯换配置前已保存内容的训练准入。撤销发现来源变化即禁用旧建议，待刷新或手选。失败、取消保留原配置。 | `test_configuration_survives_undo`、`test_summary_and_saved_training_state`、`test_empty_refresh_commits_configuration`、原 `test_late_refresh_preserves_review` |
| BR3 待复验 | `draft.py`、`review.py`、`contours.py`、`evidence.py`、`confirmation.py`。擦除和撤销按恢复后的像素重新过滤，保留候选引用与拆分关系。有效区变化时停用旧评分，允许手选或刷新。覆盖后撤销从剩 1 项变为 2 项，覆盖数归零。缺少缓存时保留草稿、提示重新分割，整图完成、摘要和提交均受保护。 | `test_undo_coverage_and_erase`、`test_manual_coverage_keeps_unfinished_decisions`、`test_missing_cache_after_undo_rejects_checked_and_submit` |
| BR4 待复验 | `review_overlay.py`、`automatic.py`、`review.py`、`AutomaticPanel.tsx`。预览和执行共用扣除已标与不确定像素后的区域、切线及每块至少 4 像素检查。面板等待对应修订和位置的预览。红线由列 6 修正为列 7，子区分别 8、4 像素。覆盖两个方向、非 50%、过小、过期及迟到响应。 | `test_split_pixels_and_revision`、`annotation-auto.test.mjs` 的 split requires a matching preview |
| BR5 待复验 | `contours.py`、`automatic.py`、`review.py`、`BatchPreparation.tsx`。原 SQLite 缓存表原位增加回退槽，每图最多两份，每份 16 MiB 预算。放弃时恢复原缓存，缺缓存时安全拒绝刷新，保留进度。生成设置中提供明确确认、仅作用于当前图的重新分割。 | `test_density_discard_and_retry`、`test_missing_cache_blocks_unsafe_completion`、`test_cache_upgrade_and_bound`、`annotation-preparation.test.mjs` 的 explicit resegmentation |

- 同步 `auto-api.ts` 和 `src-python/spectrumagent/api/openapi.json`，沿用固定 Rust 转发。旧调用仍可不传预览修订号，工作台传入当前修订，执行始终检查修订。
- `tests/test_annotation_publication.py` 和 `tests/test_annotation_repairs.py` 的两个批量正例改用有完整归档、映射和来源的模拟模型，保留原保存与撤销断言。原 `tests/test_annotation_evidence.py` 的旧缓存测试改为先验证拒绝静默替换，再显式重新分割。

#### 回归与复跑

本轮正式测试去重 **222 项通过**，Python 125 项，前端 72 项，Rust 25 项。原 P0-A 发布与返修 41 项包含在内。临时探针、桌面和真实 SAM 单列。

| .runtime/ 下的日志 | 测试组和数量 |
|---|---|
| br-final0.log | annotation_publication、annotation_auto、annotation_preparation 共 40 项 |
| br-final1.log | annotation_repairs、current_workflow、workspace_persistence 共 26 项 |
| br-final2.log | annotation_evidence 共 34 项 |
| br-new.log、br-plus.log | annotation_refresh 先跑 23 项，追加 2 项通过。br-plus 另含状态对照副本 2 项 |
| br-ui2.log、br-rust.log | 前端 72 项，Rust 标注转发 25 项 |
| br-check2.log | Git 差异检查退出 0，仅有换行提示。TypeScript 和 OpenAPI 校验也退出 0 |

在仓库根目录用 PowerShell 复跑。Python 沿用隔离工作区，脚本每次生成新目录。原始探针预期存在上述 1 条状态名差异。

```powershell
$env:PYTHONPATH='src-python;tests;.'
$groups = @('annotation_publication annotation_auto annotation_preparation',
  'annotation_repairs current_workflow workspace_persistence','annotation_evidence','annotation_refresh')
foreach ($group in $groups) {
  $tests = $group.Split(' ') | ForEach-Object { "tests/test_$_.py" }
  .\.venv\Scripts\python.exe -m pytest -q --tb=short -p no:cacheprovider @tests --basetemp ".runtime/br-$(New-Guid)"
  if ($LASTEXITCODE) { throw $group }
}
.\.venv\Scripts\python.exe -m pytest -q -s --tb=short -p no:cacheprovider .runtime/check_b_722l3gf_extra.py .runtime/check_b_722l3gf_http.py .runtime/check_b_722l3gf_cache.py --basetemp ".runtime/br-$(New-Guid)"
.\.venv\Scripts\python.exe -m pytest -q -s --tb=short -p no:cacheprovider .runtime/br-cache-status.py --basetemp ".runtime/br-$(New-Guid)"
node --test --test-concurrency=1 tests/annotation*.test.mjs tests/sam-annotation.test.mjs tests/assistant-catalog.test.mjs
cargo test --offline --manifest-path src-tauri/Cargo.toml --lib annotation::tests
node node_modules/typescript/bin/tsc --noEmit
.\.venv\Scripts\python.exe scripts/update_api_schema.py --check
git diff --check
$env:OMP_NUM_THREADS='3'
$env:MKL_NUM_THREADS='3'
.\.venv\Scripts\python.exe -m pytest -q -s --tb=short -p no:cacheprovider .runtime/p0b_real.py --basetemp ".runtime/br-$(New-Guid)"
.\.venv\Scripts\python.exe .runtime/br-desk/desktop.py
.\.venv\Scripts\python.exe .runtime/br-desk/verify.py run-ccf4bd3
```

#### 桌面及验证边界

- 使用现有 Tauri debug 程序，独立 WebView2、临时目录、数据根、SQLite 与本机 Vite 服务。第二次完整联调目录 `.runtime/br-desk/run-ccf4bd3/`，见 `events.log` 和分阶段文件清单，复核输出 `.runtime/br-verified.log`。复跑时将 verify.py 参数换为新运行目录名。四次启动均 Ready 并正常退出。
- 主应用启动后挂载实际工作台、核查面板和保存弹窗，部分步骤由脚本直接经真实 Rust IPC 调用产品服务。合成 ENVI 和真实归档随机森林，固定两块 SAM 掩膜和对应测试权重标识。换映射后旧建议被拒，撤销拒绝后禁用旧批量建议，撤销覆盖后恢复两项，预览红线与 SQLite 子区坐标相同。更换密度并重启后放弃，切回原任务仅换映射，保留拆分及两个子项。
- 确认前和取消后正式 JSON/NPZ 共 0 个。首次确认后 7 个文件，生成、重启、放弃前后 SHA-256 及 mtime_ns 相同。批量第二图过期，按图片编号仅重试失败图，成功图未重写。再重启 14 个文件一致。只读核验 2 个正式版本、3 个成功回执、1 个预期冲突、0 个待恢复发布，首图 PE、PP 与人工改类、非目标和操作编号可对应。
- 正式 Python 用例使用固定掩膜和可控模拟分类输出。另跑真实 SAM 2.1 Tiny CPU（br-sam.log），合成图 4 个原始掩膜，过滤 1 个重复，3 个候选，第二次复用成功，无正式文件。不能据此推断真实业务识别率。
- 超出两份缓存、旧任务缺数据或超预算时，无法保证免重新分割，优先保留当前核查并提示明确操作。未实测真实千图吞吐、GPU、满盘、断电或多个独立后端并发写入，未从首页逐屏人工走查。WebView2 退出仍记录窗口类注销错误 1412，未观察到进程失败、文件或回执异常。Python 运行有 Starlette TestClient 弃用提示。等待统筹第二轮独立验收。

### 2026-12-14 · P0-B 第二轮统筹验收

**BR1–BR5 原始复现路径通过。新增 BR6 尚未解决，P0-B 需继续返修，P0-C 暂缓。** 复验对象为 `master / 0e495b7` 加本机改动。未改业务实现，未打包、发布、拉取、提交或推送。使用独立测试目录，未操作用户业务项目。

| 项目 | 统筹实测 |
|---|---|
| BR1 | 停用模型后两块均无推荐，交换映射后两块均为 PP。再按旧 PE 推荐提交，接口均返回 400。 |
| BR2 | 全拒绝后换映射并撤销，旧建议无效，批量采纳返回 400。 |
| BR3 | 手工覆盖、刷新后撤销，恢复两块待核查目标，覆盖数归零。另有 BR6 的跨轮缓存问题。 |
| BR4 | 扣除手工覆盖后，红线与实际右侧子区均起于 0 基列 7，面积 8 和 4 像素。 |
| BR5 | 原密度 8 → 16 → 放弃 → 8 并更换映射，保留任务编号、拒绝和拆分记录。分割累计 2 次，待核查建议已更新。 |
| BR6 | 选择相同搜索条件但本次实际轮廓不同，放弃后原任务可能引用新轮廓，出现重标、漏标或候选编号与区域错位。详见 [第二轮返修单](fix-p0-b-2.md)。 |

#### 纠正首轮探针

- 三份原始探针 SHA-256 与 `.runtime/br-original.sha` 一致，保持原样。统筹复跑为 11 通过、1 条断言失败。原 `check_b_722l3gf_cache.py:36` 将操作 `reject` 与状态 `rejected` 混用。已核对 Git 基线、当前 Python 和 TypeScript 契约。该失败由统筹探针写错引起，无需修改产品状态名。首轮历史日志确有拒绝状态丢失、任务替换和分割 3 次，本次均已修复。
- 统筹另存 `.runtime/verify_b_elw1fr5_cache.py`，同时检查原任务编号、历史决定、拆分子项、实际分割次数及剩余候选新映射。两项通过。开发方对照副本另两项通过。后续按原始 extra、http 和统筹校正 cache 三份脚本复验。

#### 独立复跑范围

- 报告所列 **222 项正式测试全部独立复跑通过**。Python 125 项（82 + 43），含 P0-A 发布及返修 41 项与 P0-B 返修 25 项。前端 72 项、Rust 转发 25 项。TypeScript、OpenAPI、Git 差异检查通过。命令沿用上文交接，日志在 `.runtime/verify_b_elw1fr5_{a,b,node,rust,original,fixed}.log`。Starlette 弃用提示和合成单类别指标警告仍在。
- 复跑 `.runtime/p0b_real.py`，真实 SAM CPU 基础用例通过，4 个原始掩膜，过滤 1 个重复，保留 3 个候选，第二次成功复用。见 `.runtime/verify_b_elw1fr5_sam.log`。不据此推断真实业务识别率。
- 用 `.runtime/br-desk/desktop.py` 独立完成四次 Tauri 开发模式启动。新目录为 `.runtime/br-desk/run-3869002/`。只读核对本次和开发方 `run-ccf4bd3`，两组在确认前和取消时均为 0 个正式文件，首次确认 7 个，重启放弃后哈希和修改时间一致。批量部分失败仅重试失败图，最终 14 个文件，2 条正式版本、3 条成功回执、1 条预期冲突、0 条待恢复发布。见 `.runtime/verify_b_elw1fr5_desk.log`。
- 桌面使用合成 ENVI、真实归档随机森林和固定分割掩膜，脚本挂载产品组件并通过真实 IPC 调用，部分步骤直接调用接口。未从首页逐屏人工走查。四次正常退出均有 WebView2 注销错误 1412，未观察到数据异常。未测真实千图吞吐、GPU、物理断电、实际满盘和多个独立后端并发。

#### 新增 BR6 证据

- 新增 7 项检查，2 个同输出对照通过，5 项复现同一个缓存归属问题。相关脚本和同名日志位于 `.runtime/verify_b_elw1fr5_{same,undo,real}.py`，与 222 项正式测试分开统计。
- 真实 SAM 复现时两轮都选择自动搜索。原轮实际密度 8，调整去边和最小区域并明确重新分割后触发密度 16 细搜。放弃并改回原设置再准备，候选从 2 个变为 3 个。只读 SQLite 比对确认不同编号下的已拒绝项和待核查项有效掩膜逐像素相同，均为 600 个像素。未生成正式版本。见 `.runtime/verify_b_elw1fr5_compare.log`。
- 固定掩膜复现了同参数重新分割时顺序变化、少一块和位置变化。另在有 7 个旧正式文件的图上模拟第二轮少一块，重启后放弃并撤销手工补画，原待核查对象消失，整图核查和保存摘要仍获准。未提交异常结果，旧文件内容和修改时间保持不变，训练准入仍被拦截。本轮未发现未经人工确认生成正式 JSON。下一步由开发对话修复 BR6，交回统筹复验。

### 2026-12-14 · P0-B 第二轮返修开发交接 · BR6 待第三轮统筹复验

本轮只处理 [BR6](fix-p0-b-2.md)。基线为 `master / 0e495b7` 加已有本地改动。保留统筹探针及原日志，未改产品状态名。仅用隔离目录与合成数据，未操作用户业务项目，未打包、发布、拉取、提交或推送。P0-C 暂缓。

#### 复现和修复结果

- **修复前**　原 7 项探针有 5 项失败、2 项对照通过。真实 SAM CPU 在同一请求密度下由 8 转入 16 细搜。两份轮廓共用键 `313cf0e1258b`，放弃后读到第二份。刷新使已拒绝的 600 像素区域再次待核查，候选由 2 个变成 3 个。固定掩膜少一块时，重启、放弃和撤销后只剩已采纳项，整图完成和保存摘要都获准。见 `.runtime/br-6-red.log`，正式测试首批对照见 `br-6-spec-red.log`。
- **修复后**　原 7 项全部通过。真实 SAM 两次结果引用前缀分别为 `raw1:9515eb6` 和 `raw1:dbd2ff3`。放弃和刷新后均回到第一份，600 像素已拒绝、421 像素待核查，编号和区域未漂移。固定掩膜重启、放弃、撤销后仍有已采纳和待核查两项，整图完成及摘要均被拦截。7 个旧正式文件字节与修改时间未变，训练未放行。数值仅记录该次推理，正式断言比较各自运行前后的数据。
- **失效与恢复**　必要缓存被淘汰、缺失、摘要校验失败或仅有旧配置键时，保留核查、拆分和手工草稿，提示“重新分割本图”。拦截采纳、拆分、整图完成、无目标、获取保存操作号和凭旧摘要提交。测试中明确重新分割得到完全相同的内容时，可以修复缺失或损坏的缓存。旧任务没有可信结果摘要，无法据此自动认领。新生成时若超出预算或权重未知，沿用既有提示，只有自足的候选能继续操作，需要重算却缺少原轮廓时同样拦截。

#### 修改文件

| 文件 | 本轮修改 |
|---|---|
| `src-python/spectrumagent/annotation/contours.py` | 保留搜索条件指纹。用 SHA-256 标识包含搜索指纹、图像尺寸、实际密度、有序掩膜、面积和质量分数的序列化结果。按图精确读取并验摘要，重算时再核对搜索指纹及尺寸。沿用 SQLite 双槽，每槽最多 16 MiB，相同结果不挤掉上一份不同结果。 |
| `src-python/spectrumagent/annotation/automatic.py` | 分开保存 `search_key` 与 `cache_key`。更新推荐和重新过滤均锁定任务引用，提交时复核，生成结果和任务在同一事务中写入。通过已有 `needs_refresh` 向界面报告失效。 |
| `src-python/spectrumagent/annotation/review.py` | 放弃时只恢复已验证的原槽，撤销和补画按原轮廓重算，保留历史。核查请求在幂等返回前验证结果归属。 |
| `src-python/spectrumagent/annotation/confirmation.py` | 摘要与提交共用校验，在确认发布的核查记录中保存 `contour_result`。 |
| `tests/test_annotation_contour_identity.py` | 新增 15 项正式回归。 |
| `docs/annotation-automation/README.md` | 更新阶段状态与交接证据。沿用前端既有提示和 Tauri 转发接口，无需改动两层产品代码。 |

#### 验证记录

正式回归去重 **237 项通过**，Python 140 项、前端 72 项、Rust 25 项。临时探针、真实推理和桌面联调单列。下表日志均在 `.runtime/`。

| 日志 | 范围与结果 |
|---|---|
| `br-6-end0.log`、`br-6-end1.log`、`br-6-end2.log` | 沿用首轮交接的 Python 分组，最后一组并跑 evidence 与 refresh。40、26、59 项通过，含 P0-A 发布及返修 41 项、BR1–BR5 正式回归 25 项。 |
| `br-6-added.log` | 新增 15 项通过。`test_restore_exact_result` 比较相同、换序、缺失、位移、评分与密度变化。`test_restart_undo_preserves_unreviewed_pixels` 验证重启撤销和旧文件。`test_split_and_refilter_after_discard` 验证拆分、改映射与过滤。`test_consecutive_rollbacks` 验证重复结果和淘汰。`test_unverifiable_result_blocks_old_ticket` 验证旧键、损坏、丢失及过期提交。`test_aborted_new_round_preserves_cache` 验证取消与写缓存后异常回滚。 |
| `br6-ui.log`、`br6-rust.log`、`br6-validation.log`、`br6-check.log` | 前端 72 项、Rust 标注转发 25 项通过。TypeScript、OpenAPI 快照、Python 编译及 Git 差异检查通过。 |
| `br-6-controls.log` | BR1–BR5 专项对照 12 项通过。使用原 extra、http 及统筹校正的 `verify_b_elw1fr5_cache.py`。保留含 reject/rejected 断言笔误的原探针。 |
| `br-6-final.log` | 返修单原 7 项及 `p0b_real.py` 共 8 项通过。后者真实 CPU 推理得到 4 个掩膜、过滤 1 个重复、保留 3 个候选，二次准备复用，无正式文件或版本。BR6 三份探针 SHA-256 与 `br6-original.sha` 一致。 |

复跑沿用首轮命令，BR6 新增测试和统筹脚本可在仓库根目录按下列方式执行。

```powershell
$env:PYTHONPATH='src-python;tests;.'
$env:PYTHONUTF8='1'
$env:OMP_NUM_THREADS='3'
$env:MKL_NUM_THREADS='3'
.\.venv\Scripts\python.exe -m pytest -q --tb=short -p no:cacheprovider tests/test_annotation_contour_identity.py --basetemp ".runtime/br-$(New-Guid)"
.\.venv\Scripts\python.exe -m pytest -q -s --tb=short -p no:cacheprovider .runtime/verify_b_elw1fr5_same.py .runtime/verify_b_elw1fr5_undo.py .runtime/verify_b_elw1fr5_real.py .runtime/p0b_real.py --basetemp ".runtime/br-$(New-Guid)"
```

#### 桌面联调和边界

- `.runtime/br6-desk/desktop.py` 启动本机 Tauri 调试程序、Vite 和开发侧车，使用单独的数据根、WebView2 目录、合成 ENVI 与归档分类器。通过真实工作台组件、保存对话框及 IPC 自动驱动。为稳定制造同配置不同输出，桌面侧固定 SAM 掩膜与权重标识，真实 SAM CPU 推理独立运行。
- 两次联调各完成四次启动。最终扩展验证见 `.runtime/br6-desk/run-3730d59/events.log`、`refs.log` 和 `.runtime/br6-verified2.log`。同一搜索指纹下结果由 `29db520a7605` 变为 `2c93572fa893`，重启放弃、改映射和连续撤销均回到原结果。拆分父子、编号、有效与原始像素、统计一致。再制造第三份结果淘汰原槽，连续放弃后界面提示重新分割，整图完成被拒，明确重新分割可以继续。
- 取消时零正式文件。人工核查并点击确认保存后 7 个，重新分割和放弃期间哈希与修改时间不变。批量提交第二图冲突后仅重试该图，最终 14 个，重开一致。`verify.py` 独立核对 SQLite、来源与保存回执，2 条版本记录、3 条成功、1 条预期冲突、0 条未完成发布。
- **剩余边界**　每图只保留两份不同结果，连续回退超过缓存范围需明确重新分割。摘要核验增加一次有界读取，未做满预算长时性能压测。未验证 GPU、真实业务数据和发布包。WebView2 退出时记录窗口类注销错误 1412，程序均正常退出，重开及数据核验通过。Python 测试有 Starlette 测试客户端弃用提示。未发现阻断本次交接的问题，等待统筹第三轮独立复验。

### 2026-12-14 · P0-B 第三轮统筹独立验收通过

**B1–B7 已验收，BR6 关闭，P0-C 可开工。** 在 `master / 0e495b7` 加本地未提交修改上复核。未改产品或正式测试，另在 `.runtime/` 新建独立验收脚本和隔离数据，新增 [P0-C 开工提示词](start-p0-c.md)。未使用业务数据，未打包、发布、拉取、提交或推送。

#### 轮廓归属和异常恢复

- 复核 `contours.py`、`automatic.py`、`review.py`、`confirmation.py`。搜索条件只判断复用资格，任务绑定有序原始结果的 SHA-256。读取时核对所引用的内容，重新计算时还校验搜索条件与图像尺寸。确认前后沿用原有保存规则。三份 BR6 原探针的 SHA-256 与 `.runtime/br6-original.sha` 一致。
- 真实 SAM CPU 在同一搜索条件下实际密度先为 8 后为 16。两份结果摘要前缀分别为 `raw1:9515eb686a16` 和 `raw1:dbd2ff3426fd`。放弃、刷新后任务编号和候选引用恢复。只读核对 SQLite，独立解码缓存位图并逐像素比对原始区域。第一块原始 704、有效 600 像素，保留拒绝。第二块原始 517、有效 421 像素，仍待核查。没有重复区域或正式版本。具体数值为本轮合成数据结果。
- 固定掩膜换序、缺失、位移及重启撤销均通过。少一块时恢复后仍为已采纳和待核查两项，整图完成和摘要被拦截，旧 7 个文件内容和修改时间未变。
- 另加 3 项统筹探针。① 已确认结果的缓存被淘汰后，连续重启、回退两次，只恢复原确认版本的训练资格，重放成功回执不改写 7 个文件。② 将回退槽内容换成当前槽内容，放弃时保留草稿并拦截旧摘要，明确重新分割、核查和新确认后可保存。③ 相同条件先后输出 A、B、A，两次重启回退并刷新，原任务编号、候选、像素、历史与统计逐项相符。

#### 复跑结果和证据

本次正式回归 **237/237**，另有 **23/23** 统筹及专项用例。均实跑，不叠加开发报告或先前轮次数量。日志前缀为 `.runtime/b3_fofrmy2_`。

| 日志后缀 | 本轮结果 |
|---|---|
| `a.log`、`b.log` | Python 43 + 82 项，依次为 publication、repairs、current_workflow、workspace_persistence 及 refresh、evidence、preparation、auto。 |
| `br6.log` | 15 项正式轮廓身份测试和 7 项 BR6 原探针，含真实 CPU 复现。正式 Python 合计 140 项。 |
| `node.log`、`rust.log` | 前端 72 项、Rust 标注转发 25 项。TypeScript、OpenAPI 和 Git 差异检查另行通过。 |
| `probe.log`、`more.log` | BR1–BR5 对照 12 项，使用 extra、http 和统筹校正的 cache。另有真实 CPU 复用 1 项及本轮新增 3 项。脚本为 `.runtime/b3_fofrmy2_more.py`。 |
| `desk.log`、`verify.log` | 桌面原校验器及统筹追加的只读复核。后者脚本为 `.runtime/b3_fofrmy2_verify.py`，读取本轮新生成的数据库和文件。 |

#### 桌面联调与验证边界

- 独立运行 `.runtime/br6-desk/desktop.py`，四次 Tauri 调试程序启动并正常退出。见 `.runtime/br6-desk/run-30a4735/events.log`、`refs.log`。同一搜索条件生成的轮廓摘要由 `29db520a7605` 变为 `2c93572fa893`，重启放弃、换映射和连续撤销恢复第一份。缓存淘汰时界面提示重新分割，拦截错误完成，明确重分割后可继续。
- 取消时 0 个正式文件，人工确认后 7 个，重新分割、重启和放弃后内容及修改时间不变。批量第二图过期，仅重试该图，重开共 14 个 JSON/NPZ 文件。独立复算全部文件 SHA-256 和纳秒修改时间，核对第一图导出的轮廓摘要、任务与缓存。SQLite 完整性与外键检查通过，2 条正式版本、3 条成功回执、1 条预期冲突、0 条待恢复发布。
- 桌面测试使用合成 ENVI、归档随机森林、固定分割掩膜，真实 SAM CPU 另跑。脚本操作真实组件与 IPC，部分直接调用接口，未从首页逐屏人工走查。四次退出均记录 WebView2 窗口类注销错误 1412，退出码均为 0，未见数据异常。Python 有 Starlette 测试客户端弃用提示。保留每图两份结果、每份 16 MiB 限制，超出范围需明确重新分割。未评估真实业务精度、GPU、千图吞吐、满缓存长时压力、真实满盘或断电、多独立后端并发。

### 2026-12-14 · P0-C 开发交接 · C1–C5 待统筹独立验收

基线 `master / 0e495b7`，保留 P0-A、P0-B 已验收的修改与未跟踪文件，本地未提交。仅使用隔离数据和调试程序。未打包、发布、拉取、提交或推送，未实施 P1。

#### 实现与证据

| 项目 | 实际改动 | 验证与边界 |
|---|---|---|
| C1 | `src/components/datasets/DatasetPanel.tsx`、新增 `FolderLabels.tsx`、`folder-labels.css`。数据页打开即预览。以跨页已勾选图片为限，未勾选时使用当前筛选结果或全部登记图片的明确 ID 列表，显示项目、登记根、数量和交集。层级可改，支持选择现有标签、指定名称、排除和更新预览。 | 验证训练集/批次A/PP、实物号、中文、日期、混合和空目录。修改模式或规则后必须更新预览，范围变化关闭旧预览。材料列和筛选在应用及撤销后重新获取。类别层级为启发式建议，请用户核对。 |
| C2 | `src-python/spectrumagent/annotation/labels.py`、新增 `folders.py`。项目内按 Unicode NFKC、空白归一化及大小写折叠对名称与编码统一查找。多 ID 冲突不自动合并，可明确选 ID。同批同名只新建一次。 | `br-pc-red.log` 复现旧 PP/L001 不复用、同目录两张无法限定一张。新 HTTP 测试只给所选图关联原 PP。已测同名、重名、代码歧义、删除、重命名及多目录归并。 |
| C3 | `folders.py`、`api/annotations.py`、`api/openapi.json`、`agent/tools/interactive.py`、`src-tauri/src/annotation.rs`、`src/components/annotation/api.ts` 和 `types.ts`。单次登记索引，预览签名绑定项目、根、目录规则、图片集合、登记信息、源文件摘要、标签、已有关系与批次。事务内复算，失败整批回滚，重放返回已提交回执。 | 100 张登记图片取 5 张，跟踪 SQL 只扫描一次登记索引。验证根外、空选、替换、同路径等长改写并恢复时间、项目切换、篡改和故障回滚。旧请求要求重预览。当前助手仍禁用旧目录工具，独立注册的兼容适配器也只允许有预览凭据的图片赋类。 |
| C4 | `automatic.py`、`review.py`、`draft.py`、`session.py`、`confirmation.py`、`folders.py`、`AutomaticPanel.tsx` 和 `auto-api.ts`。图片赋类不生成任务、区域或正式文件。逐目录确认同类后，读取当前有效候选时生成建议，后续生成也适用。目录建议与模型证据分栏，冲突禁批采，单项采纳须复核批次、来源、轮廓、像素、修订和类别。 | 仅安全的待核查前景显示“接受目录预填”。混合、背景、人工覆盖、拆分、风险、缓存失效等不自动预填。保留人工决定，支持改类和撤销，沿用 P0-A 确认流程。正式快照与来源汇总记 `folder`，沿用数据库大类 `transfer`，核查记录可追到原目录、批次及模型证据。未增加自动发布或参考谱学习入口。 |
| C5 | `annotation/migrations.py`、`folders.py`、`labels.py`、`storage/workspaces.py`。批次和关联记录留在 SQLite。实际删除、修改、合并会使原批次失去撤销权限，重连会使同类授权失效。重扫只预览差异。 | 跨重启撤销、重复撤销、原有关联、后续批次、原样重建关联和两种合并方向均有测试。真实文件移动再走 `relink_sources`，旧建议失效，显示原路径与新路径、PP 到 PE 的差异，不自动重标。撤销仅影响本批可撤销的关联和预填，保留标签字典、人工核查和正式结果。 |

#### 联调发现与修正

1. 首次桌面应用后，材料列表因返回内部 `deleted_at` 字段被严格响应模型拒绝。修复 `session.py`，新增真实 HTTP 材料读回断言并重跑桌面。
2. 新增文件夹标签后，旧工作态扩充类别表会被算作编辑，影响确认版本的训练准入。改为只在工作态展示新增未用类别，实际编辑时再纳入草稿。新任务保留精确的持久化起点。重启放弃后仍按原确认摘要验证，未放宽保存校验。复现见 `br-pc-core.log` 与 `br-pc-restoreRed.log`，对应回归见 `test_folder_review_and_persistence` 和 `test_folder_palette_then_discard_restores_exact_confirmed_draft`。

#### 验证与复跑

正式测试去重 **348 项通过**，Python 244 项、前端 78 项、Rust 26 项。原 P0-A、P0-B 验收组包含在内，重复复跑不累计。日志均在 `.runtime/`。

| 日志 | 内容 |
|---|---|
| `br-pc-folders.log` | 新增 `tests/test_annotation_folders.py` 28 项。含真实 HTTP、SQLite、重连服务、可控掩膜与分类结果。最后追加的逐目录确认测试覆盖两目录只授权一个、只有图片类别时不生成任务、生成后仍待核查。 |
| `br-pc-final0.log` 至 `br-pc-final4.log` | 40、26、59、48、43 项，共 216 项。文件分组见下。 |
| `br-pc-ab0.log` 至 `br-pc-ab2.log` | 补测精确回退后重跑原 140 项，其中 43 项为 repairs、current_workflow、workspace_persistence、publication，57 项为 auto、preparation、evidence，40 项为 refresh、contour_identity。 |
| `pc-ui.log`、`pc-rust.log` | 78 项前端通过，含 `tests/annotation-auto.test.mjs` 新增的范围、规则、凭据与目录采纳测试。Rust 26 项通过，新增范围和固定路由测试。 |
| `pc-validation.log`、`pc-diff.log`、`pc-debug.log` | TypeScript、OpenAPI 快照、Python 编译、Git 差异检查通过，开发模式 debug 构建成功。 |
| `br-pc-probes.log` | 原 BR1–BR6 对照、真实 SAM CPU 两条路径及第三轮追加探针共 23 项通过，单列。保留统筹校正的状态断言和原脚本。 |

仓库根目录 PowerShell 复跑，Python 均使用新的隔离目录。

```powershell
$env:PYTHONPATH='src-python;tests;.'
$env:PYTHONUTF8='1'
$env:OMP_NUM_THREADS='3'
$env:MKL_NUM_THREADS='3'
$groups=@(
  'annotation_publication annotation_auto annotation_preparation',
  'annotation_repairs current_workflow workspace_persistence',
  'annotation_evidence annotation_refresh',
  'annotation_contour_identity manual_labels chat_labels agent_tool_kits workspace_training',
  'data_intake project_scopes project_storage',
  'annotation_folders'
)
foreach ($group in $groups) {
  $tests=$group.Split(' ') | ForEach-Object { "tests/test_$_.py" }
  .\.venv\Scripts\python.exe -m pytest -q --tb=short -p no:cacheprovider @tests --basetemp ".runtime/pc-$(New-Guid)"
  if ($LASTEXITCODE) { throw $group }
}
.\.venv\Scripts\python.exe -m pytest -q -s --tb=short -p no:cacheprovider .runtime/verify_b_elw1fr5_same.py .runtime/verify_b_elw1fr5_undo.py .runtime/verify_b_elw1fr5_real.py .runtime/p0b_real.py .runtime/b3_fofrmy2_more.py .runtime/check_b_722l3gf_extra.py .runtime/check_b_722l3gf_http.py .runtime/verify_b_elw1fr5_cache.py --basetemp ".runtime/pc-$(New-Guid)"
node --test --test-concurrency=1 tests/annotation*.test.mjs tests/sam-annotation.test.mjs tests/assistant-catalog.test.mjs tests/chat-labels.test.mjs
cargo test --offline --manifest-path src-tauri/Cargo.toml --lib annotation::tests
node node_modules/typescript/bin/tsc --noEmit
.\.venv\Scripts\python.exe scripts/update_api_schema.py --check
git diff --check
cargo build --offline --manifest-path src-tauri/Cargo.toml --bin spectrum-agent
.\.venv\Scripts\python.exe .runtime/pc-desk/desktop.py
.\.venv\Scripts\python.exe .runtime/pc-desk/verify.py run-ac491bd
```

#### 桌面证据及剩余风险

- 最终目录 `.runtime/pc-desk/run-ac491bd/`，另两次成功记录为 `run-37df418` 和 `run-d2dbaa5`。复跑时将 verify.py 参数替换为新目录名。见各目录 `events.log`、逐步文件清单和 `.runtime/pc-verified.log`。驱动分别隔离数据根、WebView2、临时文件、数据库和合成 ENVI。使用真实 Tauri 调试程序、Vite、产品数据页、标注工作台、保存弹窗、Rust IPC 和 Python 开发侧车。应用就绪后由脚本挂载产品组件并点击，候选准备经真实 IPC 调用，桌面使用固定分割掩膜。真实 SAM CPU 独立验证。未做首页起逐屏人工走查。
- 每次三轮启动。第一轮勾选同目录两图中的一张，预览取消不写关联，应用复用 PP/L001，筛选只剩一张，撤销后为零，再明确授权同类预填。第二轮重开接受目录预填、另一项标为非目标、整图核查、取消摘要，此前零正式文件。明确点击确认保存后 7 个 JSON/NPZ 文件。第三轮重开撤销预填批次，人工核查及正式结果保留，7 文件 SHA-256 与纳秒修改时间未变。只读核对仅 16 个 PP 像素、1 条确认版本、1 张符合训练准入、0 条未关闭核查、0 条待恢复发布，第二图无本批关联，SQLite 完整性及外键检查通过。
- 单次最多 1000 张、1000 个目录，沿用标签请求 64 KiB 限制。长路径或大量自定义映射可能需缩小批次。预览和应用分别流式复核原文件，超大数据集性能未压测。未提交的预览在后端重启后需重做，已应用的关联、批次及人工进度可跨重启。层级和前景筛查为启发式判断，不能证明真实业务识别率。未测试 GPU、多独立后端并发、物理断电和满盘。WebView2 退出仍有窗口类注销 1412 日志，退出码为 0，重开与数据验证通过。Python 有 Starlette 客户端弃用提示，Git 有用户级 ignore 读取和换行提示。
- 当前 C1–C5 标记为待验收，由统筹独立复核。P1 尚未开始。

### 2026-12-14 · P0-C 第一轮统筹独立验收未通过

**C1–C3 分项通过，C4、C5 返修。** 按 [CR1–CR3 返修单](fix-p0-c.md) 处理，P1 暂缓。基线 `master / 0e495b7` 加现有未提交修改。统筹本轮只更新任务文档、添加隔离探针和证据，未修改业务代码与正式测试。全程使用合成数据及开发模式，未打包、发布、拉取、提交或推送。

#### 新发现和复现证据

| 编号 | 本轮独立复核结果 | 对照与影响 |
|---|---|---|
| CR1 | A 已完成手绘或整图核查，B 只做图片赋类并新建类别。A 持久化草稿仍有 1 类，内存展示 2 类。两次取新摘要均允许确认，提交却都返回“草稿已变化，请重新读取后提交”。重启、撤销 B 批次后仍可复现。 | 使用已有类别时成功。批量提交旧草稿失败、新画的图成功，只重试失败项仍失败。旧图 7 个文件未改写。优先修复合法保存被阻断的问题。 |
| CR2 | PP 目录中图片的实际有效人工像素已含 PP 和 PE，仍下发目录采纳凭据。用当前修订接受先前的 PP 目录建议或批量采纳同向模型推荐，HTTP 均返回 200。原有两块人工区域外又增加一块 PP。 | 只读核实新增来源分别是 folder 和 model。已有正式混合结果、重启、单个目标人工改为 PE 后都需检查。纯 PP 同类前景与逐项手选正例可用。未确认前均未自动发布。 |
| CR3 | 初始无关联，A 首次关联 PP，B 沿用。先撤 A 再撤 B，回执均成功，剩余活动批次 0，SQLite 和材料查询仍有 1 条 folder 关联。连续三批也可复现。 | 反向撤销 B、A 时归零。后续批次仍在使用时应保护，最后解除依赖时须能撤回最初由本轮创建的关联。原有人工关联和同键重建项的保护对照通过。 |

#### 独立复跑

- 按交接命令复跑正式测试 **348/348**。Python 六组依次 40、26、59、48、43、28，共 244 项，已含 A、B 原 140 项及 C 新增 28 项。前端 78 项，Rust 转发 26 项。TypeScript、OpenAPI 快照、Git 差异检查通过。日志在 `.runtime/c1_y60hav8_0.log` 至 `_5.log`、`_node.log`、`_rust.log`。
- BR1–BR6、真实 SAM CPU 和 B 阶段追加的原 23 项专项测试全部通过。单列，不重复计入正式测试。见 `.runtime/c1_y60hav8_6.log`。
- 本轮新增 **27 项独立验收测试，9 项通过、18 项失败**。失败为上述三类问题在不同路径的复现。文件前缀均为 `.runtime/c1_y60hav8_`，同名 `.py` 和 `.log` 保留。脚本摘要见 `original.sha`，复跑命令见返修单。

| 探针 | 通过 | 失败 | 范围 |
|---|---:|---:|---|
| `save` | 1 | 5 | L0、L2、新旧摘要、重启与原有文件覆盖 |
| `saveapi` | 2 | 3 | HTTP 单图、批量与按图重试、撤销后提交、复用已有标签、等长改源并恢复修改时间 |
| `cross` | 1 | 6 | 混合图、人工改类、已有正式结果、重启、重复批次与已确认训练资格 |
| `http` | 5 | 4 | 真实 API 的混合图单项与批量、同类与手选对照、两批和三批撤销顺序、后续人工变更 |

- 另用 `.runtime/c1_y60hav8_db.py` 只读复核 27 个案例数据库。快速检查及外键检查通过，待恢复发布记录为 0。已核实失败保存回执、混合草稿来源和残留关联，详见 `.runtime/c1_y60hav8_db.log`。

#### 桌面验证与保存边界

- 独立运行 `.runtime/pc-desk/desktop.py` 和 `verify.py run-c482c98`，三轮真实 Tauri 开发模式启动均正常退出。见 `.runtime/pc-desk/run-c482c98/events.log` 和 `.runtime/c1_y60hav8_desk.log`。两图只选一图，复用 PP/L001，预览取消、筛选、撤销、授权预填、重启、人工核查及保存取消均正确。此前正式文件为 0，点击确认后 7 个，重启撤销目录批次后哈希及纳秒修改时间不变。正式版本 1 条，PP 像素 16 个，无未关闭核查及待恢复发布。此流程复用已有类别、按顺序撤销，未覆盖本轮发现的三个交叉场景。
- 本轮未发现绕过人工确认写正式 JSON 的行为。桌面由脚本驱动产品组件、WebView2、Rust IPC 和 Python 开发侧车，分割用固定掩膜。未从首页逐屏人工走查，未测实际业务精度、超大规模性能、GPU、物理断电、实际满盘或多独立后端并发。三次退出均见 WebView2 1412，退出码为 0。Python 有 Starlette 测试客户端弃用提示。

### 2026-12-14 · P0-C 第一轮返修交接 · CR1–CR3 待复验

基线 `master / 0e495b7` 加原有本地修改。仅使用隔离合成数据、开发模式和本机调试程序。未打包、发布、拉取、提交或推送，未开发 P1。原始验收记录与脚本未改动。

#### 修复前后与文件

先按返修单用新目录复跑四份原始脚本。修复前 **9 通过、18 失败**，修复后 **27 通过、0 失败**。对照 `.runtime/crf-before.log`、`.runtime/crf-after.log`。对照 `.runtime/c1_y60hav8_original.sha` 核验四份脚本 SHA-256 均一致。

| 问题 | 原因、改动与边界 | 隔离验证 |
|---|---|---|
| CR1 待复验 | `src-python/spectrumagent/annotation/confirmation.py`、`session.py`、`draft.py`。原来摘要按工作态、提交按持久化文档比较。现在两处统一生成保存用状态。核对修订、完整在用标签表与顺序、前缀、全部区域与来源，仅对能证明属于目录批次且无区域和像素使用的末尾新增标签，按原草稿文档和对应 ID 索引发布。完整项目标签仍进入签名。暂存前及事务内继续精确比较数据库文档，不改其他图、工作态或历史。 | 原 save、saveapi 8 个失败转通过，11/11 通过，见 `crf-one.log` 与最终全组。HTTP 批量从旧图失败变为两张一次成功、14 文件。正式测试核对文档、索引、像素、确认哈希与训练，覆盖重开、撤销 B、旧摘要失效、重放、重分割再放弃。模拟暂存后同修订换来源或像素、文件替换后抛错，旧文件内容与修改时间保留。 |
| CR2 待复验 | `folders.py`、`automatic.py`、`review.py`、`src/components/annotation/AutomaticPanel.tsx`。以整图最终栅格可见的类别编码解析本项目有效标签身份。忽略背景、未使用、已擦除、被覆盖和不确定像素。存在不同材料时保留目录提示及模型证据，标记类别冲突，隐藏目录采纳并禁止普通批采。读回与决定共用判断，CAS 校验草稿修订，事务内再核对关联与标签。 | 7 个失败转通过。HTTP 混合图旧凭据和同向模型批采均从 200 变为 400，草稿保持两区。纯 PP 预填及人工单项指定仍为 200。已覆盖改类、补画、撤销、切图、重开、正式混合图和不同像素覆盖。见 `crf-two.log`、`crf-after.log`。 |
| CR3 待复验 | `folders.py`、`migrations.py`。原逻辑在创建批次先撤销时遗失归属。现分开核对首次创建证据、关联是否仍有效、其他未撤批次依赖。最后一批撤销才移除有连续创建证据的目录关联，跳过项给出原因。新增插入触发器，覆盖 SQLite REPLACE 可能不触发删除事件的情况。旧授权不会因撤销后续批次而复活。 | 3 个失败转通过。HTTP AB、BA、三批顺撤均归零。新增三批全部 6 种顺序、多图部分交集、跨重启、重复回执、原人工关联、同键替换与修改保护。旧合并用例也通过。 |

#### 正式回归与复跑

- 新增 `tests/test_annotation_folder_repairs.py` 23 项、`tests/annotation-auto.test.mjs` 1 项。正式合计 **372 项通过**，其中 Python 267、前端 79、Rust 26。P0-C 原开发交接的六组测试各 40、26、59、48、43、28 项，日志依次为 `.runtime/crf-reg0.log` 至 `crf-reg5.log`。新增组见 `crf-repairs.log`，前端及 Rust 见 `crf-ui.log`、`crf-rust.log`。
- BR1–BR6 与真实 SAM CPU 等原 23 项专项回归通过，见 `crf-reg6.log`。本次统筹 27 项通过。两组专项单列，重复复跑不计入正式总数。TypeScript、OpenAPI 快照、Python 编译、差异检查及 Tauri Debug 构建通过。
- 完整复跑沿用上方 P0-C 开发交接「验证与复跑」中的六组 Python、B 专项、Node、Rust、类型、契约和 Debug 命令。另在仓库根目录 PowerShell 执行以下命令，桌面使用本轮专门驱动。每次测试使用新的隔离目录。

```powershell
$env:PYTHONPATH='src-python;tests;.'
$env:PYTHONUTF8='1'
$env:OMP_NUM_THREADS='3'
$env:MKL_NUM_THREADS='3'
$probes=@('save','saveapi','cross','http') | ForEach-Object { ".runtime/c1_y60hav8_$_.py" }
.\.venv\Scripts\python.exe -m pytest -q -s --tb=short -p no:cacheprovider @probes --basetemp ".runtime/cr-$(New-Guid)"
.\.venv\Scripts\python.exe -m pytest -q -s --tb=short -p no:cacheprovider tests/test_annotation_folder_repairs.py --basetemp ".runtime/cr-$(New-Guid)"
.\.venv\Scripts\python.exe .runtime/crf-desk/desktop.py
# 将下面的目录名替换成上一步输出的新目录名
.\.venv\Scripts\python.exe .runtime/crf-desk/verify.py run-f595f89
```

#### 真实桌面与边界

- 本轮独立驱动在 `.runtime/crf-desk/`。最终 `run-f595f89/events.log`、分步文件清单、`.runtime/crf-desk3.log` 和 `.runtime/crf-verified3.log`。三次真实 Tauri Debug 启动均正常退出。隔离数据根、WebView2 配置、合成 ENVI 和本地数据库。通过 Vite 挂载产品 DatasetPanel、AutomaticPanel、SaveDialog，使用 Rust IPC 和 Python 开发侧车。手绘用区域接口，逐项指定调用实际面板控制器，按钮与筛选由脚本操作。使用固定掩膜和隔离分类器，真实 SAM CPU 另行回归。
- 第一次启动对 A 连续赋类及授权，取得正常推荐，补画 PP 和 PE，重放目录凭据返回 FOLDER_STALE，批采返回 AUTO_RISK。第二次启动读回“请逐项判断”，保留模型票数，目录及批量按钮不可用。人工指定第一个候选为 PP，第二个标非目标，整图核查。只给 B 新建“新材料”，A 草稿原文和修订不变。先撤 A 的创建批次，提示仍被使用，PP 仍匹配 1 张。
- 第三次启动取消保存摘要，至此 0 个正式结果文件。点击确认保存后 7 个 JSON/NPZ 文件。撤销最后一个 PP 批次，筛选从 1 张变为 0 张，仅 B 保留新材料关联。文件 SHA-256 与纳秒修改时间不变。只读复核正式文档、草稿、确认摘要一致，PP 25 像素、PE 9 像素，1 条确认版本，0 个未关闭核查、0 条待恢复发布。SQLite 完整性及外键通过。
- 前两次驱动分别等待已消失的 PP 选项、已自动关闭的弹窗而超时（`run-54ca4da`、`run-9f0f1c3`）。仅调整隔离驱动，在撤销前选择筛选项并检查范围变化后的实际页面及材料接口。最终完整复跑通过。WebView2 退出仍见 1412，退出码 0。测试客户端仍有弃用提示。
- 不对旧版已经全部撤销的历史批次做启动时自动删关联。跨版本历史遗留数据未做批量清理。本次验证覆盖依赖尚在及本轮创建后完全撤销的路径。未使用真实业务数据，未从首页逐屏手动操作，未测 GPU、满盘、物理断电、多后端并发及大规模性能。保持 P1 暂缓，交统筹第二轮独立复验。

### 2026-12-15 · P0-C 第二轮统筹独立验收通过

**C1–C5 已验收，CR1–CR3 关闭。** 本轮于 12 月 14 日开始，15 日完成。验收基线为 `master / 0e495b7` 加本地未提交修改。P0 三个阶段的开发模式验收完成，下一项为 [P1-D 项目参考谱](start-p1-d.md)，尚未开发。统筹本轮只写入隔离测试脚本、证据与任务文档，未改产品代码与正式测试，未使用业务数据，未打包、发布、拉取、提交或推送。

#### 逐项复核

| 编号 | 第二轮验证结果 |
|---|---|
| CR1 | 摘要与提交共用 `publication_state`。只在核对原草稿、类别前缀、区域与未使用的文件夹新增类别后按原文档发布。完整项目标签仍参与摘要，暂存及写事务内均核验。手绘、L2、重启、覆盖、撤销关联后重试均通过。跨图批量两张首次均成功，14 个正式文件。 |
| CR2 | `check_foreground` 依据最终有效像素区分类别。混合图重放旧目录建议及批量采纳同向模型推荐均返回 HTTP 400，数据库只保留原 PP、PE 两个人工区域。纯 PP 接受预填、混合图手动指定均为 HTTP 200。改类、擦除、覆盖、背景、重启和撤销对照通过。 |
| CR3 | 初始批次先撤时保留有效依赖，最后一个依赖撤销时核对原始归属。两批正反序、三批六种顺序、部分重叠和重启均通过。复核初始无关联的两批与三批 HTTP 场景，全部撤销后关联归零。原人工关联、后续同键替换、合并和人工重建保留。 |

#### 复跑与额外验证

沿用上文开发交接的文件分组与命令。以下本轮日志前缀为 `.runtime/c2_px69afa_`，各组使用新的隔离目录。首轮四份原始探针 SHA-256 均与 `.runtime/c1_y60hav8_original.sha` 相同。

| 证据 | 独立复跑结果 |
|---|---|
| `0.log` 至 `5.log`、`7.log` | 原六组 40、26、59、48、43、28 项，新增返修 23 项，Python 共 267 项。 |
| `node.log`、`rust.log` | 前端 79 项、Rust 标注转发 26 项。正式回归共 **372/372**。TypeScript、OpenAPI 快照、Python 编译和 Git 差异检查通过。 |
| `8.log`、`6.log` | P0-C 首轮探针从 9 通过、18 失败变为 **27/27**。B 阶段专项 **23/23**，包括两条真实 SAM CPU 路径。重分割、放弃并刷新后，保留 600 像素拒绝区和 421 像素待核查区。 |
| `more.py`、`more.log` | 本轮新增 7 项通过。跨三张图的草稿分别有 1、2、3 类，旧摘要拦截，新摘要生成 21 个文件。继续用新增类修改第一图，其他图片文件保持原样。另测暂存期间另一图真实赋类后首存和覆盖均拒绝旧请求、重试成功，以及新类改判重启撤销、合并与手工重建。 |
| `extract.py`、`extract.log` | 另加 1 项现有快照读取和区域提取兼容测试。确认前没有快照，保存后两个同类物体在局部擦除后分别有 15、16 个有效像素。现有 `region_median` 的两条结果与从原始像素独立计算的结果一致，读取前后 7 个文件不变。此项不评价识别精度。 |
| `db.py`、`db.log` | 只读核对 27 个原探针、7 个新增交叉测试及本轮返修桌面实例，共 35 个 SQLite 数据库、20 个正式版本。确认文档摘要、类别索引、重绘像素、数据库逐类面积一致，完整性与外键检查通过，无未完成发布。 |

#### 桌面与边界

- 两套 Tauri 开发脚本独立运行，共六次启动、退出。返修场景见 `.runtime/crf-desk/run-90c0b4f/events.log` 和 `.runtime/c2_px69afa_desk.log`。旧目录凭据及批量采纳均被拒，重启后提示逐项判断。B 新建类别不改 A 的草稿及修订，A 确认后 PP 25 像素、PE 9 像素。撤销最后一个 PP 依赖后筛选归零，B 的新关联保留。另只读复核开发方 `run-f595f89`，不重复计数。
- 正常预填对照见 `.runtime/pc-desk/run-645adbe/events.log` 和 `.runtime/c2_px69afa_desk2.log`。只给所选图关联 PP，用户采纳后确认保存，PP 16 像素。两套流程取消时均为 0 个正式文件，点击确认后 7 个，撤销关联后仍为 7 个，SHA-256 和纳秒修改时间保持一致。未发现绕过人工确认发布的行为。
- 桌面使用合成 ENVI、固定掩膜、脚本驱动产品组件及部分直接调用接口，真实 SAM CPU 另行运行。未从首页逐屏人工走查。六次均出现既有 WebView2 窗口注销错误 1412，退出码为 0，数据复核无异常。Python 测试有 Starlette 弃用提示。不自动清理旧版已全部撤销批次的历史残留。尚未验证真实业务识别精度、GPU、超大规模性能、实际满盘、物理断电和多后端并发。

### 2026-12-15 · P1-D 项目参考谱开发交接 · D1–D6 待验收

基线为 `master / 0e495b7` 加本地 P0-A、P0-B、P0-C 等已有修改。本地未提交。范围仅限项目内已确认区域，未做 P1-E、P2。工作台路径为 L2 → 项目参考谱 → 核对用途和授权 → 勾选示例与目标 → 用已保存核查结果更新推荐 → 确认范围并准备候选。准备候选、采纳和保存用途均不发布正式文件。正式发布沿用整图核查与「确认保存」。

#### 分项实现及证据

以下 Python 文件未写目录时位于 `src-python/spectrumagent/annotation/`，组件位于 `src/components/annotation/`。下表的测试名在 `tests/test_annotation_references.py`，按函数名列举，参数化按实际用例计数。

| 项目 | 实现与改动文件 | 测试证据 |
|---|---|---|
| D1 待验收 | `confirmation.py`、`session.py`、`migrations.py`、新增 `references.py`、`../storage/workspaces.py`。确认发布事务写入源指纹、操作号和快照各部分的组合摘要。限定当前项目，核对 confirmed_cube_ids、回执、修订、文档、源文件、快照及实际 label_index。直接采纳的建议、目录预填、未确认及无法核实来源的记录不能作为示例。人工绘制、辅助选区、人工指定和改类还要另行授权。三张参考表保留在本地数据库。 | `test_end_to_end`、`test_no_implicit_proof_and_missing_axis`、`test_dependency_stale_rejects_single_and_batch`。同路径覆盖、草稿、篡改快照、原始数据和用途变化均拦截。 |
| D2 待验收 | `references.py`、新增 `ReferenceDialog.tsx`。分别展示区域、图片、已知实物、批次与缺项。逐区域设置用途、授权和版本号。独立测试按图、原始数据摘要、实物隔离，按批次核对时额外隔离批次。重复文件、来源与目标重叠、跨项目、过期预览和授权版本不一致均拒绝。 | `test_scope_permission_and_independence`、`test_object_count_and_batch_block`、`test_scope_approval_stale_or_wrong_project`。 |
| D3 待验收 | `references.py` 复用 kernel.selections 与 RegionMap 最终归属，不再去边。每区域保留中位谱和像素数、离散度、类别与来源。非有限、反射率越界、过暗和饱和像素剔除，有效像素要求至少 4 个且比例至少 80%。 | `test_final_ownership_and_quality` 同类两区域经擦除和不确定标记后分别保留 33、34 像素。`test_overwrite_trimmed_support_and_invalid_pixel` 核对完全覆盖、3 像素拒绝、去边后 16 个像素中 15 个有效，逐像素独立计算中位谱一致。NaN 源图由原超像素保存检查拒绝，正式快照测试用有限负反射率，非有限值另有匹配测试。 |
| D4 待验收 | `references.py`、`automatic.py`。只比较可核实、同轴同单位同读取条件的反射率。每类取最近参考，比较不同类前两名的光谱角及差距。按实物或批次留组，排除同实物和相同原图。单类、证据不足、组间重叠、低质、背景、混合、过远或近似冲突均可不给标签。 | `test_angle_refusals` 的 11 个用例、`test_background_and_cache_loss_guard`、`test_valid_batch_then_label_rename_invalidates`。 |
| D5 待验收 | `auto_model.py`、`automatic.py`、`review.py`、`folders.py`、`evidence.py`。为项目参考谱单列来源与轮次，保留模型及目录证据，冲突或人工前景不一致时限制批量采纳。按需提供区域与两类对比曲线，沿用原核查、拆分、拒绝和改类。同步 `../api/annotation_auto.py`、`../api/openapi.json`、`src-tauri/src/annotation.rs`、`auto-api.ts`、`AutomaticPanel.tsx`、`BatchPreparation.tsx`、`ReferenceDialog.tsx`、`annotation.css`。 | `test_real_api_and_spectra`、`test_combined_archive_conflict`、`tests/annotation-auto.test.mjs` 新增作用域转发与新鲜、过期两种面板测试。桌面回读正式区域与审计记录，可按 reference_id 对应本地集合、参数、人工决定和确认操作。 |
| D6 待验收 | `references.py`、`preparation.py`、`automatic.py`、`review.py`。冻结预览的来源、参数、曲线、目标源和任务状态，按集合摘要持久化。准备、提交结果、读取、采纳和写事务复核依赖。范围确认后复用轮廓，只更新待核查项，缓存缺失时保护旧任务。 | `test_explicit_refresh_reuses_masks_keeps_decision_and_undo`、`test_failed_update_keeps_prior_job_and_split`、`test_cancel_refresh_keeps_ready_candidates`、`test_concurrent_read_never_waits_for_preview_lease`。复用时若再调用分割则测试失败。 |

#### 开发模式证据

- 正式测试 **406 项通过**。Python 既有 267 项分别见 `.runtime/pd-reg0.log` 至 `pd-reg5.log` 和 `pd-reg7.log`，对应 40、26、59、48、43、28、23 项。新参考谱 31 项见 `.runtime/pd-complete.log`。前端 82 项见 `.runtime/pd-ui.log`，Rust 标注转发 26 项见 `.runtime/pd-rust.log`。修复桌面并发问题后另复跑 preparation 9 项，见 `.runtime/pd-prep.log`，不重复计数。
- 专项 **58 项通过**，单列。B 阶段 23 项含真实 SAM CPU，见 `.runtime/pd-reg6.log`。C 阶段 35 项含原 27 项及追加验证，见 `.runtime/pd-reg8.log`。原探针未改动。Python 编译及 git diff --check 通过，TypeScript 无报错，OpenAPI 隔离快照一致，Rust dev 构建成功，见 `.runtime/pd-tsc.log`、`pd-schema.log`、`pd-debug.log` 及复跑命令。
- 初次桌面联调发现候选回读与画布预览并发超时。见 `.runtime/pd-desk/run-6fb9e96/`、`run-b64e6e4/`。进度现在仅读取任务状态，冻结集合复核不再反向获取会话锁，仍核验回执、文件与数据库。
- 修复后两套隔离数据分别走通三次真实 Tauri Debug 启动。见 `.runtime/pd-desk/run-3336c9e/events.log`、`.runtime/pd-desk/run-e7cc44d/events.log` 与各阶段文件清单。合成 ENVI，两张示例图共四件实物，选两张目标。无归档模型，首个目标推荐 PP，距离 0.215°。重启后查看曲线、采纳、人工改为 PE、整图核查、取消、确认保存。再次授权该改类区域后仅更新第二张图，5 条参考因类间重叠转为只比较，复用轮廓，保留拒绝决定，再重启复核。
- 两套数据只读复核均通过，见 `.runtime/pd-verified.log`。正式 JSON 和 NPZ 共 14 → 取消仍 14 → 确认后 21 → 更新及重启仍 21。旧文件 SHA-256 和 mtime_ns 一致，3 张确认图与回执、快照文档、操作号相符，1 张仍在核查，SQLite 完整性及外键正常，无未完成发布。

#### 本机复跑

在项目根目录 PowerShell 使用现有开发依赖和本机探针。下列 Python 分组按 reg0 至 reg8 顺序，各次使用新临时目录。桌面脚本需要本机 1420 端口空闲且没有其他 SpectrumAgent 进程，自动创建新 run 目录。最后一行只读检查本次两个既有目录，复跑时可替换为新目录名。

```powershell
$env:PYTHONPATH='src-python;tests;.'
$env:PYTHONUTF8='1'
$env:OMP_NUM_THREADS='3'
$env:MKL_NUM_THREADS='3'
$python='.\.venv\Scripts\python.exe'
& $python -m pytest -q --disable-warnings --show-capture=no --tb=short -p no:cacheprovider tests/test_annotation_references.py --basetemp ".runtime/pd-$(New-Guid)"
$groups=@(
  'tests/test_annotation_publication.py tests/test_annotation_auto.py tests/test_annotation_preparation.py'
  'tests/test_annotation_repairs.py tests/test_current_workflow.py tests/test_workspace_persistence.py'
  'tests/test_annotation_evidence.py tests/test_annotation_refresh.py'
  'tests/test_annotation_contour_identity.py tests/test_manual_labels.py tests/test_chat_labels.py tests/test_agent_tool_kits.py tests/test_workspace_training.py'
  'tests/test_data_intake.py tests/test_project_scopes.py tests/test_project_storage.py'
  'tests/test_annotation_folders.py'
  '.runtime/verify_b_elw1fr5_same.py .runtime/verify_b_elw1fr5_undo.py .runtime/verify_b_elw1fr5_real.py .runtime/p0b_real.py .runtime/b3_fofrmy2_more.py .runtime/check_b_722l3gf_extra.py .runtime/check_b_722l3gf_http.py .runtime/verify_b_elw1fr5_cache.py'
  'tests/test_annotation_folder_repairs.py'
  '.runtime/c1_y60hav8_save.py .runtime/c1_y60hav8_saveapi.py .runtime/c1_y60hav8_cross.py .runtime/c1_y60hav8_http.py .runtime/c2_px69afa_more.py .runtime/c2_px69afa_extract.py'
)
foreach ($group in $groups) {
  $files=$group.Split(' ')
  & $python -m pytest -q -s --tb=short -p no:cacheprovider @files --basetemp ".runtime/pd-$(New-Guid)"
  if ($LASTEXITCODE) { throw $group }
}
& $python scripts/update_api_schema.py --check
node node_modules/typescript/bin/tsc --noEmit
node --test --test-concurrency=1 tests/annotation*.test.mjs tests/sam-annotation.test.mjs tests/assistant-catalog.test.mjs tests/chat-labels.test.mjs
cargo test --offline --manifest-path src-tauri/Cargo.toml --lib annotation::tests
cargo build --offline --manifest-path src-tauri/Cargo.toml
& $python .runtime/pd-desk/desktop.py
& $python .runtime/pd-desk/verify.py run-3336c9e run-e7cc44d
```

#### 适用边界与风险

- 旧正式记录若没有确认时源摘要和快照凭据，保留原结果并显示排除原因，不自动补发凭据。实物编号及独立测试用途依赖项目内的人工登记，无法识别未申报的跨图同一实物。未知分组不推算实物数，缺少可验证的对照时不给出类别。
- `region-median-angle-v1` 的距离为度。留组最近同类最大角为 A，最近异类最小角为 B。仅在各样例均能比较且分离时取上限 min(1.5A + 0.05B, 0.45B)，最小类别差为留组最小正差距的四分之一。属于保守启发式规则，不能解释为正确率。每轮最多 256 条、合计 100 万个参考谱数值，单区域最多 400 万个像素波段值。大量图片的文件摘要开销及长期轮次存储增长尚未压测。
- 桌面由 Vite 挂载产品组件、脚本点击和部分真实 IPC 共同驱动，使用固定掩膜。模拟归档分类器用于冲突用例。真实 SAM CPU 是独立 B 回归。未从首页逐屏手工走查，未验证真实材料精度、GPU、实际满盘、物理断电和多后端并发。退出日志有既有 WebView2 窗口注销 1412 提示，Python 有 Starlette 弃用提示，未影响上述核验。未操作业务数据，未打包、发布、拉取、提交或推送。等待统筹独立验收。

### 2026-12-15 · P1-D 第一轮统筹独立验收未通过

**当前处理 [第一轮返修 DR1–DR5](fix-p1-d.md)。P1-E 与 P2 均未开始。** 本轮依据 [开工提示词](start-p1-d.md) 复核，基线 `master / 0e495b7` 加本地未提交修改。保留开发交接原文，以下为独立验收结论。

#### 分项结论

| 项目 | 复核通过的范围 | 尚未通过的部分 |
|---|---|---|
| D1 参考准入 | 确认凭据、快照、来源、直接采纳排除和未确认隔离 | DR1 跨版本实物限制失效时仍能冻结光谱。与 D2 联动复验。 |
| D2 分组与用途 | 同版本重叠拦截，冻结后新增测试限制能拦截旧建议 | DR1 只修改无关区域并覆盖保存后，原区域丢失实物编号和批次。DR2 历史测试声明仍生效却无法在当前列表管理。 |
| D3 区域提取 | 擦除、不确定、异类覆盖和越界值组合后，独立计算的 26 个有效像素中位谱一致 | DR3 未处理 ENVI 声明的无效值。DR4 含大量异类的混合参考进入阈值计算。 |
| D4 匹配与拒判 | 首选与异类备选角度、单类拒判、证据不足及已知类明显分歧 | DR4 大量远离全部参考的像素仍可能被判为正常。DR3 无效像素使有效比例偏高。 |
| D5 工作台与证据 | 曲线、正式来源、人工改类、取消及确认保存、目录与归档模型冲突保护 | DR2 历史用途不可见。DR3–DR4 实测异常候选能批量进入草稿。DR5 重试入口需要联调。 |
| D6 轮次与更新 | 保留已核查决定和轮廓，确认图刷新后仍具训练资格，真实人工编辑或执行中撤销授权能阻止过期结果 | DR5 自身失败、停止或空结果改变任务状态，重试被误判为目标变化。 |

#### 独立复跑和新增探针

- **正式回归 406 项通过**。Python 298 项、前端 82 项、Rust 标注转发 26 项。P0-B 专项 23 项含真实 SAM CPU、P0-C 专项 35 项另计，均通过。TypeScript、OpenAPI、Git 差异检查通过。命令见上方开发交接的“本机复跑”。本轮日志前缀为 `.runtime/d1_hc4y7jo_`，`0.log` 至 `8.log` 对应原分组，`9.log` 为 31 项参考谱测试，另有 `node.log` 与 `rust.log`。
- **统筹新增 25 项，11 项通过，14 项失败，归为 5 项返修。** 单组脚本与同名日志使用上述前缀和 `use`、`http2`、`quality`、`retry`、`stop` 后缀。合并复跑见 `.runtime/d1_hc4y7jo_all.log`。初版 `http` 在模拟后端重启后未更换测试凭据，已独立更正为 `http2`，初版未计入。复现步骤、脚本校验值、运行命令和修复要求见 [返修任务书](fix-p1-d.md)。
- 独立测试重叠复现在两种分组下均由 HTTP 400 变为预览及冻结 200。必须先由用户重新授权才会触发。实测曲线已进入参考集合，该例因对照不足仅供比较。重试接口也返回 200，仍须检查逐图最终状态。真实停止对照中普通 SAM 重试为 `ready`，项目参考谱重试为 `failed / REFERENCE_INVALID`。

#### 桌面与文件保护

- 本轮使用全新隔离数据运行 `.runtime/pd-desk/desktop.py`，完成三次 Tauri Debug 启动，见 `.runtime/pd-desk/run-b17ba5a/events.log`。另只读复核开发方两套既有记录。三套结果均为正式文件 14 → 推荐、核查及取消后 14 → 确认后 21 → 更新并重启后 21。旧文件 SHA-256 与纳秒修改时间一致。各有 3 张确认图、1 张待核查、0 条未完成发布记录，SQLite 完整性与外键正常。
- 另写仅使用原始 BIP、快照区域坐标、SQLite 和事件记录的核验脚本，独立复算每套两轮共 4 + 5 条中位谱。目标最近 PP 为 0.215214°、最近 PE 为 48.918453°，差距 48.703239°，与产品一致。新增第 5 条参考后阈值不可用，未给出确定建议。日志见 `.runtime/d1_hc4y7jo_desk.log`、`.runtime/d1_hc4y7jo_math.log`。

```powershell
.\.venv\Scripts\python.exe .runtime/pd-desk/verify.py run-b17ba5a run-3336c9e run-e7cc44d
.\.venv\Scripts\python.exe .runtime/d1_hc4y7jo_math.py run-b17ba5a run-3336c9e run-e7cc44d
```

**边界**　本轮未观察到未经确认发布正式标注。异常采纳发生于草稿，测试重叠发生于参考集合。桌面使用合成 ENVI、固定掩膜和脚本驱动的产品组件与 IPC，真实 SAM CPU 单独复跑。未做首页起全程人工操作、真实材料精度、GPU、长期大规模、实际满盘、物理断电或多后端并发验证。退出仍有 WebView2 1412 提示。未改产品代码或正式测试，未操作真实业务数据，未打包、发布、拉取、提交或推送。

### 2026-12-15 · P1-D 第一轮返修交接 · DR1–DR5 待复验

`master / 0e495b7` 加当前本地修改，未提交。原开发和统筹验收记录均保留。仅处理 [第一轮返修单](fix-p1-d.md)。未触碰真实业务数据，未打包、发布、拉取、提交或推送。P1-E、P2 未开始。

#### 返修情况

下列后端文件位于 `src-python/spectrumagent/annotation/`，前端文件位于 `src/components/annotation/`。新增正式用例集中在 `tests/test_annotation_reference_repairs.py`。

| 编号 | 状态 | 根因与修复 | 正式回归与复验重点 |
|---|---|---|---|
| DR1 | 待复验 | 原保存操作号与快照摘要同时承担了分组身份。现在 `references.py` 单独核对源指纹、区域原文、实际标签 ID 和最终归属坐标。匹配时保留编号和批次，新的区域键仍须重新授权。无法确证身份时，若同图或同二进制的历史分组与测试样品重叠，空字段不能绕过。预览提取前、冻结、使用和采纳复核。 `session.py` 在原快照被覆盖前按已核实凭据补齐旧版身份索引。 | `test_republish_retains_group_not_consent`、`test_changed_support_and_duplicate_cannot_hide_holdout`。同物和批次两类 HTTP 探针均恢复 obj0、ref1，reserved 为真，allowed 为假。含前版无身份索引、像素变化、重复数据和重启。 |
| DR2 | 待复验 | 旧用途仍在生效，界面却只列本次保存键。 `migrations.py` 增加身份和用途审计表，`../storage/workspaces.py` 排除镜像。`references.py` 校验用途修订并记录被替代的声明，历史测试可以单独解除，不授予学习权限。 `ReferenceDialog.tsx` 和 `auto-api.ts` 列出仍生效的历史声明及限制来源，提供二次确认和取消。已知身份的直接客户端显式改用途须同时提供匹配的分组信息，单独勾选授权不能撤销旧测试。 | `test_explicit_release_is_audited_and_scoped`。两条历史测试逐一解除，剩余限制仍生效，重复操作被拒，实物编号保留。原 HTTP 直接纠正对照从允许但受限、预览 400 恢复为允许、未受限、预览 200。 |
| DR3 | 待复验 | `references.py`、`evidence.py` 共用有效像素判断。将 ENVI 无效值转为文件数据类型后按读取比例换算，任一波段命中就排除该像素。参考、目标、区域及周边曲线统一计算，拒判也返回有效数。 | `test_declared_dn_and_support`、`test_invalid_count_matches_curve_and_review`。含非 1 缩放、浮点精度、无声明、部分和全部无效。原探针的 36/36 修正为 30/36，16/16 修正为 9/16，后者禁止批量采纳，可人工指定。 |
| DR4 | 待复验 | 原残差中位数会掩盖少数异常谱，投最近类也未检查距离。 `references.py` 将算法升级为 `region-median-angle-v2`，按归一化光谱到中位谱方向的弦距离计算覆盖 80% 有效像素所需的离散度。超过 0.25 的参考在校准前拦截。目标还须至少 80% 有效像素同时支持最近类且在当轮角度上限内。 `AutomaticPanel.tsx` 显示支持数，拒判保留人工入口。 | `test_direction_and_outlier_share`、`test_mixed_source_rejected_before_calibration`。异类及同向投票的远谱均拒判，少量噪声和合理亮度变化保留。距离和支持比例均不代表识别正确率。 |
| DR5 | 待复验 | 失败、取消或空候选产生的回执改变了冻结时的任务摘要。 `automatic.py` 在终态写入时绑定准备任务和参考轮次并计算内容摘要。`preparation.py` 只允许当前准备回执重试，保留就绪图。 `references.py` 要求原始目标状态一致，或属于该次重试且草稿修订、终态摘要和轮次均匹配。源、权限、项目和写入时校验保留。失败刷新复用轮廓，显式空候选重试重新搜索。 `BatchPreparation.tsx` 在失效时引导重新核对。 | `test_retry_preserves_ready_and_original_token`、`test_retry_revalidates_frozen_inputs`。生成、刷新、空结果、停止，及真实编辑、新任务、撤权、源变化。真实 HTTP 停止后重试普通 SAM 和项目参考谱均 ready，撤权后仍 failed。 |

#### 验证证据

- 开工时核验统筹 5 份 pytest 探针及 math 脚本的 SHA-256，与任务书一致。未修改原探针或日志。仅使用更正过重启凭据的 http2。原始 25 项从 **11 通过、14 失败** 变为 **25 通过**，见 `.runtime/drf-before.log`、`.runtime/drf-after.log` 与最终 `.runtime/drf-probes.log`。按 use、http2、quality、retry、stop 分别为 5、4、6、6、4 项。
- 正式回归 **430 项通过**。Python 原 298 项、新增 24 项，前端 82 项，Rust 标注 26 项。原分组 reg0–5、7、9 分别通过 40、26、59、48、43、28、23、31 项，见 `.runtime/drf-reg*.log`、`drf-final.log`、`drf-ui.log` 和 `drf-rust.log`。P0-B 原专项 23 项含真实 SAM CPU，P0-C 35 项，合计 **58 项通过**，见 reg6、reg8，单独计数。TypeScript、OpenAPI 快照检查、Python 编译、Rust dev 构建与 git diff --check 通过。
- 中途新增的另起任务用例曾用普通准备复用空候选，未创建新分割，见 `drf-repairs.log`。调整为显式重新分割后验证旧回执不可重试。首次桌面驱动遗漏覆盖图片 ID，保存弹窗提示范围变化并拦截，见 `drf-desk1.log`。只修正驱动所列范围，保留产品校验。
- 两套隔离桌面运行各三次启动，见 `.runtime/drf-desk/run-2a43629/events.log` 与 `run-4371a88/events.log`、各目录分步清单和 `.runtime/drf-verified.log`。真实 Tauri Debug、WebView2、Vite、Rust IPC、Python 侧车。使用合成 ENVI、固定掩膜和一次临时分割故障。产品组件由脚本挂载和点击，另通过 IPC 补画与拒绝。登记独立测试，补画同图其他区域，取消后正式文件字节及 mtime_ns 不变。点击确认后仅所选图 7 个文件变化，合计仍 14 个。重启核实历史测试来源、编号和批次，明确解除再授权。第一图拒判混合区域，第二图首次失败，再次重启点击「重试未就绪项」，两图均 ready，保留第一图原任务与拒绝，第二图 9/16 有效，未给标签。更新及重试无正式文件变化。只读复核快照、哈希、纳秒时间、3 条保存回执、2 张已确认、2 张核查中、同一冻结轮次、用途审计、外键及完整性，无未完成发布。

#### 复跑方法

在项目根目录 PowerShell 按上方 P1-D 开发交接“本机复跑”执行原 Python 各组、前端、Rust、类型和契约检查。继续执行下列命令，使用本轮桌面脚本替代原开发桌面脚本。开发端需 1420 端口空闲且无其他 SpectrumAgent 进程。verify 参数可替换为新生成的运行目录名。

```powershell
$env:PYTHONPATH='src-python;tests;.'
$env:PYTHONUTF8='1'
$env:OMP_NUM_THREADS='3'
$env:MKL_NUM_THREADS='3'
$python='.\.venv\Scripts\python.exe'
$files='use','http2','quality','retry','stop' | ForEach-Object { ".runtime/d1_hc4y7jo_$($_).py" }
Get-FileHash -LiteralPath $files -Algorithm SHA256
& $python -m pytest -q -s --tb=short --show-capture=no -p no:cacheprovider --basetemp ".runtime/dr-$(New-Guid)" tests/test_annotation_reference_repairs.py
& $python -m pytest -q -s --tb=short --show-capture=no -p no:cacheprovider --basetemp ".runtime/dr-$(New-Guid)" @files
& $python .runtime/drf-desk/desktop.py
& $python .runtime/drf-desk/verify.py run-2a43629 run-4371a88
```

#### 风险及未验证范围

- 原 v1 轮次保留供追溯，旧推荐需主动更新，原人工决定不自动改写。无法追溯的旧区域不会自动继承授权。实物与批次仍依赖正确登记，无法推断所有未登记的跨图身份。旧声明若缺少可核实的图名或区域，以图片 ID 和旧区域提示。
- 方向离散度与像素支持比例为保守的工程判断。相近材质、传感器差异与真实误差需另行评估。真实 SAM CPU 来自原专项，桌面没有用真实 SAM 推理，也未从首页逐屏手工走查。未验证真实业务精度、GPU、大规模长期资源、实际满盘、物理断电或多后端并发。仍见既有 WebView2 注销 1412 和 Starlette 弃用提示。等待统筹第二轮独立验收。

### 2026-12-15 · P1-D 第二轮统筹独立验收未通过

**第一轮原始 25 项全部通过。新增两个可复现问题，转交 [第二轮返修 DR6、DR7](fix-p1-d-2.md)。** DR1、DR2、DR4 复验通过。DR3 的小写声明和 DR5 的单次重试已修复，仍需分别处理大小写变体和连续重试中的中断。P1-E、P2 未开始。基线 `master / 0e495b7` 加已有本地修改，未提交。

| 编号 | 独立复核结果 |
|---|---|
| DR1、DR2 | 同一图片连续覆盖两次，分别按实物和批次验证。无关区域身份保留，学习授权不自动继承。重启后两项限制逐条解除，2 → 1 → 0。含错误修订的组合修改回滚，重复解除被拒绝，重新授权后旧令牌仍被拒绝。 |
| DR3 → DR6 | 精确小写声明下参考 30/36、目标 9/16，批量采纳 HTTP 409。仅将字段改为 `Data Ignore Value` 或 `DATA IGNORE VALUE`，相同二进制却得到 16/16，实际 HTTP 200 进入草稿。参考和缩放后的 uint16 同样错计。 |
| DR4 | 远谱及明显混合参考拒判。20 个有效像素中 17、16 个支持时可推荐，15 个时拒判。纯亮度变化通过。亮度与离群值叠加导致中位谱自身超限时提前拒判，符合规则。 |
| DR5 → DR7 | 普通停止、重启后重试、同图连续失败后恢复通过。两张图首次未就绪，重试 A 时停止，未执行到的 B 在后续重试反复报 `REFERENCE_INVALID`。生成失败、空候选及已有人工拒绝的刷新均可复现。原始终态摘要有效，B 仍绑定首次准备编号。人工编辑或撤销授权仍能阻断旧请求。 |

#### 测试与脚本

- 原始 6 份脚本 SHA-256 与第一轮一致。正式测试 **430 项通过**，含 Python 322、前端 82、Rust 标注转发 26。P0-B 专项 23 项含真实 SAM CPU、P0-C 专项 35 项、第一轮独立探针 25 项另计，合计 **513 项通过**。TypeScript、OpenAPI、Git 差异检查通过。复跑命令沿用上方两次开发交接，日志前缀 `.runtime/d2_gn45iot_`。0–8 对应原分组，9 为参考谱、10 为返修测试、11 为第一轮探针，另有 node、rust 日志。
- **本轮新增 29 项，22 项通过、7 项失败。** 分组及合并复跑见同前缀的 `identity`、`ignore`、`chain`、`limits2`、`all` 日志。DR6 占 4 项，DR7 占 3 项。初版 `limits` 同时改变亮度和异常比例，错误假设必然进入逐像素支持数计算。独立计算的中位谱角 3.53°、4.63° 均超过上限 2.61°，改用 `limits2` 分离变量并保留两项复合拒判对照。初版不计数。版本变化测试模拟旧算法标识。见 [返修单中的脚本与校验值](fix-p1-d-2.md)。

#### 真实桌面开发模式与独立文件核验

- 新跑两套隔离 Tauri Debug 流程共 6 次启动。原脚本本轮 `.runtime/drf-desk/run-2da44a2`、开发方两份旧记录均通过原核验。额外按项目的行列坐标检查发现原脚本第三个区域在图像外，有效像素为 0。原记录可验证发布行为，补画效果以更正后的独立副本为准。
- 更正副本 `.runtime/d2_gn45iot_desk/run-dacec88` 的第三个区域实际为 9 像素，PE 原区域剩 27 像素。重新验证覆盖、历史限制、解除与授权、混合拒判、第二张图失败、重启重试和保留第一张图拒绝决定。取消保存时 14 个文件内容与修改时间不变，确认覆盖只改变选中图的 7 个文件，后续解除授权限制、生成及重试未再次改写。每套 3 条保存回执、2 张确认、2 张核查中、0 条未完成发布，SQLite 完整性及外键正常。
- 只读复核四套运行的源二进制、快照坐标和冻结内容。每套 4 条参考中位谱一致，首图仅 9/16 个像素支持推荐，第二图仅 9/16 个有效，两图均拒判异常候选。证据见 `.runtime/d2_gn45iot_desk.log`、`d2_gn45iot_corrected.log`、`d2_gn45iot_ledger-final.log` 及各运行目录 `events.log`。以下命令只读核验本轮保留现场。

```powershell
.\.venv\Scripts\python.exe .runtime/drf-desk/verify.py run-2da44a2 run-2a43629 run-4371a88
.\.venv\Scripts\python.exe .runtime/d2_gn45iot_desk/verify.py run-dacec88
.\.venv\Scripts\python.exe .runtime/d2_gn45iot_ledger3.py d2_gn45iot run-2da44a2 run-2a43629 run-4371a88 d2_gn45iot_desk/run-dacec88
```

**验证边界**　未发现未经确认发布正式文件。DR6 的错误采纳留在草稿。桌面为合成 ENVI、固定掩膜、故障注入和脚本驱动的实际组件及 IPC，DR6、DR7 由隔离 HTTP 和服务用例复现。真实 SAM CPU 单独验证。未验证真实材料精度、首页起逐屏人工操作、GPU、大规模压力、实际满盘、物理断电或多后端并发。仍见 WebView2 1412 和 Starlette 弃用提示。本轮仅写统筹文档和隔离验收材料，未改产品代码或正式测试，未操作业务数据，未打包、发布、拉取、提交或推送。

### 2026-12-15 · P1-D 第二轮返修交接 · DR6、DR7 待复验

本轮范围见 [第二轮返修任务书](fix-p1-d-2.md)。基线 `master / 0e495b7` 加已有本地修改，未提交。保留已验收项、统筹探针与原运行目录。仅操作隔离合成数据，无打包、发布、拉取、提交或推送。未进入 P1-E、P2。

#### 逐项修复

| 编号 | 状态 | 实现与变更理由 | 新增正式回归 |
|---|---|---|---|
| DR6 | 待复验 | `src-python/spectrumagent/annotation/references.py` 中 valid_pixels 原来仅读精确小写键。标准和备用读取器均保留原始可选字段名。现复用 header.key_name 处理大小写、空白、下划线，保持原始元数据。先按原始数据类型转换，再与读入时相同地缩放，任一波段命中即排除。重复、非有限、超范围、无法解析的声明拒绝用于参考匹配。参考提取、校准、目标与 evidence.py 中区域和周边曲线沿用同一判断。算法标识升至 region-median-angle-v3，旧建议需显式更新。 | `test_scaled_declared_value_across_readers`、`test_malformed_ignore_declaration_is_not_silent`、`test_conflicting_ignore_declarations`、`test_http_counts_evidence_and_adoption`、`test_saved_reference_excludes_partial_band_ignores`、`test_legacy_counts_stale_after_restart` 共 27 项。真实文件、HTTP、实际 SQLite 候选与草稿、预览、旧版本单项及批量采纳拦截、重启、原拒绝保留和轮廓复用。 |
| DR7 | 待复验 | `src-python/spectrumagent/annotation/preparation.py` 以前用最新整批编号代表每张图片的最近尝试。现在逐图保存 attempt_ref，仅在自动任务实际获准启动后推进。重试时检查最新整批回执并沿服务端 retry_of 记录核对原请求、项目、逐图身份及最近尝试，拦截断链或循环。中途未执行的图片保留原凭据及空候选重新搜索标记。沿用冻结令牌、终态摘要、源文件、授权、草稿修订和写入前复核。未新增客户端指定历史编号的入口。 | `test_skipped_twice_restart_retry_and_undo` 与 `test_skipped_retry_requires_intact_server_records` 共 6 项。生成失败、空结果、带拆分的刷新失败，连续两次停止后重启再试，核对实际分割次数、候选编号、拆分和撤销。旧回执、终态篡改、缺失父回执和循环均拒绝。 |

所有新增测试位于 `tests/test_annotation_reference_retry_chain.py`。未修改正式保存路径、前端交互协议或数据库表结构。逐图执行编号位于现有 SQLite 准备回执内，仅服务端使用。

#### 自动化与复现

- 开工及交接前按任务书核对两轮共 11 份脚本 SHA-256，一致。原始 29 项由 **22 通过、7 失败** 变为 **29 通过**。见 `.runtime/dr2f-before.log`、`.runtime/dr2f-reg12.log`。identity 4、ignore 9、chain 7、limits2 9。修复前 DR6 失败 4 项，DR7 失败 3 项。未计入旧 limits 和只读 ledger3。
- 原始 HTTP 对照中，小写、首字母大写及全大写均为 9/16，区域曲线有效数 9，批量采纳 409，仍待核查。无声明为 16/16，采纳 200，仅进草稿。参考与缩放 uint16 均为 30/36。重试中未执行到的图片从反复 REFERENCE_INVALID 恢复为 ready。真实编辑或撤权仍受保护。
- **正式测试 463 项通过**，含原 Python 322、新增 33、前端 82、Rust 标注转发 26。**另计 112 项通过**，含 P0-B 原专项 23（含真实 SAM CPU）、P0-C 原专项 35、第一轮探针 25、第二轮探针 29。共 575 项，重复运行不累加。日志前缀为 `.runtime/dr2f-`，reg0–8 对应前文 P1-D 开发交接原分组，reg9 为原参考谱，reg10 为第一轮正式返修，reg11、reg12 为两轮探针，final 为新增正式测试，另有 ui、rust、tsc、build、schema 日志。TypeScript、Python 编译、OpenAPI 快照、Rust dev 构建和 git diff --check 通过。
- 测试调整记录见 `dr2f-ignore.log`。最初 4 个通用 BinaryReader 测试错误地传入带 ENVI 魔术行的头文件，已改为该读取器要求的纯键值头，标准及备用 ENVI 测试仍使用原 .hdr，未放宽读取器校验。

#### Tauri 开发模式与只读核验

- 更正补画坐标后的统筹基线 `.runtime/d2_gn45iot_desk/run-02952eb/`，日志 `dr2f-desk1.log`、`dr2f-baseline-check.log`。使用原更正脚本。补画实际为 9 像素，原 PE 剩 27，PP 36。重启后核对历史测试、解除后重新授权、混合拒判、部分成功、重试时保留首图拒绝记录及任务。
- 独立扩展副本 `.runtime/dr2f-desk/run-293da6d/`，日志 `dr2f-desk2.log`、`dr2f-extra-verified.log`。参考图用 Data Ignore Value，目标图用 DATA IGNORE VALUE，均只在一个波段设置无效值。初次 A 失败、B 空候选。通过工作台两次点击「重试未就绪项」并在 A 运行时点击「停止准备」，B 两次未执行。重启后从工作台重试，两图均 ready，A 共调用分割 4 次、B 2 次。仍是同一冻结轮次，B 有效像素与曲线均为 9/16，真实 IPC 采纳被拒，数据库仍待核查。扩展只读脚本最初沿用基线 mixed 清单名，已改为分别核对 stopped1、stopped2 两份清单后重新通过。
- 两套共 6 次真实 Tauri Debug 启动，均用 Vite 挂载产品组件、脚本点击及部分直接 IPC，分割为固定掩膜加故障注入。每套初始 14 个正式文件，取消前后 SHA-256 和 mtime_ns 相同，确认覆盖仅所选图片 7 个文件变化，后续解除限制、生成、停止、重启、重试不再改写。每套 3 条保存回执、2 张已确认、2 张核查中、1 条解除测试用途审计、1 个冻结轮次、0 条未完成发布，SQLite 完整性及外键检查通过。独立只读脚本 `.runtime/dr2f-check.py` 按快照区域和原始 BIP 复算，见 `.runtime/dr2f-pixels.log`。两套每轮 4 条中位谱一致，扩展首条有效数 30/36，A 支持数 9/16，B 有效数 9/16。

#### 复跑

在项目根目录 PowerShell 使用前文 P1-D 开发交接的 reg0–8、原参考谱、前端、Rust、类型和快照命令，再运行下列命令。每次使用独立临时目录。桌面需要本机 1420 端口空闲，且没有其他 SpectrumAgent 进程。两套桌面顺序启动，末三行按本次目录名只读复核，新运行使用各自新目录名。

```powershell
$env:PYTHONPATH='src-python;tests;.'
$env:PYTHONUTF8='1'
$env:OMP_NUM_THREADS='3'
$env:MKL_NUM_THREADS='3'
$python='.\.venv\Scripts\python.exe'
$first='use','http2','quality','retry','stop' | ForEach-Object { ".runtime/d1_hc4y7jo_$($_).py" }
$second='identity','ignore','chain','limits2' | ForEach-Object { ".runtime/d2_gn45iot_$($_).py" }
Get-FileHash -LiteralPath ($first+$second) -Algorithm SHA256
& $python -m pytest -q -s --tb=short --show-capture=no -p no:cacheprovider --basetemp ".runtime/dr2-$(New-Guid)" tests/test_annotation_reference_repairs.py tests/test_annotation_reference_retry_chain.py
& $python -m pytest -q -s --tb=short --show-capture=no -p no:cacheprovider --basetemp ".runtime/dr2-$(New-Guid)" @first @second
& $python .runtime/d2_gn45iot_desk/desktop.py
& $python .runtime/dr2f-desk/desktop.py
& $python .runtime/d2_gn45iot_desk/verify.py run-02952eb
& $python .runtime/dr2f-desk/verify.py run-293da6d
& $python .runtime/dr2f-check.py d2_gn45iot_desk/run-02952eb dr2f-desk/run-293da6d
```

#### 风险和待复验边界

- 为避免受旧计数影响的缓存继续采纳，所有 v1、v2 旧轮次保留供追溯，继续使用建议需主动重新核对并更新。不会后台重标或改写原有决定及正式文件。
- 未覆盖真实材料精度、GPU、首页起全程手工走查、超长重试链压力、物理断电、实际满盘及多后端并发。退出时存在既有 WebView2 注销 1412，测试有 Starlette 弃用及 spectral 参数大小写提示，实际计数与文件核验通过。交统筹第三轮独立验收。

### 2026-12-15 · P1-D 第三轮统筹独立验收通过

**DR6、DR7 已关闭，D1–D6 全部验收通过。** 原 DR1–DR5 及 P0-A 至 P0-C 回归通过。本轮基线为 `master / 0e495b7` 加已有本地未提交修改。[下一阶段任务书](start-p1-e.md) 已备好，P1-E、P2 均未开工。

#### 返修复核

| 项目 | 结果 |
|---|---|
| DR6 无效像素 | 真实 ENVI 原始二进制保持相同，三种大小写声明下候选与曲线均为 9/16，批量采纳 HTTP 409，保持待核查。无声明对照 16/16，HTTP 200，只进入草稿。参考和缩放 uint16 均为 30/36。混合空白与下划线、重复、非有限、超范围和不可解析声明均有回归。 |
| DR7 连续停止后重试 | 原生成失败、空候选、刷新失败均能恢复。已核实逐图尝试编号、空候选重搜标记、父回执连续性、原轮次及成功图保护。跳过两次并重启可继续，旧回执、断链、循环和终态篡改被拒绝。 |
| D1–D6 联动 | 重新验证独立测试隔离、历史用途解除、单项与批量采纳、主动更新、轮廓复用、拒绝和拆分历史、撤销及正式保存。旧 v1、v2 建议失效，用户主动更新后可继续核查，保留原有人工决定。 |

#### 独立复跑

核对第一轮 6 份及第二轮 5 份统筹脚本 SHA-256，与两份任务书一致。正式测试 **463 项通过**，含 Python 355、前端 82、Rust 标注转发 26。专项 **112 项通过**，含 P0-B 23 项（含真实 SAM CPU）、P0-C 35 项、第一轮 25 项和第二轮 29 项。TypeScript、OpenAPI 一致性及 Git 差异检查通过。

本次日志使用 `.runtime/d3_yrmya8d_` 前缀。0–8 对应 P1-D 开发交接的原分组，9、10 为项目参考谱和首轮返修，11、12 为前两轮统筹探针，13 为 DR6、DR7 正式回归。前端与 Rust 见 `node.log`、`rust.log`。原分组运行命令见上方历次交接。

**第三轮新增 16 项，分组与合并复跑均通过。合计 591 项，重复运行、只读核验和桌面启动次数均未累加。**

| 同前缀脚本与日志 | 项数 | 验证内容 |
|---|---:|---|
| `layout.py` | 9 | 自行写入 BIL、BSQ、BIP，覆盖大小端、浮点和 uint16 缩放、混合字段写法和单像素多波段命中。两种 ENVI 读取器分开验算。实际 HTTP 核对区域与周边曲线，13/16 可采纳，12/16 和 0/16 均拒绝批量采纳，仍可人工判断。 |
| `tri.py` | 4 | 三图依次在 A、B、B 处停止，重启后无变更时三图就绪，分割次数分别为 3、4、2，保留 A 的拒绝记录。三组对照分别修改草稿、撤销学习授权、改变源文件，受影响的旧请求被拦截。 |
| `publish.py` | 3 | 模拟 v1、v2 旧建议并重启，单项和批量采纳均为 HTTP 400。主动更新复用轮廓，放弃恢复原确认图。另在停止、重试、人工指定、整图核查后取消，旧确认操作被拒。新操作只发布选择的图片。14 → 14 → 21 个正式文件，重复提交与重启后仍 21 个，低质量区域不能加入参考集合。 |
| `audit.py` | 另计 | 不导入产品模块，直接读取隔离 BIP、正式快照与 SQLite，独立核验区域、四条中位谱、留组阈值、逐图回执、文件与数据库。 |

初版 `confirm.py` 预期取消摘要后重放会返回逐图错误。实际 [提交入口](../../src-python/spectrumagent/annotation/confirmation.py#L274) 先拒绝已取消的整项操作。已在独立副本 `publish.py` 明确检查 `DRAFT_REVISION_CONFLICT` 与 409，保留原始记录，初版不计数。合并复跑见 `.runtime/d3_yrmya8d_all.log`。

#### 桌面、证据与保存边界

重新运行两套开发模式桌面流程，共 6 次启动。基线见 `.runtime/d2_gn45iot_desk/run-53bece2/events.log`，扩展见 `.runtime/dr2f-desk/run-e481539/events.log`。另只读复核开发方两套原运行。基线有效面积 36、27、9。扩展中 A 首次失败、B 首次空候选，连续停止两次、重启后均就绪，实际分割 A 4 次、B 2 次。两图共享原轮次，手工拒绝保留，异常候选禁止批量采纳。

每套初始和取消后均为 14 个正式文件，SHA-256 与纳秒修改时间保持一致。确认覆盖只改变所选图 7 个文件，后续无新增或再次改写。每套 3 条成功回执、2 张确认、2 张核查中、1 个冻结轮次，0 条待恢复发布记录。SQLite 完整性和外键正常。独立计算的光谱角上限 2.594594°、最小类别差 12.149238°，与这四套合成数据的冻结参数相符。A 仅 9/16 像素在阈值内，B 仅 9/16 有效。详见同前缀 `base.log`、`extra.log`、`pixels.log`、`audit.log`。

```powershell
$env:PYTHONPATH='src-python;tests;.'
$env:PYTHONUTF8='1'
$env:OMP_NUM_THREADS='3'
$env:MKL_NUM_THREADS='3'
$python='.\.venv\Scripts\python.exe'
$files='layout','tri','publish' | ForEach-Object { ".runtime/d3_yrmya8d_$($_).py" }
& $python -m pytest -q -s --tb=short --show-capture=no -p no:cacheprovider --basetemp ".runtime/d3-$(New-Guid)" @files
& $python .runtime/d2_gn45iot_desk/verify.py run-53bece2 run-02952eb
& $python .runtime/dr2f-desk/verify.py run-e481539 run-293da6d
& $python .runtime/d3_yrmya8d_audit.py d2_gn45iot_desk/run-53bece2 dr2f-desk/run-e481539 d2_gn45iot_desk/run-02952eb dr2f-desk/run-293da6d
```

第三轮本机脚本 SHA-256 如下。

```text
cd2a22c4cc6cd92cfb254e1b0ee6a9f78fecdb7d24b4fd56126be7301270c492  d3_yrmya8d_tri.py
7c508e9b7e43a1058d9bdb9d53f2e182d156b884079167bf6a03f973d6e1da44  d3_yrmya8d_layout.py
16cf3851b641aa1d6ed4c4dfb4e3c8e8fa8f50a12015e8e62da99e427fc4ee55  d3_yrmya8d_publish.py
e49f794ec5e7aed01b245998637b0d96162e2fb3771e09eff3367d101ba294d1  d3_yrmya8d_audit.py
```

**本轮未观察到人工确认前生成或覆盖正式标注 JSON。** 桌面使用隔离合成 ENVI、固定掩膜、故障注入、脚本驱动组件及部分真实 IPC，真实 SAM CPU 单独验证。未验证真实材料精度、GPU、首页起全程人工操作、超长重试链压力、多后端并发、物理断电或实际满盘。WebView2 退出有 1412 提示，Python 测试出现 Starlette 弃用、spectral 字段大小写及 scikit-learn 单类别指标警告。验收仅覆盖已验证的功能和保存边界。未改产品代码或正式测试，未操作真实数据，未打包、发布、拉取、提交或推送。

### 2026-12-15 · P1-E 外部标准光谱库开发交接

**E1–E6 待验收。** 本地基线为 `master / 0e495b7` 加已有未提交和未跟踪文件，开工时工作区清单见 `.runtime/pe-original.txt`。保留原探针和历史记录。未接触实际业务数据，未打包、发布、拉取、提交或推送，未进入 P2。

工作台入口为 L2 → 外部标准光谱库 → 选择 CSV 或填写本机路径 → 核对测量条件、逐列指定标签 → 预览映射 → 应用此版本 → 用本机样品核对 → 选择已授权区域和目标图 → 核对适用范围与曲线 → 确认范围并准备候选。示例见 [合成 CSV](example-standards.csv)，首列为 nm，其余为 0–1 反射率。建议把 PP-A 和 PP-B 都映射到 PP，PE 映射到 PE，具体适用性仍由本机样品验证。原项目参考谱入口保持独立。

#### 实现与正式测试

下表中的 Python 测试均位于 [test_annotation_standards.py](../../tests/test_annotation_standards.py)。后端文件相对 `src-python/spectrumagent/`，前端文件相对 `src/components/annotation/`。

| 项 | 状态 | 实现和修改文件 | 主要验证 |
|---|---|---|---|
| E1 | 待验收 | 新增 `annotation/standards.py` 与 `StandardDialog.tsx`，`BatchPreparation.tsx` 接入工作台。UTF-8 逗号 CSV，支持 BOM，检查本机绝对路径、项目输出隔离及 4 MiB、128 条、8192 波段、256000 个读数上限，行列报错及同尺度预览。 | `test_csv_errors`、`test_path_and_size_limits`、桌面取消导入后当前库为空。 |
| E2 | 待验收 | `annotation/migrations.py` 增加按项目分区的版本记录，`storage/workspaces.py` 排除工作区投影。仅映射有效非背景标签 ID，多曲线可同类或排除。预览摘要绑定前版、项目、路径、内容、测量声明及映射。撤销写入新修订，旧记录保留。 | `test_metadata_changed_and_project_isolation`、`test_invalidated_before_adoption`、`test_http_revocation_cannot_be_replayed`。替换、移动、撤销、同文件再次应用均检查过期单项及批量请求。 |
| E3 | 待验收 | `annotation/standards.py` 统一 nm、μm 及百分反射率。核对 ENVI 头中 sensor type、measurement conditions、physical quantity = reflectance、preprocessing = none，检查 BBL、全轴、缺口和带宽。同仪器同通道直读，稠密标准按声明 FWHM 对分段线性曲线做矩形带宽积分，带宽内不得外推。记录轴、带宽、窗口与裁剪原因。 | `test_incompatible_header`、`test_one_missing_channel_is_not_interpolated`、`test_bandpass_independent_numerical`、`test_dense_band_integration_and_unknown`。曲线同轴逐点对照，非线性带宽积分用每带 18000 个中点独立复算，绝对容差 1e-10。 |
| E4 | 待验收 | `annotation/references.py`、`annotation/standards.py`、`ReferenceDialog.tsx` 复用已保存凭据、手工授权、独立实物或批次留组、像素过滤和角度阈值。两向核查每件样品和每条曲线，类别必须齐全。比较不足可看曲线，后端拒绝冻结。 | `test_insufficient_and_incorrect_mapping`、`test_independent_test_and_stale_preview`、稠密谱未知材料拒判。外部曲线不计入实物，合成阈值不代表识别正确率。 |
| E5 | 待验收 | `annotation/evidence.py`、`annotation/automatic.py`、`AutomaticPanel.tsx`、`annotation.css` 显示区域中位谱、周边、最近标准和异类备选、角度及差距。保留项目、归档、目录和前景证据，复用原核查与批量拦截。 | `test_external_combined_archive`、`test_http_publication_and_curves`、前端冲突展示、桌面补画异类前景。 |
| E6 | 待验收 | 通过现有 reference_id 冻结版本及摘要、对齐曲线、本机依据、算法与范围。读取、重试、生成、采纳均接入原校验。显式更新复用轮廓、保存人工决定。正式来源区分 external_standard，记录原建议、改类与确认操作。 | `test_continuous_stop_restart_and_update` 注入生成和刷新失败，连续两次停止，跳过图重启恢复，旧回执拒绝，拆分及撤销保留。HTTP 确认保存及桌面只读复核。 |

接口同步涉及 `api/annotation_auto.py`、`api/openapi.json`、`src-tauri/src/annotation.rs` 和 `auto-api.ts`。固定 `auto_standards` 转发到 `/auto/standards`，原 `/auto/references` 的 preview、freeze 接受可选 standard_id。扩充 Rust 转发断言及 [前端测试](../../tests/annotation-auto.test.mjs)。原确认保存、训练和独立测试规则未放宽。

#### 开发验证结果

- **627 项通过**。原 591 项含 Python 正式 355、前端 82、Rust 26、专项 128。新增正式 Python 33、前端 2，另加外部库串联真实 SAM CPU 专项 1。合计正式 498、专项 129。未重复累计桌面启动、只读核验或重复复跑。
- 原 Python 及探针日志为 `.runtime/pe-reg0.log` 至 `pe-reg14.log`，依次为 40、26、59、48、43、28、23、23、35、31、24、25、29、33、16 项。6 为含真实 SAM 的 B 组，8 为 C 组，11、12、14 为 D 三轮探针。原组分批执行，后续收紧单波段缺口检查、完善过期提示和界面后复跑对应专项。新增见 `pe-final-standards.log`、`pe-final-ui.log`（84 项）。`pe-rust.log` 26 项，`pe-build.log` 为开发构建。TypeScript、OpenAPI 一致性、git diff --check 均成功，见 `pe-final-tsc.log`、`pe-schema-check.log`、`pe-diff.log`。
- `.runtime/pe_real_sam.py` 与 `.runtime/pe-cpu.log` 单独使用真实 SAM CPU 和合成 112 × 160 × 8 ENVI。首次生成 3 个候选，11846 像素背景拒判，2520 和 1909 像素区域分别匹配两个已知类别，逐个检查与对应真值区域的交集超过候选面积 90%。主动更新复用轮廓，未产生目标正式文件。
- `.runtime/pe-desk/` 为隔离脚本，`run-8c8bb29`、`run-b665fca` 各 3 次真实 Tauri Debug、WebView2 与 Python sidecar 启动，见各自 events.log 和 `.runtime/pe-desk1.log`、`pe-desk2.log`。脚本驱动实际组件及 IPC，固定分割掩膜。取消导入、映射、本机 2 类各 2 件、对比、候选、重启、人工改类、拒绝、取消摘要、确认、补画、换版失效和显式刷新通过。A 从 PP 改为 PE，B 保留拒绝，补画与标准建议冲突，禁止普通批量采纳。
- 只读校验见 `.runtime/pe-audit.log`。两套正式文件均为 **14 → 取消后 14 → 明确确认后 21 → 更新及重启后 21**，比对 SHA-256 和纳秒修改时间。逐个比对确认文档、摘要、操作及回执，3 个确认、1 个核查中、2 个版本、2 个冻结轮次、无待恢复发布，SQLite 完整性与外键正常。直接读取原始 BIP、CSV 和标签图，确认仅预期的 4 × 4 共 16 像素为 PE。独立复算与 PP、PE 的光谱角约为 0°、49.239955°，人工结果与建议分别保留。初版核验脚本读取了不存在的区域 label_id，已改为核对 class_index、来源标签 ID 及实际栅格，原输出数据未改。

#### 复跑命令

在仓库根目录使用 PowerShell，保留原始探针，逐组创建独立临时目录。桌面脚本要求 1420 端口空闲且无其他正在运行的 SpectrumAgent 实例。

```powershell
$env:PYTHONPATH='src-python;tests;.'
$env:PYTHONUTF8='1'
$env:OMP_NUM_THREADS='3'
$env:MKL_NUM_THREADS='3'
$python='.\.venv\Scripts\python.exe'
$groups=@(
  'tests/test_annotation_publication.py tests/test_annotation_auto.py tests/test_annotation_preparation.py'
  'tests/test_annotation_repairs.py tests/test_current_workflow.py tests/test_workspace_persistence.py'
  'tests/test_annotation_evidence.py tests/test_annotation_refresh.py'
  'tests/test_annotation_contour_identity.py tests/test_manual_labels.py tests/test_chat_labels.py tests/test_agent_tool_kits.py tests/test_workspace_training.py'
  'tests/test_data_intake.py tests/test_project_scopes.py tests/test_project_storage.py'
  'tests/test_annotation_folders.py'
  '.runtime/verify_b_elw1fr5_same.py .runtime/verify_b_elw1fr5_undo.py .runtime/verify_b_elw1fr5_real.py .runtime/p0b_real.py .runtime/b3_fofrmy2_more.py .runtime/check_b_722l3gf_extra.py .runtime/check_b_722l3gf_http.py .runtime/verify_b_elw1fr5_cache.py'
  'tests/test_annotation_folder_repairs.py'
  '.runtime/c1_y60hav8_save.py .runtime/c1_y60hav8_saveapi.py .runtime/c1_y60hav8_cross.py .runtime/c1_y60hav8_http.py .runtime/c2_px69afa_more.py .runtime/c2_px69afa_extract.py'
  'tests/test_annotation_references.py'
  'tests/test_annotation_reference_repairs.py'
  '.runtime/d1_hc4y7jo_use.py .runtime/d1_hc4y7jo_http2.py .runtime/d1_hc4y7jo_quality.py .runtime/d1_hc4y7jo_retry.py .runtime/d1_hc4y7jo_stop.py'
  '.runtime/d2_gn45iot_identity.py .runtime/d2_gn45iot_ignore.py .runtime/d2_gn45iot_chain.py .runtime/d2_gn45iot_limits2.py'
  'tests/test_annotation_reference_retry_chain.py'
  '.runtime/d3_yrmya8d_layout.py .runtime/d3_yrmya8d_tri.py .runtime/d3_yrmya8d_publish.py'
  'tests/test_annotation_standards.py'
  '.runtime/pe_real_sam.py'
)
foreach ($group in $groups) {
  $files=$group.Split(' ')
  & $python -m pytest -q -s --tb=short --show-capture=no -p no:cacheprovider --basetemp ".runtime/pe-$(New-Guid)" @files
  if ($LASTEXITCODE) { throw $group }
}
node node_modules/typescript/bin/tsc --noEmit
node --test --test-concurrency=1 tests/annotation*.test.mjs tests/sam-annotation.test.mjs tests/assistant-catalog.test.mjs tests/chat-labels.test.mjs
cargo test --offline --manifest-path src-tauri/Cargo.toml --lib annotation::tests
& $python scripts/update_api_schema.py --check
git diff --check
cargo build --offline --manifest-path src-tauri/Cargo.toml
& $python .runtime/pe-desk/desktop.py
& $python .runtime/pe-desk/verify.py run-8c8bb29 run-b665fca
```

新运行的目录名在 desktop.py 首行输出，复核新运行时将其目录名追加给 verify.py。

#### 边界和风险

首版只让测量声明完整、条件一致且本机样品充分的反射率库参与推荐。标准库来源真实性及仪器声明仍需用户核实。无响应函数模拟，FWHM 矩形近似须经过本机验证。所有通道均视作关键通道，坏波段或范围缺失会阻断该次推荐。各本机样品和目标沿用 P1-D 相同轴、单位和读取条件的保守要求。旧库版本保留用于追溯，大量换版后数据库增长、最大规模并发任务、真实多仪器精度、GPU、系统文件选择器全手工操作、物理断电及实际满盘未验证。桌面用路径输入，分割串联的真实推理在独立 CPU 脚本中验证。观察到 Starlette 弃用、spectral 字段大小写等既有警告。未观察到未经明确确认生成或覆盖正式标注的情况。请统筹独立验收，暂不进入 P2。

### 2026-12-15 · P1-E 第一轮统筹独立验收未通过

**本阶段暂不结项，转 [第一轮返修 ER1–ER4](fix-p1-e.md)。** 基线为 `master / 0e495b7` 加已有本地未提交及未跟踪文件。E1、E2 通过。E3、E5、E6 需返修，E4 的样品隔离和拒判对照通过，受 ER1 影响的适用范围待复验。P0-A 至 P1-D 维持原验收结论。P2 未开始。

| 编号 | 统筹独立复现及影响 |
|---|---|
| ER1 | 明确声明 `FWHM Units = um` 的 4 μm 带宽被按 4 nm 计算。标准谱实际无法覆盖，HTTP 预览、冻结、批量采纳均为 200。未知和不支持的带宽单位也能通过。真实桌面 IPC 复现 16 像素进入草稿，重启仍保留。 |
| ER2 | 标准库与项目参考谱联合使用真实归档随机森林。归档文件不可用、重启后归档服务已报错，但旧单项、批量推荐仍可写入草稿。同类目录预填也能继续采纳。模拟模型摘要改变及缺失均复现。显式移除模型后刷新可复用轮廓并保留人工拒绝。 |
| ER3 | 同一标准谱换成 μm，带宽端点只相差浮点舍入误差却被误报禁止外推。左端 1097.8 nm、右端 1137.4 nm 分别复现。真实缺口 0.2 nm 仍正确拒绝。独立逐段积分的非线性对照最大绝对误差约 5.55 × 10⁻¹⁶。 |
| ER4 | 同一目标数据用小写 `wavelength units` 通过，改为 `Wavelength Units`、`WAVELENGTH UNITS` 或 `wavelength_units` 均在本机核对时从 200 变为 400。 |

#### 独立测试与证据

- **开发交接 627 项复跑全部通过**。正式 498 项（Python 388、前端 84、Rust 标注转发 26），专项 129 项。TypeScript、OpenAPI、Git 差异检查通过。命令和分组沿用上方 P1-E 开发交接，使用全新目录，日志前缀 `.runtime/e1_93avmto_`，编号 0–16 对应原 Python 分组，另见 node、rust、types、schema 日志。真实 SAM CPU 串联专项在第 16 组，背景 11846 像素拒判，2520 和 1909 像素两区域推荐正确，显式更新复用轮廓，目标未发布。
- **统筹新增 46 项，31 通过、15 失败**。分组与合并复跑一致，重复复跑及桌面启动不累计。ER1 占 3 项、ER2 占 7 项、ER3 占 2 项、ER4 占 3 项。见 `.runtime/e1_93avmto_all.log`，7 份脚本、原摘要、实测分组及命令见 [返修任务书](fix-p1-e.md)。
- 通过对照包括示例模板、CSV 上限、预览取消、等长替换并还原修改时间、独立实物或批次不足、独立测试隔离、未确认草稿禁用、无本机依据的额外标准曲线、目录冲突、撤销库后旧目录建议受阻、人工手选、重复保存回执、直接采纳后禁止自学习、已核查决定保留。

#### 真实桌面与正式文件保护

- 本轮共 5 次 Tauri Debug 启动。基线 3 次见 `.runtime/pe-desk/run-1be908d/events.log`。复核本轮和开发侧两套旧目录，见 `.runtime/e1_93avmto_verify.log`。取消导入未登记库。正式文件 14 → 推荐和取消保存后 14 → 人工确认后 21 → 换版、更新和重启后 21。原文件 SHA-256 与纳秒修改时间保持一致，人工把 PP 改为 PE 的 16 像素、原始建议、v1 与 v2 来源、拒绝记录和 3 个确认回执均吻合。
- ER1 额外 2 次启动见 `.runtime/e1_93avmto_desk/run-6ec2a46/events.log`、`.runtime/e1_93avmto_desktop.log`。对照 A 正常，B 在错误带宽条件下仍有可采纳建议，桌面扩展最终断言失败。只读脚本 `.runtime/e1_93avmto_audit.py` 与同名日志独立核对本轮两个运行。B 的冻结带宽为 4 nm、窗口 [1098, 1137]，草稿已采纳，正式文件仍为 14 个，原 2 个回执不变。两套运行均无未完成发布，SQLite 完整性及外键检查通过。
- **本轮未观察到人工明确确认前生成或覆盖正式标注文件。** ER1、ER2 会影响草稿可靠性。联调为脚本驱动实际组件和部分直接 IPC，使用合成 ENVI、固定分割掩膜，真实 SAM CPU 独立执行。归档故障用隔离新训练的真实随机森林及模拟模型两种方式验证。未测试真实材料精度、GPU、物理断电、实际满盘、大规模并发和全程手工操作。观察到既有 WebView2 退出 1412、Starlette 弃用及 spectral 大小写提示。未操作真实业务数据，未打包、发布、拉取、提交或推送，统筹未修改产品代码和正式测试。

### 2026-12-15 · P1-E 第一轮返修交接

**ER1–ER4 均待复验**，交统筹第二轮独立验收。仅处理 [本轮任务书](fix-p1-e.md)。基线 master / 0e495b7 加原工作区，保留原有修改、未跟踪文件、统筹探针和证据。以下 Python 产品文件均在 `src-python/spectrumagent/annotation/`。

| 问题 | 状态 | 原因、改动和复验结果 |
| --- | --- | --- |
| ER1 | 待复验 | 原实现将波长单位套用于带宽。新增 `spectral_units.py`，在 `references.py`、`standards.py` 分别核对样品和目标。仅未单列带宽单位时沿用波长单位。明确声明时独立换算，拒绝未知、歧义、缺实测值、带宽不符或覆盖不足，定位到图片和原因。外部算法升至 external-angle-v2，旧外部轮次需重新核对，保留旧决定与来源。单纯项目参考谱算法未升级。原 3 项失败已通过，桌面 B 的 4 μm 按 4000 nm 拦截。 |
| ER2 | 待复验 | 候选和任务里的快照一致无法证明现行归档有效。`auto_model.py`、`preparation.py`、`automatic.py`、`review.py` 冻结并复核归档所属项目、模型及实验身份、产物摘要、类别和映射。按操作复核，覆盖重试、结果写回、状态读取、核查及草稿事务。旧项目参考谱兼容路径仍需核实原有元数据和映射。失效时只屏蔽受影响的待核查建议，单项、批量、目录预填均受保护。原 7 项失败已通过，实际 HTTP 拒绝过期采纳且草稿修订不变，正常归档和手工选择可用。 |
| ER3 | 待复验 | 直接比较浮点端点误拒等价单位。`standards.py` 在覆盖边界仅容许 4 个 binary64 最小表示间隔，积分裁入实测支持范围、按实际区间归一，不外推。原左右端 2 项失败已通过，非线性曲线、反向换算和真实缺失 0.2 nm、1e-9 nm 回归通过。 |
| ER4 | 待复验 | 原先按固定键读单位。`spectral_units.py`、`references.py`、`auto_model.py`、`evidence.py` 统一字段大小写、空白、下划线及 nm、um、μm、µm 等单位归一，推荐、模型光轴和曲线使用一致的单位解释。缺失、冲突、未知单位继续拒绝。原 3 项失败已通过。 |

- 前端 `src/components/annotation/BatchPreparation.tsx`、`AutomaticPanel.tsx` 明示归档不可用，要求选择可用归档或主动取消参与后更新。过期时同步清理自动预选，自动带入的“确认并下一个”走推荐核验，保留人工入口。复用既有目录、发布、Tauri 转发和数据库结构。
- 新增 `tests/test_annotation_standard_repairs.py` 48 项，覆盖带宽、单位、边界、历史轮次、重启、归档变动及事务中失效、目录、重试、撤销和历史来源。`tests/annotation-preparation.test.mjs` 增加 1 项失效归档交互保护。

#### 复现与自动化证据

- 修前修后对照任务书 SHA-256，7 个统筹 Python 脚本及 5 个桌面扩展文件全部一致。以下日志和运行目录均相对 `.runtime/`。修前 `erf1-before.log` 为 31 通过、15 失败。桌面 `e1_93avmto_desk/run-e4afec9/events.log`、`pe-desk-before.log` 复现 B 错按 4 nm 接受 16 像素，重启仍保留，14 文件未变。
- 原 627 项分组复跑通过。原 Python 517 项见 `erf1-reg0.log` 至 `erf1-reg16.log`，第 4 组首次因长路径 WinError 206 失败 1 项，改短隔离临时目录后同组 43 项全过，采用 `erf1-reg4short.log`。含独立真实 SAM CPU 推理和轮廓复用。Node 85 项含新增 1 项，Rust 标注 26 项，见 `erf1-ui.log`、`erf1-rust.log`。TypeScript、OpenAPI 快照和开发版编译通过，见 `erf1-tsc.log`、`erf1-schema.log`。
- 统筹原始 46 项两次全过，见 `erf1-after.log`、`erf1-final-probes.log`。新增 Python 48 项见 `erf1-formal.log`，新测试初版有 3 项将合成 μm 光轴重复换算，改用独立 nm 标准谱后重跑。原套件分组完成后细化了带宽报错及旧项目兼容，最终针对变动复跑原 46 项及新增 Python 组。分组去重合计 **722 项通过**，其中正式 547 项（Python 436、Node 85、Rust 26），专项 175 项。桌面、静态检查及重复运行另计。

#### 真实 Tauri 开发版和独立核验

- 基线 `pe-desk/run-ca8e459`，3 次启动，见 `erf1-desk-base2.log`、`erf1-audit-base.log`。正式文件 14 → 取消后 14 → 人工核查并确认后 21 → 更新和重启后 21。核验 SHA-256、mtime_ns、16 像素手工改为 PE、原 PP、拒绝记录、3 次确认及 1 项待核查。
- 统筹 ER1 扩展 `e1_93avmto_desk/run-0dcbb49`，2 次启动，见 `erf1-desk-width2.log`。A 冻结 8 个 4 nm、窗口 [1098, 1137]。B 明确返回 REFERENCE_INVALID，second 第 1 通道 FWHM 换算 4000 nm，本机样品为 4 nm。重启后 B 无误建任务、冻结目标、核查入口或草稿。
- 本轮新增 `erf1-rf/run-6926115`，3 次启动，见 `erf1-desk-rf3.log`。隔离训练真实随机森林，正常时推荐 PP。只让此运行副本的模型产物不可用，重启显示须更新，单项和批量禁用，直接 IPC 两次返回 AUTO_MODEL_CHANGED，修订不变。B 手选 PE 正常。A 显式取消归档后更新复用轮廓，原拒绝和来源重启后仍在。
- 新增只读 `erf1_audit.py` 复核两套扩展，见 `erf1-audit.log` 及各目录 `events.log`。两组各 14 个正式文件的 SHA-256 和纳秒修改时间均未变化，各 2 个回执匹配文档，无待发布记录，SQLite 完整性和外键检查通过。未修改统筹旧审计脚本。

#### 复跑与风险

原 627 项及类型、契约检查使用本页第 1011 行起的 P1-E 复跑命令。建议把该循环的 basetemp 改为下例短随机路径，避免 Windows 长路径。统筹脚本和校验值见 [返修任务书](fix-p1-e.md)。在仓库根目录分步执行，每次使用新目录。桌面运行前确认 1420 空闲且无其他 SpectrumAgent 实例，逐套等待退出，最后两行只读核验本轮成功目录，复跑时替换为各自新目录。

```powershell
$env:PYTHONPATH='src-python;tests;.'
$env:PYTHONUTF8='1'
$env:OMP_NUM_THREADS='3'
$env:MKL_NUM_THREADS='3'
$python='.\.venv\Scripts\python.exe'
$probes='csv','axis','width','scope','archive','real','paths' | ForEach-Object { ".runtime/e1_93avmto_$($_).py" }
$deskFiles='desktop.py','desk.tsx','seed.py','sitecustomize.py','vite.config.mjs' | ForEach-Object { ".runtime/e1_93avmto_desk/$_" }
Get-FileHash -LiteralPath ($probes + $deskFiles) -Algorithm SHA256
& $python -m pytest -q -s --tb=short --show-capture=no -p no:cacheprovider --basetemp ".runtime/q$((New-Guid).ToString('N').Substring(0,10))" @probes
& $python -m pytest -q -s --tb=short --show-capture=no -p no:cacheprovider --basetemp ".runtime/q$((New-Guid).ToString('N').Substring(0,10))" tests/test_annotation_standard_repairs.py
cargo build --offline --manifest-path src-tauri/Cargo.toml
& $python .runtime/pe-desk/desktop.py
& $python .runtime/e1_93avmto_desk/desktop.py
& $python .runtime/erf1-rf/desktop.py
& $python .runtime/pe-desk/verify.py run-ca8e459
& $python .runtime/erf1_audit.py e1_93avmto_desk/run-0dcbb49 erf1-rf/run-6926115
```

- 基线首次并行负载下等待重导曲线超时，原脚本单独复跑通过。自建 RF 扩展前两次运行时 Python 引擎在定时栈输出期间退出，其中一次退出码 3221225477。仅去除自建扩展的定时诊断后业务断言通过，退出原因未确证，保留 `run-e112f2b`、`run-552d273` 供排查。另观察到 WebView2 退出 1412、Starlette、spectral、sklearn 提示。
- 使用隔离合成 ENVI、CSV、真实组件脚本与部分直接 IPC，桌面采用固定掩膜，真实 SAM CPU 单独验证。未验证实际材料精度、GPU、全程手工操作、物理断电、实际满盘和大规模并发。未接触真实业务数据，未打包、发布、拉取、提交或推送，未进入 P2。

## 2026-12-15　P1-E 第二轮统筹独立复验

**结论　ER1–ER4 通过，E1–E5 已验收。发现 ER5，E6 待返修，P1-E 暂不通过，P2 未开始。** 详见 [第二轮返修任务书](fix-p1-e-2.md)。基线为 `master / 0e495b7` 加现有本地修改。统筹保留开发代码、正式测试和既有证据。

### 复验结果

| 项目 | 独立核验 |
|---|---|
| ER1 带宽 | 4 nm 与 0.004 μm 等价。4 μm 正确换算成 4000 nm 并拦截。单通道冲突、未知单位、覆盖不足和不兼容历史轮次阻断通过。 |
| ER2 联合归档 | 重启后直接发起采纳，同长度改写且恢复时间的归档文件和配置仍被识别。单项、批量、目录过期保护通过。真实随机森林失效时两次 IPC 返回 `AUTO_MODEL_CHANGED`，手工指定、主动取消归档、复用轮廓、历史拒绝与原来源均正常。 |
| ER3 覆盖边界 | 两端各向内偏移 1、4 个浮点间隔可按实际覆盖积分，5、100 个间隔被拒绝。独立逐段积分与输出在绝对误差 1e-13 内一致。 |
| ER4 单位字段 | ENVI 大小写、空白、下划线、等价单位与不同波长及带宽单位组合通过。异常声明仍被阻止。 |
| ER5 批次重试 | 联合推荐中 A 成功、B 首次分割失败。依赖暂时失效时重试一次，再恢复原依赖并重试，A、B 实际都已就绪，批次却一直把 A 列为失败。 |

### 复跑与独立证据

- 第一轮统筹 12 个脚本的 SHA-256 复跑前后均与 [原任务书](fix-p1-e.md) 一致。原 722 项全部通过，共 Python 正式 436、Node 85、Rust 标注转发 26、既有专项 129（含真实 SAM CPU）、第一轮原始探针 46。TypeScript、OpenAPI 一致性与 Git 差异格式检查通过。
- 本轮另加 34 项独立探针，29 通过、5 失败，5 项均指向 ER5。同会话和重启后均可复现，涵盖原归档暂缺、联合推荐时原 CSV 暂缺、模拟映射变化再恢复。A 无人工编辑和已有人工拒绝两种情况均失败。仅外部库和依赖始终可用的对照正常。首次探索脚本 `_live.py` 曾误以为新增无关标签后原草稿修订仍可直接提交，复核发现修订号已变化。保留原记录，按实际修订契约另建 `_joint.py` 验证旧请求 409、新修订 200，不重复计数。
- 复跑命令沿用本页 P1-E 开发交接和第一轮返修，使用新短路径。日志均位于 `.runtime/`。前缀 `e2_3pjkqz_`，0–16 为原开发分组，17 为返修新增 48 项，18 为上一轮原始 46 项。另有 `node.log`、`rust.log`、`types.log`、`schema.log`、`all.log`、`explicit.log`。第二轮脚本、哈希和复跑命令见 [ER5 任务书](fix-p1-e-2.md)。

### Tauri 开发模式及只读核验

四套隔离流程共 11 次启动和正常退出。前三套业务断言通过，第四套在最终批次就绪数断言复现 ER5。下表目录均相对于 `.runtime/`。

| 场景 | 目录 | 核验结果 |
|---|---|---|
| 基线，3 次 | `pe-desk/run-4ad2eb3` | 推荐及取消保存 14 个文件，明确确认后 21 个，更新与重启后仍为 21 个。独立核对 PP 推荐被人工改为 PE 的 16 个像素。 |
| ER1，2 次 | `e1_93avmto_desk/run-59f3985` | A 冻结 8 个 4 nm 带宽，异常 B 无任务、冻结目标、草稿及保存记录。14 个原文件未改。 |
| ER2，3 次 | `erf1-rf/run-6dd3f30` | 真实归档失效后过期采纳被拒，手工指定 PE 16 像素并保留草稿。14 个原文件未改。 |
| ER5，3 次 | `e2_3pjkqz_desk/run-bcab506` | 实际点击「重试未就绪项」，原归档恢复后连续两次显示检出 1、失败 1。两图原轮次有效，A 保留拒绝，分割调用 A 1 次、B 2 次。14 个原文件未改。 |

- 只读查询 SQLite 并比对快照、正式文档、文件 SHA-256 和纳秒修改时间，完整性与外键正常，无待发布项。独立从基线原始像素复算两类角度约为 0°、49.23995°。ER5 的两个实际候选任务均为 `ready`，连续两条批次回执却将 A 记为 `REFERENCE_INVALID`。详见 `e2_3pjkqz_audit.log`、`e2_3pjkqz_receipts.log` 及各目录 `events.log`。另交叉复核开发侧三套既有证据，见 `e2_3pjkqz_verify.log` 与 `e2_3pjkqz_audit_devel.log`。
- 临时恢复途径已通过服务接口验证。原依赖恢复且授权有效后，经「外部标准光谱库 → 用本机样品核对」重新选择原范围并主动准备候选，A 复用轮廓并保留拒绝，两图均就绪。原样品授权已撤销时仍阻断。
- 未发现未经明确确认新建或覆盖正式标注文件。本轮未复现此前的引擎退出或曲线超时，未开启开发扩展的定时栈输出，原退出原因仍未确认。仍观察到 WebView2 退出 1412。使用隔离合成数据、固定桌面掩膜、脚本驱动真实组件及部分直接 IPC，真实 SAM CPU 单独验证。未覆盖真实业务精度、全程人工操作、GPU、实际断电、满盘和大规模并发。未打包、发布、拉取、提交或推送。

## 2026-12-15　P1-E 第二轮返修交接

**ER5 与 E6 待复验。** P1-E 等待统筹第三轮独立复验，ER1–ER4 与 E1–E5 的原验收结论不变，P2 未开始。[返修任务书](fix-p1-e-2.md) 所列 12 份本轮文件和 [第一轮任务书](fix-p1-e.md) 的 12 份脚本，在修改前及复跑后逐一核对 SHA-256，全部吻合。分支基线 master / 0e495b7 加原工作区。保留本机原始脚本、日志、运行目录和已有修改。

### 根因与修改范围

- `src-python/spectrumagent/annotation/preparation.py`。原实现把逐图回执当前的 `ready` 状态作为原成功任务的唯一判据。联合依赖不可验证时改为 `failed`，再次重试改为 `pending` 后，错误进入新建任务路径。此时目标已有成功任务，无法满足准备前的目标快照，启动校验正确拒绝了请求。
- 保留非空或已有覆盖的成功任务关联。新增内部摘要 `ready_binding`，绑定项目、请求、图片、源身份、成功批次、子任务、冻结轮次、实际生效配置、模型及轮廓标识。摘要不包含可变的人工核查内容，不进入对外响应。重试沿本项目连续回执核对请求、范围、父子顺序、实际执行记录和源快照。旧回执仅在原成功链完整、原配置与当前任务可核实时兼容，证据不足时提示重新核对范围。
- 对原成功图只读检查最新实际任务、轮次、源、配置与依赖。沿用核查读取中的标准库版本与内容、授权、已确认本机样品、归档产物和类别映射校验。恢复后按实际候选和覆盖数写回批次，清除该行错误并返回 `retained`。实际失败、取消、空候选和被跳过的图片仍使用原执行及凭据校验。保留启动、终态、事务内采纳与确认发布校验。未重建原成功图，未重新授权、重新冻结或写入其草稿。
- `tests/test_annotation_joint_retry.py` 新增正式测试。包含未编辑的同会话和跨重启 HTTP、临时归档及 CSV 缺失、类别映射恢复、拒绝与拆分后撤销、连续两次停止、旧回执兼容，以及回执跨图、错误项目、缺轮次、链和摘要损坏、同编号换轮次、另起任务、失败图人工补画、源变化、配置变化及撤权等反例。
- `docs/annotation-automation/README.md` 更新状态和交接证据。现有界面根据逐图回执显示计数与入口，未修改前端、Tauri 命令、公开接口、数据库表结构、训练或发布逻辑。

### 复现与复跑

分组汇总与本轮产品及测试文件摘要见 `e5v-totals.log`。下列日志和运行目录均相对于 `.runtime/`。新旧脚本运行均使用隔离合成数据。

| 检查 | 结果与证据 |
|---|---|
| 修前原始探针 | `e5v-repro19.log` 26 通过、5 失败，`e5v-repro20.log` 3 通过。合计 29 通过、5 失败，分别为 rf_hold、changed_map、rf_same、rf_restart、csv_joint。 |
| 修前真实桌面 | `e2_3pjkqz_desk/run-ff7313b`、`e5v-deskbefore.log`、`e5v-auditbefore.log`。两图实际都 ready，恢复后连续两次 A 误报 REFERENCE_INVALID，界面始终 1 就绪、1 失败。原 14 个文件未变。 |
| 原 722 项 | Python 正式 436、既有专项 129（包括真实 SAM CPU）、第一轮原始探针 46，分组见 `e5v-reg0.log` 至 `e5v-reg18.log`。Node 85、Rust 标注转发 26，见 `e5v-node.log`、`e5v-rust.log`。 |
| 本轮统筹 34 项 | 31 + 3 全通过，见 `e5v-reg19.log`、`e5v-reg20.log`。最终增加缺轮次保护后复跑含原 5 项失败的整组，见 `e5v-final-probes.log`。 |
| 新增正式回归 | 23 项全通过，见 `e5v-final-formal.log`。先行验证 5 项及 22 项的日志为 `e5v-http.log`、`e5v-formal.log`，不重复计数。 |
| 合计 | 分组去重 779 项通过，正式 570 项（Python 459、Node 85、Rust 26），专项 209 项。类型检查、OpenAPI 快照、git diff --check 通过，见 `e5v-types.log`、`e5v-schema.log`、`e5v-format.log`。桌面与重复验证另计。 |

### 实际桌面与只读数据库核验

| Tauri Debug 场景 | 运行目录与日志 | 核验结果 |
|---|---|---|
| 基线，3 次启动 | `pe-desk/run-daa577e`，`e5v-desk0.log`、`e5v-verify.log` | 14 个文件，取消后 14，明确确认后 21，更新、重启后 21。独立核对手工改为 PE 的 16 个像素、历史拒绝、3 个确认及 1 项待核查。 |
| ER1，2 次启动 | `e1_93avmto_desk/run-a47ed7b`，`e5v-desk1.log`、`e5v-audit.log` | A 正常，B 带宽 4000 nm 与 4 nm 不符被拦截，无异常任务或草稿。 |
| ER2，3 次启动 | `erf1-rf/run-4798aaa`，`e5v-desk2.log`、`e5v-audit.log` | 归档失效后直接 IPC 两次拒绝，保留手选 PE、主动更新复用及历史拒绝来源。 |
| ER5，3 次启动 | `e2_3pjkqz_desk/run-be00761`，`e5v-deskfinal.log`、`e5v-auditfinal.log` | 实际点击重试。A 成功、B 首次分割失败 → 归档暂缺时两图阻断 → 恢复原产物后检出 2、失败 0，两行可核对并恢复“打开核对”。IPC、界面、SQLite 一致。A 分割 1 次，修订 1，第 2 个候选仍 rejected。B 分割 2 次。 |
| ER5 额外验证 | `e2_3pjkqz_desk/run-127c8ab`，`e5v-deskcheck.log`、`e5v-auditcheck.log` | 同一脚本另 3 次启动通过。`e5v-binding.py` 独立只读复算两次运行的 ENVI 头与数据文件摘要、文件身份、三代批次、成功任务绑定及冻结目标，见 `e5v-binding.log`。 |

三套扩展均逐文件核对 14 个正式 JSON / NPZ 的 SHA-256 与纳秒修改时间，全部不变。各 2 个保存回执与文档一致，SQLite 完整性和外键正常，无待发布记录。ER5 原候选、轮廓、人工决定和撤销操作另有正式测试核对。

### 复跑命令

在仓库根目录使用 PowerShell。原 0–16 组文件清单使用本页第 1022 行起的 `$groups` 数组，先定义该数组再接以下命令。17 为第一轮新增正式组，18 为第一轮探针，19、20 为本轮统筹两组，21 为 ER5 正式组。每组使用新的短路径。任务书内有原始 SHA-256 清单。桌面四套依次运行，确保 1420 空闲且无其他应用实例。审计命令示例指向本轮成功目录，复跑请按新输出替换目录名。

```powershell
$env:PYTHONPATH='src-python;tests;.'
$env:PYTHONUTF8='1'
$env:OMP_NUM_THREADS='3'
$env:MKL_NUM_THREADS='3'
$python='.\.venv\Scripts\python.exe'
$p='.runtime/e2_3pjkqz'
$orig='csv','axis','width','scope','archive','real','paths' | ForEach-Object { ".runtime/e1_93avmto_$($_).py" }
$tests='physical','joint','retry','batch' | ForEach-Object { "${p}_$($_).py" }
$desk='desktop.py','desk.tsx','seed.py','sitecustomize.py','vite.config.mjs'
$both='e1_93avmto_desk','e2_3pjkqz_desk' | ForEach-Object { $folder=$_; $desk | ForEach-Object { ".runtime/$folder/$_" } }
Get-FileHash -LiteralPath ($orig + $tests + @("${p}_explicit.py","${p}_audit.py","${p}_receipts.py") + $both) -Algorithm SHA256
$all=$groups + @('tests/test_annotation_standard_repairs.py',($orig -join ' '),($tests -join ' '),"${p}_explicit.py",'tests/test_annotation_joint_retry.py')
foreach ($group in $all) {
  $files=$group.Split(' ')
  $base=".runtime/z$((New-Guid).ToString('N').Substring(20,12))"
  if (Test-Path -LiteralPath $base) { throw $base }
  & $python -m pytest -q -s --tb=short --show-capture=no -p no:cacheprovider --basetemp $base @files
  if ($LASTEXITCODE) { throw $group }
}
node node_modules/typescript/bin/tsc --noEmit
node --test --test-concurrency=1 tests/annotation*.test.mjs tests/sam-annotation.test.mjs tests/assistant-catalog.test.mjs tests/chat-labels.test.mjs
cargo test --offline --manifest-path src-tauri/Cargo.toml --lib annotation::tests
& $python scripts/update_api_schema.py --check
git diff --check
& $python .runtime/pe-desk/desktop.py
& $python .runtime/e1_93avmto_desk/desktop.py
& $python .runtime/erf1-rf/desktop.py
& $python "${p}_desk/desktop.py"
& $python .runtime/pe-desk/verify.py run-daa577e
& $python .runtime/erf1_audit.py e1_93avmto_desk/run-a47ed7b erf1-rf/run-4798aaa
& $python "${p}_receipts.py" run-be00761
& $python .runtime/e5v-binding.py run-be00761
```

### 范围与风险

- 修前首次并行使用任务书中的 GUID 前 10 位，在本机发生同前缀临时目录冲突。保留 `e5v-before19.log`、`e5v-before20.log`，不计入测试判定。改用 GUID 尾部或独立 UUID 后重新完整复现。分组执行记录见 `e5v-run.log`。修后分组验证期间补强了缺少轮次时的拒绝逻辑，最终另跑本轮原始组、完整新增组及 ER5 桌面。
- 缺少可信关联或配置无法核实的旧记录仍需重新核对范围。回执检查按当前重试链逐代读取，未压测极长重试链或大规模并发。仅使用合成数据与开发版，实际桌面脚本驱动组件和部分直接 IPC，桌面固定掩膜，真实 SAM CPU 另测。未测试真实业务精度、GPU、全程手动、断电或满盘。本轮未涉及打包、发布、拉取、提交、推送或 P2。

## 2026-12-15　P1-E 第三轮统筹独立验收

**ER5 关闭，E6 和 P1-E 验收通过。** ER1–ER4 和 E1–E5 结论维持。已核对 [第二轮任务书](fix-p1-e-2.md)，验收基线为 `master / 0e495b7` 加已有本地修改，未提交。两轮统筹共 24 个原始脚本、产品 `preparation.py` 及正式测试 `test_annotation_joint_retry.py` 的 SHA-256 在复跑前后均与交接记录一致。

### ER5 验收依据

| 操作 | 界面与批次回执 | 独立复核 |
|---|---|---|
| 联合推荐首次分割，注入 B 首次失败 | 1 张就绪、1 张失败 | A 成功，人工拒绝第 2 个候选。 |
| 原归档暂时不可用，重启并重试 | 0 张就绪、2 张失败 | 原成功项保留绑定，过期建议不可采纳。 |
| 恢复原归档，重启并点击「重试未就绪项」 | 2 张就绪、0 张失败，逐图可核对 | A 只读复核，B 重新执行。两图实际任务均就绪，原冻结轮次一致，A 修订 1 且原拒绝仍在。 |

- 分割总次数 A 1 次、B 2 次。核对 ENVI 源身份、归档及联合配置摘要、三代回执和实际候选任务，A 的成功任务关联一致。14 个正式文件内容及纳秒修改时间均不变，2 个保存回执、2 张待核查图片、0 条待发布记录。
- 实际实现见 [preparation.py](../../src-python/spectrumagent/annotation/preparation.py#L169)。逐图成功凭据与暂时失败状态分开保存，复核原任务时重新校验依赖。旧回执证据不足时仍要求主动核对范围。另起任务、改用新轮次、授权撤销及真实数据变更的过期请求仍被阻止。

### 测试与独立对照

原 779 项全部复跑通过，包括 Python 正式 459、Node 85、Rust 标注转发 26、既有专项 129、第一轮统筹 46、第二轮统筹 34。第三轮独立新增 22 项全部通过，**合计 801 项**。桌面、数据审计和静态检查单列。TypeScript、OpenAPI 和 `git diff --check` 通过。单独运行真实 SAM CPU 推理，合成图上 11846 像素背景拒判，2520 和 1909 像素两物体获得推荐并通过轮廓复用检查。

| 新增脚本 | 通过 | 独立验证内容 |
|---|---:|---|
| `save.py` | 7 | 已核查、已取摘要、已确认保存、失效期间人工指定及明确保存、拆分撤销、放弃 A。保留有效候选、原摘要和文件，不重新生成已放弃的 A。 |
| `multi.py` | 6 | A 成功、B 空候选、C 前两次分割失败。调换顺序、复用已有分割、仅外部库或仅项目谱与归档等对照，三图最终就绪，分别分割 1、2、3 次，保留拒绝和撤销。 |
| `extra.py` | 5 | 同长度更改 CSV 并恢复时间、目标或参考样品暂不可用、多轮故障交替、同时提交两次重试。并发请求仅一次获准，另一次返回 `PREPARATION_BUSY`。 |
| `reload.py` | 4 | 在初次准备或重试到达 A、B 时分别模拟工作线程中断。重新创建应用后识别 `interrupted`，通过 HTTP 重试恢复为两图就绪，原正式文件保持不变。 |

### 桌面及只读审计

以下路径均相对本机 `.runtime/`。使用真实 Tauri Debug、WebView2、React 组件、Rust IPC、Python 开发进程及 SQLite。测试采用隔离合成数据、固定桌面分割掩膜和部分直接 IPC。另只读复核开发交接中的五个运行目录。

| 场景 | 统筹运行目录 | 结果 |
|---|---|---|
| 基线 | `pe-desk/run-1304269` | 人工核查、取消保存仍为 14 个文件，明确确认后 21 个，更新及重启仍 21 个。PP 推荐改为 PE 后实际标签图中 PE 为 16 像素。 |
| ER1 | `e3_x7tv6f_width/run-43645d5` | 仅移除隔离脚本的定时栈输出。A 带宽 4 nm，B 的 4 μm 被识别为 4000 nm 并阻止。B 无草稿、候选任务或冻结目标。 |
| ER2 | `erf1-rf/run-022fb11` | 真实随机森林归档失效，IPC 两次拒绝过期采纳，人工指定和主动更新保留原决定。 |
| ER5 | `e2_3pjkqz_desk/run-db1d2c7` | 三次启动正常，实际点击重试，组件文字、逐图结果、数据库和文件一致。 |
| ER1 原脚本单独复跑 | `e1_93avmto_desk/run-ee1fa93` | 两次启动及只读复核通过，14 个文件未改，B 被拦截且重启后仍无推荐。 |

**单独跟踪引擎稳定性。** 本轮共启动 14 次，以上 13 次完成预期流程。另一次 ER1 在并行负载下的首次尝试 `e1_93avmto_desk/run-eaa9a16` 返回 `TRANSPORT`。Python 进程退出码 3221225477，15 秒定时线程栈输出中途截断。只读核对发现准备记录为 running，尚无自动候选任务，仍为 14 个文件、2 个保存回执、0 条待发布，SQLite 完整性和外键检查通过。保留原目录，未在该现场直接恢复。新增的四个中断点用合成样例和故障注入独立验证。关闭测试脚本的定时输出后通过，原脚本在其他测试结束后也通过。该异常与此前开发记录相似，根因未确定，不能将其归因于定时输出或视为已修复。建议持续记录，若正常使用也出现或能稳定复现，单独排查。

**保存约束通过。** 未发现未确认新建或覆盖正式标注文件。核对保存文档、原文件 SHA-256、纳秒修改时间、实际像素、SQLite 完整性、外键及发布记录。合成数据不代表真实材料精度。未验证真实业务数据、GPU、全流程手工操作、极长重试链、多后端并发、实际断电或满盘。未打包、发布、拉取、提交或推送。统筹只新增隔离验收资料和文档，未改产品代码或正式测试。

### 证据与复跑

证据位于本机 `.runtime/`，前缀 `e3_x7tv6f_`。原 0–21 组及开发模式命令沿用上一节，使用新临时目录。前缀后接组号即各组日志。另有 `node.log`、`rust.log`、`types.log`、`schema.log`、`diff.log`。汇总见 `totals.log`，内含独立脚本哈希。原始校验清单见 `hashes.log`。文件和数据库核对见 `audit.log`、`audit_alone.log`、`read_run-db1d2c7.log` 和 `binding.log`。桌面分别见 `desk_base.log`、`desk_width.log`（首次异常）、`desk_nodiag.log`、`desk_alone.log`、`desk_rf.log` 和 `desk_retry.log`。

在仓库根目录用 PowerShell 复跑新增探针。末尾是本轮固定目录的只读核验及日志计数，复测新的运行目录时替换相应参数。

```powershell
$env:PYTHONPATH='src-python;tests;.'
$env:PYTHONUTF8='1'
$env:OMP_NUM_THREADS='3'
$env:MKL_NUM_THREADS='3'
$python='.\.venv\Scripts\python.exe'
$p='.runtime/e3_x7tv6f'
foreach ($name in 'save','multi','extra','reload') {
  $base=".runtime/z$((New-Guid).ToString('N').Substring(20,12))"
  if (Test-Path -LiteralPath $base) { throw $base }
  & $python -m pytest -q -s --tb=short --show-capture=no -p no:cacheprovider --basetemp $base "${p}_$name.py"
  if ($LASTEXITCODE) { throw $name }
}
& $python "${p}_audit.py" pe-desk/run-1304269 e1_93avmto_desk/run-ee1fa93 erf1-rf/run-022fb11 e2_3pjkqz_desk/run-db1d2c7
& $python .runtime/e2_3pjkqz_receipts.py run-db1d2c7
& $python .runtime/e5v-binding.py run-db1d2c7
& $python "${p}_totals.py"
```

### 下一步

P0-A 到 P1-E 均通过统筹验收。建议先做 [P2-F 物体级评估与核查效率](start-p2-f.md)，区分分割漏检、类别误判和人工改标成本，依据可复核的对照再决定分类模型升级。该建议已存为下一对话任务书，P2 未开工。

## 2026-12-15　P2-F 物体级评估与核查效率 · 开发交接（待验收）

按 [P2-F 任务书](start-p2-f.md) 完成开发。开工与交接基线为本机 `master` / `0e495b7`，保留未提交、未跟踪文件及原探针。此前“P2 未开工”为 P1-E 验收当时状态。未操作真实业务项目，未打包、发布、拉取、提交或推送。

### 工作台操作与分项结果

在标注工作台选择范围，打开「物体评估」。勾选图片和可代表单个物体的区域，核对实物、批次及未知类别。默认按局部标注处理，只有确认画全后才勾选完整。可填入已有人工记录的秒数。默认只重放分割，按需勾选归档模型、项目参考和外部标准库。预览核对范围与版本后开始，报告按原因筛选原图，青色实框标人工区域，橙色虚框标预测区域。查看过程留在报告内，不切换当前工作图片。重启后从「查看报告」查阅历史。

| 分项 | 状态 | 实现及主要核验 |
|---|---|---|
| F1 样本与分组 | 待验收 | 比对源文件、保存回执、确认版本和草稿、标签图及类别身份。仅从最终有效像素构造实例。无目标核查单独核实，不创建空标注。实物、同源二进制、历史用途、可选批次按连通关系整体留出。验证排除独立测试，最终测试要求目标前景均已登记测试用途。参考不足、未授权、跨组或重复时阻断。覆盖同源、同物多图、跨批关联、混合图、缺实物编号、部分标注、纯背景及过期凭据。 |
| F2 隔离重放与对照 | 待验收 | 独立预览摘要和评估记录。SAM 在人工覆盖过滤前生成一次候选，归档像素投票、项目参考谱、经本机验证的外部标准谱分开预测。记录分割与模型版本、映射、参考身份及光谱版本。逐图检查分组、授权、快照、源文件和依赖变化，失败单列，不静默换方法。支持进度、停止、逐图失败、重启识别中断。专测原批次重试仍为 2 张就绪，冻结集合、草稿、人工拒绝、候选、训练准入和原回执保持不变。 |
| F3 指标、负担与返查 | 待验收 | 原轮廓与人工实例 IoU ≥ 0.5，以匹配数最多、再总 IoU 最大做一对一分配。另以交集 ≥ 较小区域 10% 统计一拆多、多合一。区分漏检、零候选、背景误检、多检和未标注。逐方法列覆盖、逐类精确率和召回、混淆、已知拒判、未知误接收、高票错分（一致率 ≥ 80%）、检出且分类正确及未推荐候选。零分母显示无法计算。独立测试报告不提供调参建议。对照已保留的核查记录和人工实记用时，支持按原因返查及重启读取。 |

**口径。** 分类混淆只计匹配物体，未知含显式未知及该方法覆盖范围外的类别。误接收计入该预测类的假阳性。“检出且正确”分母含漏检。统计单位为可核验的物体区域，同一实物的重复观测可有多条，留出按实物或批次整体执行。实物数单列。局部图未画处或未勾选的前景不判为背景。失败图不进有效分母，中断时已处理量与总量单列。投票一致率和光谱相似度不代表正确率。

### 变更文件

- `src-python/spectrumagent/annotation/evaluation_inputs.py` 样本凭据、分组、最终实例、方法兼容性、核查来源与留出条件。`references.py` 复用已确认快照及输入复核，纯几何评估无需校准光谱轴，参考学习原校验保留。
- 同目录 `evaluation.py` 隔离重放、停止和恢复、历史报告、定位。SQLite 新增 `annotation_evaluation` 和 `annotation_evaluation_image`，存放评估依据和逐图结果，读取时逐图汇总。`evaluation_metrics.py` 几何分配、重叠、混淆与人工统计。
- `src-python/spectrumagent/api/annotation_auto.py`、`src-python/spectrumagent/api/openapi.json` 和 `src-tauri/src/annotation.rs` 同步 `/auto/evaluation`、`auto_evaluation` 及转发测试。动作仅含 catalog、preview、start、read、cancel、locate。
- `src/components/annotation/` 下 `BatchPreparation.tsx`、`EvaluationDialog.tsx`、`evaluation-api.ts`、`annotation.css` 负责入口、预览、报告、筛选、定位和样式。
- `tests/test_annotation_evaluation.py`、`tests/annotation-evaluation.test.mjs` 为项目正式回归。阶段记录在本文件。运行脚本、日志和合成数据另存本机 `.runtime`，保留原验证证据。

### 证据与复核

1. 原 801 项全部通过。Python 26 组共 690 项（正式 459、专项 231，含 P1-E 各轮 46、34、22），见 `.runtime/f2-run.py`、`f2-run.log`、`f2-reg0.log` 至 `f2-reg25.log`。Node 原 85、Rust 26。新增正式 Python 31、Node 4，合计 **836/836**（721 + 89 + 26）。见 `f2-final.log`、`f2-node.log`、`f2-last-rust.log`。TypeScript、OpenAPI 一致性、Debug 编译及差异空白检查通过。日志 `f2-last-tsc.log`、`f2-last-schema-check.log`、`f2-debug.log`。保留依赖弃用告警。
2. 开发中首批 25 项出现 1 个停止场景失败。重复启动原先可能等到图片锁释放才检查，已在预览计算前和写入事务内分别拒绝重复运行，单测及最终全量通过。留存 `f2-formal.log`、`f2-stop.log`。新增验证也包含运行中 CSV 改变、归档移走、取消与重启、源文件变化拒绝定位、人员决定和补画、交叉批次传递隔离。真实合成随机森林反转类别映射后查出 2 个高票错误，项目和外部两法各正确 2 个。
3. 另跑 1 项真实 SAM CPU 合成 ENVI 重放，见 `f2_real_sam.py`、`f2-real2.log`。3 个候选，匹配 2/2，背景误检 1，两种谱方法各正确 2 个、各留 1 个候选人工判断。未计入上述 836 项。
4. 真实 Tauri Debug、WebView2、Vite、Rust IPC、FastAPI、SQLite 使用隔离目录和固定掩膜。脚本挂载实际工作台批量组件，自动操作评估对话框。最终 `f2-desk2.log`、`f2-desk/run-b24db48/`、`f2-audit.py`、`f2-audit.log`。两次启动同一报告 `02d6fadd-ea72-44c5-b7a4-b40da0937399`，4 条已授权参考，2/2 匹配，两种方法均错 1 个，筛选定位到 r-0002 的 [11,2,17,8]。独立只读检查 NPZ 的 72 个前景像素、两个实例、两个重启读数、SQLite 完整性及外键。21 个 JSON/NPZ 的集合、SHA-256、纳秒修改时间与 11 张业务表内容不变。另一张未保存草稿无正式结果。桌面脚本沿用的事件名 cancel 表示首轮报告检查点，停止行为由 Python 专测覆盖。

### PowerShell 复跑

在 `E:\SpectrumAgent` 使用新临时目录，读取原 26 组清单，避免覆盖旧日志。桌面脚本仅在无运行中 SpectrumAgent 且 1420 空闲时执行，使用 Debug 和隔离用户目录。

```powershell
$env:PYTHONPATH='src-python;tests;.'
$env:PYTHONUTF8='1'
$env:OMP_NUM_THREADS='3'
$env:MKL_NUM_THREADS='3'
$python='.\.venv\Scripts\python.exe'
$groups = ((Get-Content .runtime/f2-run.py | Where-Object { $_.StartsWith('files=') }).Substring(6) | ConvertFrom-Json)
foreach ($group in @($groups) + @('tests/test_annotation_evaluation.py','.runtime/f2_real_sam.py')) {
  $base=".runtime/z$((New-Guid).ToString('N').Substring(20,12))"
  if (Test-Path -LiteralPath $base) { throw $base }
  $suite=$group.Split(' ')
  & $python -m pytest -q -s --tb=short --show-capture=no -p no:cacheprovider --basetemp $base @suite
  if ($LASTEXITCODE) { throw $group }
}
node --test --test-concurrency=1 tests/annotation*.test.mjs tests/sam-annotation.test.mjs tests/assistant-catalog.test.mjs tests/chat-labels.test.mjs
node node_modules/typescript/bin/tsc --noEmit
& $python scripts/update_api_schema.py --check
cargo test --offline --manifest-path src-tauri/Cargo.toml --lib annotation::tests
cargo build --offline --manifest-path src-tauri/Cargo.toml
& $python .runtime/f2-desk/desktop.py
# 对新运行将下行目录名替换为桌面脚本首行输出的 run-... 名称
& $python .runtime/f2-audit.py run-b24db48
git diff --check
```

### 限制和待统筹复核

- 仅用隔离合成数据。归档训练实物来源未能证明独立，归档列只作诊断。未据此切换模型、训练新物体级分类器或调整默认参数。真实跨仪器、跨批次精度与节时尚无实测结论。
- 用户需核对实物、单物体边界和完整性。保留的最终决定无法还原全部历史点击，补画按非 L2 新增区域统计，可能包含较早手绘。每百张用时只按填入的人工秒数折算，缺失不补，回放中的未推荐量不代表实际节时。
- 逐图失败不降级，缺条件可调整方法或范围重新预览。中断保留已完成明细，不自动续跑。界面列最近 20 轮。后端上限 1000 图、每图 512 个前景区域、合计 10000 区域，另受 Tauri 64 KiB 请求及 8 MiB 回包限制，复杂范围需分批。未做大规模压力或长时间稳定性验证，P1-E 记录的偶发引擎退出仍单独跟踪。
- 评估不发布标注、不改学习用途、不替代核查。后续修正仍需原人工流程与明确「确认保存」。F1—F3 交统筹独立验收。

## 2026-12-15　P2-F 第一轮统筹独立验收 · 暂不通过

**FR1—FR3 待返修。** 现阶段不能依据受影响的报告判断独立测试表现或比较两种方法对未知材料的识别能力。保留前序验收结论。下一开发对话执行 [返修任务书及复跑步骤](fix-p2-f.md)，修复后交统筹第二轮复验。暂不进入下一阶段。

本机 `master` / `0e495b7` 加已有修改，本地未提交。仅增加统筹文档和本机隔离验证材料，未修改产品代码或项目正式测试。未操作真实业务数据，未打包、发布、拉取、提交或推送。

### 三项阻塞及证据

| 编号 | 独立复现 | 对结论的影响 |
|---|---|---|
| FR1 | 相同编号会被拦截，第二张图仅切换实物编号的字母大小写，或同批次使用 `lab`、`LAB`，就能完成 4 次校准比较。两种方法在独立测试均报告 2 个判对。桌面用 `lot`、`LOT` 也能进入开始评估。 | 同一实物的重复拍摄或同一批次被当成独立对照。项目和外部方法的本机阈值依据不足。 |
| FR2 | 已做普通验证的无目标图可直接改成最终独立测试。纯背景图无批次，单独使用或与有批次的前景图混用时均未标记缺失。桌面显示 0 批次仍允许按整批留出开始最终测试。 | 不能确认测试范围独立。普通无目标验证能正确记录两个背景误检，应继续支持。 |
| FR3 | HTTP 选择 6 条却报告 7 条，桌面选择 4 条却报告 5 条。未选的同图 PS 被计入项目已知类。实际 PS 被预测为 PE，两种方法给出相同预测，项目算普通错分，外部库算未知误接收。远谱 PS 的未知拒判也被漏计。 | 项目方法的参考清单、已知与未知分母、错误类型及筛选均不可靠。已确认的是报告范围和计分错误，未发现未授权光谱被用于预测的证据。 |

### 统筹复跑统计与保留项

- 复跑交接的 **836/836**。Python 721（原 26 组 690 和评估 31）、Node 89、Rust 标注转发 26。TypeScript、OpenAPI 快照与 `git diff --check` 通过。真实 SAM CPU 追加 1 项通过，3 个候选匹配 2 个合成物体，另 1 个计为背景。
- 本轮最终独立探针 **42 项，29 通过、13 失败**。FR1 失败 4 项、FR2 失败 4 项、FR3 失败 5 项。只统计返修单列出的六组，排查过程中的早期副本和桌面断言不计入。对 160 个小场景用穷举结果核对匹配，几何及计分对照 9/9。停止、部分失败、依赖变化、过期预览和重启读取 6/6。两图均完成时每百张折算 1250 秒，仅第一张有效时为 1000 秒。
- 证据前缀为 `.runtime/f1_qo7kt8_`。汇总见 `totals.log`，分组为 `0.log` 至 `26.log`，另行真实 SAM 为 `27.log`。前端、Rust、类型、契约、差异检查分别为 `node.log`、`rust.log`、`types.log`、`schema.log`、`diff.log`。六组独立日志为 `hold.log`、`angle.log`、`blank.log`、`unknown.log`、`metrics.log`、`continuity.log`。17 份脚本的 SHA-256 已写入返修单。
- 真实 Tauri 开发模式三套流程各启动两次。基线 `.runtime/f2-desk/run-2ee5665` 通过，另只读复核开发侧 `run-b24db48`。分组与用途扩展 `.runtime/f1_qo7kt8_roles/run-0a14228` 和类别范围扩展 `.runtime/f1_qo7kt8_desk/run-ec7b836` 均重现预期业务失败。后者重启后仍是同一错误报告，独立读取标签图及源谱，第二个物体为 PS，距 PP 约 49.24°，距 PE 接近 0°。详见前缀下 `roles.log`、`checkdesk.log` 及 `audit.log`。
- 三套流程分别核对了 21 个正式文件的 SHA-256、纳秒修改时间以及 11 张业务表，均保持不变，未发现评估生成或覆盖正式标注。后续改标仍须人工核查并明确点击「确认保存」。桌面为脚本驱动真实组件和固定掩膜，CPU 推理另测。合成场景不证明实际材料识别精度或节时收益。长期压力及 P1-E 偶发引擎退出仍未定论。

## 2026-12-15　P2-F 第一轮返修交接 · 待复验

本机 `master` / `0e495b7`。仅处理 [第一轮返修任务书](fix-p2-f.md) 的 FR1—FR3 和直接依赖。保留原有工作区、原始脚本及旧证据。开工前和交接前均核验 17 份脚本 SHA-256。下述验证使用隔离合成数据，未接触业务项目，未打包、发布、拉取、提交或推送，未训练新物体级模型。原有合成像素分类回归按原样复跑。

### 分项修改及复验范围

| 任务 | 状态 | 根因及修复 | 关键证据 |
|---|---|---|---|
| FR1 实物和批次身份 | 待复验 | 留出已忽略大小写，参考间校准、测试关联及计数仍直接比较原文。统一用去首尾空白和 Unicode casefold 的身份键，空白不算身份。校准必须有不同原始数据、不同实物及所选模式下不同批次的同类和异类对照。拦截同物跨批及同物不同类别。原登记文本保留。 | hold 6/8 → 8/8，angle 2/4 → 4/4。单一实物或批次改大小写后预览被挡，真正独立对照仍有 4 次比较、两种谱方法各判对 2 个。覆盖项目单独使用、标准库并用、空白、Unicode、历史限制、过期预览、运行中改组及重启。 |
| FR2 无目标图 | 待复验 | 原区域循环遇空列表时跳过用途及批次检查。现逐图检查，缺独立用途或批次时点明图片和缺项，阻止相应预览及启动。此类图片仍可选“验证、按实物留出”做普通背景诊断，无须填写虚构编号或保存空标注。 | blank 4/8 → 8/8。普通验证 2 个背景误检，实记 42 秒折算每百张 4200 秒。无目标图单独选择、混合、验证后转测试、同源重复均检查。已登记的前景最终测试及有效批次仍可运行。 |
| FR3 参考范围及判分 | 待复验 | 预测使用已选谱，报告原先使用整张来源图的目录。现在校验选中键完整、唯一、有效，直接从实际匹配的样例生成类别、分组计数及逐条依据。沿用各方法独立计分，筛选和定位显示对应方法的结果。 | unknown 2/7 → 7/7。HTTP 选择 6 条报告 6 条，桌面选择 4 条报告 4 条。未选同图 PS 不计入已知类别。近谱记未知误接收，远谱记未知拒判。覆盖未授权、已授权但未选、未选同类、显式未知、普通已知错分及重启。 |

**兼容性及保护。** 新校准版本为 `region-median-angle-v4`。旧 v3 冻结轮次在原摘要及既有授权等检查之外复核相关身份。归一后出现身份碰撞或纯空白的旧依据须重新核对，分组等价的旧轮次可继续使用。未重写冻结内容、原始用途和历史报告。新评估依据带 `rules.scope_version=2`。对旧版含项目参考的报告及缺依据的无目标独立测试或批次报告，返回限制说明，界面提示复评，不用当前库回算，也不据旧数据给选型建议。

### 修改文件

- `src-python/spectrumagent/annotation/references.py` 统一身份、历史关联、校准和冻结轮次复核，校验选中键，提供分组计数。`standards.py` 统一外部库本机样品计数。
- 同目录 `evaluation_inputs.py` 处理范围预览、有效参考清单、无目标约束、计分依据和旧报告限制。`evaluation.py` 在逐图复核和读取报告时使用相同规则。
- `src/components/annotation/` 下 `ReferenceDialog.tsx`、`auto-api.ts` 使用服务端身份键。`EvaluationDialog.tsx`、`evaluation-api.ts` 显示实际选用清单、归一计数、无目标提示、各方法错误和历史限制。
- `tests/test_annotation_evaluation_repairs.py` 新增 18 项 Python 回归。`tests/annotation-evaluation.test.mjs` 增加 2 项界面测试。进度和复跑方法记录在本文件。
- 原请求路径及请求结构不变，响应增加分组和历史说明，沿用现有 JSON 转发。无需更改数据库结构、Tauri 路由或无固定响应模型的 OpenAPI 快照。标注保存和训练入口未改动。

### 自动化及桌面证据

- 证据在本机 `.runtime/`，下文文件名前缀均为 `fr1dev-`。修复前后六组分别见 `before-*.log`、`after-*.log` 和提示文案完善后的 `final-*.log`。原探针 29 通过、13 失败 → 42 通过。另两组 metrics 9/9（含 160 个小场景）、continuity 6/6 均保持通过。
- 原 836 项全部通过。Python 原 26 组 690 加原评估 31，Node 89，Rust 26。详见 `full.log`、`full-0.log` 至 `full-25.log`、`full-eval.log`、`node.log`、`rust.log`。本轮正式新增 18 + 2，见 `new-final.log`、`node-final.log`（含原有共 91 项）。加统筹 42 项，按不同用例合计 **898/898**。重复复跑不重复计数。另跑真实 SAM CPU 1 项，3 个候选、2 个匹配和 1 个背景误检。见 `final-evaluation.log`、`final-sam.log`、`totals.log`。类型、OpenAPI、离线 Debug 编译及差异空白检查通过，见 `types-final.log`、`schema-final.log`、`debug.log`。保留依赖弃用等原有警告。
- 真实 Tauri Debug、WebView2、Vite、Rust IPC、FastAPI 和 SQLite。每套脚本均启动两次，使用实际组件和固定掩膜。基线 `f2-desk/run-7bc2651` 保留正常已知错分，分组及用途 `f1_qo7kt8_roles/run-b9ebda3` 和最终提示复跑 `f1_qo7kt8_roles/run-e43e3fd` 两项均 blocked=True。类别范围 `f1_qo7kt8_desk/run-a433e77` 两次读取同一报告，按未知误接收筛选并定位。各目录均在 `.runtime/`，目录名不加前缀。
- 每套流程核验 21 个正式 JSON/NPZ 的集合、SHA-256 与纳秒修改时间，11 张业务表内容和 SQLite 完整性、外键均保持正常。独立读取实际标签图及源谱，PS 与 PP 约 49.24°、与 PE 接近 0°。项目、外部两法均为已知 1、未知 1、未知误接收 1、普通错分 0。日志 `f2-audit.log`、`f1_qo7kt8_audit.log`。另以只读模式对照原失败证据 run-ec7b836 和新报告，旧报告仍保留原 5 条及原始错分，显示复评警告，两个数据库哈希均未变，见 `history.log`。正式测试另核验草稿、撤销、人工决定、准备回执、参考授权、训练资格和冻结集合，实际执行手绘和候选撤销。

### 本机 PowerShell 复跑

在仓库根目录执行。沿用 26 组原始清单，每组使用新路径。桌面需本机 1420 端口空闲且无其他 SpectrumAgent 实例，两个只读审计命令使用对应脚本首行输出的目录名。

```powershell
$env:PYTHONPATH='src-python;tests;.'
$env:PYTHONUTF8='1'
$env:OMP_NUM_THREADS='3'
$env:MKL_NUM_THREADS='3'
$python='.\.venv\Scripts\python.exe'
$p='.runtime/f1_qo7kt8'
$manifest=Get-Content -Encoding UTF8 docs/annotation-automation/fix-p2-f.md |
    Where-Object { $_ -match '^[0-9A-F]{64}  \.runtime/' }
if ($manifest.Count -ne 17) { throw '请核对探针清单' }
foreach ($row in $manifest) {
    $expected,$path=$row -split '  ',2
    if ((Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -ne $expected) { throw $path }
}
"hashes=$($manifest.Count) OK"
$groups = ((Get-Content .runtime/f2-run.py | Where-Object { $_.StartsWith('files=') }).Substring(6) | ConvertFrom-Json)
$extra = @('tests/test_annotation_evaluation.py','tests/test_annotation_evaluation_repairs.py','.runtime/f2_real_sam.py')
$probes = 'hold','angle','blank','unknown','metrics','continuity' | ForEach-Object { "${p}_$_.py" }
foreach ($group in @($groups) + $extra + @($probes)) {
  $base=".runtime/z$((New-Guid).ToString('N').Substring(20,12))"
  if (Test-Path -LiteralPath $base) { throw $base }
  $suite=$group.Split(' ')
  & $python -m pytest -q -s --tb=short --show-capture=no -p no:cacheprovider --basetemp $base @suite
  if ($LASTEXITCODE) { throw $group }
}
node --test --test-concurrency=1 tests/annotation*.test.mjs tests/sam-annotation.test.mjs tests/assistant-catalog.test.mjs tests/chat-labels.test.mjs
node node_modules/typescript/bin/tsc --noEmit
& $python scripts/update_api_schema.py --check
cargo test --offline --manifest-path src-tauri/Cargo.toml --lib annotation::tests
cargo build --offline --manifest-path src-tauri/Cargo.toml
& $python .runtime/f2-desk/desktop.py
& $python .runtime/f2-audit.py run-7bc2651
& $python "${p}_roles/desktop.py"
& $python "${p}_desk/desktop.py"
& $python "${p}_audit.py" run-a433e77
# 以下只读核对本次留存的旧、新报告和测试日志
& $python .runtime/fr1dev-history.py
& $python .runtime/fr1dev-totals.py
git diff --check
```

### 剩余限制及交接

- 无目标图没有独立用途及批次登记，本轮采用保守拦截。保留普通背景诊断，不创建虚构编号、新用途或空标注。已登记用途和有效批次的前景正例已复核。
- 旧评估依据缺少新版本标记时，含项目参考的报告统一提示复评。提示表示旧依据不足，未断言所有旧指标都错误。历史明细不修写，不会自动重跑。
- 当前证据仅覆盖合成样品和开发模式。未评价业务材料精度、节时或长期压力。P1-E 记录的偶发引擎退出继续独立跟踪。保留原人工核查及明确点击「确认保存」边界。
- FR1、FR2、FR3 均待统筹第二轮独立复验。未进入后续阶段。

## 2026-12-15　P2-F 第二轮统筹独立复验 · 通过

**关闭 FR1、FR2、FR3，F1—F3 按开发模式范围验收通过。** P0-A 至 P1-E 验收状态保持不变。本轮确认评估功能和数据保护，真实材料精度与节时仍待实测。后续见 [真实样品试评指南及可复制提示词](field-evaluation.md)。

基线为本机 `master` / `0e495b7` 加已有修改，本地未提交。本轮只增加统筹文档和本机隔离验证材料。未改动产品源码、正式测试或原脚本，未操作真实业务数据，未打包、发布、拉取、提交或推送。

### 返修结论

| 编号 | 独立复核结果 |
|---|---|
| FR1 | 通过。相同实物和批次的大小写与首尾空白不再增加有效组数。补测德语、希腊语大小写、重复拍摄、目标或测试组重叠及反向选择顺序。六条参考来自四个独立实物且仍有足够对照时，分组正确、可正常评估。 |
| FR2 | 通过。无目标图缺少独立用途或批次时阻止相应预览和启动。保留普通验证中的背景误检，混合范围正序、倒序、旧摘要、补画和重启均已核验。桌面拒绝两次预览后没有创建评估任务或逐图记录。 |
| FR3 | 通过。实际选用 4 条，报告列出 4 条。PS 被预测成 PE 时项目和外部方法均记录未知误接收，另有基线确认普通已知错分保留。追加验证三种方法的类别范围不同、显式未知、局部标注和连续两轮历史报告的分母、混淆与逐图定位。 |

### 复验统计

1. 开发侧 898 项及另计的 SAM CPU 用例已核对原始分组日志。统筹从中独立复跑 **400/400**，包括 42 项原始探针、49 项 P2-F 正式后端回归、192 项 P1-D/E 相关回归、91 项 Node 和 26 项 Rust。17 份原始脚本 SHA-256 全部一致。原四组 13 项失败已全部消除。
2. 新增独立用例 **18/18**，其中 `fold2` 6 项、`mix2` 7 项、`method` 5 项。另跑真实 SAM CPU 1 项通过，合成场景 3 个候选、2 个匹配、1 个背景误检。本轮统筹实际执行 **419/419**，与开发侧重叠部分不再相加。TypeScript、OpenAPI、差异空白检查通过。首次调用新增的两组脚本时路径前缀错误，未收集用例，已用正确路径和全新目录重跑，空跑不计数。
3. 独立桌面开发模式共六次启动。基线 `.runtime/f2-desk/run-9b3af1e`，分组与无目标图 `.runtime/f1_qo7kt8_roles/run-d38979b`，参考范围及未知类 `.runtime/f1_qo7kt8_desk/run-442abca`。均为 Tauri Debug、WebView2、实际组件、Rust IPC、开发后端和 SQLite，使用隔离合成数据与固定分割掩膜。真实 SAM CPU 另跑。跨方法追加探针使用受控归档投票，检查判分逻辑。
4. 只读审计以上三套及旧失败样例 `run-ec7b836`。每套 21 个正式 JSON/NPZ 的内容与纳秒修改时间、11 张原业务表均不变，SQLite 完整性和外键检查通过，无待发布记录。审计前后数据库文件哈希不变。旧报告保留原 5 条与原错分记录，读取时提示重新评估。新报告范围正确。未发现评估生成或覆盖标注文件的情况。

### 证据与复跑

本机文件前缀均为 `.runtime/f2_d31yp9_`。总表和新增脚本摘要见 `totals.log`，只读审计见 `history.log`。开发日志复核见 `dev_totals.log`、`dev_history.log`。恢复和桌面见 `roles.log`、`desk.log`、`base.log`、`audit_desk.log`、`audit_base.log`。各测试组日志以组名为后缀。

沿用上方开发交接命令及 [第一轮返修任务书](fix-p2-f.md) 原始驱动。统筹复跑的 192 项对应原 26 组中的下标 9、10、13、15、17、21（从 0 开始）。新增检查在仓库根目录用 PowerShell 执行。

```powershell
$env:PYTHONPATH='src-python;tests;.'
$env:PYTHONUTF8='1'
$env:OMP_NUM_THREADS='3'
$env:MKL_NUM_THREADS='3'
$python='.\.venv\Scripts\python.exe'
$p='.runtime/f2_d31yp9'
foreach ($n in 'fold2','mix2','method') {
    $base=".runtime/z$((New-Guid).ToString('N').Substring(20,12))"
    if (Test-Path -LiteralPath $base) { throw $base }
    & $python -m pytest -p no:cacheprovider -q -s --tb=short --show-capture=no --basetemp $base "${p}_$n.py"
    if ($LASTEXITCODE) { throw $n }
}
# 只读复核本次保留的四套隔离记录和原日志
& $python "${p}_history.py"
& $python "${p}_totals.py"
```

### 验收边界及后续建议

- 无目标图仍没有专用测试用途和批次登记。当前只能在普通验证中按实物留出做背景诊断。旧版项目参考报告可能需要复评，历史原文不改写。
- 没有在真实业务样品上证明精度或节时。没有完成跨仪器、大规模性能与长期稳定性验证。P1-E 的偶发引擎退出仍单独跟踪。
- 下一步建议在用户指定的隔离样品上试评。先判断瓶颈是分割、分类、拒判还是人工核查，再决定是否开展物体级分类器试验。未启动新的模型开发。后续纠错仍须人工核查并明确点击「确认保存」。
