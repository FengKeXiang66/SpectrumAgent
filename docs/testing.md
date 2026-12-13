# 本地回归固定命令

批量光谱提取规模回归：`tests/test_extraction_scale.py` 覆盖19张来源合并、单张超过100万像元、4097波段、超过25万特征值的CSV读回及预处理、50001行、有效NPZ解压后超过32MiB、超过16MiB的文件、精确中位数磁盘暂存及异常清理、伪造NPY尺寸拒绝、完整105000像元区域支持以及超过一万条训练观测的真实模型。没有自动减少影像、像元、波段或训练样本。

本轮所选9个后端模块442项通过，另补大区域和大训练集2项通过；前端95项、Rust库109项和生产构建通过。Rust新增用例覆盖大配置／大响应，以及超过原32MiB下载门槛后身份核验、完整写出和不覆盖已有文件。源码及构建验证不代表EXE已重新打包；当前CSV与证据仍整体加载，实际容量受本机资源影响。

在仓库根目录、已激活项目 Python 虚拟环境的正常 Windows 用户终端执行：

```powershell
python -m pytest -q
node --test --test-concurrency=1 tests/*.test.mjs
npm run build
cargo test --manifest-path src-tauri/Cargo.toml --lib
python scripts/audit_project_resources.py --check
```

`pytest.ini` 默认指定仓库内的 `.tmp-pytest`，是专用测试临时目录，匹配仓库忽略规则；pytest 会管理并清空它，不可改成已有数据目录。固定短路径减少默认用户临时目录叠加测试名、模型和推理 UUID 以及原子写入临时文件名后触及 Windows 传统长路径限制的情况；深层仓库仍应通过 `--basetemp` 指定更短的专用目录。并发启动多次 pytest 时，各进程必须显式指定不同的 `--basetemp`，避免相互清理。不能将这一类文件写入失败解释为模型数值回归。

后端测试还包含仅针对临时测试密钥的 DPAPI 往返，需要正常 Windows 用户上下文。项目数据、实际模型服务密钥和真实训练任务不参与测试。

源码测试与前端构建通过不等于已经重打包安装版；桌面交付仍需验证打包后的后端、前端及真实窗口行为。

## 项目、对话与数据的界面引导

项目管理回归：`python -m pytest -q tests/test_project_lifecycle.py tests/test_first_project.py tests/test_project_scopes.py tests/test_session_management.py --basetemp=.tmp-project-lifecycle`，`node --test --test-concurrency=1 tests/first-project.test.mjs tests/project-management.test.mjs tests/project-guidance.test.mjs tests/project-scopes.test.mjs`。Rust 转发用例为 `project_operations_have_fixed_routes_and_session_identity`。覆盖永久删除后登记行与产物目录释放、同一文件可在其他项目重新导入、旧编号拒绝、全部删除后的空项目状态、删除后名称复用、并发删除与创建、预览过期、各类后台任务阻塞及删除后新会话归属。待核对任务的显式放弃由 `tests/test_task_protocol.py` 的 `test_abandon_retires_an_unrecoverable_task_and_unblocks_the_session` 与 `test_abandon_rejects_tasks_that_are_not_waiting_for_reconciliation` 覆盖；旧版独立 CSV 建模、预测和预处理接口已停用，Rust 侧由 `retired_csv_services_and_direct_spectral_models_are_unavailable` 验证。生产应用仅挂载 CSV 导入、光谱提取和统一实验。旧服务的回归用例使用隔离夹具 `frozen_csv_env`，生产入口关闭与老会话续用见 `tests/test_project_results.py`。

本轮实测：项目生命周期与作用域/会话专项 27 项通过，前端全量 39 项通过，Rust 95 项通过，生产构建通过。受限进程中的完整后端回归为 **284 通过、1 跳过、1 失败**；失败为 `test_router_key_is_encrypted_restored_and_cleared_independently`，Windows `CryptProtectData` 返回 `WinError 2`，单独在同一受限上下文复跑仍失败。相同源码在正常 Windows 用户上下文下，单项通过，整个 `tests/test_router_settings.py` **8 项全部通过**。因此将该项定性为测试进程的 DPAPI 上下文限制，不是项目删除的回归；未跳过它、未改加密实现或保存明文。完整后端命令不应记作单次全绿。1 项原有跳过需配置显式本地发布数据路径。

DPAPI 对照复核应在正常 Windows 用户终端运行：`python -m pytest -q tests/test_router_settings.py --basetemp=.tmp-project-settings-user`。该模块仅使用临时测试密钥和临时工作区，不操作实际模型服务密钥。

推送前保留并合并远程 `613f7b2`（标注训练与实验草稿修复）。合并后追加验证路由、实验草稿、推理、Study、工作台标注训练、共享评价定义、回归新数据推理和项目作用域/Study 生命周期，共 **97 项通过**；命令：`python -m pytest -q -x tests/test_agent_router.py tests/test_experiment_conversation.py tests/test_experiment_inference.py tests/test_experiment_study.py tests/test_workspace_training.py tests/test_evaluation_definition.py tests/test_regression_new_inference.py tests/test_project_scopes.py tests/test_study_project_lifecycle.py --basetemp=.tmp-github-merge --tb=short`。上述全量后端数字对应合并前检查，不应冒称合并后重新执行过完整全量。

`tests/project-guidance.test.mjs` 覆盖项目与对话层级、项目目录就绪/未就绪时的计数、新对话复用数据、历史导入卡归属和引导入口只填写消息。计数不使用单张画布数据，也不使用旧会话的历史数量覆盖当前目录。

真实窗口验收：

1. 左侧始终能看到当前项目，其下是本项目对话；切换项目后，对话列表、项目数据和标题同步更新。
2. 同项目新建对话后，数据数量保留，显示开始引导；打开原对话继续原步骤。
3. 点击开始引导的目录导入，选择目录后只填写输入框；发送后导入卡标明所属项目。已有输入文本应保留；选择期间若切换对话或项目，旧选择结果应丢弃。
4. 查看紧凑输入条和窄窗口：范围摘要可读；展开项目帮助或新建项目表单时，左侧内容可滚动，仍能访问对话列表。

本次环境禁用了浏览器访问，因此没有执行真实窗口截图验收；静态渲染与生产构建不代替上述窗口检查。

## 2026-11-28：Windows 重命名拒绝访问的定性

本次不能把两个不同位置的失败混为一谈：

| 检查项 | 实测结果 | 判断 |
|---|---|---|
| `test_incompatible_or_changed_inputs_cannot_predict[new_member]`：刚生成的 `unlabelled.npz` 移入子目录 | 独立进程重复 5 次，5/5 通过，未加 GC 或重试 | 未复现该 NPZ rename 失败 |
| `test_chat_entry_and_step_plan_do_not_leak_future_actions_or_defaults`：保存区域标注时把 `current.<uuid>.tmp` 原子发布为 `current` | 原实现独立重复 5 次，5/5 失败；每次仅部分样品的发布发生 WinError 5，导致可用标注不足 | 上轮实际失败点，不能忽略 |
| 失败现场 | 源目录存在、目标不存在；Python 打开的文件中没有该快照下的 NPZ/JSON；目录和全部文件的 Win32 DELETE 访问探测成功；成功启动的 Restart Manager 查询返回无占用者 | 没有发现持续占用这些文件的产品句柄；也不是目标目录已存在 |
| 一次 GC + 100 ms 重试 | 用例通过 | 仅此不足以判断是 GC 还是等待起效 |
| **不做 GC，只等待 100 ms 重试一次** | 独立重复 5 次，5/5 通过 | 支持短时 Windows 重命名访问冲突，而非必须靠 GC 释放的持久句柄 |
| 产品层修复后，不加载诊断包装器 | 原失败用例独立重复 5 次，5/5 通过 | 已交付有界恢复，不标 flaky、不跳过此用例 |

定性：本次实际问题是 **Windows 的短时目录重命名访问拒绝**。不能仅因整条用例稳定失败，就认定产品有句柄泄漏；也没有证据把占用者指定为杀毒软件或索引服务。Restart Manager 的空结果只表示查询时未发现文件占用者，不证明此前没有瞬时占用。查询只注册快照内文件；[微软文档](https://learn.microsoft.com/en-us/windows/win32/api/restartmanager/nf-restartmanager-rmgetlist)说明注册目录本身可能导致 ERROR_ACCESS_DENIED，不能把该诊断错误当成占用证据。

指定 NPZ 用例中的 rename 发生在 `dialogue.capture`、输入检查和预测读取该新文件之前；`train()` 处理的是另外的 train/test NPZ，不能据此认定新生成的 `unlabelled.npz` 已被产品加载后泄漏。

处理：`storage.guard.replace` 仅对 Windows 错误 5/32/33 等待 100 ms，再尝试一次原子的 `os.replace`；每次都重新校验并审计源/目标路径。不做 GC、不改权限、不用复制后删除替代原子发布。第二次仍失败、其他错误及非 Windows 错误原样抛出。`test_windows_replace.py` 覆盖恢复、持续失败、非目标错误及等待后权限变化。

另外发现 `tests/test_experiments.py` 的一个对照测试直接持有三个未显式关闭的 NPZ 归档，已改成 `with np.load` 后复制数组。它是独立的测试资源管理问题，不是上述快照目录错误的证据；`train()` 调用的 `config_for()` 只使用 `np.savez`，没有打开 NPZ 归档。

`test_file_handle_lifecycle.py` 专门保留所有加载过的 `NpzFile` 的强引用，验证正常训练/推理及校验异常后均已关闭，且无需 GC/重试即可移动训练、测试和预测输入；另验证 ENVI 推理结束后 HDR/IMG 可移动。当前覆盖路径未发现产品 NPZ 或 ENVI memmap 持久句柄泄漏。

复核命令（PowerShell；每次使用新的短临时目录）：

```powershell
$renameRunTag = [guid]::NewGuid().ToString('N').Substring(0,8)
foreach ($renameIteration in 1..5) {
    python -m pytest 'tests/test_experiment_inference.py::test_incompatible_or_changed_inputs_cannot_predict[new_member]' -q "--basetemp=.tmp-npz-$renameRunTag-$renameIteration"
    if ($LASTEXITCODE -ne 0) { throw "NPZ rename failed: $renameIteration" }
}
foreach ($renameIteration in 1..5) {
    python -m pytest tests/test_project_scopes.py::test_chat_entry_and_step_plan_do_not_leak_future_actions_or_defaults -q "--basetemp=.tmp-dir-$renameRunTag-$renameIteration"
    if ($LASTEXITCODE -ne 0) { throw "Annotation publish failed: $renameIteration" }
}
python -m pytest -q tests/test_windows_replace.py tests/test_file_handle_lifecycle.py --basetemp=.tmp-handle-suite
```

失败时先记录原始 WinError、源/目标存在性、文件占用者和是否需要 GC，再决定修复；不能先将测试标记 flaky 或把失败排除出通过率。

## 2026-12-01：SAM 后续修复与复核

之前“Python 相关回归通过”仅能描述当时选择的模块，不能代表完整回归通过。本轮先在短路径复现 `test_chat_labels.py` 的两处失败，再同步测试与行为：推荐 SAM 的文案、保存时不要求也不恢复 SLIC，并断言保存后的超像素光谱检查为“不适用”。创建标签后的后端引导也统一为 SAM 优先，仍保留显式超像素入口。

`pytest.ini` 已默认使用 `.tmp-pytest`；Vite 同时忽略 `.tmp-*` 测试产物，避免测试生成 HTML 导致开发窗口重载。此配置减少测试路径长度，不表示产品已支持任意深度的 Windows 路径。

SAM 候选新增八邻域连通区域数、最大区域占比和全图覆盖率。前端对多个不连通区域、超过半图或预测分数低于 0.80 提示核对，仍保留全部有效备选和原始孔洞；该分数不是实际分割准确率。旧数据库候选缺少诊断字段时读回补算。直接读取/拒绝候选增加 cube 所属项目检查，新增跨项目无副作用用例。统计依赖 SciPy 延迟加载，启动及健康检查仍不加载算法库。

真实 PE 数据在独立输出目录复跑，三个候选分别为 3383、1107、113130 像素；按八邻域统计为 1、6、374 个区域。邻域定义不同会影响区域数量，不能与四邻域统计直接比较。推荐结果的像素与此前一致，孔洞保留。验证脚本读取当前草稿 revision，已在保存后的 revision 1 工作区复跑成功，并在 `result.json` 输出候选诊断。测试目录与原始 ENVI 数据分开。

专项命令：`python -m pytest -q tests/test_engine_startup.py tests/test_sam_annotation.py tests/test_chat_labels.py --basetemp=.tmp-sam-verified --tb=short`，**29 通过**。前端完整命令 `node --test --test-concurrency=1 tests/*.test.mjs`，**42 通过**；`npm run build` 通过（保留现有体积与混合导入提示）；Rust 离线库测试 **96 通过**；依赖检查无冲突，资源清单检查通过。

受限进程的首轮完整后端回归为 **300 通过、1 跳过、2 失败**。启动用例发现本轮新增的顶层 SciPy 导入，已改为延迟加载且专项复跑通过；另一项是密钥测试中的 Windows DPAPI `CryptProtectData` 返回 `WinError 2`，同一受限上下文单独复跑仍为 **7 通过、1 失败**。只对临时虚构密钥执行正常 Windows 用户上下文对照，`tests/test_router_settings.py` **8 项全部通过**。未修改加密实现或将该项跳过。

修复后再次完整执行 `python -u -m pytest -q --basetemp=.tmp-pf --tb=short`，最终为 **302 通过、1 跳过、1 失败**（597.12 秒）。唯一失败仍是上述受限上下文的 DPAPI 用例；原有跳过项需要显式配置本地冻结安装版数据路径。完整回归包括 SAM 全部 9 项、对话标签全部 19 项和启动检查。不能将正常用户上下文的 8 项与本轮数字相加，或将该完整命令称为全绿。

原始日志保存在仓库 `.temp/sam-python-final.log`、`.temp/sam-node-verified.log`、`.temp/sam-rust-regression.log` 和 `.temp/sam-build.log`（均不进入 Git）。GPU 性能、冻结后端与 EXE 安装包尚未在本轮验证。
## T02 / PR 2 验收记录

预处理样本表 CSV/NPZ/MAT 的实施、逐项验证、已知基线失败及环境限制见 [T02 验收记录](acceptance/t02-20261208.md) 和同目录机器可读结果。T02 从 be2c769 的独立检出开发；原工作区 T01 差异不作为受测源码。

## T03 算子目录验收记录

统一身份、按 adapter 和输入条件判断的五项能力、现有路径接线及兼容性证据见 [算子目录](operator-catalog.md)、[T03 验收记录](acceptance/t03-20261208.md) 和配套机器可读结果。独立检出的最终后端批次为 700 通过、4 失败、1 跳过；失败仍是三项既有 CSV 路由与受限环境 DPAPI。正常用户上下文 DPAPI 模块另行 4 项通过，不计入批次通过数。T02 的 45 项和 T03 的 68 项均通过；未修改原工作区 T01 差异。

## T04 动作受理与证据验收记录

可信卡片、原子受理、真实业务任务/执行确认、证据投影及中断核对见 [动作协议实施说明](operator-actions.md)、[T04 验收记录](acceptance/t04-20261208.md) 和配套机器结果。完整后端批次为 763 通过、5 失败、1 跳过；最终动作专项 65 项通过。除三项 CSV 和受限 DPAPI 外，首次并发导出出现原因未确认的间歇失败，完整模块重跑 44 项通过，仍保留记录。实际独立进程验收与同进程故障注入分别记录；尚未接入的表格/训练动作明确关闭，未决执行不自动重算。


## T04-R1 并发导出路径误报

受控复现确认父目录并发创建令 Windows 路径解析错误从 3 变成 2，目标扩展前缀与根目录表示不同，旧包含关系校验因此误报。T03 和 T04 起点都实际复现；修复保持链接解析和跨项目校验，详见 [R1 验收记录](acceptance/t04-r1-20261208.md)。最终源码完整后端批次 780 通过、4 失败、1 跳过；针对性 208 项通过，不累加。原 T04 的 5 项失败记录保持原样，剩余三项 CSV 与受限 DPAPI 另行登记。


## T05 后续接线

T05 最终源码完整后端 840 通过、4 既有失败、1 既有跳过；前端 69、真实 Chrome 控件 6 组（脚本传输）、Rust 104/11/1、类型和构建通过。命令、源码及核验边界见 [T05 验收](acceptance/t05-20261208.md)。

## N00 基线整合（任务 2026-12-08，验收 2026-12-09）

整合提交 `94ee756f12c83c7bc96124e76f60daf67dff248a` 将 T05 收尾与本地 `origin/master` 固定 SHA `fbdf63723dc9fed0a328f532f249b5973d0dd5a3` 合并。最终独立检出完整后端 57 模块为 **858 通过、1 受限 DPAPI 失败、1 缺冻结数据跳过**，无收集错误；历史三项 CSV 路由失败已在完整批次与专项中通过。正常用户 DPAPI 模块另记 4 通过，不并入完整批次。Node 70、Rust 104/11/1、Chrome 控件 6 组、类型和构建、584 条 SQL 资源审计、目录投影及依赖检查通过。原 T 系列记录保持历史事实；本轮源码身份、命令、环境、先期验证器错误、日志及保全证据见 [N00 验收](acceptance/n00-20261208.md) 与 [机器结果](acceptance/n00-20261208-results.json)。未实施 T01 或 N01。

## N01 v3 数据契约及共享样例（2026-12-09）

实现提交 `07cf923738a6f5122b9c9b9e425f5cec7d2b57b0` 新增隔离的 v3 模型、明确版本分派和 SA-CSV-3 纯 codec，保留 v2 原结构/Schema/身份与全部现有业务源码。最终所选 8 个后端模块 **501 通过**（N01 专项 189＋既有兼容 312），Node 契约 **8 通过**，无失败/跳过；资源审计 584 条 SQL、目录投影与依赖检查通过。Windows 新检出副本 CSV 字节/SHA 一致，专项另记 189 通过，不累加。未重跑完整后端、Rust、类型构建、UI、DPAPI 或冻结发行版，不将 N00 858/1/1 记为本轮结果。见 [契约](contracts/data-model-v3.md)、[共享夹具](../tests/fixtures/csv-v3/README.md)、[N01 验收](acceptance/n01-20261209.md) 与 [机器结果](acceptance/n01-20261209-results.json)。未开始 N02/N03/N04。


## N02 统一缺参追问与草稿（2026-12-09）

实现 `264e2553e354e68c343f54cd591a20f0af2f4a9e`；所选 24 个后端模块 **801 通过、1 缺冻结数据跳过**，专项 87，Node 契约8通过，资源审计597条 SQL、目录投影和依赖检查通过。不是完整后端；未重跑 DPAPI/Rust/类型构建/外部模型。见 [共用机制](contracts/clarification-drafts.md)、[验收](acceptance/n02-20261209.md) 与 [机器结果](acceptance/n02-20261209-results.json)。


## N07a 共用任务与证据（2026-12-09）

实现 `d3461854ad24eb21d078b91a323dc7a678726a43`；所选 23 后端模块 **823 通过、0 失败、0 跳过**，专项45，Node契约8，资源审计618条 SQL、目录投影和依赖检查通过。不是完整后端；未重跑 Rust/类型构建/DPAPI/外部模型/发行版。见 [协议](contracts/task-evidence.md)、[验收](acceptance/n07a-20261209.md) 和 [机器结果](acceptance/n07a-20261209-results.json)。


## N04a CSV 权威存储（2026-12-09）

实现 `f0aa0459a154370efaae9548f1dea054ccb7df31`，另有仅测试路径断言的本地修订；CSV＋完整v3与证据为权威产物，NPZ为绑定版本/内容的可弃缓存。实际原生导入/另存复用N02/N07a，旧NPZ只读，未适配数值入口明确关闭。所选27模块批次961通过；补齐约束后4模块130通过；最后API修复后CSV存储54＋表格13共67通过；测试路径修订另1通过。不同源码阶段分别记录，不累加，不刷新完整后端基线。Node72、Rust105/11/1、类型/生产构建、658条SQL审计、OpenAPI、目录投影及依赖检查通过。未验收真实UI、外部模型、DPAPI或发行版。见 [存储契约](contracts/csv-primary-store.md)、[验收](acceptance/n04a-20261209.md) 与 [机器结果](acceptance/n04a-20261209-results.json)。停止在N04a。

## N03＋N07b 六种原谱提取（2026-12-09）

实现 `a139130300b7e982e65a0d194a05d1e859ae756e`。最终专项27通过；此前所选批次529通过/1外部标注非有限保存失败，修复后82项批次81通过/1新增测试载荷键错误；该断言及锁前尺寸边界修正后最终专项全过。受影响 v2 导出44、SAM标注9、点击1、内存2在保存修复后通过，此后保存源码未变。各源码批次分别记录、不累加、不刷新完整基线。671条SQL审计、目录投影、隔离OpenAPI比对通过。未重跑完整后端、Rust、Node、类型/生产构建、依赖、真实UI/外部模型/DPAPI/发行版。见 [提取接口](contracts/spectral-extraction.md)、[验收](acceptance/n03-n07b-20261209.md)、[机器结果](acceptance/n03-n07b-20261209-results.json)。停止于本单，未进入N06a、预处理或建模。


## CSV 预处理与模型联合寻优（2026-12-10）

新增严格配置版本3及独立寻优适配器，保留手动v1/v2。预处理步骤配置候选链，建模步骤仅在冻结训练行内进行分组交叉验证，选定后一次留出评价。确认与结果位于对话流，右侧只提供当前步骤模板。详见 [建模协议](contracts/csv-modeling.md)。

所选8个后端模块共186个唯一用例最终通过（分批重跑，不重复计数）；其中寻优专项9项，覆盖分类/回归的PLS、SVM和随机森林、训练/测试隔离、冻结处理链重放、候选失败、不重算、提议接受与过期授权、HTTP版本分派和报告作用域。首次扩大批次发现子进程缺少模块路径及两处需随新增适配器/异常语义更新的测试断言；修正运行环境和断言后，失败用例分别16项和12项全部通过，专项最终9项再次通过。有效子进程环境须包含项目根目录，Windows示例 `PYTHONPATH=E:\SpectrumAgent;E:\SpectrumAgent\src-python;E:\SpectrumAgent\tests`；使用新的短临时目录覆盖pytest基目录。

前端101项、Rust的CSV路由与下载5项、类型与生产构建、703条SQL资源清单及差异空白检查通过；OpenAPI在隔离目录重新生成。仅合成数据验证，没有操作实际项目训练数据，没有验收真实桌面点击或重新打包安装程序。不是完整后端或完整Rust回归。

## CSV 寻优桌面交付补充复核（2026-12-10）

发行构建支持本机 Visual Studio 与 Cargo 缓存，修复未安装专用工具目录时的定位，以及存在多个 Node 时误把多个路径当作一个程序的问题。构建记录保存 Git 修订、未提交状态和实际源文件摘要；不以 HEAD 单独代表本次工作树。

首次冻结验收发现两个问题：测试运行目录过深触发既有 Win32 分割缓存路径保护，验证器改用仓库内独立短路径；实际 CSV 训练保存指纹时读取不到 PYZ 内的 `.py` 文件，打包规格现明确收集算法源码资源。当前冻结产物补入相同的255份源码，逐一与冻结前源文件清单核对，未更改已编译算法。原失败日志保留，修复后的 `frozen-final/checks.json` 全部通过，覆盖独立启动、GeoTIFF、子进程、资源、会话、PLS与图像报告、PCA/SLIC、ENVI推理、原有寻优、分组划分，以及新CSV分类/回归联合寻优和报告下载、重复确认与结果恢复。

构建与验证记录位于 `artifacts/releases/0.4.1-20261210-011238-557`。Tauri直接下载工具曾被网络权限阻止，获准后的打包器下载仍超时；改用系统HTTPS下载官方NSIS及插件，并核对打包器内置摘要，WebView2离线运行时的微软签名为有效。所有训练使用隔离的合成数据，未安装覆盖用户程序、未进行真实桌面点击验收。

最终生成 `SpectrumAgent_0.4.1_x64-setup.exe`（620050314字节，约591.33MiB），SHA256为 `eca2455f586093b8197c11da9e6c71bb4cdd053da2debaef407be41d63b07bd3`。独立bundle命令未同步展开的Release目录；该目录按已冻结清单补齐后，4338份资源及NSIS实际文件指令逐一通过核对，`bundle-verification/bundled-smoke/checks.json`再次全部通过。包含离线WebView2，安装包未签名；机器结果见 `release-result.json`。原仓库资源目录已恢复。
