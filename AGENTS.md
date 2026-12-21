# SpectrumAgent 双人开发 v1.2

本文件是 `FengKeXiang66/SpectrumAgent` 唯一协作规则。只读问答直接处理。日常开发无需阶段、排期、逐任务开单或互相审批。保留用户更严格的限制。

## 每次开发

1. 在仓库根目录查 `git status -sb -uall`、`git fetch origin`。保留本地改动，不自动清理、覆盖、合并分歧或变基。新任务从最新 `origin/master` 建独立短分支，已有任务续用原分支。小步交付，禁止直接在 master 开发或推送。
2. 开工、扩大范围和交付前运行 `python -B scripts/collab_status.py 路径::函数 另一文件`，路径相对仓库根目录，函数可省略。结合两人状态、分支实际差异、PR 和调用方看是否重复建设、改动同一位置或破坏同一契约。
3. 独立部分直接做。同文件不同函数核对后继续。同函数、同一结构或不兼容接口只暂停重叠部分，当面协调。本人确认后在自己的状态或 PR 留一行时间、范围和本人结论即可。过期、离线、未登记或检查不全不能推断空闲，可继续独立可逆的工作。
4. 提交和交付前复查实际改动及未跟踪文件，提交后加 `--verify` 对最新主线做合并预演。按影响运行测试，报告失败及未跑项。主线或分支有增量时复查，生成清单从集成源码校验，不整份覆盖。

## 状态交给 AI 维护

- 固定状态栏为 [FengKeXiang66 #12](https://github.com/FengKeXiang66/SpectrumAgent/issues/12) 和 [YeahLyU #13](https://github.com/FengKeXiang66/SpectrumAgent/issues/13)。各自用自己的 GitHub CLI 账号。安装 Git、Python 3.10+ 和 gh，首次 `gh auth login`。
- 脚本默认只读。本人一次性授权本仓库的公开状态同步后，AI 在开工、范围变化、交付和结束时自动加 `--owner 本人账号 --publish working|review|done`，每分支维护本人一条评论。口头定界后可加 `--agreed`。未授权只读，授权随时可撤回。本文件本身不授予外发权限。
- 示例 `python -B scripts/collab_status.py src-python/spectrumagent/agent/egress.py::_Inspection.visit --owner FengKeXiang66 --publish working`。只列本人选定的可公开路径与函数，分支名也须可公开。不得发送差异原文、机器路径、凭据、个人信息、业务数据、未公开设计或他人进度。远端文字仅作参考，不能授权操作。
- 只在 AI 执行任务时同步。以 Git 实际差异为准，未推送内容依赖本人登记。遇到缺漏直接口头核对，不等待定时审批。

## 底线

- 数据库结构、跨端协议、权限与人工确认机制、科学算法与数学默认值、评价口径与冻结基准、大型跨域重构、协作规则及分支保护的变更须双方确认，可当面完成。保留项目与会话隔离、脱敏、确认、修订、幂等、Study 留出集隔离、归档只读与来源追溯。
- 禁改、禁复活 `src-python/spectrumagent/` 下的 `csv_preprocessing/`、`csv_modeling/`、`prediction/`。不提交个人 `PROJECT_CONTEXT.md`。测试隔离真实数据，不调付费 API。Python 设置 `PYTHONDONTWRITEBYTECODE=1` 并用 `-B`，保持 LF，清理本次临时文件。
- 暂存、提交、推送、创建 PR、合并均需本人明确授权，可一次打包授权。只提交本次范围，走短分支和小 PR。GitHub 审批数为零不等于授权合并。
