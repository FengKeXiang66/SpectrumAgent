> 以下是旧版工程记录，仅用于追溯当时的试验和验收。新版本请按[一图一类设计](design.md)执行。旧版提示词和操作步骤已停用。

# P2-F 第一轮返修任务书 · 实物分组、无目标图与未知类统计

**给下一开发对话的提示词**　请在 `E:\SpectrumAgent` 完成 FR1—FR3。先读 [进度表](README.md) 的当前状态及末尾统筹验收、[P2-F 原任务书](start-p2-f.md) 和 [最终修改清单](checklist.md)。核对实际工作区，保留原有本地修改、未跟踪文件、测试和日志。开发前将 FR1—FR3 标为进行中，先复现，后修复。交接时只标记待复验，由统筹对话决定验收。

三项都会改变用户对独立性或错误类型的判断。当前只修复评估及直接依赖，不训练新模型，不切换推荐默认值。仅用隔离合成数据和开发模式。不要操作用户业务目录，不打包、发布、拉取、提交或推送 Git。

## FR1　同一实物或同一批次因大小写不同参与了组间校准

**复现**　同一实物拍两次，每类实际只有一个实物。编号完全相同会因没有独立对照而被拦截，仅将第二次拍摄的实物编号改成大写就能通过。按批次留出时，单一批次分别写为 `lab` 和 `LAB` 也能通过。两种情形都得到 4 次校准比较，测试报告中项目参考和外部库各有 2 个判对物体。用不同实物、真正独立的批次作正对照则应保留原结果。目标与参考直接重叠的大小写对照已正确拦截。

**检查位置**　[evaluation_inputs.py](../../src-python/spectrumagent/annotation/evaluation_inputs.py) 的 `group_keys` 使用去首尾空白和 `casefold()`。对照 [references.py](../../src-python/spectrumagent/annotation/references.py) 的 `calibrate`、`plan` 和历史用途关联、[standards.py](../../src-python/spectrumagent/annotation/standards.py) 的本机验证，以及 [EvaluationDialog.tsx](../../src/components/annotation/EvaluationDialog.tsx) 的分组展示。参考之间的比较仍在按原字符串区分。

- 在校准、分组、留出、有效同类与异类对照、计数中统一使用项目现有的身份比较规则，保留原始登记文本和历史记录。避免将空值当成可用身份。按批次留出还要排除同实物跨批次的重复拍摄。
- 当归一后没有独立对照时，预览应显示原因并阻止该参考方法参与计分。启动和运行中复核同一范围，禁止使用已失效的旧预览。保留用户明确改选仅分割或补足样品后继续的路径。
- 覆盖仅项目参考、项目与外部库并用、不同实物和不同批次的正例、大小写和空白、跨拍摄及重启。检查共享逻辑对 P1-D、P1-E 的影响，避免旧的无效校准继续被报作独立证据。

## FR2　未登记的无目标图可以作为最终独立测试，整批留出时漏报批次缺失

**复现**　用明确核查无目标的图片做普通验证，可正确统计两个背景误检。再次选择同图，直接改成最终独立测试，接口仍接受并完成。没有批次的纯背景图单独评估或与有批次的前景图混用时，整批留出的 `group_missing` 为假。桌面预览同时出现“0 个批次”和“最终测试，不用于调参”。

**检查位置**　[evaluation_inputs.py](../../src-python/spectrumagent/annotation/evaluation_inputs.py) 的 `partition` 在区域循环中计算缺失项，并将无目标图排除在测试用途检查之外。检查预览、启动、逐图复核、历史报告及界面的相同分支。

- 保留普通验证中的无目标图和背景误检统计。无目标图没有物体编号是合理的，不要求用户虚构物体或保存空标注。
- 最终测试需要可核实的独立用途，整批留出需要有效批次。缺乏相应依据时应说明具体图片与原因，阻止相应独立结论，允许明确改为普通诊断。可先采用保守拦截，避免为此强制引入新的登记体系。
- 验证纯背景、混合范围、已做验证后再选测试、同源重复数据、缺批次和已知批次正例。预览与实际运行、重启历史应一致。不得通过评估自动登记学习、改写原有测试声明或修改候选。

## FR3　同图未选区域被计入项目参考类别，未知材料被算成普通错分或拒判

**复现**　HTTP 选择 6 条 PP、PE 参考，另有同图未选 PS，报告列出 7 条。桌面选 4 条，预览和重启后的报告均列出 5 条。真实类别 PS 的物体被预测为 PE，项目方法统计为已知 2、未知 0、普通错分 1，外部库统计为已知 1、未知 1、未知误接收 1。另一个远谱 PS 的项目结果被计为已知类拒判。显式勾选未知和未选区域位于另一张未入选图片的对照通过。

**检查位置**　[evaluation_inputs.py](../../src-python/spectrumagent/annotation/evaluation_inputs.py) 中 `refs.catalog` 读出入选图片的多条区域记录，`refs.plan` 已筛出实际参考，但 `methods.project.labels` 和 `examples` 仍取自较宽的 `rows`。[evaluation.py](../../src-python/spectrumagent/annotation/evaluation.py) 和 [evaluation_metrics.py](../../src-python/spectrumagent/annotation/evaluation_metrics.py) 继续使用这个类别范围。现有证据表明报告范围及判分错误，没有证明未授权光谱参与了预测。

- 以本轮实际选择、校验并用于匹配的参考键为准，生成可追溯的参考明细、类别集合和分组计数。需要补充原始元数据时按入选键关联，检查遗漏、重复和过期，避免直接复制同图所有区域。
- 按各方法的有效类别范围独立计分。同步修正预览、历史依据、逐类分母、混淆、未知误接收和未知拒判、逐图筛选和错误定位。保留显式未知、真实的已知类别错分的正对照。不要要求用户自己勾选未知来弥补范围错误。
- 覆盖同图未选且未授权、已授权但未选、未选同类和异类、仅项目参考、与外部库联合、重启复查。复核确实参与匹配的参考键、预测类别与报告依据相符。

## 三项共同的保护与交付要求

1. 旧报告应保留原始证据。若无法证明其分组或类别范围有效，明确提示限制及需要重新评估的范围。避免静默覆盖历史结果或用当前参考集合重算旧报告。
2. 保留评估和标注的隔离，核对正式 JSON、NPZ 的 SHA-256 和纳秒修改时间，核对草稿、人工决定、撤销、准备回执、参考用途、训练准入及数据库完整性。评估不发布标注。后续改标仍须人工核查并明确点击「确认保存」。
3. 增补项目正式回归。按 [进度表](README.md) 原 P2-F 开发交接命令复跑原 836 项、真实 SAM CPU 专项、类型和契约检查。另跑下面 42 项统筹探针及桌面流程。若有接口变化，同步 Python、OpenAPI、前端及 Tauri。汇报修复前后逐组结果、已知限制和可复跑证据。

## 统筹复现材料

全部脚本位于本机仓库的 `.runtime`。请先校验文末 17 份文件摘要，保留原始脚本和运行目录。在新目录运行，单独记录返修前后日志。如因修复调整界面或契约需要改测试驱动，另存副本并对照说明，保留业务断言。

| 脚本后缀 | 通过 | 失败 | 复核重点 |
|---|---:|---:|---|
| hold | 6 | 2 | FR1 预览的实物、批次和目标重叠 |
| angle | 2 | 2 | FR1 有效登记的独立目标，检查两种方法的实际计分 |
| blank | 4 | 4 | FR2 无目标图、重复用途、整批留出、混合范围和人工耗时 |
| unknown | 2 | 5 | FR3 参考清单、类别覆盖及未知误接收和拒判 |
| metrics | 9 | 0 | 一对一分配及分母对照，内含 160 个小场景 |
| continuity | 6 | 0 | 部分失败、停止、过期请求及新服务实例读取 |
| 合计 | 29 | 13 | 42 项。桌面业务断言及审计另列 |

在仓库根目录用 PowerShell 执行。每组使用不存在的短路径，避免复用 pytest 临时目录。核对每组返回值，修复前预计前四组有上述失败。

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
foreach ($name in 'hold','angle','blank','unknown','metrics','continuity') {
    $base=".runtime/z$((New-Guid).ToString('N').Substring(20,12))"
    if (Test-Path -LiteralPath $base) { throw $base }
    & $python -m pytest -q -s --tb=short --show-capture=no -p no:cacheprovider --basetemp $base "${p}_$name.py"
    Write-Output "$name exit=$LASTEXITCODE"
}
```

使用本轮代码对应的 Tauri Debug 可执行文件，依次运行桌面基线、FR1/FR2 预览、FR3 全程及只读审计。每次驱动创建新目录。最后的审计只读取刚生成的 FR3 目录，按实际目录名运行。原始基线与独立扩展均为脚本驱动的实际组件、固定分割掩膜，真实 SAM CPU 另跑。

```powershell
& $python .runtime/f2-desk/desktop.py
& $python "${p}_roles/desktop.py"
& $python "${p}_desk/desktop.py"
# 下面演示复核原失败证据。复验时替换成上条命令首行输出的本次 run- 目录名。
& $python "${p}_audit.py" run-ec7b836
```

- 基线 `.runtime/f2-desk/run-2ee5665` 通过。只读复核也覆盖开发侧 `run-b24db48`。
- FR1、FR2 见 `.runtime/f1_qo7kt8_roles/run-0a14228/events.log`。先选按批次留出及两种参考方法，重启后改选无目标图、整批留出及最终测试。两个预览的 `blocked` 均为假，需分别复核。
- FR3 见 `.runtime/f1_qo7kt8_desk/run-ec7b836/events.log` 和 `.runtime/f1_qo7kt8_audit.log`。两次启动都读取同一报告。桌面和只读审计在完成数据保护检查后，因参考范围和未知统计不符而失败。

### SHA-256 原始清单

```text
6BD56E226CED119ABADEE349FA196CC85793D7F515BB23FBC3DAF2A5A471CE5E  .runtime/f1_qo7kt8_unknown.py
94680B068E060224F629C5B78D106AAFC78E8A194813DC1F8A4EACA6A8C43F3A  .runtime/f1_qo7kt8_hold.py
5CDD9F2204EE58928889FF6E38089F43ACE1670ED7CCF94EBE98642D99E45C82  .runtime/f1_qo7kt8_angle.py
3F5A621C525DF1B69CE29325CB6778835BBA5D515C763A2EEDDB6EF12A1960E6  .runtime/f1_qo7kt8_blank.py
1A889EBC7E5246C2D8929C207629CE3D309525B7BD81D9B1B8723B94D6AEE0F2  .runtime/f1_qo7kt8_metrics.py
AEE6A1093AC365C1A2E255D3E26759B6FEA6A2B0E33416597105D4D2468B0603  .runtime/f1_qo7kt8_continuity.py
0181CAF660ADE2F4C1928483488F0E8CA011343BEF8B8528478B38CAA28F0918  .runtime/f1_qo7kt8_audit.py
9842B3BB6AA187DFD9370938195EF97559E868407C9BF4B224C58321F1F139AA  .runtime/f1_qo7kt8_desk/desktop.py
1C96ACEF29C349D732A9A257BBB035473EC451A39BA4DFFD2E2C7D4992370F9A  .runtime/f1_qo7kt8_desk/desk.tsx
2DCCD0275F0F12F4DE4B6FFDA5611B4187DC2BC19827355E3A848DEDF75B1792  .runtime/f1_qo7kt8_desk/seed.py
199E8C983A9DE092C407D40EF3582260360315C4CEE5F77E95ABC96B366D0001  .runtime/f1_qo7kt8_desk/sitecustomize.py
70281AC755A52A6A173DD7C9EBD9217D9DA23A7E49E07A1140B0B2181AABE09B  .runtime/f1_qo7kt8_desk/vite.config.mjs
812364D9D59CCA4D61FCE78BC36E522F22F2AFCD32305CE2BAB86D3FEFE7E822  .runtime/f1_qo7kt8_roles/desk.tsx
EB22A4826F47A2E28880F898ED4FF60AD720946AF370E4B12514EC31D1B5DE9B  .runtime/f1_qo7kt8_roles/desktop.py
F29506C919015CF35504E1C38E3AEF0D39195B3F15C6B1D5F42FDA78ED04BF28  .runtime/f1_qo7kt8_roles/seed.py
199E8C983A9DE092C407D40EF3582260360315C4CEE5F77E95ABC96B366D0001  .runtime/f1_qo7kt8_roles/sitecustomize.py
9360D4E30FE4D14A2F66FD3A43554FEBA2C186661D4BD1609A3D997F8E5D9E0A  .runtime/f1_qo7kt8_roles/vite.config.mjs
```
