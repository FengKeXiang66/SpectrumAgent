"""Closed, whole-message grammar for explicit text approvals."""
from collections.abc import Callable
from dataclasses import dataclass
import re

from spectrumagent.data import DataError
from spectrumagent.agent.workflow_rules import review_issue, unique_target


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
        if confirmation.pending_candidates is not None:
            cards = dialogue.confirmations(owner, db)
            if (not unique_target(cards, competing=confirmation.pending_candidates(owner, db))
                    or cards[0] != confirmation.target):
                raise DataError('CONFIRMATION_AMBIGUOUS', '待确认对象已变化，请在对应卡片上明确选择。未执行任何操作。')
        confirmation = confirmation.target
    return confirmation is UNBOUND or review_issue(confirmation, target) is None


def command(pattern):
    return re.compile(r'(?:(?:好的?|嗯嗯?|没问题|ok(?:ay)?|可以|行)\s*[，,、]?\s*)?(?:请\s*)?'
                      + pattern + r'\s*(?:吧|哈)?[。！!\s]*', re.I)
