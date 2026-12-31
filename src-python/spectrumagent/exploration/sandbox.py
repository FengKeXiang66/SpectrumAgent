"""Only run generated code in a supported OS sandbox. Never fall back to host Python."""
import json
import sys
import time

from .privacy import redact


LIMIT = 6000


def prepare(path, control):
    if sys.platform != 'win32':
        raise OSError('Windows AppContainer required')
    from .windows import prepare as stage
    return stage(path, control)


def run(path, code, control, timeout=300):
    if sys.platform != 'win32':
        raise OSError('Windows AppContainer required')
    from .windows import execute
    started = time.monotonic()
    try:
        # Windows rewrites TEMP/TMP during AppContainer initialization. Set them
        # inside the isolated interpreter before importing scientific libraries.
        bindings = ("DEV_NPZ = 'dev.npz'\nDEV_CSV = 'dev.csv'\n"
                    "WORK_DIR = 'work'\nREPORT_HTML = 'work/report.html'\n"
                    "import os as _os\n_os.environ['TEMP'] = _os.environ['TMP'] = _os.path.abspath(WORK_DIR)\ndel _os\n")
        exit_code, stdout, stderr = execute(path, bindings + code, control, timeout)
    except TimeoutError:
        exit_code, stdout, stderr = -1, '', '脚本执行超时，已终止进程。'
    stdout, stderr = redact(stdout), redact(stderr)
    if len(stdout) + len(stderr) > LIMIT:
        marker = '…[输出已截断]'
        stderr = stderr[:LIMIT-len(marker)] + marker
        stdout = stdout[:LIMIT-len(stderr)]
    return dict(stdout=stdout, stderr=stderr, exit_code=exit_code,
                duration_ms=round((time.monotonic()-started)*1000))


_versions = None


def packages(control):
    global _versions
    if _versions is not None:
        return _versions
    probe = """
import importlib, json
packages = {}
for name in ('numpy','scipy','sklearn','pandas','lightgbm','xgboost'):
    try:
        packages[name] = importlib.import_module(name).__version__
    except (ImportError, OSError):
        pass
print(json.dumps(packages))
"""
    result = run(None, probe, control)
    if result['exit_code'] != 0:
        raise OSError('Python environment unavailable')
    installed = json.loads(result['stdout'])
    if not installed.get('numpy'):
        raise OSError('NumPy unavailable')
    _versions = installed
    return installed
