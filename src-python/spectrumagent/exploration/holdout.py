"""One local prediction pass after the model loop has returned. Never send results to chat."""
import ast
from hashlib import sha256
import json
import shutil

import numpy as np

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from spectrumagent.experiments import csv_usage, managed, workspace_evidence
from spectrumagent.experiments.inputs import enforce_split, load_input, split_preflight
from spectrumagent.experiments.report import metrics
from spectrumagent.experiments.inputs import sha256 as file_digest
from . import report, snapshot


PROMPT = """
已启用结束后的本机单次盲测。你只能使用开发集，不能读取留出数据或依据盲测结果选择方案。
在 finish 前冻结报告中排名前 1–3 的方案到独立脚本 work/evaluate.py，定义
def evaluate_candidates(X_train, y_train, X_test, wavelengths_nm):
返回按推荐顺序排列的字典列表，每项仅含 name（中文方案名）与 y_pred（与 X_test 等长的一维数值数组）。
分类返回开发集整数类别编号，回归返回有限预测值。仅使用传入数组及已安装库，所有拟合只用训练侧，
不得读写文件、依赖其他脚本、引入全局数据或使用测试侧调参。请先用 run_python 通过 runpy.run_path
载入该脚本，按开发集固定 fold_id 留出一折做冒烟验证，确认输出正确后才调用 finish。"""

# No labels or validation metrics enter the disposable prediction process.
DRIVER = """
import json, runpy
import numpy as np
with np.load('dev.npz', allow_pickle=False) as dev, np.load('test.npz', allow_pickle=False) as held:
    x = held['X']
    evaluate = runpy.run_path('work/evaluate.py')['evaluate_candidates']
    plans = evaluate(dev['X'], dev['y'], x, dev['wavelengths_nm'])
if type(plans) is not list or not 1 <= len(plans) <= 3:
    raise ValueError()
rows = []
for plan in plans:
    values = np.asarray(plan['y_pred'])
    if values.shape != (len(x),) or values.dtype.kind not in 'iuf':
        raise ValueError()
    rows.append(dict(name=plan['name'], y_pred=values.tolist()))
with open('predictions.json', 'w', encoding='utf-8') as f:
    json.dump(rows, f, allow_nan=False, ensure_ascii=False)
"""


def eligible(record):
    doc = record['document']
    return bool(record['active'] and doc.get('test') and doc.get('test_usage') != 'none'
                and record['run_status'] != 'running')


def read_script(work):
    try:
        code = report.read_file(work, work / 'work' / 'evaluate.py', limit=512 * 1024)
        module = ast.parse(code.decode('utf-8-sig'))
        if any(isinstance(node, ast.FunctionDef) and node.name == 'evaluate_candidates'
               for node in module.body):
            return code
    except (OSError, report.InvalidReport, SyntaxError, ValueError, RecursionError):
        pass
    return None


def freeze(work, check):
    code = read_script(work)
    if code:
        try:
            return code, file_digest(work / 'dev.npz', check)
        except OSError:
            return None


def load_test(dialogue, record, state, axis, check):
    current = snapshot.draft_record(dialogue, state['session_id'])
    if not eligible(current) or any(current[k] != record[k] for k in ('revision', 'document', 'sources')):
        raise ValueError('stale')
    config = dialogue._config(record, training_only=False)
    paths = dialogue.service.paths
    if (not config.test or config.test_usage == 'none' or config.task_type != state['profile']['task_type']
            or not np.array_equal(config.wavelengths_nm, axis)
            or snapshot.label_map(config.classes) != state['local_label_map']):
        raise ValueError('mismatch')
    check()
    identifier = state['run_id']
    if config.train.kind == 'managed_v1':
        samples = managed.evaluate_exploration(paths, config, record, identifier)
    else:
        hashes, checks = split_preflight(config, check=check, local=paths)
        enforce_split(config.test_usage, checks)
        if config.workspace_evidence:
            workspace_evidence.validate_config(config, hashes=hashes)
            workspace_evidence.record_access(dialogue.database, config.workspace_evidence,
                                             identifier, config.test_usage)
        csv = record['document'].get('csv_selection')
        if csv:
            with connect_database(dialogue.database) as db:
                db.execute('BEGIN IMMEDIATE')
                csv_usage.check_experiment(db, dialogue, record)
                manifest, _ = csv_usage.manifest(record, paths)
                scope = csv_usage.test_scope(dialogue.data_profiles.csv_store, record['document'],
                                             manifest.get('test_table_id'))
                csv_usage.register(db, projects.current(db), 'evaluation:' + identifier, scope, False)
        samples = load_input(config.test, axis, config.classes, lambda **_: check(),
                             local=paths, **config.mask_options)
        if any(hashes.get(path) != row['sha256'] for path, row in samples.sources.items()):
            raise ValueError('changed')
        if csv:
            with connect_database(dialogue.database) as db:
                csv_usage.register(db, projects.current(db), 'evaluation:' + identifier, scope, True)
    codes = snapshot.class_codes(config.classes)
    y = np.array([codes[str(v)] for v in samples.y]) if codes else np.asarray(samples.y, dtype=float)
    X = np.asarray(samples.X, dtype=np.float32)
    if not len(y) or X.shape != (len(y), len(axis)) or not np.isfinite(X).all() or not np.isfinite(y).all():
        raise ValueError('invalid')
    return X, y, config.test_usage


def score(data, truth, labels):
    rows = json.loads(data)
    if type(rows) is not list or not 1 <= len(rows) <= 3:
        raise ValueError()
    classes = {int(k): v for k, v in labels.items()}
    scores = []
    for row in rows:
        name, values = row['name'], row['y_pred']
        if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 120
                or not isinstance(values, list) or len(values) != len(truth)
                or any(type(v) not in (int, float) for v in values)):
            raise ValueError()
        pred = np.array(values, dtype=float)
        if not np.isfinite(pred).all() or (classes and not np.isin(pred, list(classes)).all()):
            raise ValueError()
        result = metrics(truth, pred, classes, ['balanced_accuracy'])
        fields = ('accuracy', 'macro_f1', 'balanced_accuracy', 'confusion') if classes else ('rmse', 'r2', 'mae')
        summary = {k: result[k] for k in fields}
        if classes:
            summary['recall'] = [c['recall'] for c in result['per_class']]
        scores.append(dict(name=name.strip(), **summary))
    json.dumps(scores, allow_nan=False)
    return scores


def evaluate(dialogue, frozen, state, dev, bundle, control):
    if not bundle:
        return dict(status='failed', reason='缺少有效的独立预测脚本，未读取留出集。')
    code, dev_digest = bundle
    reason = '无法建立独立的本机盲测环境。'
    try:
        from . import windows
        with windows.evaluation(control) as (root, isolated):
            (root / 'work' / 'evaluate.py').write_bytes(code)
            reason = '开发集快照缺失或已变更，未读取留出集。'
            if dev.resolve(strict=True) != dev:
                raise ValueError()
            shutil.copyfile(dev, root / 'dev.npz')
            if file_digest(root / 'dev.npz', control.check) != dev_digest:
                raise ValueError()
            with np.load(root / 'dev.npz', allow_pickle=False) as archive:
                axis = archive['wavelengths_nm']
            reason = '草稿、数据版本或留出集审计未通过，已停止盲测。'
            X, truth, usage = load_test(dialogue, frozen, state, axis, control.check)
            control.check()
            reason = '留出集已读取，无法准备盲测输入。'
            np.savez(root / 'test.npz', X=X)
            del X
            reason = '留出集已读取，预测脚本执行失败或返回格式错误。'
            exit_code, _, _ = windows.execute(root, DRIVER, control, 300, isolated=isolated)
            control.check()
            if exit_code:
                raise ValueError()
            reason = '留出集已读取，预测数量、类别或数值校验未通过。'
            data = report.read_file(root, root / 'predictions.json', limit=8192 + 96 * len(truth))
            scores = score(data, truth, state['local_label_map'])
            return dict(status='succeeded', n=len(truth), test_usage=usage, candidates=scores,
                        script_sha256=sha256(code).hexdigest(), dev_sha256=dev_digest)
    except TimeoutError:
        reason = '本机盲测超时，已终止执行。'
    except DataError as exc:
        reason += ' ' + exc.code
    except Exception:
        # No sandbox output, exception text or individual predictions enter state or the gateway.
        pass
    return dict(status='failed', reason=reason)
