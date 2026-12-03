"""Closed, whole-message grammar for explicit text approvals."""
import re


def command(pattern):
    return re.compile(r'(?:(?:好的?|嗯嗯?|没问题)\s*[，,、]?\s*)?(?:请\s*)?'
                      + pattern + r'\s*(?:吧|哈)?[。！!\s]*', re.I)
