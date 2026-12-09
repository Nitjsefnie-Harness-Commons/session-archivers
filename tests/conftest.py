"""Fixtures and hooks every suite shares."""
import os
import sys
from pathlib import Path

import pytest

import _util

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(name="tmp")
def _tmp(tmp_path) -> str:
    # macOS resolves /var to /private/var; a path handed in must match the one the code derives.
    return os.path.realpath(tmp_path)


@pytest.fixture(autouse=True)
def _isolated_machine(tmp, monkeypatch) -> None:
    monkeypatch.chdir(ROOT)
    if store := sys.modules.get("session_archivers.store"):
        monkeypatch.setattr(store, "MACHINE_ID_SOURCES", ())
        monkeypatch.setattr(store, "MACHINE_ID_FILE", Path(tmp) / "machine-id")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    ours = call.excinfo is not None and call.excinfo.errisinstance(_util.Skip)
    if (report.skipped and not ours) or hasattr(report, "wasxfail"):
        report.outcome = "failed"
        report.longrepr = f"only `_util.skip` may skip, and nothing may xfail: {report.longrepr}"
    # Name the test, or equal skips from helpers fold into one line.
    elif call.when == "call" and report.skipped and isinstance(report.longrepr, tuple):
        path, line = item.reportinfo()[:2]
        reason = report.longrepr[2].partition(": ")[2]
        report.longrepr = str(path), line + 1, f"{item.name}: {reason}"
    return report


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(collector):
    report = yield
    if report.skipped:
        report.outcome = "failed"
        report.longrepr = f"only `_util.skip` may skip: {report.longrepr}"
    return report
