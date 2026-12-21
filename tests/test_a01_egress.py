"""Keep both import-time modes and all model credentials in disposable interpreters."""
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest


@pytest.mark.parametrize("mode", ["1", "0"], ids=["open", "strict"])
def test_egress_contract(mode, tmp_path):
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, SPECTRUMAGENT_OPEN_ACCESS=mode,
               SPECTRUMAGENT_PERMANENT_ROOT=str(tmp_path / "settings"),
               PYTHONPATH=os.pathsep.join(map(str, (root, root / "src-python", root / "tests"))))
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--tb=no", "-ra", "-p", "no:cacheprovider",
         "--basetemp", str(tmp_path / "work"), "tests/fixtures/a01_egress_probe.py"],
        cwd=root, env=env, capture_output=True, encoding="utf-8", timeout=300)
    # Even on failure never forward request bodies, headers or raw child logs.
    failed = re.findall(r"^(?:FAILED|ERROR) tests/fixtures/a01_egress_probe.py::(test_[\w\[\]-]+)",
                        result.stdout, flags=re.M)
    counts = re.findall(r"(\d+) (passed|failed|errors?|skipped)", result.stdout)
    if result.returncode or failed or not counts or any(state != "passed" for _, state in counts):
        pytest.fail(f"probe exit={result.returncode} counts={counts} failed={failed}", pytrace=False)
