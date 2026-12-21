"""A01-3 exercises the actual execution boundary in both import-time modes."""
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest


@pytest.mark.parametrize("mode", ["0", "1"], ids=["strict", "open"])
def test_local_admin(mode, tmp_path):
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, SPECTRUMAGENT_OPEN_ACCESS=mode, PYTHONUTF8="1",
               SPECTRUMAGENT_PERMANENT_ROOT=str(tmp_path / "settings"),
               PYTHONPATH=os.pathsep.join(map(str, (root, root / "src-python", root / "tests"))))
    probe = "tests/fixtures/a01_local_admin_probe.py"
    child = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--tb=no", "-ra", "-p", "no:cacheprovider",
         "--basetemp", str(tmp_path / "work"), probe],
        cwd=root, env=env, capture_output=True, encoding="utf-8", timeout=600)
    # Never include raw child output, synthetic values or HTTP bodies in diagnostics.
    failed = re.findall(rf"^(?:FAILED|ERROR) {re.escape(probe)}::(test_[\w\[\]-]+)", child.stdout, re.M)
    counts = re.findall(r"(\d+) (passed|failed|errors?|skipped|xfailed|xpassed)", child.stdout)
    if child.returncode or failed or counts != [("18", "passed")]:
        pytest.fail(f"probe exit={child.returncode} counts={counts} failed={failed}", pytrace=False)
