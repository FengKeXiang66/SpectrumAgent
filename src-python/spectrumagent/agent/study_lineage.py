"""Trace explicit adoption records. Similar model parameters alone prove nothing."""
import json
import re
from uuid import UUID

from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from .llm import _json


def origin(document, study_id, result):
    selection = document.get('study_selection')
    if not isinstance(selection, dict) or selection.get('study_id') != study_id:
        return None
    choice = selection.get('candidate_id')
    evidence = '结构化采纳记录'
    if choice is None:
        # Legacy adoption appended this exact line. Require the same structured
        # Study ID as well; never echo free-form notes or infer by score.
        ids = set(re.findall(r'^参数来自训练集内寻优 ' + re.escape(study_id) + r'，候选 ([1-9][0-9]{0,9})。$',
                             document.get('notes', ''), re.M))
        if len(ids) != 1:
            return None
        choice = int(ids.pop())
        evidence = '历史寻优编号与采纳备注'
    if type(choice) is not int or choice < 1:
        return None
    row = next((item for item in result['candidates'] if item['id'] == choice and 'error' not in item), None)
    if not row:
        return None
    match = '无法核对'
    if row.get('model_params') and 'preprocessing' in row:
        from pydantic import TypeAdapter
        from spectrumagent.experiments.schema import ClassifierConfig, Step
        try:
            steps, model = TypeAdapter(list[Step]), TypeAdapter(ClassifierConfig)
            same = (steps.validate_python(document['preprocessing']) == steps.validate_python(row['preprocessing'])
                    and model.validate_python(document['model']) == model.validate_python(row['model_params']))
            match = '一致' if same else '有改动'
        except (KeyError, ValueError):
            pass
    return {'study_id': study_id, 'candidate_id': choice, 'evidence': evidence,
            'model_and_preprocessing': match}


def _archived_config(dialogue, model_id):
    path = dialogue.service.artifact(model_id, 'config.json')
    config = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(config, dict):
        raise ValueError('训练归档配置无效')
    return config


def _training_origin(dialogue, owner, model_id, document, study_id, result):
    link = origin(document, study_id, result)
    if not link:
        return None
    from spectrumagent.provenance import Sources, ref
    with connect_database(dialogue.database) as db:
        projects.require(db, 'experiment', model_id)
        book = Sources(db, owner=owner)
        run = ref('experiment', model_id)
        # Selection links precede the (potentially very large) member list.
        page = book.upstream(run, limit=3)
        choices = [use.source for use in page.items if use.role == 'selected_candidate']
        if choices:
            study = book.identity(ref('study', study_id))
            published = book.identity(ref('experiment_model', model_id))
            if (choices != [ref('study_candidate', study_id, link['candidate_id'])]
                    or published.coverage == 'unknown' or study.coverage == 'unknown'):
                raise ValueError('采纳记录与归档来源不一致')
            if study.coverage == 'partial':
                link['evidence'] = '结构化采纳记录，寻优来源不完整'
    return link


def inference_origin(dialogue, owner, model_id, run_id, *, public=None):
    facts = {'model_id': model_id, 'run_id': run_id, 'study_origin': '无法确认'}
    try:
        document = _archived_config(dialogue, model_id)
        if public is not None:
            from . import model_views as views
            public.update(views.project(document, views.origin_config))
        facts['training_method'] = training_method(document)
        selection = document.get('study_selection')
        study_id = selection.get('study_id') if isinstance(selection, dict) else None
        if isinstance(study_id, str) and str(UUID(study_id)) == study_id:
            with connect_database(dialogue.database) as db:
                projects.require(db, 'study', study_id)
            result = dialogue.study.result(owner, study_id)
            link = _training_origin(dialogue, owner, model_id, document, study_id, result)
            if link:
                facts.update(link, study_origin='已找到来源')
    except (DataError, OSError, ValueError, KeyError, TypeError):
        pass  # Missing or inaccessible history cannot invalidate an inference report.
    if public is not None:
        public.update({k:v for k,v in facts.items() if k != 'training_method'})
    return facts


def study_lineage(dialogue, owner, study_id, result):
    with connect_database(dialogue.database) as db:
        projects.require(db, 'session', owner)
        projects.require(db, 'study', study_id)
        choices = {row[0] for row in db.execute("""SELECT json_extract(result_summary,'$.adopted_candidate_id')
            FROM agent_step WHERE session_id=? AND status='ok'
            AND tool IN ('experiments.study_adopt','experiments.draft_presentation')
            AND json_extract(result_summary,'$.adopted_study_id')=?""", (owner, study_id))}
        tasks = db.execute("""SELECT json_extract(snapshot,'$.experiment_id'),revision FROM experiment_task
            WHERE session_id=? AND status='succeeded' ORDER BY rowid DESC LIMIT 21""", (owner,)).fetchall()
        runs = db.execute("""SELECT model_id,run_id FROM experiment_inference_task
            WHERE session_id=? AND status='succeeded' ORDER BY rowid DESC""", (owner,)).fetchall()
        draft = dialogue._read(owner, db)
    links = []
    if draft and draft['run_status'] == 'idle':
        link = origin(draft['document'], study_id, result)
        if link:
            links.append(dict(link, draft_revision=draft['revision'], draft_active=bool(draft['active'])))
    # Keep file reads bounded and outside database transactions. No input,
    # model binary or holdout is needed for this check.
    incomplete = len(tasks) > 20
    for model_id, revision in tasks[:20]:
        try:
            link = _training_origin(dialogue, owner, model_id, _archived_config(dialogue, model_id), study_id, result)
        except (DataError, OSError, ValueError, KeyError, TypeError):
            incomplete = True
            continue
        if link:
            linked = [run for model, run in runs if model == model_id]
            links.append(dict(link, training_revision=revision, experiment_id=model_id,
                              successful_inferences=len(linked), inference_run_ids=linked[:5]))
    choices &= {row['id'] for row in result['candidates'] if 'error' not in row}
    choices.update(link['candidate_id'] for link in links)
    return {'adopted_candidates_json': _json(sorted(choices)), 'lineage_json': _json(links),
            'archive_check_partial': incomplete,
            'evidence_note': '仅限本会话，未找到记录不能推断从未采用。模型及预处理一致也不代表数据划分相同。'}


def training_method(config):
    """Describe the archived pipeline without input paths, free-form notes or sample data."""
    from spectrumagent.experiments.classifiers import MODEL_NAMES
    from spectrumagent.experiments.inference_presentation import pipeline

    train = config.get('train') or {}
    model = config.get('model') or {}
    kind = model.get('kind', 'plsda')
    if not model or kind not in MODEL_NAMES or 'preprocessing' not in config:
        return '归档缺少可核实的训练配置。'
    source = {'roi_images':'已标注的 ENVI 区域', 'npz':'已保存的光谱样本'}.get(train.get('kind'), '未记录')
    if train.get('members'):
        source += f"（{len(train['members'])} 幅原图，采样步长 {train.get('sampling_stride', 1)}）"
    if train.get('neighborhood', 1) > 1:
        size = train['neighborhood']
        source += f'（{size}×{size} 邻域均值）'
    settings = {'n_components':'潜变量', 'kernel':'核函数', 'C':'C', 'n_estimators':'树数',
                'max_depth':'最大深度', 'epochs':'训练轮数', 'learning_rate':'学习率'}
    params = '，'.join(f'{label} {model[key]}' for key, label in settings.items() if model.get(key) is not None)
    method = MODEL_NAMES[kind] + (f'（{params}）' if params else '')
    steps = ' → '.join(f"固定选择 {len(step['wavelengths_nm'])} 个波段"
                       if step['op'] == 'band_select' and step.get('method') == 'explicit'
                       else pipeline([step]) for step in config['preprocessing'])
    processing = '预处理为 ' + steps if steps else '无额外预处理'
    return f'训练输入为{source}，{processing}，模型为 {method}。'
