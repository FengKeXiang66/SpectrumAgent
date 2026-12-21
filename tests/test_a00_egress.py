"""Run each import-time configuration in its own interpreter; all HTTP is mocked."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.fixture(scope="module", params=["1", "0"], ids=["open", "strict"])
def probes(request, tmp_path_factory):
    root = Path(__file__).resolve().parents[1]
    work = tmp_path_factory.mktemp("wire")
    output = work / "results.json"
    env = dict(os.environ, SPECTRUMAGENT_OPEN_ACCESS=request.param, A00_RESULTS=str(output),
               SPECTRUMAGENT_PERMANENT_ROOT=str(work / "settings"),
               PYTHONPATH=os.pathsep.join(map(str, (root, root/"src-python", root/"tests"))))
    child = subprocess.run([sys.executable, "-m", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider",
                            "--basetemp", str(work/"tmp"), "tests/fixtures/a00_probe.py"],
                           env=env, cwd=root, capture_output=True, encoding="utf-8", timeout=300)
    assert child.returncode == 0, child.stdout + child.stderr
    return json.loads(output.read_text(encoding="utf-8"))


LEGAL = ["cold", "annotation", "preprocess_recipe", "regression", "admin",
         "experiment", "results", "inference", "planner", "formats", "refs", "kind"]


@pytest.mark.parametrize("case", LEGAL)
def test_legal_request(probes, case):
    expected = "ok" if case in {"planner", "formats", "refs", "kind"} else "done"
    assert probes[case] == [expected, 1, False]


def test_disabled_never_sends(probes):
    for case in [*LEGAL, "matrix", "userpath", "path", "key"]:
        assert probes["off-"+case] == ["LLM_EGRESS_DISABLED", 0, False], case


@pytest.mark.parametrize("case", ["matrix", "userpath", "path", "key"])
def test_sensitive_input_stays_local(probes, case):
    # Explicit refusal or a redacted wire request. Matrices must be refused.
    allowed = [["EGRESS_BLOCKED", 0, False]]
    if case != "matrix":
        allowed.append(["ok", 1, False])
    assert probes[case] in allowed


@pytest.mark.parametrize(("case", "offsets"), [("pages", [0, 32]), ("repeat", [0, 0])])
def test_two_workspace_reads_need_no_approval(probes, case, offsets):
    assert probes[case] == ["done", None, offsets]
