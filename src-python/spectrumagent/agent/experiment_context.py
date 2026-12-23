"""Request-local source aliases and safe kit-specific model context."""
import json
import re
from pathlib import Path, PureWindowsPath

from spectrumagent.data import DataError
from spectrumagent.experiments.language import PATHS, INFERENCE_INTENT, plain_csv_request
from .llm import ABSOLUTE_FRAGMENT, _json
from .session_summary import draft_status, workflow_facts, workflow_state


def source_path_key(path):
    windows = PureWindowsPath(path)
    return windows if windows.is_absolute() else path


def draft_metadata(dialogue, owner, *, facts=None):
    facts = facts or workflow_facts(dialogue, owner, include_document=True)
    state = workflow_state(dialogue, owner, facts=facts)
    document = facts.training_document or {}
    if csv := document.get('csv_selection'):
        # Class and grouping names may be literal CSV cells. Keep display values local.
        labels = {row['name']: f"类别{row['label']}" for row in document['classes']}
        document = {**document, 'classes': [dict(row, name=labels[row['name']]) for row in document['classes']]}
    train = state['training_draft']
    summary = {'revision': facts.training_revision, 'run_status': train['run_status'] if train else 'idle',
               'active': bool(train and train['active']), 'ready': bool(train and train['ready']),
               'state': draft_status(train),
               'plan': dialogue.describe_plan(document),
               **{key: document[key] for key in ('task_type', 'preprocessing', 'model', 'classes', 'test_usage') if key in document}}
    if summary['active'] and 'draft_edit' in facts.training_missing:
        summary['next_step'] = '原实验已完成，恢复后尚未修改。可查看原结果，或修改方案生成新修订后再确认训练。'
    if summary['state'] == 'closed':
        summary['next_step'] = dialogue.resume_hint
    if csv:
        def counts(values):
            return {labels.get(name, '观测'): count for name, count in values.items()}
        summary['csv_selection'] = {**csv, 'class_counts': counts(csv['class_counts']),
            'groups': [dict(number=g['number'], counts=counts(g['counts'])) for g in csv['groups']]}
    waves = document.get('wavelengths_nm') or (document.get('axis') or {}).get('wavelengths_nm')
    if not waves:
        waves = dialogue.native_wavelengths(document)
    if waves is not None and len(waves):
        summary.update(wavelength_range_nm=[float(min(waves)), float(max(waves))], wavelength_count=len(waves))
    return redact_values(summary, lambda value: ABSOLUTE_FRAGMENT.sub('本地输入源', value))


def redact_values(value, redact):
    if isinstance(value, dict):
        return {redact(key): redact_values(item, redact) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_values(item, redact) for item in value]
    return redact(value) if isinstance(value, str) else value


def recent_form(store, owner):
    """Recover the latest verified report target from the preceding turn."""
    for batch in reversed(store.rounds(owner, limit=1)):
        for step in reversed(store.steps(owner, batch['id'])):
            if step['status'] != 'ok' or step['tool'] not in {
                'experiments.sample_evaluation_get', 'experiments.sample_evaluation_update',
                'experiments.sample_evaluation_form',
            }:
                continue
            result = json.loads(step['result_summary'])
            if result.get('experiment_id') and 'revision' in result:
                return {key: result[key] for key in ('experiment_id', 'revision', 'applicable') if key in result}
    return None

class ExperimentContext:
    def __init__(self, machine, tools, content=None):

        self.dialogue = machine.tools.experiment_dialogue
        self.inference = self.dialogue.inference
        self.owner = machine.session_id
        self.form = recent_form(machine.store, self.owner)
        self.study = self.dialogue.study.draft_summary(self.owner)
        self.names = {tool['function']['name'] for tool in tools}
        self.kits = set()
        draft = self.dialogue._read(self.owner)
        infer = self.inference.read(self.owner)
        # Archive inspection binds sources before a draft exists. Completed CSV
        # imports and submitted drafts must still release their tool kit.
        inspecting = draft and not draft['document'] and any(
            not path.lower().endswith('.csv') for path in draft['sources'].values())
        if 'experiments.draft_get' in self.names and ((draft and draft['active']) or inspecting or self.study):
            self.kits.add('experiment')
        elif 'experiments.sampling_draft' in self.names:
            sampling = self.dialogue.sampling
            if sampling.read(sampling.caller(self.owner)).get('card', {}).get('status') == 'review':
                self.kits.add('experiment')
        if {'experiments.csv_probe', 'experiments.csv_import_draft'} <= self.names:
            csv_import = getattr(self.dialogue, 'csv_import', None)
            if csv_import is not None and csv_import.has_pending(self.owner):
                self.kits.add('experiment')
            elif content:
                paths = [match['quoted'] or match['bare'] for match in PATHS.finditer(content)]
                text = PATHS.sub(' ', content)
                if plain_csv_request(text, paths):
                    if not INFERENCE_INTENT.search(text):
                        self.kits.add('experiment')
        if 'experiments.input_inspect' in self.names and content:
            paths = [match['quoted'] or match['bare'] for match in PATHS.finditer(content)]
            if paths and all(Path(path).suffix.lower() == '.mat' for path in paths):
                if not INFERENCE_INTENT.search(PATHS.sub(' ', content)):
                    self.kits.add('experiment')
        if 'experiments.sample_evaluation_get' in self.names and self.form:
            self.kits.add('results')
        if 'experiments.inference_get' in self.names and infer and infer['active'] and not infer['run_id']:
            self.kits.add('inference')
        self.captured = set()
        self.restart_pending = False
        self.previous_inference = (infer or {}).get('document', {})
        self.sources = {}
        self.csv_names = set()

    def bind(self, raw, kits):
        found = [match['quoted'] or match['bare'] for match in PATHS.finditer(raw)]
        paths = bool(found)
        self.csv_names.update(PureWindowsPath(path).name for path in found if path.lower().endswith('.csv'))
        if 'experiment' in kits and 'experiments.draft_update' in self.names and 'experiment' not in self.captured:
            draft = self.dialogue._read(self.owner)
            archived_inference = draft and draft['run_status'] != 'idle' and (
                'inference' in kits or INFERENCE_INTENT.search(PATHS.sub(' ', raw)))
            csv_only = paths and all(path.lower().endswith('.csv') for path in found)
            if (not archived_inference or csv_only) and (paths or not draft):
                self.dialogue.capture(self.owner, raw, pairing=True)
            self.captured.add('experiment')
        if 'inference' in kits and 'experiments.inference_update' in self.names and 'inference' not in self.captured:
            infer = self.inference.read(self.owner)
            if infer and (infer['run_id'] or not infer['active']):
                if paths:
                    self.inference.request_restart(self.owner, raw)
                    self.restart_pending = True
            elif paths or not infer:
                self.inference.capture(self.owner, raw)
            self.captured.add('inference')
        self.refresh_sources()

    def refresh_sources(self):
        self.sources = {kit: record['sources'] for kit, record in (
            ('experiment', self.dialogue._read(self.owner)), ('inference', self.inference.read(self.owner))
        ) if record}
        self.csv_names.update(PureWindowsPath(path).name for refs in self.sources.values()
                              for path in refs.values() if path.lower().endswith('.csv'))

    def needs_document(self, kits):
        return 'experiment' in kits and 'experiments.draft_get' in self.names

    def system(self, kits, *, workflow=None):
        from .experiment_prompts import EXPERIMENT_PROMPT, INFERENCE_PROMPT, RESULTS_PROMPT

        prompts = []
        if 'experiment' in kits and 'experiments.draft_get' in self.names:
            facts = workflow or workflow_facts(self.dialogue, self.owner, include_document=True)
            view = draft_metadata(self.dialogue, self.owner, facts=facts)
            if view['state'] == 'closed':
                view = {key: view[key] for key in ('revision', 'active', 'ready', 'state', 'run_status', 'next_step')}
            elif selection := self.dialogue.workspace_selection(self.owner, document=facts.training_document or {}):
                view['workspace_selection'] = selection
                from spectrumagent.experiments.spatial_split import latest
                if card := latest(self.dialogue, self.owner, facts.training_revision):
                    view['spatial_preview'] = json.loads(card['spatial_json'])
            context = {'experiment_draft': view, 'input_sources': self.dialogue.source_summary(
                self.owner, sources=facts.training_sources or {})}
            focus = facts.focus
            if focus and focus[0] == 'experiment' and not facts.training_document:
                context['focused_experiment_id'] = focus[1]
            if self.study and facts.preview and self.study['study_preview_id'] == facts.preview.study_id:
                context['study_draft'] = {k: self.study[k] for k in
                    ('training_revision', 'folds', 'grouping', 'evaluation_target', 'spec')}
            prompt = EXPERIMENT_PROMPT.replace(
                '先读experiments.draft_get获得真实revision。',
                '系统上下文 experiment_draft.revision、preprocessing、model、classes 和 test_usage 是当前草稿状态。'
                '已有活跃草稿时直接用 experiments.draft_update、experiments.workspace_split、experiments.csv_split、experiments.archive_split 或 experiments.study_prepare，无需先调用 experiments.draft_get。'
                '用户说沿用原数据起止波长时，使用已核验的 wavelength_range_nm 与 wavelength_count，不猜单位，不外推。'
                '有 focused_experiment_id 且没有草稿时，这些操作会以该归档为起点，保留原归档。'
                '用户明确用新数据新建实验时，draft_update 传 reset=true。')
            prompt += ('\n从实验复用前 N 个关键波段或整组冻结波段、从体检复用前 N 个差异波段，用 experiments.reuse_bands。'
                       'source_id 取真实实验或体检编号，排名、数量或来源不明确先追问，不抄写或猜测波长。'
                       '用户直接指定固定波长时，使用 preprocessing 步骤'
                       '{"op":"band_select","method":"explicit","wavelengths_nm":[...],"tolerance_nm":1}，'
                       '只用用户提供或工具核验的真实波长，不得编造。容差未指定时可省略，默认 1 nm。'
                       '指定或替换固定波段、增删单个波长（提交更新后的完整列表）、调整容差、切换 VIP/SPA 或移除选择恢复全波段时，'
                       '用 preprocessing_edit 更新或移除已有 band_select；新增时插在 savgol、band_aggregate 后和 pca 前。保留其他步骤，只出方案待用户确认。')
            prompts.extend([prompt, '外部本机 CSV 尚未导入为项目光谱表时，即使同句提出回归或分类、波段重采样、预处理或模型参数，也必须先调用 experiments.csv_probe 和 experiments.csv_import_draft 生成 CSV 导入审阅卡，不得跳过导入直接调用 experiments.draft_update 创建空训练方案。待用户确认导入后，再继续配置划分、重采样、预处理和训练参数。', _json(context)])
        if 'results' in kits and 'experiments.history_select' in self.names:
            prompts.append(RESULTS_PROMPT)
            focus = self.dialogue.focus(self.owner)
            try:
                result = (self.dialogue.service.get(focus[1]) if focus and focus[0] == 'experiment'
                          else self.dialogue.result(self.owner))
            except DataError as error:
                if error.code not in {'EXPERIMENT_NOT_FOUND', 'RESOURCE_NOT_FOUND'}:
                    raise
                result = None
            if result and result.get('status') == 'succeeded':
                prompts.append(_json({'current_experiment_id': result['experiment_id'],
                                      'current_model_kind': result['config']['model'].get('kind', 'plsda')}))
            if self.form:
                prompts.append(_json({'sample_evaluation_form': self.form}))
        if 'inference' in kits and 'experiments.inference_get' in self.names:
            sources = (self.inference.read(self.owner) or {}).get('sources', {})
            context = {'inference_draft': self.inference.tool_view(self.owner),
                       'input_sources': {ref: '目录' if Path(path).is_dir() else Path(path).suffix.lower().lstrip('.')
                                         for ref, path in sources.items()}}
            prompts.extend([INFERENCE_PROMPT, _json(context)])
        return [{'role': 'system', 'content': prompt} for prompt in prompts]

    def redact(self, value):
        # Replace complete captured paths before masking any other path, including
        # UNC paths and paths in older tool receipts.
        if '/' in value or '\\' in value:
            refs = {}
            for paths in self.sources.values():
                for ref, path in sorted(paths.items(), key=lambda item: -len(item[1])):
                    value = value.replace(json.dumps(path, ensure_ascii=False)[1:-1], ref).replace(path, ref)
                    refs.setdefault(source_path_key(path), ref)
            if refs:
                value = PATHS.sub(lambda match: refs.get(source_path_key(match['quoted'] or match['bare']), match[0]), value)
            value = ABSOLUTE_FRAGMENT.sub('本地输入源', value)
        for name in sorted(self.csv_names, key=len, reverse=True):
            if name.lower() in value.lower():
                value = re.sub(re.escape(name), '本地 CSV 文件', value, flags=re.I)
        return value

    def messages(self, messages, raw, kits, *, workflow=None):
        refs = {}
        for kit, sources in self.sources.items():
            if kit in kits:
                for ref, path in sources.items():
                    refs.setdefault(source_path_key(path), {}).setdefault(kit, ref)

        def label(match):
            roles = refs.get(source_path_key(match['quoted'] or match['bare']), {})
            if len(roles) == 2:
                return f"同一输入源（推理引用 {roles['inference']}；实验引用 {roles['experiment']}）"
            return next(iter(roles.values()), '本地 CSV 输入源' if (match['quoted'] or match['bare']).lower().endswith('.csv') else '本地输入源')

        safe = PATHS.sub(label, raw)
        # The loop appends this turn's tool exchanges after the current user message.
        user = max(i for i, message in enumerate(messages) if message['role'] == 'user')
        messages[user] = {'role': 'user', 'content': self.redact(safe)}
        return [self._scrub_message(message) for message in self.system(kits, workflow=workflow) + messages]

    def _scrub_message(self, message):
        clean = dict(message)
        for key in ('content', 'reasoning_content'):
            value = clean.get(key)
            if isinstance(value, str):
                clean[key] = self.scrub_json(value)
        # Keep replayed tool arguments intact. The gateway rejects unsafe
        # calls rather than turning their values into different arguments.
        return clean

    def scrub_json(self, text):
        try:
            value = json.loads(text)
        except ValueError:
            return self.redact(text)

        return _json(redact_values(value, self.redact))
