"""Export the saved annotation through the shared v2 instance service."""
from spectrumagent.exports.service import annotation


def export_annotation(sessions, cube_id, fmt, annotation_version_id=None, *, precision='preserve'):
    return annotation(sessions, cube_id, fmt, annotation_version_id, precision)
