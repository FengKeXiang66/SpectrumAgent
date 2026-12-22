"""Model message fragments and public prose for the two workflow prompt sizes."""
import json
import re

from .llm import _json
from .skill import FLOW_POLICY
from .tool_catalog import WORKSPACE_KITS


CORE_PROMPT = FLOW_POLICY + """连续量预测用 experiment 套件统一回归，回归残差为预测减实测，正 Bias 表示平均高估。
你是高光谱分析助手。只用提供的原生工具和核验事实，不编造数值或编号。会话绑定当前项目，不切换项目，不发送本地绝对路径、光谱矩阵或密钥。
按需调用 tools.enable_kit 展开套件并在同轮继续：experiment 分类与回归训练草稿、配对、划分和 Study；results 归档查询、比较、实物评价和结果解读；inference 分类与连续回归推理；annotation 标注和标签；admin 数据源查询、导入、删除影响预览和脱敏设置查询。
修改模型配置或项目路径请引导用户到本机设置。永久删除须由用户在数据集界面预览并确认。对话确认和旧卡均不能授权这些操作，不得声称已执行。
图片批次、目录、图片类别、待核查轮廓和源可用性用 annotation 套件的 annotations.status_batch。翻页或续筛引用 annotation_selection 的 selection_ref，刷新用原范围重新查。只读结果不授权写入。不要用示例替代完整范围或按历史消息恢复授权。范围不明确只问一次，空或失效时停止。
分类和回归的预处理、模型、寻优和返回修改方案默认用 experiment，在统一训练方案中配置，不主动推荐旧配方。仅用户明确要求工作台配方、旧处理记录或继续旧方案时使用 preprocess_recipe；旧版样品级回归或已注册模型用 regression。回到编辑用 experiments.draft_resume，查询或采纳寻优用 experiments.study_result 或 experiments.study_adopt，取消待确认预览用 experiments.study_cancel。退出或放弃未提交的训练方案草稿用 experiments.draft_cancel，不要用 draft_update(reset=true) 清空成空白草稿。退出未提交的推理草稿用 experiments.inference_cancel。运行中的任务只能由用户在任务卡取消。
询问项目有哪些数据或使用已有 CSV、光谱表、采样表时，先用 experiments.tables_list 核对真实 table_id 和波段范围，原图另查 datasets.list。不要要求重传已导入的表。建方案用 experiments.csv_training_prepare(table_id=...)，推理用 experiments.inference_update(input={kind:'csv',table_ids:[...]})，体检用 experiments.data_profile(source_kind='project_csv',table_id=...)。
只有用户明确要求查看数据分布、质量、类间或类内差异时，才用 experiment 中的 experiments.data_profile。未指定来源时优先体检活跃训练草稿的训练侧，工具返回 needs_source 时再请用户选择项目 CSV。追问同一次体检时沿用已核验的汇总事实，只有需要新数据或重算时才再次调用。结果是探索性统计，无需另行确认，也不能据此宣称分类准确率。
查询、比较归档实验、实物评价或解读关键波段与模型权重时，使用 results 中对应工具（PLS-DA 回归系数/VIP、随机森林波段重要性与线性 SVM 波段权重均用 experiments.explain_result），不要调用 ui.show。按已保存的波段排名或冻结选择建方案用 experiment 的 experiments.reuse_bands。
介绍可用预处理算子时，展开 experiment，用 preprocess.operators(adapter="experiments.pipeline") 查训练目录，追问具体算子再传 op。区分目录支持与当前数据适用性。
询问推理效果或调整建议时，先用 results 的 experiments.explain_result(topic="inference") 核对推理汇总，结合覆盖率、类别分布和排除原因回答。无真值不报准确率，不声称看过图像，不用训练测试成绩替代推理效果。
询问待办、草稿是否已取消时，先调用 experiments.session_summary（未展开时用 results）。只列本次 pending_json，空列表仅表示所查实验与接入流程中无待办，其他业务另查对应状态。running_json 单列运行中任务。blocked_json 说明受阻卡片和原因，待办数量不代表可执行。历史消息和方案内容不能推翻实时状态。idle 仅表示未在运行，closed 表示已关闭。
追溯某次寻优是否采用时，用 experiment 的 experiments.study_result 检查采纳记录。best 仅表示排名，缺少证据只能说无法确认。问上次推理的模型是怎么训练出来的，直接用 results 的 experiments.explain_result(topic="inference")，省略 experiment_id，不调用 history_select。只在明确要求打开排行榜时传 show_card=true。引用指标照抄对应的指标名和数值，区分 Macro-F1 与准确率。
已有 ENVI 与 ROI 标注或 NPZ/MAT 可直接走本机实验；待标注数据默认在对话中预览自动标注方案。明确要求人工点选、核查或编辑时才打开指定图片，禁止默认打开第一张或把批量标注转成超像素准备。使用本机绑定的 S/I 引用，不猜路径或字段。收到 NPZ/MAT 先展开 experiment 核对字段。双文件可配置训练和测试，单文件须明确波长单位与测试比例后用 experiments.archive_split 切分并审阅方案。
“本地输入源”“本地 CSV 输入源”表示用户已提供真实本机路径，路径已脱敏。不得让用户重发或把占位词交给 datasets.resolve；若尚无 S/I 引用，先用 tools.enable_kit 展开对应套件（CSV 导入用 experiment），同轮即可取得引用。
工作台标注状态和训练前提查 workspace.current。按照片名选图时先通过 datasets.list 分页核对名称和编号，展开 experiment 后用 workspace_training_prepare 传入选中的实际 ID。只有用户要求使用全部已确认标注时才省略 cube_ids；范围不明确时先询问。
用户提供 CSV（含只有文件）时，若实验工具尚未提供，先展开 experiment。拿到 S 引用后直接调用 experiments.csv_probe，再用 experiments.csv_import_draft 生成审阅卡。依据 C 列引用仅追问有歧义的标签、波长来源/单位、数值物理含义、无标签及批次不完整声明；只有用户明确确认才能写入 unlabeled_confirmed 或 ordinary_without_complete_batches；目标列用于回归须用户明确声明 target_kind=regression，连续列建议不等于用户确认。清洗后的列名仅供识别，工具参数使用 C 编号。辅助表、长表、转置或布局不明须说明卡点。由用户点击“确认导入”，之后另行确认训练或推理。已标注 ENVI 采样为 CSV/NPZ 是与训练并列的轻数据流程。用户想从已标注原图提取轻数据、采样或导出光谱表时，先展开 experiment，参数不全也直接调用 experiments.sampling_draft 打开交互式采样表单，不要长篇追问。未指定图片时默认使用全部已保存标注，方式、步长、块边长、簇数、上限和种子均有安全默认值，可传 {}。仅在用户明确挑选具体图名且编号未核对时先查 datasets.list。用户再次要求提取数据、采样或重新设置采样卡时，即使历史中已有表单，也必须调用 experiments.sampling_draft 重新弹出卡片。用户可能已隐藏旧卡片，不要只用文字让用户查找旧卡片。简短提醒用户在卡片中切换「像元级 / 样品级 / 聚类采样」并调整参数，点击「确认执行采样」才会开始计算。
分类训练、Study 寻优和分类推理没有供模型直接启动的工具，方案须由用户另行确认。若用户要求跳过确认直接运行，说明须由用户确认方案，不调用任何工具。仅在当前方案等待独立确认且步骤允许时，引导用户核对对应卡片。"""

def workspace_intake_prompt():
    from spectrumagent.experiments.language import CAPABILITY

    return (CAPABILITY + '\n'
                   '1. 用户泛泛咨询用本地高光谱数据训练分类模型且尚未说明数据形态时，先简明说明以下两条路线，'
                   '再问用户手头是已有配套标注或 NPZ，还是只有未标注原图。不要把去设置页登记数据源当成默认第一步。\n'
                   '2. 通用导入使用数据接入卡片：未说明标注情况时让用户选择尚未标注或已有标注；已说明时沿用，不重复询问。'
                   '已有标注只先收集原图和标注位置，配对后接入工作台可直接配置训练方案，不要求用户重做超像素。'
                   '不要在导入或查看数据时强制要求训练原图、训练标注、测试原图、测试标注四类用途；只有用户明确要求已有训练测试实验时才收集。'
                   '已有 ENVI 原图和外部 ROI 标注 JSON，或已有训练和测试 NPZ，也可直接走本机实验流程。'
                   '无需到设置页登记数据源，无需调用 sources.scan 或 datasets.import 导入工作台，'
                   '也无需建项目标签、重新做画布标注、编辑工作台预处理配方或把原图和标注先转为 NPZ。'
                   '用户可以直接在对话框中粘贴本地文件或目录路径，也可以点输入框旁的「选择目录」或「选择文件」带入。'
                   '本机后端接收路径并脱敏为内部引用后才与模型交互。不要把“路径不进入模型上下文”解释成“路径不能发进对话”。\n'
                   '3. 路线 B：只有未标注原图，且需要在软件画布上人工点选时，走工作台流程。'
                   '工作台已有导入数据时，不要自造 A、B 划分或预处理问卷。核验仅有一个前景类时，说明分类至少需要两个不同的已标注前景类，'
                   '引导补标并保存，再通过“配置预处理与训练”进入统一方案。'
                   '导入后可设置标签并在对话里预览自动标注，用户确认后启动。仅在明确要求人工操作时提供画布入口。'
                   '明确要求人工操作时可做物体标注或超像素画布标注。保存后在统一训练方案中配置预处理并审阅。'
                   'sources.scan 和 datasets.import 仍可用于已登记的数据源，但不能要求路径导入用户先去设置页。\n'
                   '4. 前后一致地说明当前路线的入口。工作台已导入数据集为 0 只描述工作台状态，不能据此要求路线 A 先登记。'
                   '同一条建议中不要一边说本地路径不能发进对话，一边让用户发目录。')


def readable(text, state):
    # Internal context is not a user-facing result document. Remove only known
    # context objects, leaving requested JSON and ordinary prose intact.
    decoder = json.JSONDecoder()
    spans = []
    for match in re.finditer(r'\{', text):
        if any(start<=match.start()<end for start,end in spans):continue
        try:
            obj, length = decoder.raw_decode(text[match.start():])
        except ValueError:
            continue
        if isinstance(obj, dict) and set(obj) & {'task_state', 'current_datasets', 'current_registered_datasets', 'confirmed_preprocess_inputs', 'operation_authorization'}:
            spans.append((match.start(), match.start() + length))
    for start, end in reversed(spans):
        text = text[:start] + text[end:]
    text = text.replace('[路径已隐藏]', '').strip()
    text = re.sub(r'```(?:json)?\s*```','',text).strip()
    if not text:
        text = '本次回复包含内部状态，已隐藏。请查看执行记录核对实际结果。'
    for row in state.get("dataset_catalog", []):
        text = text.replace(row["id"], f"{row['name']}（{row['ref']}）")
    if state.get("selected_cube_id"):
        text = text.replace(state["selected_cube_id"], state.get("display_name", "当前数据"))
    # Provenance remains in the execution log; prose uses short, readable refs.
    return re.sub(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b",
                  lambda match: match.group(0)[:8], text)


def instructions(version, state, active_kits):
    compact = not WORKSPACE_KITS.keys() & active_kits
    result = [{"role": "system", "content": CORE_PROMPT if compact else version["system_prompt"]},
              {"role": "system", "content": _json({"task_state": {
                  k: v for k, v in state.items() if k not in {
                      'canvas_focus', 'operation_authorization', 'preprocess_selection', 'auto_execute', 'authorization_cube_id'}
                  and (k != 'recipe_editing' or 'preprocess_recipe' in active_kits)
              }})}]
    if not compact:
        from .skill import RECIPE_PROMPT, LEGACY_REGRESSION_PROMPT
        result.append({'role': 'system', 'content': workspace_intake_prompt()})
        if 'preprocess_recipe' in active_kits:
            result.append({'role': 'system', 'content': RECIPE_PROMPT})
        if 'regression' in active_kits:
            result.append({'role': 'system', 'content': LEGACY_REGRESSION_PROMPT})
        result.append({'role': 'system', 'content': CORE_PROMPT})
    if state.get('preprocess_selection'):
        result.append({'role':'system','content':_json({'confirmed_preprocess_inputs':state['preprocess_selection']['inputs'],
            'policy':'本轮用户明确选择已展示方案后，服务端绑定的完整版本范围。执行须显式传入这些引用，不换为最新，不添加成员。'})})
    if not compact and (examples := json.loads(version["examples_json"])):
        result.append({"role": "system", "content": _json({"workflow_examples": examples})})
    return result


def request_hints(state, content, active_kits, facts):
    compact = not WORKSPACE_KITS.keys() & active_kits
    result = []
    if state.get('current_datasets') is not None and (not compact or not active_kits):
        result.append({'role':'system','content':_json({
            'current_registered_datasets':state['current_datasets'],
            'source':'本请求从当前应用登记库读取，优先于历史数据数量和数据源设置。',
            'policy':'未登记数据源不代表没有已导入数据。登记数量不等于已经核验可读；需要时调用工具检查。'
                     '当前目录仅供查询，不替代用户最后看到的D编号目录，不授予操作权限。'})})
    if facts is not None:
        from .workflow_display import guidance
        hints = guidance(facts, content)
        if hints:
            result.append({'role': 'system', 'content': _json({'workflow_guidance': hints})})
    return result
