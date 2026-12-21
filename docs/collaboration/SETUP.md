# 首次接入和日常使用

双方从仓库根目录打开 Codex，或在个人上层规则中明确要求读取仓库根目录的 AGENTS.md。个人偏好放在各自机器。避免同级 AGENTS.override.md 遮住共享规则。详见 [Codex 加载机制](https://developers.openai.com/codex/guides/agents-md/)。

## 各自本机

在 Windows PowerShell 中运行以下命令。已安装的跳过安装，安装后重开终端。使用各自账号在 GitHub 浏览器页面完成登录。现有 Git 凭据正常时可以选择 Continue without it，保留 Git 原有认证。不要将登录码、令牌交给 AI。

```powershell
winget install --id GitHub.cli --exact --source winget
gh --version
gh auth login --hostname github.com --web --git-protocol https
gh auth status
gh repo view FengKeXiang66/SpectrumAgent --json nameWithOwner,viewerPermission,hasIssuesEnabled
```

若浏览器能访问而命令行超时，检查本机网络和正在使用的代理。仅在需要时为当前 PowerShell 配置自己信任的 HTTPS_PROXY，再重试。不要复制别人的端口或禁用证书校验。脚本使用支持 `gh api --paginate --slurp` 的 GitHub CLI 及 Python 3.10 以上标准库。

## 一次性初始化

1. 经授权后通过独立 PR 合入本批协作文件。保留原有分支和本地工作区。配置期间不要让 AI 直接推送 master。模板合入默认分支后才可通过网页使用。
2. 由具备权限的人启用 Issues 并建立下表标签，已有同名标签保留。无需额外 Projects 或服务器。

| 标签 | 用途 |
| --- | --- |
| stage:active | 唯一生效的阶段协调单 |
| type:task | 开发与预约 |
| type:rfc | 跨边界协调 |
| area:shared | 共享核心 |
| area:annotation | 标注与工作台 |
| area:assistant-exp | 助手、实验和光谱业务 |
| status:blocked | 局部阻塞 |
| status:stale | 疑似过期，仍须确认 |
| needs:joint-review | 请求联合验收 |

3. 从两个账号分别检查读取能力。用阶段模板声明首轮分工，先覆盖尚未推送的历史改动。双方确认后将唯一生效的阶段加 `stage:active` 并置顶。无须对规范全文重复评审。协作信息写入由各自用户决定，示例授权为“本阶段允许自动创建、更新我在 FengKeXiang66/SpectrumAgent 的开发任务和本人进度评论，仅限脱敏后的工作信息，不包含代码提交、推送、PR 或合并”。此示例本身不构成授权。
4. 双方决定是否启用 GitHub 分支保护。先核实权限与套餐。建议禁止强推和删除 master，要求走 PR。若审批数设为零，共享区的人工验收须另外执行。标签不构成平台强制约束。

## 日常检查

```powershell
git status -sb
git fetch origin
python -B scripts/collab_status.py
```

脚本只读 Git 及 GitHub，不更新任务、不修改代码。先看阶段、关联评论、PR 和未建立 PR 的分支，按需用 `gh issue view 编号 --comments` 或 `gh pr view 编号 --comments` 深读。输出留在本机，不直接复制到外部。脚本返回 0 表示读完且未检测到预设警告，1 表示阶段或基线等有疑点，2 表示获取不全。即使返回 0，AI 仍需结合任务对比业务重叠和本地改动。

## 两人首次试运行

- 甲登记工具目录调整，乙尝试以不同文件名声明同一目标。预期双方发现重复，暂停重叠部分。
- 甲登记未推送的实际路径，乙只改采样卡样式。预期对方能看到路径且可独立推进，主分支没有业务改动。
- 双方几乎同时登记同一共享子域。预期二次检查时重新核对排期，不能各自宣布独占。
- 撤销网络或会话授权后测试降级。预期只汇报未核实项，不发布信息或篡改他人任务。

接入提示见 [给队友 Codex 的说明](TEAMMATE.md)。
