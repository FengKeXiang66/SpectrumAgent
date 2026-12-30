from spectrumagent.data.error_catalog import INFERENCE_REASONS as REASONS, TASK_REASONS


def failure_text(code):
    if not isinstance(code, str) or code not in REASONS:
        code = 'INFERENCE_FAILED'
    return f'{code} · {REASONS[code]}'
