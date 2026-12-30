"""Regenerate the review index of SQL resources; not a SQL rewriting layer."""
import argparse
import ast
from collections import Counter
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
TABLES = set('''agent_object_alias agent_message_object agent_inference_binding dataset_registry label label_schema label_alias sample_label
preprocess_recipe preprocess_recipe_version project_recipe preprocess_run
training_run classification_model classification_evaluation classification_export
training_job experiment_dialogue study_task experiment_inference_task model_registry inference_run sample_target
agent_session agent_session_scope dataset_intake agent_regression_plan study_draft annotation_sam_view annotation_sam_candidate
annotation_auto_job annotation_preparation annotation_handoff
project project_trash project_resource agent_step_plan inference_draft inference_foreground_probe inference_restart_request spectral_table spectral_table_run data_profile_run
business_operation business_submission recipe_draft recipe_execution_confirmation agent_session_archive
operator_action_card operator_action operator_action_member operator_action_event
configuration_draft configuration_draft_active business_operation_intent business_operation_event
sampling_review chat_csv_review csv_publication csv_intake_source csv_user_operation csv_intake_review csv_intake_request'''.split())


def enforcement(path, function, sql):
    if '/prediction/' in path:
        return '项目内模型只读能力经原训练任务/登记/全部摘要/冻结状态/实现和依赖核验；新任务按发起对话/N02/N07a绑定；输入锁、独立授权、取消及原凭据恢复，不重训/重算', 'test_saved_prediction/test_prediction_images：三版六模型独立数值、跨对话/跨域、补参接受、重复/取消、原任务、真实文件和空间统计'
    if '/csv_modeling/' in path:
        return '可信会话/N02/N07a；实际 CSV/父链与冻结行划分；v1/v2固定分派；处理链仅训练侧fit、测试transform；状态与模型共同登记及凭据核验，恢复不重拟合/重训', 'N05a/N04b2a 后续人工：旧产物/空链、四步顺序与训练隔离、状态/轴/下载、泄漏拒绝和原任务恢复；本轮未运行功能测试'
    if '/extraction/' in path:
        return '可信原生提取/N02修订/N07a原任务；固定保存标注与实际源部件；Windows写排除贯穿读取/发布；最终RegionMap及N04a统一发布，不自动重提取', 'test_spectral_extraction：六方法独立预期/实际源、缺参确认、输入变化/跨域、独立进程写竞争、计算后与发布后原任务核对'
    if '/csv_store/' in path:
        return '可信原生用户操作/N02/N07a；项目及会话绑定；CSV+v3实际字节/声明/父项核验；原发布凭据、固定任务身份；缓存可弃，历史NPZ只读', 'test_csv_primary_store：共享11夹具/实际父项/缓存、独立进程并发及13退出窗口、原任务恢复、下载/隔离/只读'
    if '/tasks/' in path:
        return '可信调用作用域及授权；草稿修订/有效参数/实际输入证据；复用 business_operation 原子受理和认领；追加证据、未知不重算、指定项目 UUID 投影', 'test_task_protocol：独立进程并发/退出、持久计数/故障、丢失回执/投影恢复、生命周期'
    if '/clarification/' in path:
        return '可信项目/会话/草稿身份；固定输入与内容摘要；活动草稿和修订 CAS；指定数据库持久化；不授权不派任务', 'test_clarification_drafts：跨域/并发/迟到/失效/保存失败/重启'
    if path.endswith('/operator_prompts.py'):
        return '可信项目/会话与显式已保存输入；实际内容/schema/发布范围重验；模板 JSON 闭合解析；AI 单轮零工具；指定项目 conversations UUID 路径', 'test_operator_prompts：编辑失效/语义差异/内容变化/跨域/重启/真实 HTTP 零执行；Chrome 真实控件与脚本传输'
    if '/actions/' in path or path.endswith('/api/operator_actions.py'):
        return '可信项目/会话、固定卡片与输入内容；原子幂等受理；成员沿父 submission；证据限服务端 UUID 及指定项目根', 'test_operator_actions：三个真实动作、独立进程认领/崩溃恢复、过期/伪造/跨域、任务与文件证据'
    if path.endswith('/spectral_tables.py'):
        return '可信原生操作经 N02/N07a；CSV 权威读取；历史 NPZ 只读；旧数值入口明确拒绝；表及历史结果按 project_id', 'test_spectral_tables/test_csv_primary_store：实际发布、身份保持、下载、跨项目、只读及未适配拒绝'
    if any(part in path for part in ('/migrations.py', 'session_migrations.py')) or function in {'migrate', 'initialize', 'install_guards', 'recover_interrupted', '_recover_interrupted', '_existing_sources', 'cleanup'}:
        return '启动/结构维护；不作为会话发现入口', '迁移备份与重启用例'
    if path.endswith('projects.py'):
        return '可信项目上下文；显式项目管理/只读迁移预览', 'HTTP 绑定、迁移预览、历史迁移'
    if '/storage/recycle.py' in path:
        return '预览/执行先验 cube；依赖闭包再次校验项目', 'UUID 拒绝；完整删除回归'
    if path.endswith('/experiments/data_profile.py'):
        return '项目内读取权威输入；体检产物同时按会话、项目和 UUID 核验；摘要与 PNG 校验登记摘要', 'test_data_profile：只读输入、范围隔离、数据隐私'
    if '/experiments/' in path:
        return '会话绑定；归档/Study 由 project_resource 校验；草稿重验父资源', '归档与后台任务；逐步计划；分类/推理回归'
    if '/modeling/' in path or path.endswith('/tools/modeling.py') or path.endswith('/regression_plan.py'):
        return 'cube/schema/run/model/evaluation 父链校验；列表按当前项目筛选', '跨项目模型/run 拒绝；训练回归'
    if '/preprocess/' in path:
        return 'cube/annotation/run 父链校验；配方 builtin 或 project_recipe', '跨项目配方拒绝；模板只读；重启不改归属'
    if '/annotation/' in path:
        return 'Registry.get 或 LabelStore.require_project/require_label；缓存重验', '跨项目标注/标签；并发复用；颜色隔离'
    if '/agent/' in path:
        return 'ScopedToolRegistry + 服务域校验；列表/编号用项目内目录', 'D 编号、UUID 绕过、旧引用与确认'
    return 'HTTP 项目身份与业务父资源校验；不依赖前端隐藏', 'HTTP UUID、字段校验与全量回归'


def scan():
    result = []
    for path in sorted((ROOT/'src-python/spectrumagent').rglob('*.py')):
        tree = ast.parse(path.read_text('utf-8-sig'))
        functions = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            sql = ' '.join(node.value.split())
            if not re.search(r'\b(SELECT|INSERT|UPDATE|DELETE|CREATE|ALTER)\b', sql, re.I):
                continue
            tables = sorted(t for t in TABLES if re.search(r'\b'+t+r'\b', sql))
            if not tables:
                continue
            function = min((f for f in functions if f.lineno <= node.lineno <= f.end_lineno),
                           key=lambda f:f.end_lineno-f.lineno, default=None)
            name = function.name if function else '<module>'
            relative = path.relative_to(ROOT).as_posix()
            policy, test = enforcement(relative, name, sql)
            kind = '结构/维护' if re.search(r'\b(CREATE|ALTER|DROP)\b',sql,re.I) or '维护' in policy else '列表' if name in {'list','catalog','dataset_catalog','display_names','state','view','projects','known_sources'} and sql.upper().startswith('SELECT') else '编号读取/校验' if sql.upper().startswith('SELECT') else '写入'
            result.append((relative, node.lineno, name, tables, kind, policy, test, sql[:130]))
    return sorted(result)


def document():
    rows = scan()
    counts = Counter(t for row in rows for t in row[3])
    content = '''# 项目作用域资源清单

生成：`python scripts/audit_project_resources.py --write`。检查：`python scripts/audit_project_resources.py --check`。

这是逐条 SQL 审查索引，不把字符串次数当成独立权限入口数。每行给出文件、函数、访问类型、处理边界和验收组。编号读取不一定重复添加 WHERE：已经校验的 cube/run/model 可以向其子表传递边界。

## 动态查询和文件资源（静态 SQL 扫描的补充）

| 入口 | 处理方式 | 验收 |
|---|---|---|
| ProjectMiddleware | 会话路径从 agent_session 取身份；原生页面从持久化选择取身份；结构化请求及路径引用校验 | HTTP 原生/会话绑定不同、跨项目 UUID |
| ScopedToolRegistry.invoke/_check | 先绑定会话项目，后校验引用，最后处理授权和调用；模型不能指定其他项目 | cube、recipe、model 绕过用例 |
| DatasetRegistry / CurrentWorkspace / dataset_catalog / authorization.capture | 项目内列表、计数与 D 编号；Registry.get 拦截直取及缓存 | 项目内目录、D1、全量范围 |
| ExperimentService.get/folder / ExperimentArchive.folders | 新归档持久化 project_resource；无索引旧归档只归默认项目；原始产物不改写 | NPZ 归档隔离、跨会话、产物直取 |
| Study.prepare / folder / submit | 草稿、归属及确认同事务提交；旧草稿/归档按可信会话补索引；默认项目也拒绝无归属编号；确认与结果读取均校验 | test_study_project_lifecycle：非默认项目、恢复、冲突、回滚；Study 评价回归 |
| InferenceDialogue / inference_flow | 已执行及已关闭草稿只读；新请求经会话绑定暂存，修订号及令牌防旧按钮重放；明确新建才重置草稿 | test_inference_draft_lifecycle：新建、微调、历史文件不变；前端只读卡片 |
| csv_preprocessing / csv_modeling / prediction | 旧版独立服务已停用，生产应用不注册接口或恢复任务。保留历史数据及隔离测试，项目 CSV 训练与推理走统一实验流程 | test_project_results / test_csv_unified_workflow：旧入口关闭、原数据保留、统一训练与推理 |
| RecipeStore / recipe drafts | builtin 公共模板只读；自建配方按 project_recipe；重启不收编取消关联的配方 | 配方 UUID、重启、模板只读 |
| operator_catalog / operator_conditions / preprocessing-editor | 目录查询只读，不读取谱矩阵/文件/SQL、不签发授权；输入事实仅作适用性说明；HTTP 认证及项目中间件先处理，执行仍由原业务边界校验 | test_operator_catalog：认证、伪造项目拒绝、无执行/写入、Agent/方案/身份共源；既有跨项目回归 |
| OperatorActions / actions.image / actions.evidence / operator-actions API | 卡片绑定项目会话、内容寻址输入、完整参数/修订/分支；DB 受理及业务父任务同事务，写证据后才认领；查询只核对原任务；文件证据按 SQLite 串行投影；对话只保留动作引用 | test_operator_actions：三动作真实业务、跨进程去重/认领及退出恢复、失败成员与旧成功不重复、指定位置、生命周期 |
| OperatorPrompts / operator-prompts API / PromptMachine | 共用目录与 T04 实际条件；服务端固定源/显式标注内容；封闭全文 JSON 解析及差异、核验引用；项目 conversations/session/operator-prompts/UUID.json 原子保存，解析后路径归属；发送复验并只给 AI 空工具清单，对话仅附 prompt/verification 引用，不签卡片、不认领任务 | test_operator_prompts：同名差异、发布/条件、输入/会话/项目变化、重启、发送一致、模型工具拒绝；真实 Chrome 控件配脚本传输，不代表外部模型服务 |
| Modeling / Evaluations / TrainingJobs | run 的 cube 数组及模型父链归属；缓存任务回执、导出、取消均校验 | 模型 UUID、任务与部署回归 |
| RecycleStore | 入口验证 cube，展开删除依赖后再次检查项目 | 删除影响清单与隔离测试 |
| exports.service / exports.run_table / exports.common / exports API | 标注经 Registry.get 校验 cube，run 经 projects.require 校验；处理表组合核验 run/report/源及显式标注内容，发布前重验；实例清单绑定当前项目，下载限定 UUID、登记文件名、解析后路径与字节摘要 | test_export_v2、test_preprocessed_table_export：跨项目、内容/代次/输出根变化、文件完整性、并发实例及旧文件只读 |
| ReferenceBook | SRC/C/DEL 内部引用记录签发项目；不能跨项目重放 | 源引用重放拒绝 |
| SAM 视图与候选 | 通过 cube 父资源验证项目；直接候选读取/拒绝也调用 Registry.get；对话另校验 owner_session、revision 和 view_ref | test_sam_annotation：跨项目读取/拒绝无副作用；候选跨重启及对话确认 |
| 线程与 SSE | 每次生成器推进绑定会话项目；提交线程捕获上下文；队列按任务会话重绑 | 切项目后后台归档仍归原项目 |
| 启动恢复 | 仅内部 maintenance 上下文跨项目恢复；不向模型/HTTP 暴露开关 | 重启中断恢复与历史读取 |

具体验收函数见 `tests/test_project_scopes.py`；历史功能由全量 Python、Node、Rust 测试覆盖。静态扫描不能替代新增入口的人工边界审查；增加资源类型应同时更新 projects.owned、此表及绕过测试。

## 表统计

| 表 | 涉及文件 | SQL 字符串数 |
|---|---:|---:|
'''
    for table, count in sorted(counts.items()):
        files = {r[0] for r in rows if table in r[3]}
        content += f'| `{table}` | {len(files)} | {count} |\n'
    content += '\n## 逐条访问位置\n\n| 文件:行 / 函数 | 表 | 类型 | 处理方式 | 验收组 | SQL 摘要 |\n|---|---|---|---|---|---|\n'
    for path, line, name, tables, kind, policy, test, sql in rows:
        content += f'| `{path}:{line}` · `{name}` | {", ".join(tables)} | {kind} | {policy} | {test} | `{sql.replace("|"," ")}` |\n'
    return content


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--write', action='store_true')
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    path = ROOT/'docs/project-scope-inventory.md'
    expected = document()
    if args.write:
        path.write_text(expected, encoding='utf-8')
    elif not path.is_file() or path.read_text('utf-8') != expected:
        raise SystemExit('资源清单已过期；请重新生成并审查。')
    print(f'资源清单：{len(scan())} 条 SQL；已'+('生成' if args.write else '核对'))
