"""Stable display order, independent of archived numeric class IDs."""
import re


def class_key(name):
    parts = re.split(r'([0-9]+)', name.lower())
    return tuple((len(s.lstrip('0')), s.lstrip('0')) if i % 2 else s
                 for i, s in enumerate(parts)), name
