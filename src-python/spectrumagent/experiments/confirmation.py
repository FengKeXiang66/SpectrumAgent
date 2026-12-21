"""Closed, whole-message grammar for explicit text approvals."""
from collections.abc import Callable
from dataclasses import dataclass
import re

from spectrumagent.data import DataError


# Only legacy service calls and the separately checked UI paths omit a target.
UNBOUND = object()


@dataclass(frozen=True)
class TextConfirmation:
    target: tuple[str, int, str] | None
    pending_candidates: Callable | None = None
    receipt_id: str | None = None


def matches(db, dialogue, owner, confirmation, target):
    """Called under the domain's write lock, before consuming its review."""
    if isinstance(confirmation, TextConfirmation):
        if confirmation.pending_candidates is not None and (
                confirmation.pending_candidates(owner, db)
                or dialogue.confirmations(owner, db) != [confirmation.target]):
            raise DataError('CONFIRMATION_AMBIGUOUS', '待确认对象已变化，请在对应卡片上明确选择。未执行任何操作。')
        confirmation = confirmation.target
    return confirmation is UNBOUND or (confirmation is not None and confirmation == target)


def command(pattern):
    return re.compile(r'(?:(?:好的?|嗯嗯?|没问题|ok(?:ay)?|可以|行)\s*[，,、]?\s*)?(?:请\s*)?'
                      + pattern + r'\s*(?:吧|哈)?[。！!\s]*', re.I)
