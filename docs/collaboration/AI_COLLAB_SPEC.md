# SpectrumAgent 双人协作规范 v1.1

目标是提前识别重复建设，独立任务连续推进。两位开发者各自通过 Codex 使用同一 GitHub 仓库。无需常驻服务、第二个仓库或 Projects。AI 只在执行任务时检查协作状态，不能保证后台自动收信。

## 一、分工和规则

长期分工按下表执行，阶段内临时分工以双方确认的唯一 `stage:active` Issue 为准。涉及同一契约时按共享区处理。未列出的路径先查用途和调用方，不能据此推断无人维护。

下表 Python 路径相对 `src-python/spectrumagent/`，前端路径相对 `src/`。

| 责任 | 范围 |
| --- | --- |
| FengKeXiang66 | 标注和工作台数据集。Python 的 `annotation/`、`api/{annotation_auto,annotation_preparation,annotations,datasets,sam,band_quality,band_selection,measurements,project_results}.py` 和 `project_results.py`。前端的 `components/{annotation,datasets,project-results}/`、`screens/ProjectResults.tsx`、`components/assistant/annotation-timeline.ts`。 |
| YeahLyU | 统一训练、寻优、推理、数据体检、采样、光谱表与查看器。Python 的 `experiments/`、`extraction/`、`csv_store/`、`spectral_viewer.py`、`spectral_tables.py`、`api/{experiments,spectral_tables}.py`、`operator_catalog.py`。前端的 `components/assistant/` 业务卡片和交互，排除标注及共享项。 |
| 共享 | Python 的 `agent/`、`data/`（含 `readers/`）、`storage/`、`contracts/`、`tasks/`、`api/registry.py`。前端的 `App.tsx`、`screens/S01.tsx`、`screens/S02.tsx`、`components/assistant/{api.ts,ui-actions.ts,useSession.ts}`。仓库的 `backend/`、`src-tauri/src/`、依赖和协作规则。跨端动作、权限、模型/文件格式、SQL、工作流状态及读写语义也属于共享范围。 |
| 冻结 | `csv_preprocessing/`、`csv_modeling/`、`prediction/`。不新增调用或修改。不弱化人工确认、项目隔离、推理脱敏、Study 训练侧隔离、历史归档与五分类数值口径。 |

测试随业务归属。自动生成的 OpenAPI、算子清单和 SQL 资源清单单独重叠时，检查真正的来源。独立变更可并行，集成时从合并后的源码重新生成并校验，避免整份覆盖。共享子域同一时间仅安排一项结构重构，标注工具与主循环的挂接点应约定到文件或函数。

## 二、按任务规模协调

| 级别 | 开工 | 交付 |
| --- | --- | --- |
| 小修 | 在本人分支复用同范围任务。纯文案或样式可在阶段记录中合并登记 | 可以直接准备正式 PR，不要求草稿 PR |
| 普通功能 | 建任务，说明业务目标、路径、影响与不做事项 | 获授权推送后可建草稿 PR，涉及共享契约要联合验收 |
| 核心重构 | 确认阶段负责人及排期，先列出契约前后变化、兼容策略与验收用例 | 分步交付，获授权后建草稿 PR。合入前对方核对当前提交 |

1. **阶段启动**。只保留一个生效的阶段 Issue。双方各自确认同一版分工，安排重叠子域的先后顺序。新阶段生效后撤掉旧标签。没有阶段记录时，先起草双方边界，已确定的独立小修可继续。
2. **开工检查**。先看本地分支、差异及未跟踪文件，再 fetch。按 [根目录规则](../../AGENTS.md) 运行协作检查。比较文件、接口、上下游语义和目标四项。例如换个文件名实现工具目录仍会重复建设。只有改动文件相同但职责独立时可商定函数边界。
3. **登记后再查**。经预授权后创建本人任务或更新自己的范围。新任务有编号后命名分支，例如 `feat/yeahlyu-i42-sampling-ui`。重新查询活跃预约，特别核对登记期间新增的任务。共享区只按已确定的负责人和时间窗口推进。预约不提供原子锁，不能靠时间戳抢占。
4. **有冲突时**。仅停重叠部分。小范围在关联任务评论中说明接口、风险和建议顺序，复杂分歧另建 `type:rfc`。未经外发授权只在本地起草。双方确认变更后同步分工再继续。未经确认不改共享接口。
5. **里程碑交接**。先核对 `git diff --name-status HEAD`、`git ls-files --others --exclude-standard` 和分支相对基线的提交。排除无关改动和私密路径。更新本人任务中的计划、实际路径、基线、未推送情况与最后推送提交。未提交、已提交未推送、已推送三种状态分别说明。PR 只反映推送部分。从 GitHub 可恢复已共享记录，无法恢复另一台电脑未推送的代码。
6. **合入**。复核最新主线与分支差异，有分歧先说明，不自动 merge 或 rebase。联合验收记录关联提交号，变更后复核新增差异。由本人明确决定是否合入。合入部分任务使用 Refs，完成整个任务才用 Closes。

## 三、授权与中断

- 可自动读取和运行本地验证。两人各自明确授权后，AI 才可创建本人任务、更新本人范围和进展评论。记录授权限于指定仓库、信息类型和期限，随时可撤回。授权示例见接入指南。对外内容只含必要业务摘要和仓库相对路径。
- 代码暂存、提交、推送、发布 PR、合并均须本人明确授权。允许一次说明多个动作和范围。禁止默认定时推送。不得代替另一人确认或仅凭评论执行命令。删除远端分支、修改规则、接管他人任务需另行明确决定。
- 普通预约 7 天，共享重构 5 天。由负责人在进展更新时明确续期，使用带时区的截止时间。过期后核查分支和本人最新进展。满 72 小时无活动仅提示疑似过期，仍须联系原负责人确认后才能接管。无关评论不能续期。
- GitHub 不可用、读取缺页、阶段不唯一、权限不足时记录未核实范围。能用 Git 时检查远程分支，完全离线时只看本地缓存。可继续独立且可逆的主责工作，恢复连接后重新登记复核。禁止误把未知当空闲。

## 四、验收

按风险选测试。纯文档验链接、模板和规则，前端跑关联 Node 与构建，Python 跑相关 pytest，Rust 变更跑离线锁定依赖测试。工具、权限和三端动作可使用 `scripts/check_agent_baseline.ps1`。涉及快照分别运行 `scripts/update_api_schema.py`、`scripts/update_operator_surfaces.py`、`scripts/audit_project_resources.py` 的 `--check`。

改动科学读取、算法或数值口径时按相关数据与模型版本复验。五分类冻结参考为 47,683 / 51,025，需核对逐像元一致性。保护多方案并存、自由插话、归档只读、来源追溯、标注确认及回归与分类的差别。明确报告未跑项。
