"""A frozen wall clock for the F37 validation tests (TEST-ONLY helper).

Several tests build a video on a fixed date (2026-11-24) and then run the daily collection "the day after". The collection's rules depend on how many days old
a video is (a video older than 7 days is no longer checked every day), so the same test passed on the day it was written and failed a day later. With
the clock frozen at FROZEN_NOW every such test sees the same calendar on every machine and every day.

`freeze(monkeypatch)` replaces the `datetime` and `date` classes that application and tool modules (under src/ and scripts/) and the test helpers imported with versions whose
now / utcnow / today answer FROZEN_NOW. Everything else about them behaves as before (isinstance checks, arithmetic, parsing). The standard library, boto3 and
moto keep the real clock, which is what they should use: fake AWS stamps its objects with the real time. Nothing outside the process is affected, and
nothing is patched without monkeypatch, so the real classes come back after every test."""

from __future__ import annotations

import datetime as _dt
import sys
from pathlib import Path

import pytest

FROZEN_NOW = _dt.datetime(2026, 12, 1, 3, 0, tzinfo=_dt.timezone.utc)  # 2026-12-01 12:00 in Tokyo: the day the tests were written against
_REAL_DATETIME, _REAL_DATE = _dt.datetime, _dt.date
_ROOT = Path(__file__).resolve().parents[2]
_PATCHED_TREES = (str(_ROOT / "src"), str(_ROOT / "scripts"), str(_ROOT / "tests"))


def frozen_classes(now: _dt.datetime) -> tuple[type, type]:
    """(datetime, date) classes whose "current time" methods answer `now` and that are instances of the real classes for isinstance checks."""

    class _DatetimeMeta(type):
        """Real datetimes are instances of the frozen class."""

        def __instancecheck__(cls, obj: object) -> bool:
            return isinstance(obj, _REAL_DATETIME)

    class _DateMeta(type):
        """Real dates are instances of the frozen class."""

        def __instancecheck__(cls, obj: object) -> bool:
            return isinstance(obj, _REAL_DATE)

    class FrozenDatetime(_REAL_DATETIME, metaclass=_DatetimeMeta):
        """datetime with the frozen clock."""

        _is_frozen_clock = True

        @classmethod
        def now(cls, tz=None):
            """The frozen moment, in `tz` or the machine's local time."""
            return now.astimezone(tz) if tz is not None else now.astimezone().replace(tzinfo=None)

        @classmethod
        def utcnow(cls):
            """The frozen moment as a naive UTC time."""
            return now.astimezone(_dt.timezone.utc).replace(tzinfo=None)

        @classmethod
        def today(cls):
            """The frozen moment as a naive local time."""
            return cls.now()

    class FrozenDate(_REAL_DATE, metaclass=_DateMeta):
        """date with the frozen clock."""

        _is_frozen_clock = True

        @classmethod
        def today(cls):
            """The frozen moment's local date."""
            return now.astimezone().date()

    return FrozenDatetime, FrozenDate


def _owned(module: object) -> bool:
    """Whether the module is application or test code of this repository."""
    return str(getattr(module, "__file__", "") or "").startswith(_PATCHED_TREES)


def freeze(monkeypatch: pytest.MonkeyPatch, now: _dt.datetime = FROZEN_NOW) -> None:
    """Freeze the clock for the rest of the test in every application and test module loaded so far."""
    frozen_datetime, frozen_date = frozen_classes(now)
    for module in list(sys.modules.values()):
        if module is None or module is sys.modules[__name__] or not _owned(module):
            continue
        for name, value in list(vars(module).items()):
            if value is _REAL_DATETIME or (isinstance(value, type) and getattr(value, "_is_frozen_clock", False) and issubclass(value, _REAL_DATETIME)):
                monkeypatch.setattr(module, name, frozen_datetime)
            elif value is _REAL_DATE or (isinstance(value, type) and getattr(value, "_is_frozen_clock", False) and issubclass(value, _REAL_DATE)
                                         and not issubclass(value, _REAL_DATETIME)):
                monkeypatch.setattr(module, name, frozen_date)
