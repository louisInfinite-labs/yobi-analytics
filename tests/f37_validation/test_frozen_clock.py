"""The frozen clock the F37 date tests use (TEST-ONLY): it answers one fixed moment to application and test modules, leaves everything else alone, and puts
the real clock back."""

from __future__ import annotations

import datetime as stdlib
from datetime import date, datetime, timedelta, timezone

import pytest

from api import read_api
from scripts.backfill import backfill_video_actual_start as backfill_tool
from tests.f37_validation import frozen_clock as clock
from tests.f37_validation import pipeline_env


def test_the_application_and_the_test_helper_see_the_frozen_moment(frozen_clock):
    """Every module that imported datetime or date answers the same day, whatever the machine's date is."""
    assert pipeline_env.datetime.now(timezone.utc) == clock.FROZEN_NOW
    assert read_api.datetime.now(timezone.utc) == clock.FROZEN_NOW
    assert backfill_tool.datetime.now(timezone.utc) == clock.FROZEN_NOW  # the operator tools too
    assert pipeline_env.yesterday_in_tokyo() == date(2026, 11, 30)
    assert pipeline_env.datetime.utcnow() == datetime(2026, 12, 1, 3, 0)


def test_frozen_classes_still_behave_as_dates(frozen_clock):
    """isinstance, arithmetic, parsing and comparison with real values are unchanged."""
    frozen = pipeline_env.datetime
    parsed = frozen.fromisoformat("2026-11-24T10:00:00+00:00")
    assert isinstance(parsed, stdlib.datetime) and isinstance(stdlib.datetime(2026, 1, 1), frozen)
    assert parsed + timedelta(days=7) == stdlib.datetime(2026, 12, 1, 10, tzinfo=timezone.utc)
    assert (clock.FROZEN_NOW - parsed).days == 6


def test_the_standard_library_keeps_the_real_clock(frozen_clock):
    """boto3 and moto use the standard library's classes, which stay real: fake AWS stamps its objects with the real time."""
    assert stdlib.datetime.now(timezone.utc) != clock.FROZEN_NOW and stdlib.datetime.now(timezone.utc).year >= 2026


def test_the_real_classes_come_back_after_the_test():
    """Nothing stays patched once the monkeypatch ends."""
    before = pipeline_env.datetime
    with pytest.MonkeyPatch.context() as patch:
        clock.freeze(patch)
        assert pipeline_env.datetime is not before
        clock.freeze(patch, datetime(2027, 3, 1, tzinfo=timezone.utc))  # a second freeze moves the same patched names
        assert pipeline_env.datetime.now(timezone.utc).year == 2027
    assert pipeline_env.datetime is before and before is stdlib.datetime


def test_the_clock_can_be_moved(frozen_clock):
    """A moment other than the default can be frozen on top of the first."""
    with pytest.MonkeyPatch.context() as patch:
        clock.freeze(patch, datetime(2027, 3, 1, 3, tzinfo=timezone.utc))
        assert pipeline_env.yesterday_in_tokyo() == date(2027, 2, 28)
    assert pipeline_env.yesterday_in_tokyo() == date(2026, 11, 30)
