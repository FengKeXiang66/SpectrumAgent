> 以下是旧版工程记录，仅用于追溯当时的试验和验收。新版本请按[一图一类设计](design.md)执行。旧版提示词和操作步骤已停用。

# P1-E 第二轮返修任务书

2026-12-15，统筹第二轮独立复验。**只处理 ER5。** ER1–ER4 已通过，E1–E5 已验收。E6 待返修，P2 暂缓。

先核对分支、提交、现有修改和未跟踪文件。验收基线为 `master / 0e495b7` 加本机已有修改。先读 [进度表](README.md) 开头和文末、[P1-E 原任务 E6](start-p1-e.md)、[第一轮返修](fix-p1-e.md)。保留既有代码、测试、统筹脚本、日志及运行目录。新证据请使用独立目录。

## ER5　联合推荐的依赖恢复后，批次仍把原成功图列为失败

**影响**　原图候选仍能单独打开，批次统计和逐图结果却一直报错。用户反复点击重试无法得到正确的就绪数量，从其他图查看该批次时也缺少原成功图的「打开核对」。属于可复现的重试与进度问题。本轮未发现误发布、错误采纳或原人工决定丢失。

### 最小复现

1. 用外部标准库、已验证的本机样品及有效的随机森林归档联合准备 A、B。A 就绪，仅注入 B 第一次分割失败。A 保持修订 0 即可复现。另有对照在 A 拒绝第 2 个候选后复现。
2. 仅在隔离测试数据内让归档产物暂时不可用，此时点击「重试未就绪项」。当前 A 变为 `READY_INVALIDATED`，B 报归档不可用。此时禁止采纳旧建议是正确的。
3. 恢复完全相同的产物，校验哈希与纳秒修改时间。对最新批次再次点击重试。无论在原会话恢复还是重启后恢复，B 都成功，A 却反复报 `REFERENCE_INVALID`。此时逐图读取 A、B 都已就绪，A 与初始成功任务一致。
4. 联合归档时，临时移开原 CSV 再原样恢复也可复现。在服务层模拟归档类别元数据暂时交换再恢复，同样复现。无依赖故障、只用外部库而未叠加归档的对照均通过。

已验证临时处理办法。原依赖恢复且授权有效时，主动从「外部标准光谱库」进入「用本机样品核对」，选原范围，再点「核对适用范围与曲线」和「确认范围并准备候选」。本轮通过服务接口验证新轮次两图就绪，A 复用轮廓并保留原拒绝。撤销样品授权后无法用此办法绕过限制。正常重试应能直接复核原成功项。

### 代码定位与修复要求

- [preparation.py](../../src-python/spectrumagent/annotation/preparation.py) 第 196–230、254–307 行。执行时仅用当前行的 `status == 'ready'` 判断原成功项。临时失效会让该行变成 `failed`。再点重试，行被改为 `pending` 后误入 `_sam` 新启动路径。
- [automatic.py](../../src-python/spectrumagent/annotation/automatic.py) 第 270 行及 [references.py](../../src-python/spectrumagent/annotation/references.py) 第 505–538 行。启动校验会比对准备前的目标快照。A 已有成功任务，即使未人工编辑也不同于原快照，且无失败重试凭据。这里拦截是合理的。**保留启动、修订、终态凭据及事务内的采纳校验。**
- [BatchPreparation.tsx](../../src/components/annotation/BatchPreparation.tsx) 第 163–184 行。计数、失败文案和「打开核对」都依赖后端逐图回执。修复持久化状态及对外回执，不能只隐藏提示或修改前端计数。

1. 区分「已成功生成，依赖暂时无法验证」和「从未就绪，需要执行」。让重试、停止、跳过和重启都保有可验证的原成功任务关联，可沿用原回执或等效机制。能可靠验证的旧批次也应恢复，证据不足时提示重新核对范围。
2. 每次仅对原成功项做只读复核。校验所属项目和图片、可信回执链、实际任务及冻结轮次、请求配置、目标源身份、库版本及内容、授权、本机样品、归档产物和类别映射。任务编号可能在更新推荐时复用，单凭编号或存在候选不足以证明可恢复。原依赖确已恢复且原任务仍有效时，返回真实就绪状态、数量和可用入口。不得重建 A 或重置其草稿、候选、来源、拆分、人工决定和撤销历史。
3. 仅对仍需执行且满足重试条件的图片执行原请求。保留空候选重搜、失败与取消凭据、连续停止、旧回执拒绝以及明确主动更新的语义。不得把所有失败图直接置为成功，也不得自动重新冻结、覆盖替换后的任务或重授学习权限。
4. 依赖仍无效时阻断旧建议由单项、批量或目录预填进入草稿，保留人工逐项指定。库换版、归档或映射实际变化、授权撤销、目标真实变更时须继续拦截旧请求并提示适当操作。未核查并明确点击「确认保存」之前不得写入或覆盖正式标注 JSON、NPZ，不得放宽训练准入。

## 交付验收

- 补正式回归。至少包含无需人工编辑的原会话和跨重启 HTTP、保留拒绝决定、临时归档缺失、联合时 CSV 暂缺、映射恢复、连续重试中途停止后恢复。逐图验证实际任务、冻结轮次、重试链、源身份、草稿和历史完整性。加入反例，防止篡改或跨用回执、同一编号已换轮次、目标另起任务或人工修改失败图后误放行。
- 在当前两图脚本下应恢复为 2 张就绪、0 张失败。A 总共分割 1 次，B 总共 2 次，A 历史拒绝保留。界面、HTTP/IPC 和 SQLite 结果须一致。原依赖不能恢复时仍应阻止过期采纳，并允许用户主动重新核对范围。记录修复前后证据。
- 复跑既有 722 项、下述 34 项独立探针、类型与契约检查。命令见 [进度表](README.md) P1-E 开发交接与第一轮返修。使用全新短路径，独立统计新测试和重复复跑。实际桌面开发模式重跑原基线、ER1、ER2 与 ER5。只读复核正式文件 SHA-256 与纳秒修改时间、保存回执、待发布记录、SQLite 完整性及外键。不得改动原探针来消除失败。
- 仅用隔离合成数据，开发模式验证。不要打包、发布、拉取、提交、推送或开发 P2。更新进度表和证据，完成后 ER5 与 E6 标为待复验，给出中文交接报告供统筹第三轮独立复验。

### 统筹探针及复跑

复验基线保留在本机 `.runtime`，与正式测试分开。以下在仓库根目录用 PowerShell 执行。两个测试组均需运行，第一组修复前预期退出码非零。桌面单独执行，先确保 1420 空闲，无其他应用实例，使用当前 Debug 开发版。每次运行会生成全新目录。将核验参数换为本次实际输出的目录名。

```powershell
$env:PYTHONPATH='src-python;tests;.'
$env:PYTHONUTF8='1'
$env:OMP_NUM_THREADS='3'
$env:MKL_NUM_THREADS='3'
$python='.\.venv\Scripts\python.exe'
$p='.runtime/e2_3pjkqz'
$tests='physical','joint','retry','batch' | ForEach-Object { "${p}_$($_).py" }
$desktop='desktop.py','desk.tsx','seed.py','sitecustomize.py','vite.config.mjs' | ForEach-Object { "${p}_desk/$_" }
Get-FileHash -LiteralPath ($tests + @("${p}_explicit.py","${p}_audit.py","${p}_receipts.py") + $desktop) -Algorithm SHA256
& $python -m pytest -q -s --tb=short --show-capture=no -p no:cacheprovider --basetemp ".runtime/q$((New-Guid).ToString('N').Substring(0,10))" @tests
& $python -m pytest -q -s --tb=short --show-capture=no -p no:cacheprovider --basetemp ".runtime/q$((New-Guid).ToString('N').Substring(0,10))" "${p}_explicit.py"
& $python "${p}_desk/desktop.py"
# 以下示例只读核验统筹的失败目录。复跑后换成新目录名。
& $python "${p}_receipts.py" run-bcab506
```

| 分组 | 通过 | 失败 | 基线判定 |
|---|---:|---:|---|
| physical | 15 | 0 | 组合单位、通道冲突、两端覆盖与非线性积分复算 |
| joint | 6 | 0 | 真实归档更改、重启后直接采纳、手工决定与保存 |
| retry | 2 | 2 | `rf_hold`、`changed_map`，A 已拒绝第 2 个候选 |
| batch | 3 | 3 | `rf_same`、`rf_restart`、`csv_joint`，A 修订 0，真实 HTTP 接口 |
| explicit | 3 | 0 | 原依赖恢复、主动换版更新、样品撤权对照 |

查看 `.runtime/e2_3pjkqz_all.log` 与 `_explicit.log`。桌面记录在 `.runtime/e2_3pjkqz_desk/run-bcab506/events.log`，另见 `.runtime/e2_3pjkqz_desk_retry.log` 和 `.runtime/e2_3pjkqz_receipts.log`。桌面驱动和只读核验只在最终就绪数断言失败，属于同一缺陷的交叉证据。修复后对新目录应通过。旧目录保留原始失败结果。`_audit.py` 只复核统筹原三套固定目录。

### SHA-256

```text
27D318A254096BEBB3141C7E2EF3B492B483A9362410EF2F7251BF74F13CC16F  .runtime/e2_3pjkqz_physical.py
EF4D2D7BD4B9E1EACD59AF86BEE829A5273B3A36A3B9BACA1CEE90536C10A77E  .runtime/e2_3pjkqz_joint.py
73AB995BFD1D8CD5C63D28E13BCA8587A9CA8376A693D0DBF47B6DDCF5D6E23D  .runtime/e2_3pjkqz_retry.py
788BF3AF83A2C28004416992DA4EA9D82FB8D0602968D6BDDA7F6ADBFF4A1B0C  .runtime/e2_3pjkqz_batch.py
D0F039FC29F439B18998C3A899CD980DBEE0F28E410E4BD2D1CF23EAEB4AFA5A  .runtime/e2_3pjkqz_explicit.py
C360890B871CD6B092253298E75C46C78A9C3CDD25BE91926E581FCF24E6DB45  .runtime/e2_3pjkqz_audit.py
8FBE03C06DF9B07150B5C9B41A0A67C56A4359BE7B337FEC243AF9F9015129BA  .runtime/e2_3pjkqz_receipts.py
AA6A669BF35FFE17945B1E4B101658F75EE39332D484CFEAA84522B96884E1F6  .runtime/e2_3pjkqz_desk/desktop.py
26B76BF21197403037B51057026A3485C8EE6157BAB767E2D479CD5C5A1F2FA8  .runtime/e2_3pjkqz_desk/desk.tsx
3AE59606CBC7972CCD619328D46E4B7E82137445703762DD1C3FFB2D6BFFCAE2  .runtime/e2_3pjkqz_desk/seed.py
AC97585905C89D5B76E450263BD08635EAA2F95E98C88683672E09B15CEE2B78  .runtime/e2_3pjkqz_desk/sitecustomize.py
D0BA58069A3695AD29DDB5D38950E50E8D6E92AC21A1FDF9D7E164AE24396D9C  .runtime/e2_3pjkqz_desk/vite.config.mjs
```
