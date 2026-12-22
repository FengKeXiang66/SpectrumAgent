# SpectrumAgent 进度

> 本文件只保留**当前待开发/进行中的任务**；完成后直接删除或替换成下一项，不保留历史（历史看 git log）。
> 开工前先读本文件；完成后更新自己负责的行（状态、分支、日期）。
> 只改自己那行；动公共文件（`workflow.py` / `AnnotationWorkbench.tsx` / `router.py` / `tool_policy.py`）前先看有没有人在改。
> 负责人 A / B 请替换成实际姓名。

## 当前方向
- 近期：修复 Agent 误路由 + 统一业务事实投影 → CORE_PROMPT 拆薄 → 选一个环节做试算预览样板
- 红线：模型只编排不产数；写操作必须人工确认；保留自研 Agent Loop + SQLite；不引入 LangGraph

## 任务表
| 任务 | 负责人 | 状态 | 分支 | 涉及文件 | 更新 |
|---|---|---|---|---|---|
| 修复标注规划器误拦截（训练指令误进标注/参考流程） | A | 进行中 | feat/agent-routing-facts | annotation_planner.py, session_facts.py | 12-22 |
| 标注链路收尾：一图一类、SAM 重跑、保存与跳转 | B | 进行中 | feat/annotation-rerun | annotation/*, components/annotation/* | 12-22 |
| CORE_PROMPT 拆薄 + 领域规则按 kit 注入 | A | 待办 | — | workflow_messages.py, tool_catalog.py | 12-22 |
| 采样/去背景 preview 试算样板（只读预览） | B | 待办 | — | agent/tools/*, annotation/* | 12-22 |
| 回归测试基线整理（历史失败归因） | 两人 | 待办 | — | tests/* | 12-22 |

状态取值：待办 / 进行中 / 待评审 / 已完成 / 阻塞

## 决策记录
- 12-22 不引入 LangGraph，保留自研主 Loop + SQLite + 确认闸门
- 12-22 标注采用一图一类、多物体同类别，保留 ROI 数据结构
- 12-22 伪彩优先支持参考波长复用，自动伪彩作为无参考兜底
- 12-22 模型只负责编排与解释，数值与执行由确定性后端产生
