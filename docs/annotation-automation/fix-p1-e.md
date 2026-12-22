> 以下是旧版工程记录，仅用于追溯当时的试验和验收。新版本请按[一图一类设计](design.md)执行。旧版提示词和操作步骤已停用。

# P1-E 第一轮返修任务书 · ER1–ER4

你是 SpectrumAgent 智能自动标注的开发执行对话。在 `E:\SpectrumAgent` 处理本轮四项返修及必要联动。先读 [进度表](README.md) 开头与最新验收记录、[P1-E 原任务](start-p1-e.md) 和 [清单第 6 节](checklist.md)。核对分支、提交、现有修改和未跟踪文件。验收基线是 `master / 0e495b7` 加本地修改。保留已验收功能、本机原始探针和证据，开工后标记“返修中”。

原 627 项复跑通过。统筹新增 46 项，31 通过、15 失败。ER1、ER2 会让依据不可靠的建议进入草稿，优先修复。ER3、ER4 会误拒有效输入。本轮只修 P1-E，在开发模式使用隔离合成数据，不操作实际业务数据，不打包、发布、拉取、提交或推送，不开发 P2。

**只有人工核查并明确点击「确认保存」才可发布所选合格图片的正式标注。** 异常输入、未完成核查、主动更新、撤销、重启和重试都要保持正式文件内容与修改时间。不得把之前的人工决定或历史来源抹掉，不得让未确认草稿参加训练或本机验证。

## ER1　显式带宽单位与波长单位不一致时仍可批量采纳

**复现**　标准库覆盖 1098–1137 nm，每 1 nm 采样。两张本机参考图使用 1100–1135 nm 八个通道、FWHM 数值 4。对照目标声明 `fwhm units = nm`，另一目标明确声明 `FWHM Units = um`。后者若按声明换算，带宽为 4000 nm，标准库无法覆盖。当前预览、冻结及批量采纳均返回 200。声明 `fwhm_units = unverified`、`FWHM units = mm` 也被当作 nm。坏波段、外部响应函数及冲突的 DN 声明对照均能被拦截。

真实桌面扩展在 `.runtime/e1_93avmto_desk/run-6ec2a46`。对照 A 用实际组件完成导入与核对，B 通过同一桌面的产品 IPC 验证。B 的原头文件见 `source/second.hdr`，SQLite 冻结值却为 8 个 4 nm，窗口仍为 [1098, 1137]。B 批量采纳 16 像素，重启仍为 accepted。脚本末尾的 ER1 断言按预期失败，正式文件 14 个未变。

**修改和复验**

- 查看 [standards.py](../../src-python/spectrumagent/annotation/standards.py#L222) 的 compatible、alignment、validate、verify 与 [references.py](../../src-python/spectrumagent/annotation/references.py#L62) 的 axis。目前换算带宽时直接沿用波长单位，未核对 ENVI 中独立给出的带宽单位。
- 对每张本机样品和每张目标都核对带宽及其单位。无单独声明时保留已有同单位约定。有声明则按归一化字段识别，处理可确认的 nm 和 μm 换算，或明确提示本版不支持不同单位。未知、矛盾、不可验证、无覆盖均禁止冻结及推荐，指出图片和原因。不得把通道间隔当作实测带宽。
- 在本机对比、冻结、执行及采纳之间保持一致。对旧算法可能误判的外部轮次，按需要提升外部算法版本或等效重验，确保旧建议在重启、重试、更新前不能继续采纳。保留原始证据和已核查决定。无外部库的 P1-D 项目不应无故失效。
- 加入本机样品与目标分别异常、单张异常混入多目标、合法同单位、数值等效换算、未知单位、真实不足及历史轮次的回归。用下方第二套桌面脚本核对 A 正常、B 在预览或冻结时被明确阻止，检查具体错误和重启后的数据库。不得依赖通用报错让测试通过。

## ER2　外部库联合推荐未在采纳时复核归档模型

**复现**　在隔离项目中训练归档随机森林，外部标准、已授权项目参考谱和归档模型共同推荐 PP。仅让该测试模型文件不可用，重启后归档服务明确报告“实验产物缺失或校验失败”。原建议仍为可批量采纳，单项接受和批量采纳均返回 200 并改变草稿。同类目录已授权时，已签发的目录预填也可通过 200 被接受。另用可控模型独立更换 SHA-256 或模拟归档不存在，单项与批量共 4 项同样失败。合计 7 项。

- 检查 [automatic.py](../../src-python/spectrumagent/annotation/automatic.py#L163)、[auto_model.py](../../src-python/spectrumagent/annotation/auto_model.py#L162)、[review.py](../../src-python/spectrumagent/annotation/review.py#L303) 和 [folders.py](../../src-python/spectrumagent/annotation/folders.py#L409)。候选与任务内保存的模型信息可以彼此一致，仍要验证现行归档是否可用、是否匹配原来源。可复用 [归档元数据及产物核验](../../src-python/spectrumagent/experiments/archive.py#L77)。
- 凡本轮明确使用的归档依赖，检查当前项目、模型身份、内容摘要、所需类别和映射。读取核查状态时将受影响的未处理建议标为需更新，明确说明原因。禁用过期推荐、普通批量和依赖该推荐的目录预填，不能自动退回仅按外部库推荐。服务端即使未先读取页面也须在写入前复核，覆盖核查事务、重启及失败重试，拒绝后草稿和修订不变。避免对每个候选重复读取同一模型。
- 对照需保留正常归档可采纳、人工手选、已完成核查的历史决定及原来源。用户显式取消归档后再更新，应能复用轮廓、保留拒绝和撤销记录并按新配置推荐。不得通过强制重分割或清空原草稿解决。覆盖归档变化的单项、批量、目录、重启、界面更新与实际 HTTP。补做真实桌面验证。

## ER3　等价的 μm 标准谱在带宽边界被误判为覆盖不足

- [alignment](../../src-python/spectrumagent/annotation/standards.py#L276) 对换算后的左右边界直接作严格大小比较。宽 4.4 nm 时，CSV 左端 1.0978 μm 乘 1000 得 1097.8000000000002，对应理论左边界 1097.8 nm。宽 4.8 nm 时，右端 1.1374 μm 换算得 1137.3999999999999，理论右边界 1137.4 nm。两种输入均被 HTTP 400 拒绝。同一组 4.4 nm 数据直接按 nm 表示则通过。
- 只吸收数值表示产生的舍入误差，明确限定容差和积分边界，避免任何实际外推。不要放宽真实缺口、采样密度或坏波段检查。覆盖左右端、反向换算、非线性光谱、nm 与 μm 数值对照。真实缺失 0.2 nm 必须继续被拒绝，增加更小真实缺失的对照。

## ER4　合法的 ENVI 波长单位字段变体被误报缺少单位

- 同一份目标数据仅将字段 `wavelength units` 改成 `Wavelength Units`、`WAVELENGTH UNITS`、`wavelength_units`。读取器可正常导入，但本机核对预览从 HTTP 200 变为 400，提示“缺少可核实的波长轴或单位”。实际目标单位均为 nm。
- 复用 [key_name](../../src-python/spectrumagent/data/readers/header.py#L19) 统一读取，覆盖本机样品、目标、归档联合匹配和曲线证据。检查 [references.py](../../src-python/spectrumagent/annotation/references.py#L62)、[auto_model.py](../../src-python/spectrumagent/annotation/auto_model.py#L23) 及 [evidence.py](../../src-python/spectrumagent/annotation/evidence.py#L52)。不要只让预览通过，曲线也必须显示真实波长与单位。原头文件与源指纹保持不变。
- 回归字段大小写、空白、下划线和已有受支持的 μm 写法，核对导入、预览、冻结、生成及曲线返回。缺失、重复、矛盾和未知单位仍须安全拒绝。

## 原始证据与复跑

本机 `.runtime` 是忽略目录。以下 7 份脚本以仓库根目录为起点，均在 `.runtime/`。原日志同名改为 `.log`。合并日志为 `.runtime/e1_93avmto_all.log`。保留原始脚本、日志及运行目录，修复前先核对摘要，再用新目录复现。补充正式测试，不要改原探针来消除失败。

| 文件 | 通过 | 失败 | 原始 SHA-256 |
|---|---:|---:|---|
| `e1_93avmto_csv.py` | 7 | 0 | `4bcb6f815c9e85055e0255ec887fd036be2869a2fa464abe0ca08aad494908b5` |
| `e1_93avmto_axis.py` | 3 | 5 | `75707fe0bae945ed5c036267453fca148d32c538fcb9621aa35bec77c80bec7e` |
| `e1_93avmto_width.py` | 4 | 3 | `05c7ff0c9a715d2d2087a26040929248d64eedd76fd9afa76516c2d72e1679c7` |
| `e1_93avmto_scope.py` | 10 | 0 | `2c36a9159d5a8ad8a9af438960242459976138835531ba738cbc55184a523a78` |
| `e1_93avmto_archive.py` | 2 | 4 | `616cf77f178f4a823ae5762914b0b48ea95c63c37a11d705ba088c567fed8813` |
| `e1_93avmto_real.py` | 2 | 2 | `de50d3826586dd0ed77ee2d1554e92f5716597d039b8684c9de077478d95b754` |
| `e1_93avmto_paths.py` | 3 | 1 | `66a9ddab6ebe5e0d0e2914d4fe5ab78d0e15ee673e2106d0f8496b95f3f2da86` |

桌面扩展位于 `.runtime/e1_93avmto_desk/`。仅在 1420 端口空闲、没有其他 SpectrumAgent 运行时使用。以下 SHA-256 供核对。

```text
549ffb0fdd3b550d137566051846b2ec1a8050127cc8098415ca7091e7f206f4  desktop.py
7b17e020a21c1d3fe97e2b6557d1d03273dca6141a4cfe77517a64ca590c311d  desk.tsx
973d4c73588786c76ca0f07e124a494646384f5777d24f54513897b431768b92  seed.py
b799b6aa97eac98741bf4123a871bd7ab34ed8caed5bf7118e5b83ac1cf1ddfb  sitecustomize.py
a430c09131714c5d1dc12f39cda2958de7d666dd890439449788fb1112c9fccb  vite.config.mjs
```

在 PowerShell 分步执行。每次使用新的 basetemp，保留不同轮次的日志。修复前 pytest 和 ER1 桌面扩展应能复现失败。桌面命令用当前开发版，前一套退出后再启动后一套。

```powershell
$env:PYTHONPATH='src-python;tests;.'
$env:PYTHONUTF8='1'
$env:OMP_NUM_THREADS='3'
$env:MKL_NUM_THREADS='3'
$python='.\.venv\Scripts\python.exe'
$prefix=".runtime/er1-$(New-Guid)"
$probes='csv','axis','width','scope','archive','real','paths' | ForEach-Object { ".runtime/e1_93avmto_$($_).py" }
Get-FileHash -LiteralPath $probes -Algorithm SHA256
& $python -m pytest -q -s --tb=short --show-capture=no -p no:cacheprovider --basetemp $prefix @probes > "$prefix.log" 2>&1
$code=$LASTEXITCODE
Get-Content "$prefix.log" -Tail 20
Write-Output "pytest=$code"
cargo build --offline --manifest-path src-tauri/Cargo.toml
& $python .runtime/pe-desk/desktop.py
& $python .runtime/e1_93avmto_desk/desktop.py
```

另按 [进度表的 P1-E 开发交接](README.md#L983) 复跑原 627 项、类型与契约检查，补测新增逻辑。基线桌面新目录名传给 `.runtime/pe-desk/verify.py`。扩展脚本只负责对照有效样品和冲突目标，必须另行核实 B 被拒绝的具体原因、数据库无异常新草稿和正式文件不变。`.runtime/e1_93avmto_audit.py` 只读复核本次既有运行，包含对原缺陷数据的断言，不可用旧输出冒充修复后复验。

交接时在进度表追加修改范围、正式及原始测试结果、复跑命令、桌面新目录、文件摘要及纳秒修改时间、SQLite、核查历史、剩余风险。标记 ER1–ER4 为“待复验”，由统筹对话第二轮独立验收后再决定是否进入下一阶段。
