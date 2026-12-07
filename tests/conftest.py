import json
from pathlib import Path

import pytest

from scripts.testing import offline_guard, outside_simulation

# Underneath the guard, a simulated outside world: even with the guard switched off or broken, no test can send anything or run an outside program.
outside_simulation.install()
# Before any application module is imported: no inherited Production setting, no `.env`, no proxy, nothing outside this machine (child processes too).
offline_guard.activate()

from tracking import video_topics  # noqa: E402

_CATALOG_FIXTURE = Path(__file__).parent / "fixtures" / "topic_catalog_global.json"


def load_global_topic_catalog_fixture() -> list[dict]:
    """The production GLOBAL Topic Catalog snapshot (tests/fixtures/topic_catalog_global.json): what GET /topics, classification and
    topic validation read in tests, so they see production-shaped data and never touch DynamoDB."""
    return json.loads(_CATALOG_FIXTURE.read_text(encoding="utf-8"))["items"]


# Installed at import time (before any test module is collected), because some modules read the live topic ids while parametrizing.
video_topics.set_catalog_loader(load_global_topic_catalog_fixture)


@pytest.fixture(autouse=True)
def topic_catalog_fixture():
    """Every test starts on the GLOBAL snapshot with an empty taxonomy cache; a test that needs a different catalog calls
    video_topics.set_catalog_loader(...) itself (this fixture restores the default afterwards)."""
    video_topics.set_catalog_loader(load_global_topic_catalog_fixture)
    yield
    video_topics.set_catalog_loader(load_global_topic_catalog_fixture)

@pytest.fixture(autouse=True)
def premiere_archive_times_cache_is_reset():
    """The API caches the durable Premiere availability times per warm Lambda; no test may see another test's cached record."""
    from api import read_api

    read_api.clear_premiere_archive_times_cache()
    yield
    read_api.clear_premiere_archive_times_cache()


@pytest.fixture(autouse=True)
def no_real_youtube_classification(monkeypatch):
    """GET /live-streams asks the YouTube Data API about unclassified upcoming streams; no test may ever do that for real (a local .env
    may hold a real key). A test that needs the lookup patches api.livestream_classification._fetch_classifications itself."""
    from api import livestream_classification

    def _blocked(video_ids):
        raise RuntimeError("the real YouTube Data API is not available in tests")

    livestream_classification.clear_cache()
    monkeypatch.setattr(livestream_classification, "_fetch_classifications", _blocked)
    yield
    livestream_classification.clear_cache()


@pytest.fixture(autouse=True)
def no_real_provisional_discovery_sources(monkeypatch):
    """Home's provisional new-video overlay reads discovery events and Video Master records; no test may reach DynamoDB through it. A test
    that exercises the overlay patches api.provisional_discoveries._events_for_date / _records_for itself."""
    from api import provisional_discoveries

    provisional_discoveries.clear_cache()
    monkeypatch.setattr(provisional_discoveries, "_events_for_date", lambda event_date, moment: [])
    monkeypatch.setattr(provisional_discoveries, "_records_for", lambda video_ids, moment: {})
    yield
    provisional_discoveries.clear_cache()


@pytest.fixture(autouse=True)
def unknown_live_snapshot_freshness_for_the_dispatcher(monkeypatch):
    """The notification dispatcher asks the shared live snapshot how fresh it is (one small DynamoDB read) to decide whether its derived stream
    schedule is current. Its tests stub the stores at module level, so that read would reach for a real table: default it to "unknown", which
    selects the time-based fallback rule. A test of the snapshot-following behaviour overrides _read_source_refreshed_at itself."""
    from notifications import notification_dispatcher
    from stores import notification_delivery_log_store

    monkeypatch.setattr(notification_dispatcher, "_read_source_refreshed_at", lambda: None)
    # Same reason for the legacy-row check (a delivery-log read): default "no recent legacy row"; a test about it overrides handled_within.
    monkeypatch.setattr(notification_delivery_log_store, "handled_within", lambda *args, **kwargs: False)


@pytest.fixture(autouse=True)
def aws_credentials(monkeypatch):
    """moto still requires boto3 to resolve *some* credentials; these never reach real AWS.

    Shared across every test module that mocks AWS (DynamoDB, Secrets Manager, etc.) via
    moto — previously copy-pasted byte-for-byte into 8 separate test files.
    """
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SECURITY_TOKEN", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-northeast-1")


# ---------------------------------------------------------------------------------------------------------------------------------------------
# Fail-closed network guard (scripts/testing/offline_guard.py, switched on at the top of this file). No test may reach a non-loopback host (real AWS, YouTube,
# Holodex, Firebase, ...), directly, through a proxy or from a child process. It is VERIFIED before the first test runs: if a connection to a public address can
# still be opened the whole run is aborted. Application code often swallows connection errors on purpose, so an attempt would otherwise pass silently: every
# attempt is recorded and fails the test that made it.
_BLOCKED_NETWORK_ATTEMPTS: list[str] = offline_guard.ATTEMPTS


def _install_network_guard() -> None:
    """Switch the shared offline guard on (it refuses, and records, every non-loopback target)."""
    offline_guard.install()


def pytest_sessionstart(session):
    """Install the network guard and prove it works before any test starts; abort the run if a public address could still be reached."""
    import socket

    _install_network_guard()
    for probe in (lambda: socket.create_connection(("93.184.216.34", 443), timeout=1), lambda: socket.getaddrinfo("example.com", 443)):
        try:
            probe()
        except OSError:
            continue
        pytest.exit("The network guard is not effective (a public address could be reached): refusing to run any test.", returncode=3)
    _BLOCKED_NETWORK_ATTEMPTS.clear()


@pytest.fixture(autouse=True)
def no_external_network():
    """Fail the test that attempted a non-loopback connection or lookup, even when the code under test swallowed the error."""
    _BLOCKED_NETWORK_ATTEMPTS.clear()
    yield
    attempts = sorted(set(_BLOCKED_NETWORK_ATTEMPTS))
    _BLOCKED_NETWORK_ATTEMPTS.clear()
    if attempts:
        pytest.fail("This test tried to reach the network (blocked): " + ", ".join(attempts) + ". Stub the dependency in the test.", pytrace=False)


@pytest.fixture
def actual_start_writes_on(monkeypatch):
    """F37: the writer switch set to on, for tests of the writers' storing behaviour (it is off unless asked for)."""
    monkeypatch.setenv("YOBI_ACTUAL_START_WRITES", "true")


@pytest.fixture
def no_waiting_time(monkeypatch):
    """F37: the rollback's waiting time set to zero, for tests of what it removes and checks. The waiting time itself is tested at its real value in
    tests/f37_validation/test_writer_consistency_on_moto.py."""
    from datetime import timedelta

    from scripts.backfill import rollback_video_actual_start as rollback

    monkeypatch.setattr(rollback, "SETTLE_PERIOD", timedelta(0))


@pytest.fixture
def frozen_clock(monkeypatch):
    """The wall clock stands at 2026-12-01 12:00 Tokyo for application and test modules (tests that build videos on fixed dates use this)."""
    from tests.f37_validation import frozen_clock as clock

    clock.freeze(monkeypatch)
