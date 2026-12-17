# 大批量读取和交互性能验证

本次对照使用同一台 Windows 主机、相同依赖和固定随机种子。基线包含本轮开始前工作区已有的标注与对话修改。测试数据全部为合成数据，不涉及用户项目。计时取三次中位数，单文件重复登记取五次。操作系统缓存未清空，期间另有回归测试在运行。

## 测量结果

| 场景 | 优化前 | 优化后 |
| --- | ---: | ---: |
| 首屏 JavaScript，含 HTML 声明的预加载依赖，未压缩 | 956,389 字节 | 353,571 字节 |
| 已登记 300 张 ENVI 时打开一张，后端调用合计 | 413.52 ms | 13.05 ms |
| 同项目重复登记一张并生成 JSON | 33.99 ms | 17.29 ms |
| 上述单次登记响应 | 395,593 字节 | 76 字节 |
| 3,000 个同名数据集生成唯一显示名 | 723.64 ms | 5.67 ms |
| 512 × 512 × 128 的 uint16 均值谱 | 298.19 ms | 119.23 ms |
| 上述均值谱的跟踪分配峰值 | 576.03 MiB | 18.00 MiB |
| 20,000 行 × 98 列 CSV 探查 | 779.60 ms | 686.66 ms |
| 上述 CSV 的跟踪分配峰值 | 196.84 MiB | 29.81 MiB |

均值谱的 float64 字节摘要及 CSV 完整探查结果的 JSON 摘要在前后两版分别一致。额外测试覆盖接口允许的 100 万像素，1,000 × 1,000 × 200 共 2 亿个 uint16 数值。均值谱中位数 728.12 ms，跟踪分配峰值 17.17 MiB，结果与逐行整数总和计算的参考值在相对误差 1e-12 内一致。

跟踪分配峰值采用独立的 `tracemalloc` 测次。进程的实际工作集还包括内存映射、系统文件缓存、原生库和界面。打开耗时只统计目录核验和读取记录，未计入会话切换、IPC、预览和绘制。前端分屏加载会在首次进入对应页面时读取本地模块。CSS 与基线逐字节一致。安装包大小、冷启动提速和任意硬件条件下的帧率均未由上述数字测得。

## 运行方式与兼容性

- 同时更新桌面外壳、前端和 Python 引擎。原有完整导入和详情接口仍可用，桌面新增 `POST /api/v1/datasets/import/receipt` 和 `GET /api/v1/datasets/{identifier}/open`。沿用项目权限、事务、源文件和元数据校验。
- 打开已登记图片时只核验当前源。其他文件在外部被移动或删除后，可在数据页使用“重新扫描源文件”更新全项目状态。选中失联图片时会停止打开并刷新目录。
- 数据页批量导入逐项保留成功或失败信息，结束时统一刷新。目录内任一头文件错误仍会拒绝该目录整批登记。项目切换会停止过期的分页请求。已发出的当前页请求会自然结束。
- 等步长读取采用内存映射切片。返回给外部的数组仍是独立数据，乱序和重复索引保持原有顺序。均值谱按像素顺序分块，保留部分 NaN 传播和全 NaN 波段的区分。未改变算法默认参数、采样、标注提交或撤销规则。
- CSV 探查保留原始字节快照，逐行统计，超出不同值预算时缩小列范围并重读同一快照。极高基数的单列、大文件原始字节和用户指定的预览仍会占用内存，多次扫描也可能增加耗时。
- 标注悬停和待提交斜纹只为有关块的包围区域创建画布，命中仍依据全分辨率 ID 图。相距很远的多个块可能覆盖大部分画布。
- 引擎启动时不再提前加载 SciPy。首次训练或评估需要加载相应模块。训练准备保留已校验的标注压缩字节和类别索引，逐张解压生成训练掩码。批量准备的内存仍与压缩数据总量有关。

## 复测

在项目根目录执行。基准命令要求新的输出目录，保留输入文件和 `results.json`。可通过 `--source` 指向另一份与当前依赖兼容的 `src-python` 目录进行对照。

```powershell
$env:PYTHONPATH = "$(Get-Location);$(Get-Location)\src-python"
$env:PYTHONUTF8 = '1'
.\.venv\Scripts\python.exe scripts/benchmark_bulk.py .runtime/bulk-check --stress
.\.venv\Scripts\python.exe -X utf8 -m pytest -o pythonpath=src-python tests/test_large_dataset_reads.py tests/test_catalog_reads.py tests/test_csv_probe.py -q
.\.venv\Scripts\python.exe scripts/update_api_schema.py --check
$env:SPECTRUMAGENT_TEST_PYTHON = (Resolve-Path .venv/Scripts/python.exe).Path
node --test --test-concurrency=1 tests/*.test.mjs scripts/verify_dataset_ui.mjs
npm run build
cargo test --manifest-path src-tauri/Cargo.toml --locked --offline
```

本地独立构建已通过 WebView2 启动、前端加载、引擎就绪与正常退出检查。冻结后端通过资源一致性、GeoTIFF、子进程、项目与多会话、导入回执、单图打开、均值谱、PCA/SLIC、PLS、推理、实验与 CSV 工作流检查。桌面验证使用隔离目录，没有对现有项目执行写操作，也没有进行 NSIS 安装或卸载测试。

## 交付与回归结果

在 `artifacts/SpectrumAgent-0.4.2-perf-1216` 中启动 `spectrum-agent.exe`。移动时请保留相邻的 `resources` 目录。保留了完整模型和运行库，后端资源共 834,425,765 字节。此次轻量化主要减少首屏加载、重复传输和计算时的临时内存。最后一次桌面启动记录从进程启动计时到窗口显示就绪为 3.426 秒，退出清理成功。未进行长时间连续人工操作测试。

- 前端 214 项、Rust 134 项、新增 Python 大数据回归 44 项全部通过。前端生产构建和 OpenAPI 快照检查通过。
- 原 Python 全量测试在开发期间启动，收集 2,044 项。首次运行有 1,944 项通过、88 项失败、9 项准备错误和 3 项跳过。使用短临时目录、UTF-8 和显式子进程模块路径，修正测试夹具并按功能组复测后，原 97 个异常中 96 个通过。三项跳过用例依赖外部冻结样本或本地鸡蛋参考数据。
- 剩余的 `test_saved_prediction_accepts_only_verified_pre_cap_classifiers` 在优化前工作区的源码副本和交付版本的源码上都失败。该测试模拟旧分类器归档，现有模型加载器拒绝了未登记的实现摘要组合。本次保持模型加载校验规则不变。

在 Windows 上重跑整套 Python 用例时可使用以下命令。临时目录由系统生成，避免复用已有数据目录。运行前先设置上节的三个环境变量。

```powershell
$testRoot = Join-Path (Get-Location) ('.tmp-' + [guid]::NewGuid().ToString('N').Substring(0, 6))
.\.venv\Scripts\python.exe -m pytest tests -q --tb=short --basetemp=$testRoot
```
