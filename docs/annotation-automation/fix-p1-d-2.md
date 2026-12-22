> 以下是旧版工程记录，仅用于追溯当时的试验和验收。新版本请按[一图一类设计](design.md)执行。旧版提示词和操作步骤已停用。

# P1-D 第二轮返修任务书 · DR6、DR7

你是 SpectrumAgent 智能自动标注的开发执行对话。请在 `E:\SpectrumAgent` 只处理下列两项及必要联动。先读 [进度表](README.md) 开头与文末、[P1-D 原任务](start-p1-d.md)、[第一轮返修单](fix-p1-d.md)。核对分支、提交与工作区，验收基线为 `master / 0e495b7` 加本地未提交修改。保留已有工作、原始探针和日志。开工时标记返修中。

第一轮 DR1–DR5 的 25 项原始探针均已通过。本轮 DR6 延续 DR3 的无效像素要求，DR7 延续 DR5 的逐图重试要求。不要重做已经通过的路径。仅用隔离合成数据和开发模式，不操作真实业务项目，不打包、发布、拉取、提交或推送，不开发 P1-E 或 P2。

**自动生成、采纳、更新、重试、停止及重启均不得写出正式标注。** 只有人工核查并明确点击「确认保存」后，才能发布选中图片的合格结果。保留原正式文件、草稿、训练准入、来源审计及 P0-A 至 P0-C 的保护。

## DR6　无效值字段的大小写改变了参考谱和批量采纳结果

**复现**　使用二进制内容完全相同的 12 × 18 × 8 合成 ENVI。目标的 16 个像素中有 7 个仅在第 4 个波段等于声明的无效值 0.375。只改变头字段名称，读取器均成功导入。HTTP 调用 `auto/preview` 核对光谱证据，调用 `auto/decide` 的 `adopt` 核对实际草稿。

| 声明 | 有效数与曲线计数 | 批量采纳 | 实际状态 |
|---|---:|---:|---|
| `data ignore value` | 9/16 | 409 | 待核查 |
| `Data Ignore Value` | 16/16 | 200 | 已采纳到草稿 |
| `DATA IGNORE VALUE` | 16/16 | 200 | 已采纳到草稿 |
| 无声明的对照 | 16/16 | 200 | 已采纳到草稿 |

同一问题在参考提取中把 30/36 错计为 36/36，使用 uint16 原始值 3750、比例因子 10000 亦可复现。上述采纳没有改写正式文件。

**定位**　[header.py](../../src-python/spectrumagent/data/readers/header.py#L19) 有头字段归一化逻辑，未列入已知字段的元数据仍然[保留原始键名](../../src-python/spectrumagent/data/readers/header.py#L106)。[references.py](../../src-python/spectrumagent/annotation/references.py#L78) 的 `valid_pixels` 只取精确小写键。检查 [evidence.py](../../src-python/spectrumagent/annotation/evidence.py) 和两个数据读取路径。

**复验要求**

1. 按项目已有头字段命名规则一致识别无效值，保留原始数据类型、缩放顺序和任一波段命中就排除的行为。对矛盾或无法解析的声明给出明确处理，避免静默放行。
2. 参考曲线、校准、目标、区域与周边证据共用判断。三种大小写下应同为 9/16 并拒绝普通批量采纳，保留人工入口。参考应同为 30/36。无声明的正常数值继续有效。
3. 核对已冻结旧轮次、缓存与重启。修复前受错误计数影响的旧建议不能继续按原值被采纳，必要时提示主动更新。保留可追溯的历史、已有人工决定、已确认版本及文件，不后台重标。
4. 增加真实文件导入和 HTTP 正反例。核对数据库中的候选与草稿，避免只改前端展示。

## DR7　重试过程中停止，尚未轮到的图片无法再次重试

**复现**　同一参考轮次同时准备 A、B。首次 A 失败，B 分别是生成失败、无候选或已有拒绝记录的刷新失败。点击「重试未就绪项」，A 正在工作时调用停止，B 尚未执行。解除故障，再点重试。A 成功，B 返回 `REFERENCE_INVALID`，反复点击仍失败。期间未修改参考、源文件或目标草稿。

普通 SAM 同样操作、参考谱首次准备时停止、同图连续三次失败后恢复均能成功。故障集中在跨多次重试时某图被跳过的情况。真实编辑或撤销授权的对照仍应失败。

**定位**　[preparation.py](../../src-python/spectrumagent/annotation/preparation.py#L163) 用整批的上一次编号作为 `retry_of`，并按最近一次状态重算 `retry_empty`。被跳过的 B 在中间批次为 `not_attempted`，其 [automatic.py](../../src-python/spectrumagent/annotation/automatic.py#L328) 中的实际尝试仍属于首次准备。[check_start](../../src-python/spectrumagent/annotation/references.py#L482) 要求这两个编号相同。独立只读核验确认 B 的原终态摘要仍正确、冻结轮次未变，生成失败和空结果两例均无目标草稿。

**复验要求**

1. 区分最新整批回执与每张图最近一次实际执行的有效凭据。未执行的中间批次不得使原凭据失效或丢失需要重新搜索的空候选状态。依据服务端持久化记录验证连续重试关系，不信任客户端自行指定的任意旧批次。
2. 覆盖连续停止、重启后再重试、部分成功、首次生成失败、刷新失败及空候选。无外部变化时 B 能恢复，空候选按用户操作重新搜索，失败刷新复用原轮廓，原拒绝、拆分、可撤销历史及成功图保持不变。
3. 必须保留真实修改、换项目、另起任务、源变化、过期回执、授权撤回和篡改校验。禁止全局跳过摘要或目标校验。检查逐图最终结果、冻结编号和实际分割次数。
4. 验证 [工作台入口](../../src/components/annotation/BatchPreparation.tsx#L153) 的停止与重试。变化确实需要用户重新核对时继续告知原因。

## 本机复跑与证据

在项目根目录运行以下命令。先复跑本轮 29 项独立探针。日志及临时数据使用新目录，不覆盖原始记录。

```powershell
$env:PYTHONPATH='src-python;tests;.'
$env:PYTHONUTF8='1'
$env:OMP_NUM_THREADS='3'
$env:MKL_NUM_THREADS='3'
$python='.\.venv\Scripts\python.exe'
$files='identity','ignore','chain','limits2' | ForEach-Object { ".runtime/d2_gn45iot_$($_).py" }
Get-FileHash -LiteralPath $files -Algorithm SHA256
$run=".runtime/dr2-$(New-Guid)"
& $python -m pytest -q -s --tb=short --show-capture=no -p no:cacheprovider --basetemp $run @files > "$run.log" 2>&1
$code=$LASTEXITCODE
Get-Content -LiteralPath "$run.log" -Tail 22
"pytest=$code"
```

| 组 | 修复前通过 | 失败 | 范围 |
|---|---:|---:|---|
| identity | 4 | 0 | 两次覆盖、叠加限制、撤权再授权、算法版本变化 |
| ignore | 5 | 4 | DR6 真实 ENVI 和 HTTP 采纳 |
| chain | 5 | 2 | DR7 连续重试、停止及普通 SAM 对照 |
| limits2 | 8 | 1 | 80% 边界、亮度、DR7 已有人工决定的刷新、撤权及目标编辑 |

各组同名 `.log` 与 `.runtime/d2_gn45iot_all.log` 保留。只读脚本 `ledger3` 用于复核本轮已留存的失败现场，不用于断言修复后的新数据库仍应失败。校验值为 SHA-256。

```text
e413903017514b016c91bbb2390fbd51a4ac8f3540daee2d20df0c3d23f18103  d2_gn45iot_identity.py
8e8f965afad1c24b6bbe9d9323474edf46208d939d54705eb60ef6136ec81730  d2_gn45iot_ignore.py
9aad59b8dc2fe656ab444424d5007d1d66f3178be1c29431a6b432df8ede4ec4  d2_gn45iot_chain.py
1b14e3def06f461f8e967d1343948ef99e8625c766df8bad5444ee87045d64f6  d2_gn45iot_limits2.py
14ebcc1e9b984a57b50b8ec15c01bd7eddc48dd70d3f03b8ab1ae52935fc43e7  d2_gn45iot_ledger3.py
```

**桌面验证注意事项**　原 `.runtime/drf-desk/desk.tsx` 的多边形按行列顺序落在 12 行图像之外，第三个区域实际为 0 像素。请使用统筹独立副本 `.runtime/d2_gn45iot_desk/desktop.py` 复跑基线，坐标改为 `[[3,12],[3,15],[6,15],[6,12]]`，已确认新区域实际占 9 像素，原 PE 区域剩 27 像素。需要增加 DR6、DR7 场景时请另建隔离副本，保留现有脚本与运行目录。

每项补充正式回归。复跑上述探针、[第一轮 25 项探针](fix-p1-d.md)、[原分组和额外返修测试](README.md#L805)，以及开发模式桌面验证。复核正式文件数量、哈希、纳秒修改时间、用途和保存审计、SQLite 一致性。更新进度表记录修改、可复跑命令、结果和风险。标记待复验并提供可复制的中文交接报告，等待统筹第三轮独立验收。
