> 以下是旧版工程记录，仅用于追溯当时的试验和验收。新版本请按[一图一类设计](design.md)执行。旧版提示词和操作步骤已停用。

# P1-D 第一轮返修任务书 · DR1–DR5

你是 SpectrumAgent 智能自动标注的开发执行对话。在 `E:\SpectrumAgent` 处理 P1-D 第一轮统筹验收发现的 5 项问题。先读 [进度表](README.md) 开头和文末的独立验收记录、[原始任务](start-p1-d.md) 和 [最终修改清单](checklist.md) 第 1、6、8 节。核对 Git 分支、提交、已有修改和未跟踪文件。验收基线为 `master / 0e495b7` 加本地工作。保留已有实现和验收证据。开工时在进度表标记返修中。

只修 P1-D 及其必要联动，不开始 P1-E 或 P2。只用隔离合成数据和开发模式。不要操作真实业务数据，不打包、发布、拉取、提交或推送。**自动推荐、批量采纳、用途变更、冻结和重试均不得发布标注。只有用户核查并明确点击「确认保存」后，才可写入所选合格图片的正式文件。** 原有 JSON、NPZ、草稿和训练准入保护持续有效。

## DR1　覆盖保存后，同一实物或批次可能重新进入参考集合

**复现**　A 图中的 PP 区域已有实物编号和批次。B 图登记为独立测试，分别按同实物、同批次两种方式隔离。旧预览 HTTP 400。只在 A 图另一个位置重画 PE 并确认覆盖保存，重启。PP 区域原文、有效像素及源文件哈希均未变化，但编号和批次变空，排除标记消失。此时仅重新勾选「允许参考」就能使预览、冻结均返回 200，冻结集合中确有该区域的 8 波段曲线。该组数据因缺少独立对照只显示曲线，未观察到由此给出确定类别。

**定位**　[references.py](../../src-python/spectrumagent/annotation/references.py#L134) 的区域键包括整图操作号与快照摘要。旧身份仍在用途表中，当前区域却按新键读取空身份。[reserved](../../src-python/spectrumagent/annotation/references.py#L199) 无法通过空字段识别已知的跨图重叠。

**验收要求**

- 将实物、批次和独立测试限制与本次正式保存凭据区分开。能证明同源、同区域、同标签、最终像素归属未变的区域保留已知分组和限制。旧轮次、旧摘要及旧学习授权不能自动生效。
- 存在已知测试重叠且身份无法确定时，明确提示重新核对。防止空编号或仅勾选授权绕过限制。不得把所有从未登记过的未知实物视为同一件。
- 在读取参考光谱前、预览、冻结、使用冻结集合及采纳时核查相同规则。覆盖同图异区、跨图同物、按批次隔离、同源重复导入、撤销和重启。新加入的独立测试限制也须阻断旧建议。

## DR2　覆盖保存后，界面无法管理仍然生效的历史测试用途

**复现**　在当前图片标记独立测试，随后只重画另一处区域并确认保存。当前目录中没有一行显示「独立测试」，两行仍被排除。将原区域显式设为参考并授权，配置 HTTP 200，返回 `allowed=true` 且 `reserved=true`，预览 HTTP 400。同一保存版本上更改用途可以正常恢复。

**定位**　[permissions](../../src-python/spectrumagent/annotation/references.py#L100) 读取所有历史键，[configure](../../src-python/spectrumagent/annotation/references.py#L312) 只能修改当前目录键。[ReferenceDialog.tsx](../../src/components/annotation/ReferenceDialog.tsx) 无法指明哪个历史声明在生效。

**验收要求**　保留测试保护和审计历史。显示真实限制来源，支持用户明确核实、纠正自己登记的用途。若仍受其他独立测试记录限制，列明图片、实物或批次，并清晰告知仍不能学习。不得静默清空历史限制或自动授权。覆盖保存、重启、撤销授权和重复修改后都要验证。DR1 与 DR2 可共用身份管理实现。

## DR3　ENVI 明确声明的无效像素计入有效光谱

**复现**　合成 ENVI 的 `data ignore value = 0.375` 已被数据读取层保留。36 个参考像素中有 6 个整条光谱为该值，预览显示 36/36，按有效像素应为 30/36。目标中有 7/16 个相同无效像素，实际显示 16/16 并允许批量采纳。排除后只剩 9/16，低于本阶段已有的 80% 要求。

**定位**　[pixels](../../src-python/spectrumagent/annotation/references.py#L76) 只核对有限性、范围和均值。核对 [evidence.py](../../src-python/spectrumagent/annotation/evidence.py) 中曲线、有效数与实际匹配是否一致。

**验收要求**　参考提取、目标匹配和证据展示统一处理源数据声明的无效值，考虑数据类型、原值与缩放后的单位。无效像素不得参与中位谱、距离和有效数。覆盖有效像素仍足够与不足、整区无效、非 1 比例因子、无声明时相同数值确为正常读数等情形。证据不足时保留人工指定路径。

## DR4　明显混合或含大量远距离像素的区域通过质量判断

**复现**

- 目标的 16 个有效像素中，9 个为正常 PP，另 7 个为 `[0,0,0,0,0,0,0,1]`。异常谱距最近参考约 56.92°，远超本轮约 2.6° 的上限，但其最近类别仍为 PP。实际离散度为 0、风险为正常，批量采纳后状态变为 `accepted`。将这 7 个像素换成 PE 的对照能正确拒判。
- 一条标为 PP 的参考区域包含 20 个 PP 和 16 个 PE 像素。系统报告离散度 0，允许这条混合参考与原四条共同参加阈值计算，显示 5 条留组对照。

**定位**　[区域离散度](../../src-python/spectrumagent/annotation/references.py#L95) 使用残差中位数，多数像素相同时会掩盖大比例异常。[match](../../src-python/spectrumagent/annotation/references.py#L437) 统计每个像素最近类别的一致性，距离很远的像素也可能全投同一类。

**验收要求**　对参考、候选分别检查异常比例及区域内的光谱分歧。考虑方向差异、偏离中心或远离全部类别的像素，避免把亮度变化直接当成混合。检测不可靠的参考时在阈值计算前排除或要求核对。对异常目标不给确定推荐，禁止普通批量采纳，保留原始证据、人工指定和拆分。验证已知异类、未知远谱、均一实物、少量噪声、合理亮度变化及正常小区域。不得硬编码探针里的数值、角度或类别。

## DR5　参考谱任务失败或停止后无法重试未就绪项

**复现**　两图任务第一张成功，第二张分别模拟首次生成失败、刷新失败、空候选或中止。去掉故障后调用「重试未就绪项」，第二张均报 `REFERENCE_INVALID`，提示目标范围或核查状态变化。另用实际 HTTP 启动、执行中停止、重试，普通 SAM 恢复为 `ready`，项目参考谱重试接口返回 200，逐图结果却为 `failed`。成功图与原拒绝决定保持不变。

**定位**　[target_state](../../src-python/spectrumagent/annotation/references.py#L278) 包含最新自动任务编号和整个任务内容的哈希。任务自身生成失败回执或更新状态就改变了它。[retry](../../src-python/spectrumagent/annotation/preparation.py#L163) 沿用原冻结令牌，[启动校验](../../src-python/spectrumagent/annotation/references.py#L353) 仍要求完全匹配最初状态。另检查 [automatic.py](../../src-python/spectrumagent/annotation/automatic.py#L294) 对空候选重试的处理，以及 [BatchPreparation.tsx](../../src/components/annotation/BatchPreparation.tsx#L153) 的实际入口。

**验收要求**

- 区分本轮自身产生的失败、取消或空结果与真实人工修改。无外部变化时可安全重试未就绪项，保留成功图和原轮次。已有有效轮廓优先复用，显式重试空候选应能重新搜索。无法安全复用时引导用户重新核对明确范围。
- 确认撤销授权、源变化、目标实际编辑、切换项目、另起新任务、过期请求及迟到结果均无法覆盖核查。禁止整体取消状态校验或后台自动重建并切换参考集合。
- 覆盖正常 SAM、项目参考谱、新生成和刷新、真实停止接口、两图部分成功。检查最终逐图回执、候选编号、拒绝与拆分、撤销、草稿及正式文件。

## 复跑与交接

统筹原始探针和对应日志保留在本机 `.runtime` 下。先核验并复跑，不改动原始文件或用删断言消除失败。若为保持安全需要不同的交互或拒绝时点，保留原结果并单列等价验证。首次 HTTP 探针使用了重启前的鉴权信息，已换用新进程的凭据，统计只采用 `http2`。

| 探针后缀 | 用例 | 修复前通过 | 修复前失败 | 主要覆盖 |
|---|---:|---:|---:|---|
| use | 5 | 3 | 2 | DR1、DR2、冻结后新增测试限制 |
| http2 | 4 | 1 | 3 | DR1、DR2、真实 HTTP 与重启 |
| quality | 6 | 2 | 4 | DR3、DR4、逐像素对照 |
| retry | 6 | 2 | 4 | DR5、保存资格和真实目标编辑保护 |
| stop | 4 | 3 | 1 | DR5、停止接口、执行中撤销授权 |

在项目根目录运行下列 PowerShell 命令。使用新的隔离目录和日志，保留原始失败证据。

```powershell
$env:PYTHONPATH='src-python;tests;.'
$env:PYTHONUTF8='1'
$env:OMP_NUM_THREADS='3'
$env:MKL_NUM_THREADS='3'
$python='.\.venv\Scripts\python.exe'
$files='use','http2','quality','retry','stop' | ForEach-Object { ".runtime/d1_hc4y7jo_$($_).py" }
Get-FileHash -LiteralPath $files -Algorithm SHA256
$run=".runtime/dr-$(New-Guid)"
& $python -m pytest -q -s --tb=short --show-capture=no -p no:cacheprovider --basetemp $run @files > "$run.log" 2>&1
$code=$LASTEXITCODE
Get-Content -LiteralPath "$run.log" -Tail 22
"pytest=$code"
```

本轮脚本 SHA-256 如下，`math` 为独立只读核验脚本，未计入 pytest。

```text
df3caa533e61bdce79ad04d4f368f6abcb59b7d60b7965dfb26dbab9f5eee30f  d1_hc4y7jo_use.py
2ee3942306bf883e02a8e1319c0286c7b1aba2b381970026158a5941a10caf15  d1_hc4y7jo_http2.py
a121de3b071ff497ada73bda691d93e9cefc6e381f528321c8ed6396beef7f5d  d1_hc4y7jo_quality.py
a9ebc3611dd315e3529b904356dbcd5d57c585885e7d4f92243e552586137345  d1_hc4y7jo_retry.py
63aa9b66d094b66ed9e622e195591df1492287c3cee2e9a200e9853ac9ece59f  d1_hc4y7jo_stop.py
3f5bfaf2f60c256c6cacdddc4c02b196d74c70af5ead634e789ce6d5c8fc94d0  d1_hc4y7jo_math.py
```

每项增加正式回归，复跑 [开发交接中的正式测试与专项](README.md#L707) 和上述探针。开发模式验证真实产品入口、重启、混合区域拦截、重试及人工确认保存，核对数据库、文件哈希和修改时间。更新进度表的逐项实现、证据、命令和未验证边界，标记待复验，给出可复制回统筹对话的中文报告。不要自行关闭验收或提前进入下阶段。
