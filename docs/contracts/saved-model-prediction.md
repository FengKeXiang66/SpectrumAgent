# 已保存模型预测协议 1（0.4.2）

顶层流程仍是导入、保存标注、光谱提取、CSV、预处理、建模、结果。预测是结果中的子流程。项目模型可跨对话只读复用；草稿、授权、任务、取消与结果属于发起预测的对话。旧实验模型继续使用原实验推理服务，不转成 CSV 模型。

## 可信读取及计算顺序

`prediction.adapter.Models` 只接收本项目 `spectral_table_run` 已登记的模型 UUID。通过原训练调用身份核验成功任务、不可变发布凭据、6/7/8 个实际文件、原输入父链、依赖版本、实现源摘要及冻结状态；不接收 joblib 路径，不改写原模型文件。只读核验不申请 SQLite 写锁，登记仍在写事务内。

`csv-model/1` 使用原估计器和训练编码器。`/2` 从权威 `preprocessing.json` 恢复训练状态，不能补 fit。`/3` 另核验 `search.json`，先执行所选无拟合链，再执行冻结训练链；不执行寻优，不调用保存对象中的任意 pipeline 作为替代核验。类别及 score_i 顺序沿用原 classes/label_encoder。PLS 响应、SVM margin、RF 分数保留实际定义；回归直接输出连续值。

入口为 `raw` 时，顺序是原值读取、原空间提取定义、按实际 CSV 父链逐段重放第 5 步及精度边界、所选寻优链一次、冻结训练变换一次、估计器。`model_entry` 表示已经完成第 5 步，服务端校验该入口的轴、数值声明及 transform_fingerprint，不再次应用上游链。没有自动缩放、填补、删行、目标补造、降维容量调整或模型替换。

物理量 unknown 不等于读取方式 unknown：原生提取的 raw_read=true 可证明按原值读取，不除 ENVI scale_factor。没有原生空间定义、原值读取证据、原始物理波长轴或完整父链时，能力返回具体不可用原因。未知轴不以列数相同认定兼容；波长单位先归一化，顺序和特征定义必须一致；普通特征/PCA 分量不能代替波长。

## 原生接口与授权

前缀 `/api/v1/agent/prediction`。POST 路由：models、prepare、current、locate、history、review、accept-answer、commit、cancel-draft、cancel、task、reconcile、abandon、result。模型发现按 project_id；其余任务查询按 project_id/session_id/principal/channel。locate 只按原 client_request_id 查找已保存配置，不准备新配置、不执行。客户端不指定 handler 或工具名。Rust 只转发此固定集合。

prepare 字段：session_id、client_request_id、model_id、source、name；可带 mapping、wavelength_unit、new_prediction_intent。source.kind 为 csv/table/envi，分别携带 path、table_id、paths（可多张）；区域模型另需 regions_path。请求键绑定原意图；明确新建独立预测才换键。绑定包含模型完整声明及原输入文件 SHA256/字节数。原始文件及模型在实际执行期间使用 Windows 写排除，并在边界核验变化。

外部 CSV mapping：feature_columns（有序列名）、axis（现有 Axis 契约）、values（ValueSemantics）、input_level（raw/model_entry）、transform_fingerprint、encoding（utf-8-sig/gb18030）。不需要 y、sample_id、batch_id，不做训练划分；一行观测有效。存在的 row_id/source_id/region_id/sample_id/batch_id/group_id 原样输出，缺失保持空，不将行号命名为物理样品。项目规范 CSV 自动核验 model_entry 元数据。

review_token 绑定草稿修订、调用身份、参数、原模型和输入摘要；draft_token 只接受显示的字段提议。接受参数不授权。commit 单独产生 `native_prediction_user_action` 授权，复用 N07a 原子受理与认领。重复提交返回原任务。输入框有未发送修改时，客户端禁用接受/执行；清空后仍须重新核验。刷新恢复 current 或 history，不自动计算。状态不确定只查询/reconcile 原凭据。

cancel-draft 复用现有取消草稿机制。运行中 cancel 只向原任务追加停止请求；计算块及发布边界检查，执行者确认停止后记录 prediction_stopped，reconcile 将原任务收口失败。发布完成后的停止请求不撤回已完成结果。没有停止证据的中断保持 needs_reconciliation；abandon 必须明确操作，不能自动重新计算。

## 无标签区域文件

`prediction-regions/1` 可直接在界面选择 JSON 文件，格式为：

```json
{"protocol":"prediction-regions/1","images":[{"header_path":"E:\\data\\new.hdr","shape":[3,4],"regions":[{"region_id":"object-1","op":"add","geometry":{"type":"rle","rows":[[0,0,4],[1,0,4],[2,0,4]]}}]}]}
```

每条区域仅有 region_id、op（add/erase/uncertain）和 geometry。polygon 的 points 为 [row,col] 顶点，像元中心判定、边界包含；rle 的 rows 为 [row,start,length]。按区域顺序重放，后者覆盖、擦除/不确定清空；完全被擦除的 add 仍保留在 region_index。文件不接收类别、样品或批次。每张影像用绝对 header_path 和精确 shape 对应，区域身份在影像内唯一。

region_mean、region_median、eroded_mean 以及 region_center 使用最终区域支持及训练中的确切统计/腐蚀/质量参数；区域中心保持原距离与行列平局规则。中位数按全区域精确计算，大区域用临时磁盘列存储。指定像元模型应用于新图每个像元；stride 保持原图网格和原步长。这是新输入上的应用范围，不声称原评价已验证新图性能。现有 CSV 提取协议未提供邻域核；仅有裸外部特征表的模型不能据此构造邻域影像能力。

影像读取分块、RegionMap 和结果图使用临时 memmap，不设置总像元或影像张数业务上限；腐蚀保留最终区域孔洞，图外无效。没有真实标签也可运行，foreground=none。遇非有限特征拒绝整次发布，不静默排除或填补。计算失败保留原任务待核对。

## 结果与证据

新目录为项目根 `predictions/<task_uuid>/`，文件固定为 predictions.csv、result.json、report.html、maps.zip。使用原任务事件 prediction_artifact_plan 绑定每个文件的大小和 SHA256；临时目录只在完整核验后原子发布，已有目录不覆盖，无新增业务表或迁移。原任务的 actions/<task_uuid>/intent.json、receipt.json、events.jsonl 继续作为治理证据。

CSV 保留身份、0 基行列、参与像元数、prediction 及实际 score_i。无标签表身份为空；ENVI 来源为任务内 input-N，原文件摘要另记，不冒充训练来源或物理样品。空间输出 maps.zip 含各影像的 image-N.npz（values、valid）、PNG 预览及适用的区域 JSON。分类图整数值按显式 display_mapping 对应原类别代码、名称和颜色；回归图保存 float64 数值，以热图显示并记录显示抽样范围及单位。区域统计着色最终区域支持，中心/像元方法只着色实际观测位置。

result 协议 `saved-model-prediction/1` 记录任务/模型/新输入身份、完整处理链、参数、有效/排除数量、类型与分数含义。truth_provided=false、metrics=null；报告不生成准确率、F1、RMSE。未分类或空白不表示开放集未知材料。

GET `sessions/<sid>/runs/<run_id>/files/<filename>` 仅允许四个固定文件名，核验原发布凭据及字节摘要后流式下载，发送 SHA256 头。原始文件、旧 CSV 模型和旧实验产物保持原样。

## 验收边界

合成数据用例覆盖三协议六模型直接数值参考、禁止 fit/search、单行无目标输入、上游只执行一次、六种影像观测独立参考、连续回归图、几何顺序、项目/对话边界、文件/轴/数值/环境/状态改变、补参接受及独立授权、重复/取消/重启。Node 用例核验七步路由与对话/侧栏位置；Rust 用例核验固定路由和文件名。发行脚本要求核验打包源资源，并由冻结与随包后端实际执行分类/回归新 CSV 预测、保存和报告读取。按用户最后指示，最终补丁的复测、完整界面链路及安装包验证交人工执行；本轮不据此宣称已完成产品验收。
