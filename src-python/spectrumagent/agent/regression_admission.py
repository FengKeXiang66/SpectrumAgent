"""Read-only guards, also used on the connection owning the regression claim."""
from backend.database import connect_database
from spectrumagent import projects
from spectrumagent.data import DataError
from . import step_plan


DIRECT = 'modeling.regress'
EXECUTE = 'modeling.regression_plan_execute'
UNBOUND = object()


def require_session(db, sid):
    projects.require(db, 'session', sid)
    # The request binds the original project. Check the desktop selection too,
    # since the bound context alone cannot detect a switch during preparation.
    if not db.execute("""SELECT 1 FROM agent_session s
            JOIN desktop_project p ON p.singleton=1 AND p.project_id=s.project_id
            JOIN agent_session_scope g ON g.session_id=s.id
            LEFT JOIN agent_session_archive a ON a.session_id=s.id
            WHERE s.id=? AND g.scope_kind='global' AND a.session_id IS NULL""", (sid,)).fetchone():
        raise DataError('SESSION_SCOPE_MISMATCH', '需要当前项目的有效全局会话')
    return step_plan.current_request(sid)


def released_step(db, sid, request, expected=UNBOUND):
    """Only new submissions need a released step. None pins absence."""
    current = step_plan.read_in(db, sid)
    if ((request is not None and request.record != current)
            or (expected is not UNBOUND and expected != current)):
        raise DataError('PLAN_STEP_BOUNDARY', '逐步计划已变化，请核对当前步骤后再确认。')
    step_plan.validate_regression(current)
    if request is not None and request.control is not None:
        request.control.check()
    return current


def require_numerical(db, sid, request, name, args):
    # Only the native approval path can claim this round. The server step id
    # and validated arguments, not the provider call id, identify the check.
    row = request and request.check_id and db.execute("""
        SELECT s.arguments_json FROM agent_step s JOIN agent_round r ON r.id=s.round_id
        WHERE s.id=? AND s.session_id=? AND r.session_id=s.session_id AND s.tool=?
          AND r.status='running' AND s.status='human_check_pending'
        """, (request.check_id, sid, name)).fetchone()
    if not row or type(args).model_validate_json(row[0]) != args:
        raise DataError('INVALID_REQUEST', '请核对并确认本次回归训练的数值卡。')


def preflight_direct(db, sid, values, *, numerical=None, expected=UNBOUND):
    request = require_session(db, sid)
    if numerical is not None:
        require_numerical(db, sid, request, DIRECT, numerical)
    projects.check_document(db, values)
    return released_step(db, sid, request, expected)


def direct_claim(database, sid, args):
    """Check before input preparation and return a guard for the INSERT."""
    values = args.model_dump()
    with connect_database(database) as db:
        db.execute('BEGIN')
        request = step_plan.current_request(sid)
        record = preflight_direct(db, sid, values, numerical=args)

    def claim(db):
        if step_plan.current_request(sid) is not request:
            raise DataError('PLAN_STEP_BOUNDARY', '回归训练请求已变化，请重新确认。')
        preflight_direct(db, sid, values, numerical=args, expected=record)

    return claim
