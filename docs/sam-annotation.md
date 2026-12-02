# SAM 物体标注

默认模型为 **SAM 2.1 Hiera Tiny**，使用官方静态图像 Predictor。
SAM 确定物体轮廓，类别由用户指定。轮廓预测质量不是材料识别置信度。

## 安装与运行

先按仓库 README 准备现有 Python、Node 和 Rust 环境，再运行：

```powershell
# 通用 CPU 运行包，不要求 CUDA。首次安装需要网络。
& .\scripts\install_sam.ps1

# 可选：匹配驱动的 NVIDIA 设备可使用 CUDA 12.1 运行包。
& .\scripts\install_sam.ps1 -Device cu121
```

源码固定到官方提交 `2b90b9f5ceec907a1c18123530e92e794ad901a4`。
安装关闭可选 CUDA 扩展；点选图像预测不依赖该扩展。权重来自官方发布地址，
SHA256 为 `7402e0d864fa82708a20fbd15bc84245c2f26dff0eb43a4b5b93452deb34be69`。
大权重保存在 `models/sam2.1_hiera_tiny.pt`，不进入 Git。

安装完成后重启开发后端。现有 release EXE 使用冻结后端，需重新构建才能获得新功能。
`backend.spec` 会在安装了 SAM 运行库时收集其配置和本地权重。
建议通用安装包使用 CPU PyTorch；CUDA 包显著增大分发体积。
安装完成后，分割不需要联网，也不会上传光谱或伪彩图。

配置项：

| 环境变量 | 含义 |
| --- | --- |
| `SPECTRUMAGENT_SAM_DEVICE` | `auto`（默认）、`cpu` 或 `cuda` |
| `SPECTRUMAGENT_SAM_CHECKPOINT` | 本地 Tiny 权重绝对路径 |
| `SPECTRUMAGENT_SAM_SHA256` | 自定义兼容权重的 SHA256；默认验证官方权重 |

不安装运行库也能使用超像素和手工工具；SAM 页签会说明缺失原因，不自动下载。

## 画布操作

1. 进入标注工作台的“SAM 智能选物”，等待当前伪彩图编码完成。
2. 普通左键点击物体，生成备选轮廓；右栏默认选择推荐结果。
3. 点击标签或按类别快捷键即可确认；已选好标签时也可按 Enter。
4. Shift+左键补充前景点，右键添加排除点；也可切换框选。
5. 普通左键重新开始下一个物体。整图完成后保存当前标注。

候选预览不修改标注草稿。已确认区域使用像素 RLE 存储，可撤销和手工修正。
单点不一定得到期望的物体层级，可选择其他备选或补点。
候选栏显示覆盖全图的比例；多个不连通区域、覆盖超过半张图或预测分数低于 0.80 时提供核对提示。
0.80 仅是界面提示阈值，不是实测准确率或候选过滤条件；所有有效备选仍可选择。
不连通区域按八邻域统计，保留原始孔洞和碎片，不自动填孔或删除区域。
当前支持最多 64 个点和最多 1600 万像素的输入。

## 数据与并发约定

- 无 SLIC 时，像素草稿仍能显示、统计、保存和重开；SLIC 参数允许为空。
- 超像素光谱诊断在没有 SLIC 时明确为“不适用”，不表示检查通过。
- SAM 输入复用画布的实际 RGB 波段、拉伸和黑白点/Gamma LUT；坐标由行列转换为 XY。
- `view_ref` 绑定数据内容及显示配置。切换伪彩后重新编码，当前画布不叠加旧视图候选。
- 一个 Predictor 串行访问，仅缓存当前视图特征；RGB 缓存最多两张且最多 96 MiB。
- 候选 mask 独立存放在工作区数据库，不参与已确认标注、导出或训练统计。
- 同次预测的多个备选属于一组，接受其中一个会消费该组；新的预测替换同图待确认候选。
- 重复点击相同位置也签发新候选引用，旧引用失效；即使 mask 相同，也不会让旧的对话确认误消费新选区。
- 候选可跨进程恢复；修改草稿后，旧 revision 候选不能直接接受。
- 接受操作的候选引用写入 region 来源信息，响应丢失后重试不会重复追加区域。
- 已确认几何保存在草稿中；重算 SLIC 或更换模型不会重新计算、覆盖这些几何。
- 原有撤销栈仍不跨进程恢复。

## AI 对话

“进入人工标注”卡片提供 SAM 和超像素入口。对话工具 `annotations.open`
默认选择 SAM，不提交 SLIC 准备任务。

画布将当前图片、候选、伪彩视图和标注方式作为引用提供给对话。
用户说“把这个标为 PP”时，AI 使用 `annotations.apply_candidate`，明确提供
候选引用、当前 revision 和用户指定的 `class_code`。引用须通过项目、图片和会话归属检查。
需要重新推理时使用 `annotations.propose(method="sam")`；明确要求光谱扩散时使用
`method="diffusion"`。完整 mask 和光谱不放进对话模型上下文。

## 验证真实数据

脚本只读原始 ENVI，所有工作区和图像输出到单独目录：

```powershell
& .\.venv\Scripts\python.exe -B scripts/validate_sam.py `
  --hdr 'E:\高光谱数据集\plastic\pe\20260804205214_64.hdr' `
  --output .temp/sam-validation --preview-only

# 查看 pseudocolor.png，再指定原图的行、列坐标。
& .\.venv\Scripts\python.exe -B scripts/validate_sam.py `
  --hdr 'E:\高光谱数据集\plastic\pe\20260804205214_64.hdr' `
  --point 145 320 --output .temp/sam-validation
```

输出包含伪彩图、各候选 mask、叠加图和两次预测的实测时间。
这些结果用于检查实际体验；没有人工真值时不报告分割 IoU 准确率。

本次在项目机器上使用 CPU 运行包，对 `plastic` 目录中 PE、PP、PET 各一张
`231×640×200` 原图进行了单点实测。冷启动加载与编码约 4.3–4.8 秒，
复用特征后的请求约 0.35–0.39 秒。目视检查推荐轮廓覆盖了所点击的塑料片；
PE 样本的孔洞得到保留。PE 的真实 mask 还通过了无 SLIC 的 HTTP 确认、保存、
导出和重新构建应用后的读回一致性检查。这不是整个数据集的准确率评估，也不是 GPU 性能数据。

自动测试见 `tests/test_sam_annotation.py` 和 `tests/sam-annotation.test.mjs`。
预测器替身测试几何、持久化和事务契约；真实模型由上述脚本独立验证。

参考：[官方 SAM 2](https://github.com/facebookresearch/sam2)、
[官方安装说明](https://github.com/facebookresearch/sam2/blob/main/INSTALL.md)。
