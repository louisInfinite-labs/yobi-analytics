import pytest

from notifications import new_video_dispatcher
from stores import notification_delivery_log_store
from tests.notifications.new_video_harness import default_creator


@pytest.fixture(autouse=True)
def stub_delivered_lookup(monkeypatch):
    """The dispatcher reads a client's delivery log in bulk (delivered_video_ids). Most notification tests declare "already
    delivered" per (client, video) by patching already_delivered, so by default the bulk read is answered from whatever
    already_delivered is patched to at call time -- the same answers through the one new read path. Tests of the bulk read
    itself patch delivered_video_ids directly."""
    monkeypatch.setattr(
        notification_delivery_log_store,
        "delivered_video_ids",
        lambda client_id, video_ids, *, now=None: {v for v in video_ids if notification_delivery_log_store.already_delivered(client_id, v)},
    )


@pytest.fixture(autouse=True)
def stub_new_video_dispatcher_environment(monkeypatch):
    """No real VAPID credentials or creator master file for the slot dispatcher -- push_sender itself is stubbed in every test."""
    monkeypatch.setattr(new_video_dispatcher, "get_vapid_credentials", lambda: ("pem", {"sub": "mailto:a@b.com"}))
    monkeypatch.setattr(new_video_dispatcher, "load_creators", lambda: [default_creator()])


@pytest.fixture(autouse=True)
def stub_expired_subscription_marker(monkeypatch):
    """A push the push service rejects as gone (404/410) makes the dispatchers mark the client's stored subscription inactive (a DynamoDB update). Tests
    of the dispatchers never reach a table: the marker is a recording stub that reports "written". A test of the marker itself (or of what a dispatcher
    does when it fails) patches stores.remote_config_store.mark_push_subscription_inactive on its own, which wins over this default."""
    from stores import remote_config_store

    calls: list[tuple] = []
    monkeypatch.setattr(remote_config_store, "mark_push_subscription_inactive", lambda *args, **kwargs: calls.append((args, kwargs)) or True)
    return calls


@pytest.fixture(autouse=True)
def reset_simultaneous_dispatch_cache():
    """The simultaneous-livestream dispatcher remembers settled collisions per warm container; no test may inherit another's memory."""
    from notifications import simultaneous_dispatcher

    simultaneous_dispatcher.reset_cache()
    yield
    simultaneous_dispatcher.reset_cache()


@pytest.fixture(autouse=True)
def deterministic_dispatcher_defaults(monkeypatch):
    """Existing dispatcher tests run one recipient at a time on the calling thread, with recovery of unserved minutes switched off (they call the
    dispatcher at arbitrary instants, which the recovery would -- correctly -- treat as missed runs). The tests of those two features turn them on."""
    from datetime import timedelta

    from notifications import notification_dispatcher, simultaneous_dispatcher

    monkeypatch.setattr(notification_dispatcher, "_SEND_WORKERS", 1)
    monkeypatch.setattr(notification_dispatcher, "_MAX_RECOVERY_LOOKBACK", timedelta(0))
    monkeypatch.setattr(notification_dispatcher, "_last_served_ms", None)
    monkeypatch.setattr(notification_dispatcher, "_unsaved_retry_items", {})  # no retry item is waiting to be stored; the retry queue itself is read on every run
    monkeypatch.setattr(simultaneous_dispatcher, "_ATTEMPT_WORKERS", 1)
