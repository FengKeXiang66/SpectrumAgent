"""Per-session tool views; no shared registry/handler is mutated."""
import json
import re

from backend.database import connect_database
from spectrumagent.data import DataError
from .state import _failure
from .local_admin import local_hint, require_agent_access
from . import context as memory
from . import regression_admission as regression
from .open_access import OPEN_ACCESS
from .tool_policy import Access, Caller, DraftFact, SCOPES as POLICIES, is_retired


from .authorization import canvas_requested as _canvas_requested


def _recipe_only(state, content, canvas_requested):
    from .authorization import annotation_mode
    return bool((state.get('recipe_editing') or '配方' in content)
                and not annotation_mode(content)
                and not canvas_requested and not re.search(r'标注|分割|候选|工作台|笔画', content))


class ScopedToolRegistry:
    @property
    def workflow_bound(self):
        from .tools import ToolRegistry
        return isinstance(self.base, ToolRegistry) and self.base.workflow_bound

    @property
    def clarification_drafts(self):
        return getattr(self.base, 'clarification_drafts', None)

    @property
    def data_intake(self):
        return getattr(self.base, 'data_intake', None)

    @property
    def experiment_dialogue(self):
        return getattr(self.base, 'experiment_dialogue', None)

    def __init__(self, base, service, session_id, *, engine=None, annotations=None, batch=None, request_id=None, tasks=None):
        self.base, self.service, self.session_id = base, service, session_id
        self.engine, self.annotations, self.batch = engine, annotations, batch
        self.request_id = request_id
        self.tasks = tasks
        self.online = False
        self.user_content = None
        self.annotation_original = None
        self.annotation_workspace = None
        self.annotation_grant = None
        self.annotation_delegate = None
        self.annotation_epoch = service.annotation_epoch
        self.catalogue_version = getattr(base, 'catalogue_version', 1)
        self.hidden_names = getattr(base, 'hidden_names', frozenset())
        self.binding = service.scope(session_id)
        # A scoped view must not follow a reassigned session or another application's services.
        from spectrumagent.projects import session_project
        database = getattr(service, 'database', None)
        self.project = session_project(database, session_id) if database is not None else None
        self.work = self.binding['scope_kind'] == 'dataset_version'
        self.call_identity = None
        self.call_round = None

    def begin_call(self, round_, call):
        self.call_identity = round_['id'] + ':' + (call['id'] or 'local')
        self.call_round = round_

    def bind_annotation_turn(self, row, *, resume=False):
        """A confirmation may reuse only the grant of its original server turn."""
        turn = row.get('turn_id') or row['id']
        if resume:
            state = self.service.store.context(self.session_id)
            ref = (state.get('operation_authorization') or {}).get('authorization_id')
            grant = self.service.authorization_records.get(ref)
            self.annotation_grant = ref if grant and grant.get('turn') == turn else None
        elif self.annotation_grant:
            self.service.authorization_records[self.annotation_grant].setdefault('turn',turn)

    def capture_intent(self, content, workspace, state, *, batch=None):
        self.user_content = content
        from .authorization import AnnotationAuthorization, annotation_text
        if self.online:
            self.annotation_grant = None
            state.pop('preprocess_selection', None)
            # Never turn model arguments into evidence of a user selection.
            # Canvas operations must match the actual UI attachment.
            if batch and workspace and workspace.get('cube_id') and content == self.annotation_original:
                from .authorization import tool_operation
                ops = {tool_operation(c['name'], c['arguments']) for c in batch} - {None}
                if ops:
                    AnnotationAuthorization(self.service).capture(
                        self.session_id, content, workspace, self.request_id, state,
                        selected_cube_ids=(workspace['cube_id'],), canvas_operations=ops)
                    self.annotation_grant = (state.get('operation_authorization') or {}).get('authorization_id')
            return
        from spectrumagent.experiments.language import PATHS
        csv_import = getattr(self.experiment_dialogue, 'csv_import', None)
        paths = [match['quoted'] or match['bare'] for match in PATHS.finditer(content)]
        csv_only = bool(paths) and all(path.lower().endswith('.csv') for path in paths)
        canvas_requested = _canvas_requested(content)
        csv_review = (not self.work and csv_import is not None and not canvas_requested
                      and (csv_only or csv_import.has_pending(self.session_id)))
        self.annotation_grant = None
        if self.annotation_original is None or self.annotation_original == content:
            try:
                direct = annotation_text(content)
                task_control = re.search(r'重试|继续|停止|取消',direct) and re.search(r'任务|失败项|未完成项',direct)
                read_only = (self.annotation_delegate in ('status','other') or csv_review or task_control
                             or _recipe_only(state, direct, canvas_requested))
                dialogue = getattr(self, 'experiment_dialogue', None)
                training_active = bool(
                    not self.work and workspace is None and dialogue is not None
                    and (draft := dialogue._read(self.session_id)) and draft.get('active') and draft.get('document')
                )
                AnnotationAuthorization(self.service).capture(self.session_id, content, workspace, self.request_id, state,
                    denials_only=read_only, training_active=training_active, batch=batch)
                grant = state.get('operation_authorization') or {}
                if not read_only and grant.get('source_request_id') == self.request_id:
                    self.annotation_grant = grant.get('authorization_id')
            except DataError as error:
                if error.code == 'TASK_TARGET_REQUIRED':
                    raise DataError(error.code, error.payload.detail, annotation_target_required=True) from error
                raise
        from .preprocess_authorization import capture
        capture(self.service.database,self.session_id,content,state,self.request_id)

    def annotation_choice_target(self, state):
        if self.annotation_delegate in ('status','other'):
            return None
        from .authorization import AnnotationAuthorization,annotation_text,QUERY,QUESTION,operations
        text=annotation_text(self.user_content)
        if _recipe_only(state, text, _canvas_requested(text)):
            return None
        if operations(text) or _canvas_requested(text) or re.search(QUERY+'|'+QUESTION+r'|预处理|配方|建模|训练|模型|推理',text):
            return None
        target = AnnotationAuthorization(self.service).pending_target(self.session_id, state)
        if target and target.get('awaiting_mode') and target['source_request_id']==self.request_id:
            return target['cube_ids'].copy()

    def start_annotation_mode(self, mode, state):
        if getattr(self, 'control', None) is not None:
            self.control.begin('tool')
        from .annotation_flow import submit_flow, flow_reply
        grant = self.service.authorization_records.get(self.annotation_grant)
        if not grant or 'prepare' not in grant['operations']:
            raise DataError('TASK_TARGET_REQUIRED','请重新选择图片和生成方式')
        accepted = submit_flow(self.service, self.tasks, self.session_id, self.request_id,
                               grant['cube_ids'], mode, state, grant)
        return flow_reply(accepted)

    def select_annotation_targets(self, cube_ids, state):
        """Bind an intake-owned batch for the user's next mode choice."""
        from .authorization import AnnotationAuthorization
        AnnotationAuthorization(self.service).capture(self.session_id, '人工标注', None,
            self.request_id, state, selected_cube_ids=tuple(cube_ids))
        state.pop('pending_clarify', None)

    def authorize_annotation(self, name, args):
        from .authorization import AnnotationAuthorization, tool_operation
        operation = tool_operation(name,args)
        if operation:
            self.service.require_active(self.session_id,self.annotation_epoch)
            if name=='annotations.prepare_batch' and args.get('retry_of') and self.tasks and args['retry_of'] in self.tasks.receipts:
                if args.get('cube_ids'):
                    raise DataError('OPERATION_NOT_AUTHORIZED','重试只使用原任务失败成员，请勿另传图片范围')
                return self._task_grant(dict(task_id=args['retry_of'],action='retry_failed'))
            state = self.service.store.context(self.session_id)
            grant_id = (state.get('operation_authorization') or {}).get('authorization_id')
            if not grant_id or grant_id != self.annotation_grant:
                raise DataError('OPERATION_NOT_AUTHORIZED','请在本轮明确指定标注动作和图片范围')
            return AnnotationAuthorization(self.service).require(self.session_id,state,name,args,self.batch)
        if self.online:
            return None
        from .authorization import unquoted
        text = unquoted(self.user_content or (self.call_round or {}).get('user_message',''))
        action = ('保存|另存' if name == 'preprocess.draft_save'
                  else '预处理|执行|运行' if name == 'workspace.preprocess'
                  else '删除|移除' if name == 'preprocess.recipe_delete'
                  else '恢复|还原' if name == 'preprocess.recipe_restore'
                  else '保存|创建|新建' if name in {'preprocess.recipe_create','preprocess.recipe_ensure'}
                  else None)
        if action and re.search(r'(?:不要|不用|暂不|先不|先别|禁止|别|不允许|不)\s*(?:再|先|自动|进行|做|执行)?\s*(?:'+action+r')', text):
            raise DataError('OPERATION_NOT_AUTHORIZED', '已遵循本轮停止或否定指令，未执行该操作')
        if OPEN_ACCESS:
            return None
        if name in {'preprocess.recipe_create','preprocess.draft_save','preprocess.recipe_delete','preprocess.recipe_restore'}:
            verb = (r'删除|移除' if name=='preprocess.recipe_delete' else r'恢复|还原' if name=='preprocess.recipe_restore'
                    else r'保存|另存|创建配方|新建配方')
            if not re.search(verb,text) or re.search(r'(?:不要|不用|暂不|先不|禁止)\s*(?:保存|执行|运行|预处理|删除|恢复|创建|新建)|是否|如何|怎么|[?？]',text):
                raise DataError('OPERATION_NOT_AUTHORIZED','本轮未明确要求该配方提交；讨论和草稿修改不会自动保存或执行')

    def modeling_provenance(self):
        from .tools.modeling import ModelingProvenance
        if self.call_round is None:
            return None
        turn = self.call_round.get('turn_id') or self.call_round['id']
        rounds = self.service.store.turn_rounds(self.session_id, turn)
        root = next((r for r in rounds if r['id'] == turn), None)
        if root is None:
            return None
        steps = tuple(s for r in rounds for s in self.service.store.steps(self.session_id, r['id']))
        return ModelingProvenance(root['user_message'], turn, self.request_id, steps,
                                  self.binding['dataset_version_ref'] if self.work else None,
                                  tuple(self.service.store.steps(self.session_id)))

    def allowed(self, name):
        # Goal intent is offered only with a live user message by the dedicated planner.
        if name == 'goals.intent' or local_hint(name) or name not in POLICIES:
            return False
        from .tool_policy import PLANNING
        from .tool_policy import TRIAL_READS
        if name == 'annotations.sam_preview' and not getattr(self.annotations, 'sam_engine', None):
            return False
        if name == 'experiments.inference_foreground_preview' and (self.work or not self.experiment_dialogue):
            return False
        if name in TRIAL_READS:
            return bool(self.annotations and self.service.registry and self.service.active_session == self.session_id
                        and self.service.annotation_epoch == self.annotation_epoch)
        if name in PLANNING:
            if not self.data_intake or self.service.active_session != self.session_id:
                return False
            if name.startswith(('automatic.', 'references.')) and not getattr(self.service, 'automatic', None):
                return False
            if name.startswith('automatic.') and not getattr(self.service, 'preparation', None):
                return False
        if name == 'annotations.observe' and not (
                getattr(self.service, 'preparation', None) and getattr(self.service, 'automatic', None)):
            return False
        # A non-canvas handoff cannot turn into a default D1 open or a legacy
        # superpixel/write operation, including after enabling another kit.
        if self.annotation_delegate in ('status','other') and (
                name=='workspace.save_annotation' or name.startswith('annotations.') and
                name not in {'annotations.observe','annotations.status_batch','annotations.context','annotations.draft_get'}):
            return False
        return not self.work or POLICIES[name] != 'global'

    def resolve(self, name):
        require_agent_access((name,))
        if not self.workflow_bound:
            raise DataError('TOOL_NOT_IMPLEMENTED', '当前目录不支持会话工具执行')
        # Preserve the unknown-tool protocol in global conversations. Scope
        # restrictions and retired names still reject the entire group.
        if name not in POLICIES and not self.work and not self.annotation_delegate and not is_retired(name):
            raise DataError('TOOL_NOT_FOUND', '工具未注册')
        if not self.allowed(name):
            raise _failure('SESSION_SCOPE_MISMATCH','当前工作会话不提供该操作，请进入全局会话',409)
        tool = self.base.resolve(name)
        if not tool.ready:
            raise DataError('TOOL_NOT_IMPLEMENTED', '该工具所需的服务尚未就绪')
        return tool

    def snapshot(self):
        if not self.workflow_bound:
            return []
        return [t for t in self.base.snapshot() if self.allowed(name := t['function']['name'])
                and self.base.resolve(name).ready]

    def has_active_regression_plan(self, *, editable_only=False):
        plans = getattr(self.base, 'regression_plans', None)
        return bool(plans and self.allowed('modeling.regression_plan_get')
                    and plans.has_active(self.session_id, editable_only=editable_only))

    def validate(self, name, arguments):
        self.resolve(name)
        return self.base.validate(name, arguments)

    def member(self, cube):
        with connect_database(self.service.database) as db:
            row = db.execute('SELECT content_hash FROM agent_session_member WHERE session_id=? AND cube_id=?',(self.session_id,cube)).fetchone()
        if not row:
            raise _failure('SESSION_SCOPE_MISMATCH','目标不属于绑定版本，请进入全局或对应工作会话',409)
        return row[0]

    def _reference_cube(self, table, ref):
        with connect_database(self.service.database) as db:
            row = db.execute(f'SELECT cube_id FROM {table} WHERE id=?',(ref,)).fetchone()
        if row is None:
            raise _failure('SESSION_REFERENCE_INVALID','引用已失效，请重新明确对象',409)
        return row[0]

    def _regression_in(self, db, name, args):
        if name == regression.EXECUTE:
            self.base.regression_plans.preflight_in(db, self.session_id, self.validate(name, args))
        elif name == regression.DIRECT:
            regression.preflight_direct(db, self.session_id, args)
        elif regression.is_inference(name, args):
            regression.preflight_inference(db, self.session_id, args)

    def recheck_confirmation(self, db, round_id, original, group, offset, pending):
        """Narrow SQL checks on the connection that owns the claim."""
        from . import step_plan
        from .authorization import AnnotationAuthorization, tool_operation
        from .execution import confirmation_for
        from .effects import stale
        from spectrumagent import projects
        from spectrumagent.review_sources import numerical_approval_current
        sid = self.session_id
        if self.service._scope_in(db, sid) != self.binding:
            raise _failure('SESSION_SCOPE_MISMATCH', '会话范围已变化，请重新审阅。', 409)
        request = step_plan.current_request(sid)
        if request and request.goal:
            request.goal.verify(db)
        if request and step_plan.read_in(db, sid) != request.record:
            raise DataError('PLAN_STEP_BOUNDARY', '逐步计划已变化，请核对当前步骤后再确认。')
        for call in original:
            projects.check_document(db, call['arguments'])
        if pending:
            call = group.calls[offset-1]
            approval = confirmation_for(self.resolve(call['name']), call)
            if not approval or approval.summary != json.loads(pending['result_summary'] or '{}'):
                raise DataError('INVALID_REQUEST', '原卡与当前确认要求不符，请拒绝后重新审阅。')
            if numerical_approval_current(db, sid, pending['id'], call['name'], call['arguments']) is False:
                raise _failure('PROJECT_RECONFIRM_REQUIRED', '来源已失效或缺少绑定，请拒绝后重新审阅。', 409)
        edited = set()
        for index in range(offset - int(bool(pending)), len(group.calls)):
            call = group.calls[index]
            name = call['name']
            args = self.validated_arguments(name, call['arguments'])
            self._check_in(db, name, args)
            if name == 'workspace.preprocess':
                from .preprocess_authorization import workspace_inputs
                from spectrumagent.review_sources import preprocess_current
                key = round_id + ':' + call['id']
                if any(preprocess_current(db, sid, key, member) is not True for member in workspace_inputs(db, args)):
                    raise DataError('RECIPE_CONFIRMATION_STALE', '原计划缺少绑定或输入已变化，请拒绝后重新审阅。')
            if name.startswith('preprocess.') and args.get('draft_id'):
                draft = args['draft_id']
                self._draft_in(db, draft)
                if draft not in edited and 'expected_revision' in args:
                    if not db.execute("""SELECT 1 FROM recipe_draft
                            WHERE owner_session_id=? AND draft_id=? AND revision=?""",
                            (sid, draft, args['expected_revision'])).fetchone():
                        raise stale()
                    edited.add(draft)  # Later changes still use the handler's CAS.
            target = group.bindings.get(str(group.start + index))
            if isinstance(target, str):
                fact = self._draft_in(db, target)
                if (args.get('source_recipe_version_id') and fact.source != args['source_recipe_version_id']
                        and group.start + index not in group.save_dependencies):
                    raise stale()
            if tool_operation(name,args) and not args.get('retry_of'):
                self.service.require_active(sid,self.annotation_epoch)
                grant = self.service.authorization_records.get(self.annotation_grant)
                if (not grant or grant['session_id'] != sid or grant['status'] in ('revoked','invalid')
                        or (request and request.project != grant['project'])):
                    raise DataError('OPERATION_NOT_AUTHORIZED','原标注授权已失效，请重新指定操作')
                AnnotationAuthorization(self.service).check_scope(grant,grant['cube_ids'],args,db)

    def _check_in(self, db, name, args):
        from .step_plan import current_request, validate_tool_in
        from spectrumagent.projects import current, check_document, require
        request = current_request(self.session_id)
        if (self.service._scope_in(db, self.session_id) != self.binding
                or self.project != current(db) or self.base.database != self.service.database
                or request and request.project != self.project):
            raise DataError('SESSION_SCOPE_MISMATCH', '项目或会话范围已变化，请重新核对。')
        require(db, 'session', self.session_id)
        if regression.numerical_flow(name, args):
            self._regression_in(db, name, args)
        else:
            validate_tool_in(db, self.session_id, name)
            check_document(db, args)
        if args.get('run_id'):
            kind = 'training' if name in {'modeling.register','modeling.run'} else 'inference' if name == 'modeling.inference' else 'preprocess' if name.startswith('preprocess.') else None
            if kind:
                require(db, kind, args['run_id'])
        if name == 'datasets.resolve' and re.fullmatch(r'[0-9a-f-]{36}', args.get('query','')):
            require(db, 'cube', args['query'])

    def _check(self, name, args, *, scientific=False, live_references=True):
        if self.resolve(name).policy.hidden:
            raise DataError('OPERATION_NOT_AUTHORIZED', '该工具仅可通过专用入口使用。')
        if name in ('annotations.task','modeling.training_task','modeling.classification_task') and args.get('action')=='cancel':
            raise DataError('OPERATION_NOT_AUTHORIZED','请单独说明要停止的任务，不能用模型参数代替停止指令。')
        from spectrumagent.projects import bind, session_project
        with bind(session_project(self.service.database, self.session_id)), connect_database(self.service.database) as db:
            db.execute('BEGIN')
            self._check_in(db, name, args)
        if self.work and name=='annotations.status_batch':
            if args.get('scope') not in (None,'session'):
                raise _failure('SESSION_SCOPE_MISMATCH','只可汇总当前绑定版本',409)
            for cube in args.get('cube_ids') or args.get('member_ids') or ():
                self.member(cube)
        selecting = name == 'annotations.status_batch' and (args.get('all_same_name') or args.get('select'))
        if selecting and self.online:
            # Only resolve selections against the current attachment, shown
            # catalog or exact page. Selection is not a grant to modify it.
            memory = self.service.store.context(self.session_id)
            if args.get('select') == 'current':
                current = (self.annotation_workspace or {}).get('cube_id')
                valid = current and current == memory.get('selected_cube_id')
            elif args.get('select') == 'members':
                valid = set(args['member_ids']) <= {r['id'] for r in memory.get('dataset_catalog', [])}
            else:
                ref = args.get('selection_ref')
                valid = ref and ref == (memory.get('annotation_selection') or {}).get('selection_ref')
            if not valid or args.get('all_same_name'):
                raise DataError('SESSION_REFERENCE_INVALID', '请先核对当前画布或清单范围。')
        elif selecting:
            from .authorization import annotation_text, current_image, dataset_references, CURRENT, PAGE, MATCHES, DENY, QUESTION
            text = annotation_text(self.user_content).strip(' ，。！!')
            memory = self.service.store.context(self.session_id)
            if self.annotation_original is not None and (self.user_content or '').strip()!=self.annotation_original.strip():
                raise DataError('SESSION_SCOPE_MISMATCH','请直接指定本轮要选择的图片')
            if args.get('all_same_name'):
                explicit = not args.get('select') and re.search(r'(?:全部|所有)(?:的)?同名|同名(?:的)?(?:目录|文件夹)?(?:全部|都)',text)
            elif args['select']=='current':
                explicit = (re.search(CURRENT,text) and re.search(r'选择|选中|只选|仅选',text)
                            and current_image(self.annotation_workspace,memory)
                            and current_image(self.annotation_workspace,memory) == memory.get('selected_cube_id'))
            elif args['select']=='members':
                requested = dataset_references(text,memory.get('dataset_catalog',[]))
                if not requested:
                    requested = [cube for cube,label in self.service.registry.display_names().items()
                                 if cube in text or label and re.search(r'(?<![a-zA-Z0-9_])'+re.escape(label)+r'(?![a-zA-Z0-9_])', text)]
                explicit = re.search(r'选|指定',text) and set(requested)==set(args['member_ids'])
            else:
                from spectrumagent.projects import current
                with connect_database(self.service.database) as db:
                    item = self.service.selections.get(args['selection_ref'],self.session_id,current(db))
                if text!='选择整个导入批次' and item.ref!=(memory.get('annotation_selection') or {}).get('selection_ref'):
                    raise DataError('SESSION_REFERENCE_INVALID','查询页面已更换，请核对最新结果后选择')
                if args['select']=='page':
                    explicit = re.search(PAGE,text) and re.search('选|指定',text) and not re.search(MATCHES,text.replace('全选','选择'))
                else:
                    explicit = not re.search(PAGE,text) and (re.search(MATCHES,text) and re.search('选|指定',text)
                                or text=='选择整个导入批次' and item.origin.kind=='intake' and not item.filters
                                or re.fullmatch(r'(?:选择|选)?(?:全部|所有)',text)
                                or re.search(rf'(?:全部|所有)\s*{len(item.members)}\s*张',text))
            if not explicit or re.search(DENY+'|'+QUESTION+r'|不选|不是|(?<!类)别',text):
                raise DataError('SESSION_SCOPE_MISMATCH','请明确选择一个目录或全部同名目录' if args.get('all_same_name')
                                else '请先明确选择当前页或全部匹配结果')
        from .tools.modeling import MODELING_TOOLS, WRITE_TOOLS
        if name in MODELING_TOOLS:
            cubes = self.base.modeling.reference_members(name, args, owner=self.session_id)
            if self.work:
                for cube in cubes:
                    self.member(cube)
                if name in WRITE_TOOLS and args.get('dataset_version_id') not in (None, self.binding['dataset_version_ref']):
                    raise _failure('SESSION_SCOPE_MISMATCH', '训练版本与会话绑定不一致', 409)
                for item in args.get('items', []):
                    for key, table in [('annotation_version_id', 'annotation_version'), ('preprocess_run_id', 'preprocess_run')]:
                        if item.get(key):
                            actual = self._reference_cube(table, item[key])
                            self.member(actual)
                            if actual != item['cube_id']:
                                raise _failure('SESSION_SCOPE_MISMATCH', '建模成员引用不一致', 409)
            if scientific and (name in WRITE_TOOLS or name == 'modeling.classification_infer'
                               or name == 'modeling.classification_task' and args.get('action') == 'retry'):
                for cube in cubes:
                    if not self.service.availability(cube)['available']:
                        raise _failure('SESSION_MEMBER_UNAVAILABLE', '成员当前不可用', 409)
                    if self.work and (self.engine is None or self.engine.source_identity(cube)[0] != self.member(cube)):
                        raise _failure('SESSION_SOURCE_MISMATCH', '当前源内容与会话绑定不一致', 409)
            return
        if name=='annotations.prepare_batch' and args.get('retry_of'):
            receipt=(self.tasks.receipts.get(args['retry_of']) if self.tasks else None) or (self.batch.receipts.get(args['retry_of']) if self.batch else None)
            if not receipt or receipt.get('owner_session_id')!=self.session_id or receipt.get('owner_boot_id')!=self.service.boot_id:
                raise _failure('SESSION_SCOPE_MISMATCH','不能使用其他会话或已失效的批次回执',409)
        if not self.work:
            if live_references and (args.get('candidate_ref') or args.get('gesture_ref') or args.get('region_id') or isinstance(args.get('geometry'),dict) or (args.get('params') or {}).get('gesture_ref')):
                self._live_reference(args)
            return
        cubes = set()
        def visit(value):
            if isinstance(value, dict):
                direct = value.get('cube_id') or value.get('dataset_id')
                if direct:
                    self.member(direct);cubes.add(direct)
                for key, table in [('run_id','preprocess_run'),('annotation_version_id','annotation_version')]:
                    if value.get(key):
                        actual = self._reference_cube(table,value[key]);self.member(actual);cubes.add(actual)
                        if direct and direct!=actual:
                            raise _failure('SESSION_SCOPE_MISMATCH','引用与目标样品不一致',409)
                if name=='training_mat.export' and value.get('version_id'):
                    actual=self._reference_cube('annotation_version',value['version_id']);self.member(actual);cubes.add(actual)
                    if direct and actual!=direct:
                        raise _failure('SESSION_SCOPE_MISMATCH','标注版本与样品不一致',409)
                for nested in value.values():visit(nested)
            elif isinstance(value,list):
                for nested in value:visit(nested)
        visit(args)
        if name=='annotations.prepare_batch':
            for cube in args.get('cube_ids') or ():
                self.member(cube)
            if not args.get('cube_ids') and args.get('dataset_version_id')!=self.binding['dataset_version_ref']:
                raise _failure('SESSION_SCOPE_MISMATCH','批量版本与会话绑定不一致',409)
        if live_references and (args.get('candidate_ref') or args.get('gesture_ref') or args.get('region_id') or isinstance(args.get('geometry'),dict) or (args.get('params') or {}).get('gesture_ref')):
            self._live_reference(args)
        if scientific and name not in {'datasets.describe','datasets.resolve','datasets.list','annotations.context','annotations.draft_get','preprocess.run_get','annotations.prepare_batch'}:
            for cube in cubes:
                if not self.service.availability(cube)['available']:
                    raise _failure('SESSION_MEMBER_UNAVAILABLE','成员当前不可用',409)
                if self.engine is None or self.engine.source_identity(cube)[0]!=self.member(cube):
                    raise _failure('SESSION_SOURCE_MISMATCH','当前源内容与绑定版本不一致',409)

    def _live_reference(self, args):
        cube=args.get('cube_id')
        if not cube or self.annotations is None:
            raise _failure('SESSION_REFERENCE_INVALID','当前引用不可核验',409)
        state=self.annotations._states.get(cube)
        context=self.service.store.context(self.session_id)
        if state is None:
            raise _failure('SESSION_REFERENCE_INVALID','工作态已失效，请重新准备',409)
        gesture=args.get('gesture_ref') or (args.get('geometry') or {}).get('gesture_ref') or (args.get('params') or {}).get('gesture_ref')
        if gesture and (gesture not in state.gestures or context.get('gesture_ref')!=gesture):
            raise _failure('SESSION_SCOPE_MISMATCH','手势不属于本会话的当前样品',409)
        candidate=args.get('candidate_ref')
        if candidate:
            sam = getattr(self.annotations, 'sam_engine', None)
            if sam is not None:
                with connect_database(self.service.database) as db:
                    row = db.execute('SELECT owner_session,status FROM annotation_sam_candidate WHERE ref=? AND cube_id=?', (candidate,cube)).fetchone()
                if row is not None:
                    if row[0] != self.session_id or context.get('candidate_ref') != candidate or row[1] not in ('pending','accepted'):
                        raise _failure('SESSION_SCOPE_MISMATCH','候选不属于本会话的当前样品',409)
                    return
            preview=getattr(self.annotations,'_orchestration_previews',{}).get(candidate)
            actual=next((c for c in state.candidates if c.get('candidate_ref')==candidate),None)
            if not (preview and preview.get('cube_id')==cube or actual) or context.get('candidate_ref')!=candidate or not self.owns_candidate(candidate):
                raise _failure('SESSION_SCOPE_MISMATCH','候选不属于本会话的当前授权',409)
        region=args.get('region_id')
        if region and not any(r.get('region_id')==region for r in json.loads(state.document_json).get('regions',[])):
            raise _failure('SESSION_REFERENCE_INVALID','区域不属于当前样品',409)

    def owns_candidate(self, reference):
        with connect_database(self.service.database) as db:
            if getattr(self.annotations, 'sam_engine', None) is not None:
                if db.execute('SELECT 1 FROM annotation_sam_candidate WHERE ref=? AND owner_session=?', (reference,self.session_id)).fetchone():
                    return True
            return bool(db.execute("SELECT 1 FROM agent_step WHERE session_id=? AND tool='annotations.propose' AND status='ok' AND json_extract(result_summary,'$.candidate_ref')=? LIMIT 1",(self.session_id,reference)).fetchone())

    def effective_arguments(self, name, args, *, live_references=True):
        result=dict(args)
        if name=='preprocess.run_batch' and result.get('items'):
            result['items']=[dict(item) for item in result['items']]
            with connect_database(self.service.database) as db:
                for item in result['items']:
                    if item.get('cube_id') and item.get('annotation_version_no') is not None and not item.get('annotation_version_id'):
                        row=db.execute('SELECT id FROM annotation_version WHERE cube_id=? AND version_no=?',
                                       (item['cube_id'],item['annotation_version_no'])).fetchone()
                        if row:item['annotation_version_id']=row[0]
        for key in ('cube_id','dataset_id'):
            if result.get(key) and self.catalogue_version==2 and self.service.registry is not None:
                self.service.registry.get(result[key])
        if name=='annotations.propose':
            context=self.service.store.context(self.session_id)
            grant = self.service.authorization_records.get(self.annotation_grant) or {}
            if not result.get('method'):
                result['method'] = 'diffusion' if 'diffuse' in grant.get('operations',()) else 'sam'
            if context.get('selected_cube_id') == result.get('cube_id'):
                if not result.get('gesture_ref'):
                    result['gesture_ref'] = grant.get('gesture_ref')
                if result.get('method') == 'sam' and not result.get('view_ref'):
                    result['view_ref'] = grant.get('view_ref')
        if self.work and name=='annotations.prepare_batch' and not result.get('cube_ids') and result.get('dataset_version_id') is None:
            result['dataset_version_id']=self.binding['dataset_version_ref']
        self._check(name,result,live_references=live_references)
        return result

    def draft_fact(self, draft_id=None):
        """Only identity and source. Never call create to discover a draft."""
        from spectrumagent import projects
        with projects.bind(projects.session_project(self.service.database, self.session_id)), connect_database(self.service.database) as db:
            if draft_id is None:
                row = db.execute("SELECT draft_id FROM recipe_current_draft WHERE owner_session_id=?",
                                 (self.session_id,)).fetchone()
                if not row:
                    return None
                draft_id = row[0]
            return self._draft_in(db, draft_id)

    def _draft_in(self, db, draft_id):
        from spectrumagent import projects
        row = db.execute("SELECT source_recipe_version_id FROM recipe_draft WHERE draft_id=? AND owner_session_id=?",
                         (draft_id, self.session_id)).fetchone()
        if row is None:
            raise DataError('DRAFT_NOT_FOUND', '配方草稿不存在或不属于当前会话')
        if row[0]:
            projects.require(db, 'recipe_version', row[0])
        return DraftFact(draft_id, row[0])

    def recipe_source(self, recipe_id):
        from spectrumagent import projects
        with projects.bind(projects.session_project(self.service.database, self.session_id)), connect_database(self.service.database) as db:
            projects.require(db, 'recipe', recipe_id)
            row = db.execute("SELECT id FROM preprocess_recipe_version WHERE recipe_id=? ORDER BY version_no DESC LIMIT 1",
                             (recipe_id,)).fetchone()
            if not row:
                raise DataError('RECIPE_VERSION_NOT_FOUND', '配方版本不存在')
            return row[0]

    def _task_grant(self, args):
        """Read server metadata only. The task service rechecks ownership at dispatch."""
        if self.tasks is None:
            raise DataError('TOOL_NOT_IMPLEMENTED', '后台任务服务未就绪')
        task = args['task_id']
        if args['action'] != 'get':
            self.service.require_active(self.session_id,self.annotation_epoch)
        if args['action'] != 'get' and not self.online:
            from .authorization import annotation_text, explicit_scope, QUESTION
            text = annotation_text(self.user_content)
            pattern = {'retry_failed':r'重试|重新准备|重新生成', 'continue_remaining':r'继续|恢复',
                       'cancel':r'取消|停止|终止'}[args['action']]
            owned = self.tasks.context(self.session_id)
            if (self.annotation_original is not None and self.annotation_original!=self.user_content
                    or not re.search(pattern,text)
                    or task not in text and not re.search('超像素|分割任务|准备任务|失败项|未完成项',text)
                    or re.search('自动标注|训练|推理|预处理|提取|配方|导入|映射',text)
                    or re.search(QUESTION+r'|不要|不用|别再|不再|禁止|暂不|先不|不重试|不继续|不取消|不停止|别(?:重试|继续|取消|停止)|查看|查询',text)
                    or explicit_scope(text) or re.search(r'(?<![a-z0-9])D\d+(?![a-z0-9])|第.{1,5}张|指定图片|这几张',text,re.I)
                    or task not in text and (len(owned)!=1 or owned[0]['task_id']!=task)):
                raise DataError('OPERATION_NOT_AUTHORIZED','请在原超像素任务卡明确选择要执行的操作')
        receipt = self.tasks.receipts.get(task)
        if not receipt:
            expired = getattr(self.tasks, 'expired', None)
            if isinstance(expired, set) and (self.session_id, task) in expired:
                raise DataError('TASK_EXPIRED', '任务明细已过期，不会自动重新执行')
            raise DataError('TASK_NOT_FOUND', '任务不存在、已过期或不属于本会话')
        grant = receipt.get('grant') or {}
        if (receipt.get('owner_session_id', grant.get('session_id')) != self.session_id
                or receipt.get('owner_boot_id', self.service.boot_id) != self.service.boot_id):
            raise DataError('TASK_NOT_FOUND', '任务不存在、已过期或不属于本会话')
        if grant.get('session_id') != self.session_id:
            raise DataError('OPERATION_NOT_AUTHORIZED', '任务授权不属于本会话')
        if self.work:
            for member in receipt.get('members', ()):
                self.member(member['cube_id'])
        if args['action'] in {'retry_failed', 'continue_remaining'} and (
                grant.get('boot_id', self.service.boot_id) != self.service.boot_id
                or grant.get('status') in {'invalid', 'revoked'}
                or 'operations' in grant and 'prepare' not in grant['operations']):
            raise DataError('OPERATION_NOT_AUTHORIZED', '原任务准备授权已失效')
        return grant

    def preflight_group(self, calls):
        require_agent_access(call['name'] for call in calls)
        for call in calls:
            if self.resolve(call['name']).policy.hidden:
                raise DataError('OPERATION_NOT_AUTHORIZED', '该工具仅可通过专用入口使用。')
        state=self.service.store.context(self.session_id)
        # 2026-11-13 ruling: a global session is global. The visible workspace
        # is only the UI's current canvas target, never a boundary on which
        # dataset a tool may address. Scope, live references and per-cube
        # consent are still checked for the whole group before any handler runs.
        effective = []
        for call in calls:
            name = call['name']
            raw = self.validated_arguments(name, call['arguments'])
            refused=(call['name']=='annotations.apply_candidate' and call['arguments'].get('candidate_ref')
                     and call['arguments']['candidate_ref']==state.get('rejected_candidate_ref'))
            args=self.effective_arguments(name,raw,live_references=not refused)
            self._check(name, args, scientific=not refused, live_references=not refused)
            self.authorize_annotation(name, args)
            self.check_preprocess_discovery(name, args)
            if name == 'annotations.task':
                self._task_grant(args)
            if name.startswith('preprocess.') and args.get('draft_id'):
                self.draft_fact(args['draft_id'])
            effective.append(args)
        return effective

    def validated_arguments(self, name, arguments):
        from .tool_policy import validated_arguments
        return validated_arguments(self, name, arguments)

    def hydrate(self, state):
        state=dict(state)
        review = state.get('annotation_review') or {}
        live = self.service.annotation_dialogue.get(self.session_id)
        pending = live.peek() if live else None
        if review.get('review_ref') and (not pending or pending.ref!=review['review_ref']):
            state.pop('annotation_review',None)
        from spectrumagent import projects
        with connect_database(self.service.database) as db:
            for key in ('annotation_selection','annotation_chosen'):
                if key in state:
                    try:
                        self.service.selections.peek(state[key]['selection_ref'], self.session_id, projects.current(db))
                    except (DataError, KeyError, TypeError):
                        state.pop(key, None)
                        if key=='annotation_chosen' or not state.get('annotation_chosen'):
                            state['annotation_scope_expired'] = True
                            state['scope_notice'] = '旧图片范围已失效，请重新查询'
            old_catalog = state.get('dataset_catalog') or []
            if any(not projects.owned(db, 'cube', row['id']) for row in old_catalog):
                state.pop('dataset_catalog', None)
                state.pop('catalogs', None)
                state['scope_notice'] = '数据归属已变化，旧编号与确认需重新核对'
            if state.get('selected_cube_id') and not projects.owned(db, 'cube', state['selected_cube_id']):
                for key in ('selected_cube_id','task_target','operation_authorization','gesture_ref','candidate_ref','recipe_version_id'):
                    state.pop(key, None)
        if self.tasks:
            # Refresh accepted background work at each user turn. A stale
            # "accepted" receipt is not the current completion state.
            state['background_tasks'] = self.tasks.context(self.session_id)
        record = self.service.authorization_records.get((state.get('operation_authorization') or {}).get('authorization_id'))
        if record and state.get('task_target'):
            state['task_target'] = {**state['task_target'], 'identity_status': record['status']}
            if record['verified_targets']:
                state['task_target']['task_target_id'] = next(reversed(record['verified_targets']))
        state['session_scope']={'kind':self.binding['scope_kind'],
                                'dataset_version_id':self.binding['dataset_version_ref'],
                                'member_count':self.binding['member_count']}
        if not self.work:
            with connect_database(self.service.database) as db:
                ids = ([r[0] for r in db.execute('SELECT id FROM dataset_registry WHERE project_id=?',
                                                (projects.current(db),))] if self.service.registry is not None else [])
            counts = self.service._counts(self.session_id, False, self.binding, ids)
            from spectrumagent.projects import session_project
            state['session_scope'].update(kind='global', scope='project', project_id=session_project(self.service.database, self.session_id), total=counts['total_members'],
                member_count=counts['total_members'],
                available_members=counts['available_members'], availability_status=counts['availability_status'])
            if self.service.registry is not None:
                from .tools.workflows import dataset_catalog
                state['current_datasets']=dataset_catalog(self.service.registry)
            return state
        # Scope is read from its table every time, never from context keys.
        rows=self.service.members(self.session_id,limit=20)['members']
        summary=self._catalog(rows)
        summary.update(dataset_count=self.binding['member_count'],count=self.binding['member_count'],truncated=len(rows)<self.binding['member_count'])
        state=memory.observe(state,'datasets.list',{},summary)
        selected=state.get('selected_cube_id')
        if selected:
            self.member(selected)
        return state

    def defer_context(self, content):
        """Discovery can still end in a pure read. Preserve explicit grants and refusals."""
        if self.online:
            return True
        from .authorization import annotation_intent
        from .preprocess_authorization import requested
        return bool(content and self.workflow_bound and (
            self.annotation_delegate == 'other' or not any(annotation_intent(content)) and not requested(content)))

    def check_workspace(self, workspace, *, bind=True):
        if workspace and workspace.get('cube_id'):
            if self.service.registry:
                self.service.registry.get(workspace['cube_id'])
                if bind:
                    self.service.remember_canvas(self.session_id, workspace['cube_id'])
            if self.work:self.member(workspace['cube_id'])
            if workspace.get('candidate_ref'):
                sam = getattr(self.annotations, 'sam_engine', None)
                if sam is None:
                    raise _failure('SESSION_REFERENCE_INVALID','SAM 候选服务不可用',409)
                if bind:
                    sam.bind(workspace['cube_id'], workspace['candidate_ref'], self.session_id)
                else:
                    candidate = sam.candidate(workspace['cube_id'], workspace['candidate_ref'])
                    if candidate[3] != 'pending' or candidate[4] not in (None, self.session_id):
                        raise _failure('SESSION_SCOPE_MISMATCH', '该候选不属于当前对话或已失效', 409)
            if workspace.get('gesture_ref'):
                state=self.annotations._states.get(workspace['cube_id']) if self.annotations else None
                if not state or workspace['gesture_ref'] not in state.gestures:
                    raise _failure('SESSION_REFERENCE_INVALID','画布手势已失效，请重新点选',409)

    def check_preprocess_discovery(self, name, args):
        """An explicitly selected workspace batch must still match every input."""
        if name == 'workspace.preprocess':
            from .preprocess_authorization import selected_inputs, workspace_inputs
            confirmed = selected_inputs(self.service.store.context(self.session_id), self.user_content or '')
            if confirmed:
                with connect_database(self.service.database) as db:
                    db.execute('BEGIN')
                    actual = workspace_inputs(db, args)
                if sorted(actual, key=lambda item: item['cube_id']) != sorted(confirmed, key=lambda item: item['cube_id']):
                    raise DataError('PREPROCESS_REFERENCES_REQUIRED', '样品或版本与明确确认的范围不一致，请重新核对。')
            return
    @staticmethod
    def _catalog(rows, *, start=1):
        result={'dataset_count':len(rows),'count':len(rows),'truncated':False}
        for i,m in enumerate(rows,start):
            result.update({f'dataset_{i}_id':m['cube_id'],f'dataset_{i}_ref':m['ref'],f'dataset_{i}_name':m['display_name'],f'dataset_{i}_available':m['available']})
        return result

    def invoke(self, name, arguments):
        if getattr(self, 'control', None):
            self.control.check_goal()
        from spectrumagent.projects import bind, session_project
        with bind(session_project(self.service.database, self.session_id)):
            return self._invoke_project(name, arguments)

    def invoke_reference(self, registry, name, args):
        from .tool_policy import REFERENCE_POLICIES
        from .step_plan import current_request
        from .tool_context import dispatch
        from .observations import digest
        from .model_views import receipt
        tool = registry.resolve(name)
        live = current_request(self.session_id)
        if (not self.workflow_bound or not registry.workflow_bound or not live or not live.control
                or live.control is not self.control or self.request_id != live.control.request_id
                or tool.policy is not REFERENCE_POLICIES.get(name)
                or self.work and tool.policy.scope == 'global'):
            raise DataError('OPERATION_NOT_AUTHORIZED','引用请求已失效')
        self.control.begin('tool')
        with connect_database(self.service.database) as db:
            db.execute('BEGIN')
            self._check_in(db,name,args)
        token = dispatch.set((self,Caller.MODEL,name,digest(args)))
        try:
            self._authorize_execution(tool,args,args)
            result = registry._invoke(tool,args)
            public = receipt(name,result)
            if not public or public.get('status')=='unavailable':
                raise DataError('TOOL_RESULT_INVALID','无法核验引用回执')
            return public
        finally:
            dispatch.reset(token)

    def _invoke_project(self, name, arguments):
        if name == 'annotations.status_batch':
            from spectrumagent.annotation.mapping_store import preview_lock
            with preview_lock:
                self.service.require_active(self.session_id,self.annotation_epoch)
                return self._invoke_checked(name, arguments)
        return self._invoke_checked(name, arguments)

    def _authorize_execution(self, tool, arguments, args):
        from .step_plan import current_request
        from .observations import digest
        from .tool_context import dispatch, draft_binding
        source = dispatch.get()
        caller = Caller.INTERNAL
        if source is not None:
            tools, caller, name, proposed = source
            if tools is not self or name != tool.name or proposed != digest(arguments):
                raise DataError('OPERATION_NOT_AUTHORIZED', '调用与当前请求不匹配。')
            if tool.policy.count_as == 'draft' and not args.get('draft_id') and draft_binding.get() is None:
                raise DataError('DRAFT_BINDING_CHANGED', '草稿绑定已失效，请重新核对。')
        if tool.policy.numerical:
            # Proposal and plan approval cannot dispatch a numerical handler.
            # The domain repeats this check under its INSERT transaction.
            with connect_database(self.service.database) as db:
                regression.require_numerical(db, self.session_id, current_request(self.session_id),
                                             tool.name, self.validate(tool.name, args))
        return tool.policy.authorize(caller, args), caller

    def _invoke_checked(self, name, arguments):
        if getattr(self, 'control', None) is not None:
            self.control.begin('tool')
        raw=self.validated_arguments(name, arguments)
        args=self.effective_arguments(name,raw)
        self._check(name,args,scientific=True)
        tool = self.resolve(name)
        access, caller = self._authorize_execution(tool, arguments, args)
        grant = self.authorize_annotation(name, args)
        self.check_preprocess_discovery(name,args)
        annotation_target = None
        if name == 'annotations.task':
            grant = self._task_grant(args)
            action=args['action']
            if action in {'get','cancel'}:
                row=(self.tasks.cancel if action=='cancel' else self.tasks.view)(self.session_id,args['task_id'])
                return {k:row.get(k) for k in ('task_id','task_status','phase','total','cancel_requested')} | {
                    'count_'+k:v for k,v in row['counts'].items()}
            self.tasks.view(self.session_id,args['task_id'])
            return self.tasks.retry(self.session_id,args['task_id'],self.request_id or self.call_identity,
                                    grant,'failed' if action=='retry_failed' else 'remaining')
        if grant and name not in ('annotations.prepare_batch','annotations.open','workspace.save_annotation') and not (
                name == 'annotations.propose' and not args.get('gesture_ref') or self.tasks and name=='annotations.prepare'):
            from .authorization import AnnotationAuthorization
            annotation_target = AnnotationAuthorization(self.service).verify_target(grant, self.engine, args['cube_id'])
        if self.tasks and name == 'annotations.prepare':
            def prepare_one():
                from .authorization import AnnotationAuthorization
                cube = args['cube_id']
                if 'prepare' not in grant['operations']:
                    raise DataError('OPERATION_NOT_AUTHORIZED', '分割授权已撤销')
                target = AnnotationAuthorization(self.service).verify_target(grant, self.engine, cube)
                result = self.base._invoke(tool, args)
                return {**result,'task_target_id':target}
            return self.tasks.run_sync(prepare_one)
        if self.tasks and name == 'annotations.prepare_batch':
            if args.get('retry_of') in self.tasks.receipts:
                return self.tasks.retry(self.session_id, args['retry_of'], self.request_id or self.call_round['id'], grant)
            ids = args.get('cube_ids')
            if args.get('retry_of') and not ids:
                parent = self.batch.receipts.get(args['retry_of']) if self.batch else None
                if parent:
                    ids = [item['cube_id'] for item in parent['items'] if item['status'] != 'ready']
                    if not ids:
                        raise DataError('NOTHING_TO_RETRY', '父批次没有未就绪成员')
                    grant['expected_content_hashes'].update({m['cube_id']:m['content_hash'] for m in parent['members'] if m['cube_id'] in ids})
            if not ids and args.get('dataset_version_id'):
                ids = [m['cube_id'] for m in self.service.versions.get_frozen(args['dataset_version_id'])['members']]
            # Stable ordinal within this user turn, independent of provider call ID.
            slot = sum(1 for s in self.service.store.steps(self.session_id)
                       if self.call_round and s['round_id'] in {r['id'] for r in self.service.store.turn_rounds(self.session_id, self.call_round.get('turn_id') or self.call_round['id'])})
            return self.tasks.submit(self.session_id, self.request_id or self.call_round['id'], ids, grant, slot=slot, retry_of=args.get('retry_of'))
        from .tools.modeling import MODELING_TOOLS
        if name in MODELING_TOOLS:
            allowed = {r['cube_id'] for r in self.service._members(self.session_id)} if self.work else None
            from .tool_context import owner_session
            from spectrumagent.preprocess import submissions
            token = owner_session.set(self.session_id)
            try:
                turn = (self.call_round.get('turn_id') or self.call_round['id']) if self.call_round else None
                if turn:
                    slot, found = 0, False
                    for round_ in self.service.store.turn_rounds(self.session_id, turn):
                        for planned in json.loads(round_['calls_json']):
                            if round_['id'] == self.call_round['id'] and self.call_identity == round_['id'] + ':' + planned['id']:
                                found = True; break
                            slot += 1
                        if found: break
                    reference, source = submissions.conversation_submission(self.service.database, self.session_id, turn, self.request_id or turn)
                    submission = submissions.Submission(reference, str(slot), self.session_id, source)
                else:
                    submission = submissions.explicit_submission(owner=self.session_id)
                with submissions.execution_context(submission):
                    result = self.base.modeling.invoke(name, self.validate(name, args),
                        provenance=self.modeling_provenance(), allowed_cubes=allowed)
            finally:
                owner_session.reset(token)
            # Modeling owns its reference domain; never interpret a training ID
            # as preprocess_run, or update canvas/selection from a model result.
            return result
        if name=='annotations.propose' and not args.get('gesture_ref'):
            return {'cube_id':args['cube_id'],'status':'need_seed','class_code':args.get('class_code'),
                    'detail':'本会话没有有效种子，请在画布重新指认；共享草稿不继承其他会话手势。'}
        if self.work and name=='datasets.list':
            if 'offset' in args:
                offset = args['offset']
                page = self.service.members(self.session_id, after=offset, limit=args['limit'])
                rows = page['members']
                total = self.binding['member_count']
                return {**self._catalog(rows, start=offset+1), 'dataset_count':total, 'count':total,
                        'offset':offset, 'page_count':len(rows), 'next_offset':page['next_after'],
                        'truncated':page['next_after'] is not None}
            rows=self.service.members(self.session_id,limit=20)['members']
            return {**self._catalog(rows),'dataset_count':self.binding['member_count'],'count':self.binding['member_count'],'truncated':len(rows)<self.binding['member_count']}
        if self.work and name=='datasets.resolve':
            q=args['query'].strip().casefold()
            ordinal=re.fullmatch(r'(?:d|第)?(\d+)(?:个|项|个数据集)?',q)
            words={'第一项':1,'第一个':1,'第一个数据集':1,'第二项':2,'第二个':2,'第二个数据集':2,
                   '第三项':3,'第三个':3,'第三个数据集':3,'第一':1,'第二':2,'第三':3}
            ordinal_number=int(ordinal[1]) if ordinal else words.get(q,-1)
            with connect_database(self.service.database) as db:
                found=db.execute("SELECT m.ordinal,m.cube_id,json_extract(r.payload,'$.name') FROM agent_session_member m LEFT JOIN dataset_registry r ON r.id=m.cube_id WHERE m.session_id=? AND (m.ordinal=? OR m.cube_id=? OR substr(m.cube_id,1,?)=? OR lower(json_extract(r.payload,'$.name'))=?) ORDER BY m.ordinal LIMIT 51",(self.session_id,ordinal_number,q,len(q),q,q)).fetchall()
            from spectrumagent.api.registry import safe_name
            rows=[{'cube_id':cube,'ref':'D'+str(i),'display_name':safe_name(name) if name else '缺失样品','available':self.service.availability(cube)['available']} for i,cube,name in found]
            exact=[m for m in rows if q in {m['cube_id'].casefold(),m['display_name'].casefold()}]
            matches=exact or [m for m in rows if m['ref']=='D'+str(ordinal_number)]
            if not matches:matches=[m for m in rows if m['cube_id'].startswith(q) or m['display_name'].casefold().startswith(q)]
            if len(matches)==1:
                m=matches[0]
                return {'status':'resolved','cube_id':m['cube_id'],'display_name':m['display_name'],'dataset_ref':m['ref'],'available':m['available']}
            return {'status':'ambiguous' if matches else 'not_found','match_count':len(matches)}
        from .tool_context import experiment_inputs, owner_session, owner_turn, request_control, selection_store, preprocess_review
        review = None
        if name == 'workspace.preprocess' and (self.call_round or {}).get('status') in {'plan_check', 'human_check'}:
            review = (self.session_id, self.call_identity)
        from .experiment_authorization import CSV_EDITS, Edit, verify_csv_target, verify_review
        owner = self.session_id
        target = getattr(self, 'training_target', None)
        if target and (name in CSV_EDITS or name in {'experiments.draft_get', 'experiments.inspect',
                                                                   'experiments.session_summary'}
                       or name == 'experiments.request_run' and args.get('flow') == 'training'):
            from .step_plan import current_request
            self.service.require_active(self.session_id, self.annotation_epoch)
            request = current_request(self.session_id)
            if not request or request.draft_target != target or request.control is not self.control:
                raise DataError('OPERATION_NOT_AUTHORIZED', '无法核实新方案的来源请求。')
            if name not in CSV_EDITS:
                with connect_database(self.service.database) as db:
                    record = self.experiment_dialogue._read(target, db)
                    if not record:
                        raise DataError('OPERATION_NOT_AUTHORIZED', '新方案不可用。')
                    verify_csv_target(db, self, target, record['revision'])
            owner = target
        review_token = preprocess_review.set(review)
        token = owner_session.set(owner)
        turn = (self.call_round.get('turn_id') or self.call_round['id']) if self.call_round else None
        turn_token = owner_turn.set(turn)
        control_token = request_control.set(getattr(self, 'control', None))
        selection_token = selection_store.set(self.service.selections)
        try:
            from spectrumagent.preprocess import submissions
            if self.call_round is None or name not in {
                    'workspace.preprocess', 'preprocess.recipe_create', 'preprocess.recipe_ensure', 'preprocess.draft_save'}:
                submission = submissions.explicit_submission(owner=self.session_id, source='conversation_explicit')
            else:
                turn = self.call_round.get('turn_id') or self.call_round['id']
                rounds = self.service.store.turn_rounds(self.session_id, turn)
                # Stable position in the server-persisted plan; provider call IDs
                # are used only to locate that position, never as commit identity.
                slot = 0
                found = False
                for round_ in rounds:
                    for planned in json.loads(round_['calls_json']):
                        if round_['id'] == self.call_round['id'] and self.call_identity == round_['id'] + ':' + planned['id']:
                            found = True
                            break
                        slot += 1
                    if found:
                        break
                reference, source = submissions.conversation_submission(self.service.database, self.session_id, turn,
                                                                        self.request_id or turn)
                submission = submissions.Submission(reference, str(slot), self.session_id, source)
            with submissions.execution_context(submission):
                inputs = experiment_inputs.get()
                if access is Access.EDIT:
                    edit = getattr(inputs, 'edit', None)
                    if (not isinstance(edit, Edit) or inputs.owner != owner or edit.owner != owner
                            or edit.dialogue is not self.experiment_dialogue or edit.ui != (caller is Caller.BUTTON)):
                        raise DataError('OPERATION_NOT_AUTHORIZED', '缺少本次实验编辑的独立授权。')
                    edit.consume(self, name, args)
                if access in (Access.INSPECT, Access.REQUEST):
                    verify_review(self, owner, inputs, args)
                if inputs is not None and inputs.owner == owner and tool.policy.experiment:
                    # A failed or unpresented call cannot lend its check to a later edit.
                    inputs.preflight = None
                    if restart := inputs.bind(name, args):
                        return restart
                from .tool_context import observation_request
                request = observation_request.get()
                if request and request[1]:
                    from . import observations
                    machine, inquiry = request
                    if machine.tools is not self:
                        observations.deny('scope')
                    inquiry.validate(name, args, self.annotation_original or '')
                    if inquiry.tool and inquiry.topic not in ('workspace','draft','inference_draft','session') and name != observations.TASKS:
                        # Resolve historical targets locally, never through latest-only handlers.
                        from .task_query import read
                        result = read(machine, inquiry)
                        if name == observations.ANNOTATION and result.get('query_binding'):
                            result['filter_binding'] = observations.digest(args)
                        return result
                    observations.verify(machine, inquiry)
                if getattr(self, 'control', None):
                    self.control.check_goal()
                result = self.base._invoke(tool, args)
                if request and request[1]:
                    observations.verify(machine, inquiry)
        finally:
            preprocess_review.reset(review_token)
            selection_store.reset(selection_token)
            request_control.reset(control_token)
            owner_turn.reset(turn_token)
            owner_session.reset(token)
        if name=='annotations.context':
            context=self.service.store.context(self.session_id)
            # A shared draft read cannot grant another session's canvas consent.
            if result.get('last_gesture_ref')!=context.get('gesture_ref'):
                result={k:v for k,v in result.items() if not k.startswith('last_gesture_')}
            if result.get('latest_candidate_ref') and not self.owns_candidate(result['latest_candidate_ref']):
                result={k:v for k,v in result.items() if not k.startswith('latest_candidate_')}
        if self.work:
            expected=args.get('cube_id') or args.get('dataset_id')
            if expected and result.get('cube_id',result.get('dataset_id',expected))!=expected or any(
                    args.get(k) and result.get(k) and args[k]!=result[k] for k in ('run_id','annotation_version_id','recipe_version_id','dataset_version_id')):
                raise _failure('SESSION_RESULT_SCOPE_MISMATCH','工具已返回但结果与有效输入不一致；未更新样品，未宣称回滚',409)
            for key,value in result.items():
                if value and (key in {'cube_id','dataset_id','open_cube_id'} or re.fullmatch(r'(?:item|run|example)_\d+_cube_id',key)):
                    try:self.member(value)
                    except Exception:
                        raise _failure('SESSION_RESULT_SCOPE_MISMATCH','工具已返回但结果目标越界；未更新当前样品，既有副作用未宣称回滚',409) from None
                table=('preprocess_run' if key=='run_id' or re.fullmatch(r'(?:item|run)_\d+_run_id',key) else
                       'annotation_version' if key=='annotation_version_id' or re.fullmatch(r'(?:item|run)_\d+_annotation_version_id',key)
                       or key=='version_id' and name=='annotations.draft_confirm' else None)
                if value and table:
                    try:
                        actual=self._reference_cube(table,value);self.member(actual)
                        if expected and actual!=expected:raise ValueError()
                    except Exception:
                        raise _failure('SESSION_RESULT_SCOPE_MISMATCH','工具已返回但产出引用归属不一致；未更新上下文，未宣称回滚',409) from None
        if name=='annotations.prepare_batch':
            if result.get('batch_ref') and self.batch:
                self.batch.receipts[result['batch_ref']]['owner_session_id']=self.session_id
                self.batch.receipts[result['batch_ref']]['owner_boot_id']=self.service.boot_id
            if self.work and not raw.get('dataset_version_id'):
                result={**result,'binding_source':'session_scope','original_dataset_version_id':None,'effective_dataset_version_id':args['dataset_version_id']}
        return {**result, 'task_target_id': annotation_target} if annotation_target else result
