"""One submission contract for typed mode choices and structured UI actions."""
from spectrumagent.data import DataError
from .sessions import digest
from .authorization import AnnotationAuthorization


def flow_receipt(state, request_id, cube_ids, mode):
    fingerprint = digest({'cube_ids': cube_ids, 'mode': mode})
    old = state.get('annotation_flow_request')
    if old and old['request_id'] == request_id:
        if old['fingerprint'] != fingerprint:
            raise DataError('IDEMPOTENCY_CONFLICT', '模式请求 ID 已被占用')
        return fingerprint, old['response']
    return fingerprint, None


def submit_flow(service, tasks, sid, request_id, cube_ids, mode, state, grant=None):
    if tasks is None:
        raise DataError('TOOL_NOT_IMPLEMENTED', '分割服务不可用')
    fingerprint, prior = flow_receipt(state,request_id,cube_ids,mode)
    if prior:
        return prior
    service.require_active(sid)
    authorizer = AnnotationAuthorization(service)
    target = authorizer.pending_target(sid,state)
    if state.get('annotation_pending_target') and not target:
        raise DataError('TASK_TARGET_REQUIRED','原标注范围已失效，请重新选择')
    if mode not in ('all','per_image') or not cube_ids or (
            target and target['cube_ids'] and target['cube_ids']!=list(cube_ids)):
        raise DataError('TASK_TARGET_REQUIRED','生成方式或成员顺序与本轮选择不一致，请重新选择')
    if grant is None:
        # Only the structured mode endpoint supplies the user's explicit list.
        text = '提前批量生成' if mode=='all' else '逐张生成'
        authorizer.capture(sid,text,None,request_id,state,selected_cube_ids=tuple(cube_ids))
        target = authorizer.pending_target(sid,state)
        grant = service.authorization_records.get((state.get('operation_authorization') or {}).get('authorization_id'))
    if (not grant or not target or target['target_id'] != grant['target_selection_id']
            or grant['source_request_id']!=request_id or grant['cube_ids'] != list(cube_ids)):
        raise DataError('TASK_TARGET_REQUIRED','原标注范围已失效，请重新选择')
    authorizer.check_scope(grant,cube_ids,{})
    ids = cube_ids if mode == 'all' else cube_ids[:1]
    accepted = tasks.submit(sid, request_id, ids, grant)
    response = {**accepted, 'mode': mode, 'flow_id': grant['authorization_id'], 'member_count': len(cube_ids)}
    service.flow_requests[(sid, request_id)] = response
    state['annotation_flow_request'] = {'request_id': request_id, 'fingerprint': fingerprint,
        'authorization_id': grant['authorization_id'], 'mode': mode, 'response': response}
    if (state.get('pending_clarify') or {}).get('kind') == 'dataset':
        state.pop('pending_clarify', None)
    service.store.save_context(sid, state)
    return response


def flow_reply(response):
    return {
        'content': ('已选择提前生成全部，超像素任务已受理。' if response['mode'] == 'all'
                    else '已选择逐张生成，首张超像素准备任务已受理。'),
        'step_count': 0, 'task_result': 'working', 'annotation_task_id': response['task_id'],
        'annotation_flow_id': response['flow_id'], 'annotation_mode': response['mode'],
        'annotation_member_count': response['member_count'],
    }
