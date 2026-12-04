"""F37 finding F-C: the CI step for the rolling-deploy compatibility test cannot pass without that test having run. No network and no real git write:
the commands are replaced, except one real pytest run that must fail without an old source."""

from __future__ import annotations

import io
import os
import re
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.testing import rolling_deploy_gate as gate

REPO = Path(__file__).resolve().parents[1]
WORKFLOW = (REPO / ".github" / "workflows" / "pr-ci.yml").read_text(encoding="utf-8")


def _archive(files: dict[str, str]) -> bytes:
    """A tar archive holding these files."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as bundle:
        for name, text in files.items():
            data = text.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(data)
            bundle.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


OLD_TREE = {"src/api/api_handler.py": "ROUTES = {}\n"}


def _report(tests: int, skipped: int = 0, failures: int = 0, errors: int = 0) -> str:
    """A JUnit report with these counts."""
    return f'<testsuites><testsuite tests="{tests}" skipped="{skipped}" failures="{failures}" errors="{errors}"/></testsuites>'


def _runner(*, fail: str | None = None, missing: str | None = None, archive: bytes | None = None, pytest_exit: int = 0, report: str | None = _report(2)):
    """A stand-in for subprocess.run: git fetch, git archive and pytest."""

    def run(command, **kwargs):
        """Answer one command the way the case says."""
        step = command[1] if command[0] == "git" else "pytest"
        if step == missing:
            raise FileNotFoundError(command[0])
        if step == fail:
            raise subprocess.CalledProcessError(128, command)
        if step == "archive":
            return SimpleNamespace(returncode=0, stdout=_archive(OLD_TREE) if archive is None else archive)
        if step == "pytest":
            assert kwargs["env"]["F37_REQUIRE_OLD_SRC"] == "1" and Path(kwargs["env"]["F37_OLD_SRC_ROOT"], "src").is_dir()
            if report is not None:
                Path(next(part.split("=", 1)[1] for part in command if part.startswith("--junitxml="))).write_text(report, encoding="utf-8")
            return SimpleNamespace(returncode=pytest_exit, stdout=b"")
        return SimpleNamespace(returncode=0, stdout=b"")

    return run


def test_the_gate_passes_when_the_tests_ran_and_passed(tmp_path):
    """Control."""
    assert "tests=2" in gate.run_gate(tmp_path, run=_runner())


@pytest.mark.parametrize("case", [
    {"fail": "fetch"}, {"fail": "archive"}, {"missing": "fetch"}, {"missing": "archive"}, {"missing": "pytest"},
    {"archive": b""}, {"archive": b"not a tar"}, {"archive": _archive({"src/other.py": ""})},
    {"archive": _archive({"src/api/api_handler.py": "GET /creators/{creatorId}/videos/on-this-day"})},
    {"pytest_exit": 1}, {"pytest_exit": 5}, {"report": None}, {"report": "<broken"}, {"report": _report(0)}, {"report": _report(1)},
    {"report": _report(2, skipped=2)}, {"report": _report(3, skipped=1)}, {"report": _report(2, failures=1)}, {"report": _report(2, errors=1)},
])
def test_the_gate_fails_whenever_the_tests_did_not_demonstrably_run(tmp_path, case):
    """A failing or missing command, a wrong or empty export, no report, no tests, a skip, a failure."""
    with pytest.raises(gate.GateError):
        gate.run_gate(tmp_path, run=_runner(**case))


def test_a_leftover_folder_cannot_stand_in_for_a_fresh_export(tmp_path):
    """The command refuses a folder that already holds something."""
    (tmp_path / "src").mkdir()
    assert gate.main([str(tmp_path)]) == 2
    assert gate.main([]) == 2


def test_required_mode_turns_the_skip_into_a_failure(tmp_path):
    """Run for real: with the export required and absent, pytest does not exit successfully."""
    environment = {**os.environ, "F37_REQUIRE_OLD_SRC": "1", "F37_OLD_SRC_ROOT": str(tmp_path / "nothing"), "PYTHONDONTWRITEBYTECODE": "1"}
    result = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", gate.TEST_FILE], cwd=REPO, env=environment,
                            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    assert result.returncode != 0 and "F37_REQUIRE_OLD_SRC" in result.stdout


def test_the_pinned_commit_and_the_test_file_exist():
    """The gate points at something real."""
    assert re.fullmatch(r"[0-9a-f]{40}", gate.OLD_COMMIT) and (REPO / gate.TEST_FILE).is_file()
    assert len(re.findall(r"(?m)^def test_", (REPO / gate.TEST_FILE).read_text(encoding="utf-8"))) >= gate.MINIMUM_TESTS


def _backend_job() -> str:
    """The backend job's text in the workflow."""
    return WORKFLOW[WORKFLOW.index("  backend-focused-tests:"):WORKFLOW.index("  frontend-focused-tests:")]


def test_the_workflow_runs_the_gate_unconditionally_and_nothing_can_swallow_its_result():
    """One step, no condition, no continue-on-error, fail-fast shell; the plain test file is not run (and so cannot skip) anywhere else."""
    job = _backend_job()
    steps = re.split(r"(?m)^      - ", job)
    [step] = [s for s in steps if "scripts/testing/rolling_deploy_gate.py" in s]
    assert 'run: python scripts/testing/rolling_deploy_gate.py "$RUNNER_TEMP/pre-f37"' in step and "shell: bash" in step
    assert not re.search(r"(?m)^\s+(if|continue-on-error):", step) and "||" not in step
    assert "continue-on-error" not in WORKFLOW
    assert gate.TEST_FILE not in WORKFLOW
    assert "tests/test_rolling_deploy_gate.py" in job
    assert '[ "$BACKEND" = "success" ]' in WORKFLOW  # the required check fails when this job does
