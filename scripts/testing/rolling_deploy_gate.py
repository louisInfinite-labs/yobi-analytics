"""CI gate for the F37 rolling-deploy compatibility test: export the code from BEFORE F37, run the test against it, and fail unless it really ran.

    python scripts/testing/rolling_deploy_gate.py <empty folder for the export>

The test alone is skipped when no old source is available, which once let CI stay green without running it. This gate fails when a command fails, when
git or pytest is missing, when the export is not the old code, and when the report shows fewer tests than expected, a skip, a failure or an error."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tarfile
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from typing import Callable

REPO_ROOT = Path(__file__).resolve().parents[2]
# Pinned: after F37 is merged, a pull request's base is no longer "old code".
OLD_COMMIT = "3526165b50c39052d34926cfdf82f7976cd042c6"
TEST_FILE = "tests/f37_validation/test_rolling_deploy_old_code.py"
MINIMUM_TESTS = 2


class GateError(RuntimeError):
    """The compatibility test did not demonstrably run and pass."""


def export_old_source(destination: Path, *, run: Callable = subprocess.run) -> None:
    """Fetch the pinned commit and unpack its src/ into `destination`; raises GateError unless the result is the code from before F37."""
    try:
        run(["git", "fetch", "--quiet", "--no-tags", "--depth=1", "origin", OLD_COMMIT], check=True, cwd=REPO_ROOT)
        archive = run(["git", "archive", OLD_COMMIT, "src"], check=True, cwd=REPO_ROOT, capture_output=True).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise GateError(f"the old source could not be exported: {exc}") from exc
    try:
        with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
            bundle.extractall(destination, filter="data")
    except (tarfile.TarError, OSError) as exc:
        raise GateError(f"the exported archive could not be unpacked: {exc}") from exc
    handler = destination / "src" / "api" / "api_handler.py"
    if not handler.is_file():
        raise GateError("the export holds no src/api/api_handler.py")
    if "on-this-day" in handler.read_text(encoding="utf-8"):
        raise GateError("the exported source is not the code from before F37")


def check_report(report: Path, *, minimum: int = MINIMUM_TESTS) -> str:
    """A summary of a JUnit report; raises GateError unless at least `minimum` tests ran and none was skipped, failed or errored."""
    try:
        suites = list(ElementTree.parse(report).getroot().iter("testsuite"))
        counts = {name: sum(int(suite.get(name, "0")) for suite in suites) for name in ("tests", "skipped", "failures", "errors")}
    except (OSError, ElementTree.ParseError, ValueError) as exc:
        raise GateError(f"there is no readable test report: {exc}") from exc
    summary = ", ".join(f"{name}={value}" for name, value in counts.items())
    if counts["tests"] - counts["skipped"] < minimum or counts["skipped"] or counts["failures"] or counts["errors"]:
        raise GateError(f"the compatibility tests did not all run and pass ({summary}; at least {minimum} must run)")
    return summary


def run_gate(destination: Path, *, run: Callable = subprocess.run) -> str:
    """Export, run the test with the export required, and check its report. Returns the report summary."""
    export_old_source(destination, run=run)
    report = destination / "rolling-deploy.xml"
    environment = {**os.environ, "F37_OLD_SRC_ROOT": str(destination), "F37_REQUIRE_OLD_SRC": "1"}
    try:
        result = run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", TEST_FILE, f"--junitxml={report}"], cwd=REPO_ROOT,
                     env=environment)
    except OSError as exc:
        raise GateError(f"pytest could not be started: {exc}") from exc
    if result.returncode != 0:
        raise GateError(f"pytest exited with {result.returncode}")
    return check_report(report)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: 0 only when the compatibility tests ran and passed."""
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) != 1:
        print("usage: rolling_deploy_gate.py <empty folder for the export>", file=sys.stderr)
        return 2
    destination = Path(arguments[0]).resolve()
    destination.mkdir(parents=True, exist_ok=True)
    if any(destination.iterdir()):
        print(f"{destination} is not empty: a leftover export must not stand in for this one", file=sys.stderr)
        return 2
    try:
        summary = run_gate(destination)
    except GateError as exc:
        print(f"rolling-deploy gate FAILED: {exc}", file=sys.stderr)
        return 1
    print(f"rolling-deploy gate passed: {summary}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
