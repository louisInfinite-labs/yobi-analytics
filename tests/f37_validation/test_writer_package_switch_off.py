"""F37 writer switch, proven on the BUILT package (TEST-ONLY, fake AWS): deploying a writer package without the switch cannot start storing starts.

The package's first-party tree is made by the packager's own copy step, and its entry points run in a separate process that imports nothing from this
checkout's src/. The same run with the switch set to "true" is the control: it shows the run would have seen an activation."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.deploy.package_lambda import copy_source_files

REPO = Path(__file__).resolve().parents[2]
DRIVER = Path(__file__).with_name("writer_package_driver.py")
SWITCH = "YOBI_ACTUAL_START_WRITES"
STORED = "2023-01-01T00:00:00+00:00"
REPORTED = "2026-10-15T09:05:00+00:00"


@pytest.fixture(scope="module")
def package(tmp_path_factory) -> Path:
    """The first-party files exactly as scripts/deploy/package_lambda.py puts them in a deployment package."""
    tree = tmp_path_factory.mktemp("writer-package")
    copy_source_files(tree)
    return tree


def _run(package: Path, tmp_path: Path, switch: str | None) -> dict:
    """Run the driver on the package with the switch set to `switch` (None: absent) and return its report."""
    environment = {key: value for key, value in os.environ.items() if key not in (SWITCH, "PYTHONPATH", "YOBI_HISTORY_BUCKET")}
    if switch is not None:
        environment[SWITCH] = switch
    environment.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
    out = tmp_path / "run.json"
    result = subprocess.run([sys.executable, str(DRIVER), str(package), str(REPO), str(out)], env=environment, cwd=tmp_path,
                            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    assert result.returncode == 0, result.stderr[-4000:]
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["switch"] == switch and report["modules"] > 10 and report["outsidePackage"] == []
    return report


@pytest.mark.parametrize("switch", [None, "", "false", "TRUE", "1"])
def test_a_deployed_package_without_the_switch_stores_no_start(package, tmp_path, switch):
    """Both writers run and do their work: nothing gains a start, anywhere; the one stored before is kept."""
    report = _run(package, tmp_path, switch)

    assert report["masterStarts"] == {"stored": STORED}
    assert report["manifestStarts"] == {"stored": STORED}
    assert report["masterMarks"] == []
    assert set(report["snapshotCounts"].values()) == {1}  # the daily run really processed every video
    assert report["dailyWrites"] == ["BatchWriteItem", "PutItem"]  # rows that could be given a start meanwhile take the conditional put, switch or not
    assert report["completed"] == ["v1"] and report["completedStatus"] == "completed"
    assert report["lifecycleWrites"] == ["UpdateItem"]


def test_the_same_package_with_the_switch_on_does_store_them(package, tmp_path):
    """Control: the checks above can see an activation."""
    report = _run(package, tmp_path, "true")

    assert report["masterStarts"] == {"stored": STORED, "done": REPORTED, "soon": REPORTED, "now": REPORTED, "unclassified": REPORTED, "v1": REPORTED}
    assert report["manifestStarts"]["done"] == REPORTED
    assert "PutItem" in report["dailyWrites"]


def _calls(package: Path, name: str) -> dict[str, list[int]]:
    """file -> the argument counts of every call of `name` in the package."""
    found: dict[str, list[int]] = {}
    for path in sorted(package.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", None)) == name:
                found.setdefault(path.relative_to(package).as_posix(), []).append(len(node.args) + len(node.keywords))
    return found


def test_the_package_has_no_other_way_to_store_a_start(package):
    """The backfill's writer is called by nothing that is packaged (the backfill script itself is not), and only the lifecycle passes a start to
    the status update."""
    assert _calls(package, "set_video_actual_start") == {}
    assert not list(package.rglob("backfill_video_actual_start.py"))
    with_start = {file for file, counts in _calls(package, "set_video_live_status").items() if max(counts) > 2}
    assert with_start == {"tracking/livestream_lifecycle.py"}
