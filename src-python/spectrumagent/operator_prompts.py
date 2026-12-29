"""Versioned, closed-language prompt drafts. No cards, grants or business tasks.

The whole editable prompt is JSON, not a JSON block hidden inside unparsed prose.
Every executable field is parsed; unsupported natural language stays unverified.
"""
import json
from types import SimpleNamespace
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from typing import Literal

from backend.database import connect_database
from spectrumagent.actions import evidence, image
from spectrumagent.contracts import fingerprint
from spectrumagent.contracts.schema_v2 import OperationIdentity
from spectrumagent.data import DataError
from spectrumagent.exports.common import safe_path
from spectrumagent.operator_catalog import catalog, describe, identity, parameter_model
from spectrumagent.storage.workspaces import atomic_json


VERSION = 'operator-prompt/1'
PURPOSES = ('add_to_plan', 'execute_once', 'compare_plans')


def fail(detail, code='PROMPT_INVALID'):
    error = DataError(code, detail)
    error.status_code = 409
    raise error


class Closed(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, hide_input_in_errors=True)


class PromptDefinition(Closed):
    template_version: Literal['operator-prompt/1']
    project_id: str
    session_id: str
    input: dict
    purpose: Literal['add_to_plan', 'execute_once', 'compare_plans']
    operation: OperationIdentity
    params: dict
    execution_scope: Literal['one_saved_image;no_training;baseline_plus_step_if_compare']
    schema_sha256: str
    operator_semantics: dict
    input_conditions: dict


class PromptPreview(Closed):
    cube_id: str = Field(min_length=1, max_length=128)
    annotation_version_id: str = Field(min_length=1, max_length=128)
    adapter: str
    op: str
    version: int
    params: dict
    purpose: Literal['add_to_plan', 'execute_once', 'compare_plans']


class PromptVerification(Closed):
    text: str = Field(min_length=1, max_length=32768)


def parse_text(text):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('duplicate key')
            result[key] = value
        return result
    try:
        value = json.loads(text, object_pairs_hook=pairs,
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError('nonfinite')))
        return PromptDefinition.model_validate(value).model_dump(mode='json')
    except (ValueError, TypeError, ValidationError, RecursionError):
        fail('提示词须为完整、无重复字段的模板 JSON；自由文字、未知字段或歧义不能核验')


def differences(before, after, path=''):
    if isinstance(before, dict) and isinstance(after, dict):
        return [d for key in sorted(before.keys() | after.keys())
                for d in differences(before.get(key), after.get(key), path+'.'+key)]
    return [] if before == after else [dict(field=path.lstrip('.'), before=before, after=after)]


def template_rows():
    rows = []
    for row in catalog():
        adapter = row['identity']['adapter'].rsplit('.', 1)[0]
        opened = adapter == 'preprocess.image_run' and all(row['publication'][p] for p in ('recipe_editor', 'agent'))
        reasons = []
        if adapter != 'preprocess.image_run':
            reasons.append(adapter+' 没有 T04 固定影像输入/方案/成员账本动作适配')
        if not row['publication']['recipe_editor']:
            reasons.append('未在当前影像配方 UI 发布')
        if not row['publication']['agent']:
            reasons.append('未在当前 Agent 发布清单开放')
        rows.append(row | dict(template_available=opened,
            template_reason='；'.join(reasons)))
    return rows


class OperatorPrompts:
    def __init__(self, actions):
        self.actions = actions
        self.database, self.paths = actions.database, actions.paths

    def _scope(self, owner):
        with connect_database(self.database) as db:
            project = self.actions._scope(db, owner)
            focus = db.execute('SELECT cube_id FROM agent_canvas_focus WHERE session_id=?', (owner,)).fetchone()
        return project, focus[0] if focus else None

    def _path(self, owner, identifier):
        project, _ = self._scope(owner)
        root = evidence.output_root(self.paths, project)
        try:
            relative = 'conversations/'+str(UUID(owner))+'/operator-prompts/'+str(UUID(identifier))+'.json'
        except ValueError:
            fail('模板引用不合法')
        # Reuse R1's resolved namespace/link containment, not another Windows anchor comparison.
        return safe_path(root, relative)

    def _save(self, owner, record):
        try:
            atomic_json(self._path(owner, record['prompt_id']), record)
        except OSError:
            fail('指定项目位置无法保存模板；未回退默认位置', 'PROMPT_OUTPUT_UNAVAILABLE')

    def get(self, owner, identifier):
        path = self._path(owner, identifier)
        if not path.is_file():
            fail('模板不属于当前项目会话', 'PROMPT_SCOPE_MISMATCH')
        record = json.loads(path.read_text('utf-8'))
        project, _ = self._scope(owner)
        if record['original']['project_id'] != project or record['original']['session_id'] != owner:
            fail('模板不属于当前项目会话', 'PROMPT_SCOPE_MISMATCH')
        return record

    def options(self, owner, cube=None):
        self._scope(owner)
        rows = template_rows()
        source = None
        if cube:
            with connect_database(self.database) as db:
                from spectrumagent import projects
                projects.require(db, 'cube', cube)
                source = dict(cube_id=cube, annotation_version_id=self._version(db, cube))
                self.actions.preflight(db, owner, [source])
        return dict(template_version=VERSION, purposes=PURPOSES, operators=rows, source=source)

    @staticmethod
    def _version(db, cube):
        row = db.execute('SELECT annotation_version_id FROM annotation_confirmation_state WHERE cube_id=?', (cube,)).fetchone()
        if row is None:
            fail('请先明确保存并确认此影像的标注', 'PROMPT_INPUT_REQUIRED')
        return row[0]

    def _check(self, owner, binding):
        with connect_database(self.database) as db:
            self.actions.preflight(db, owner, [binding])

    def _compile(self, owner, adapter, op, version, params, purpose, binding):
        self._check(owner, binding)
        row = describe(adapter, op, params, version=version)
        if not row['implemented'] or adapter != 'preprocess.image_run' or not all(row['publication'][p] for p in ('recipe_editor', 'agent')):
            fail('当前 UI/AI 发布范围或 T04 动作适配未开放此算子实现', 'PROMPT_UNAVAILABLE')
        try:
            effective = parameter_model(adapter, op).model_validate(params).model_dump(mode='json')
            operation = identity(op, version, effective, adapter=adapter)
        except (ValueError, KeyError, ValidationError):
            fail('参数不符合共用目录 schema')
        row = describe(adapter, op, effective, version=version)
        fit = 'unfitted' if row['semantics']['fit_required'] else 'not_required'
        from spectrumagent.contracts.schema_v2 import TransformStep
        pipeline, _ = image.compile_steps([TransformStep.model_validate(dict(operation=operation, params=effective,
            fit_state=fit, fitted_state_ref=None, fitted_state_sha256=None))])
        facts, numeric = image.facts_for(self.actions.runner, self.actions.sessions, binding)
        checks = image.check_pipeline(pipeline, facts, numeric, executing=purpose != 'add_to_plan')
        return effective, operation, row, dict(facts=facts, checks=checks,
            b01='影像实际执行仍须自动 B01；表格未开放且不施加 B01；此核验只读取条件，不执行用户算子')

    def preview(self, owner, body):
        try:
            value = PromptPreview.model_validate(body)
        except ValidationError:
            fail('模板预览结构不合法')
        with self.actions._locks():
            project, focus = self._scope(owner)
            reference = dict(cube_id=value.cube_id, annotation_version_id=value.annotation_version_id)
            self._check(owner, reference)
            binding = image.input_binding(self.actions.runner, self.actions.sessions, reference)
            params, operation, row, conditions = self._compile(owner, value.adapter, value.op, value.version, value.params, value.purpose, binding)
            self._check(owner, binding)
            definition = dict(template_version=VERSION, project_id=project, session_id=owner,
                input=reference | {k: binding[k] for k in ('snapshot_id', 'data_fingerprint')},
                purpose=value.purpose, operation=operation, params=params,
                execution_scope='one_saved_image;no_training;baseline_plus_step_if_compare',
                schema_sha256=fingerprint(row['params_schema']), operator_semantics=row['semantics'],
                input_conditions=conditions)
            text = json.dumps(definition, ensure_ascii=False, indent=2, allow_nan=False)
            if len(text) > 32768:
                fail('完整模板超过 32768 字符；未截断参数或保存不可核验文本')
            record = dict(prompt_id=str(uuid4()), original=definition, text=text, verified=False,
                verification_id=None, final_definition=None, differences=[], conditions=conditions,
                schema=row['params_schema'], schema_sha256=fingerprint(row['params_schema']),
                semantics=row['semantics'], binding=binding, focus=focus, op=value.op, adapter=value.adapter,
                version=value.version, attempts=[], output_root=str(evidence.output_root(self.paths, project)))
            self._save(owner, record)
            return self._public(record)

    @staticmethod
    def _public(record):
        return {k: v for k, v in record.items() if k not in ('binding', 'focus', 'output_root', 'attempts')}

    def verify(self, owner, identifier, text):
        with self.actions._locks():
            record = self.get(owner, identifier)
            # Revoke before parsing, including when an edit is invalid.
            record.update(text=text, verified=False, verification_id=None, final_definition=None, differences=[])
            try:
                definition = parse_text(text)
                original = record['original']
                for key in ('template_version', 'project_id', 'session_id', 'input', 'execution_scope', 'schema_sha256'):
                    if definition[key] != original[key]:
                        fail('固定输入、项目、会话或执行范围已改变；请重新预览', 'PROMPT_STALE')
                params, operation, row, conditions = self._compile(owner, record['adapter'], record['op'], record['version'],
                    definition['params'], definition['purpose'], record['binding'])
                if definition['operation'] != operation:
                    fail('文本三层身份与参数/原实现冲突；请重新选择实现', 'PROMPT_CONFLICT')
                if definition['operator_semantics'] != row['semantics'] or definition['input_conditions'] != conditions:
                    fail('文字中的数学说明或输入条件与最终参数不一致；请重新生成预览', 'PROMPT_CONFLICT')
                # Edits must express complete effective parameters, not silently inherit old values.
                if fingerprint(params) != fingerprint(definition['params']):
                    fail('编辑文本须列出完整有效参数，不能隐式补默认值', 'PROMPT_CONFLICT')
                self._current(owner, record, row)
                record.update(verified=True, verification_id=str(uuid4()), final_definition=definition,
                    differences=differences(original, definition), conditions=conditions)
                record['attempts'].append(dict(verified=True, text=text, definition=definition))
            except DataError as error:
                record['attempts'].append(dict(verified=False, text=text, code=error.code, detail=error.payload.detail))
                self._save(owner, record)
                raise
            self._save(owner, record)
            return self._public(record)

    def _current(self, owner, record, row):
        project, focus = self._scope(owner)
        if focus != record['focus'] or str(evidence.output_root(self.paths, project)) != record['output_root']:
            fail('预览后的工作区或项目位置已变化；请重新预览', 'PROMPT_STALE')
        original_row = describe(record['adapter'], record['op'], record['original']['params'], version=record['version'])
        if fingerprint(row['params_schema']) != record['schema_sha256'] or original_row['semantics'] != record['semantics']:
            fail('算子实现/schema 已变化；请重新预览', 'PROMPT_STALE')
        self._check(owner, record['binding'])
        if image.input_binding(self.actions.runner, self.actions.sessions, record['binding']) != record['binding']:
            fail('源或同 ID 标注的实际内容已变化；请重新预览', 'PROMPT_STALE')
        self._check(owner, record['binding'])

    def prepare_send(self, owner, identifier, verification_id, content):
        with self.actions._locks():
            record = self.get(owner, identifier)
            if not record['verified'] or verification_id != record['verification_id'] or content != record['text']:
                fail('文本已编辑或核验引用无效；须重新核验', 'PROMPT_UNVERIFIED')
            try:
                definition = parse_text(content)
                _, operation, row, conditions = self._compile(owner, record['adapter'], record['op'], record['version'], definition['params'], definition['purpose'], record['binding'])
                if operation != definition['operation'] or conditions != definition['input_conditions']:
                    fail('发送时实际身份或条件已变化；请重新预览', 'PROMPT_STALE')
                self._current(owner, record, row)
            except DataError as error:
                record.update(verified=False, verification_id=None, final_definition=None)
                record['attempts'].append(dict(verified=False, stage='send_recheck', code=error.code, detail=error.payload.detail))
                self._save(owner, record)
                raise
            return record


class PromptMachine:
    """SessionHistory-compatible, single read-only model turn with zero tools."""
    def __init__(self, service, owner, llm):
        self.service, self.owner, self.llm = service, owner, llm
        self.tools = SimpleNamespace()

    def message(self, *, content, operator_prompt, **unused):
        record = self.service.prepare_send(self.owner, operator_prompt['prompt_id'], operator_prompt['verification_id'], content)
        self.control.check_goal()
        yield 'step', dict(seq=1, tool='operator.prompt', status='ok', result_summary=dict(
            prompt_ref=record['prompt_id'], verification_ref=record['verification_id'], template_version=VERSION,
            intent_sha256=fingerprint(record['final_definition']), numerical_execution=False))
        try:
            self.control.check_goal()
            reply = self.llm.chat([
                dict(role='system', content='这是待讨论的算子意图，不是执行授权。仅解释固定输入、实现、参数及条件；不得调用工具。任何生成或修改定义都是未核验草稿，实际执行必须另经 T04 明确动作受理。'),
                dict(role='user', content=content)], [], stream=False)
            self.control.check_goal()
            if reply.tool_calls:
                fail('模型提出了工具调用；此发送通道不执行任何工具', 'PROMPT_MODEL_TOOL_REJECTED')
            yield 'done', dict(content='AI 回复（待核验草稿，未执行）：\n'+(reply.content or ''), step_count=1,
                request_status='finished', reply_status='replied')
        except DataError as error:
            yield 'error', dict(code=error.code, detail=error.payload.detail)
