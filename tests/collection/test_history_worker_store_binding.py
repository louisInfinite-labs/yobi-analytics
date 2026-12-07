"""F37 data integrity: the deployed history worker can never silently fall back to the unprotected Video Master write-back (moto only, no network).

The scheduler write-back protects a livestream's status and actualStartAt with the store's conditional put. The production handler hands the worker the store MODULE
(stores.dynamodb_store), and the worker looks the guarded methods up by name, so a partial deployment (a patch zip with a newer worker but an older dynamodb_store.py)
used to quietly keep the plain batch put and lose a concurrent completion or start again. These tests pin the real handler-to-store binding and prove a mismatched
deployment now fails explicitly, before any YouTube request, history write or Video Master write."""

from __future__ import annotations

import importlib.util
import sys
import types
from collections import Counter

import pytest
from moto import mock_aws

import collection.history_worker as history_worker_module
from api import history_worker_handler as handler
from collection.history_worker import VideoMasterStoreMismatchError, require_conditional_write_support
from stores import dynamodb_store
from stores.history_store import S3HistoryStore, shard_for_video
from tests.f37_validation.pipeline_env import BUCKET, CREATOR, create_world, publish_manifest_from_master, yesterday_in_tokyo
from tracking.tracking_manifest import S3TrackingManifestStore
from tracking.video_master import Video

pytestmark = [pytest.mark.usefixtures("actual_start_writes_on", "frozen_clock")]  # these test what the writers store with the F37 switch on

STARTED = {"title": "t", "publishedAt": "2026-11-24T09:00:00Z", "viewCount": 5, "contentType": "live", "liveStatus": "completed", "actualStartTime": "2026-11-24T10:00:00Z"}
START = "2026-11-24T10:00:00+00:00"
GUARD_METHODS = ("put_video_if_live_state_unchanged", "get_video_consistent")


@pytest.fixture
def world(monkeypatch):
    """Fake S3 bucket and Video Master table; the handler reads its bucket from the environment."""
    monkeypatch.setenv("YOBI_HISTORY_BUCKET", BUCKET)
    with mock_aws():
        yield create_world()


def _stream(video_id="ls-bind") -> Video:
    """An unfinished livestream: the kind of row the guarded put exists for."""
    return Video(video_id=video_id, creator_id=CREATOR, title="t", published_at="2026-11-24T09:00:00+00:00", activity_state="Hot", content_type="live", live_status="live", topic="chatting")


def _old_store_module(*, without=GUARD_METHODS) -> types.ModuleType:
    """What an older deployment's stores.dynamodb_store looks like: the real module's surface minus the guarded-write / consistent-read methods."""
    old = types.ModuleType("stores.dynamodb_store")
    old.__dict__.update({name: value for name, value in vars(dynamodb_store).items() if name not in without})
    return old


def _stub_handler_collaborators(monkeypatch, calls: dict) -> None:
    """Replace everything the handler reaches outside the process (secret, YouTube client, execution lock) and record whether it was reached."""
    monkeypatch.setattr(handler, "get_api_key", lambda: calls.setdefault("api_key_read", True) and "k")
    monkeypatch.setattr(handler, "build_youtube_client", lambda key: calls.setdefault("youtube_built", True) and object())
    monkeypatch.setattr(handler.execution_lock, "renew_execution_lock", lambda **kwargs: calls.setdefault("lock_renewed", True))


def _event() -> dict:
    """A per-shard Step Functions event for the shard that holds the test stream."""
    return {"shard": shard_for_video("ls-bind"), "reportDate": yesterday_in_tokyo().isoformat(), "ownerToken": "owner"}


def test_the_handler_passes_the_real_store_module_and_it_provides_both_guard_methods(monkeypatch):
    """The production binding: lambda_handler -> collect_history_shard(video_master_store=<the dynamodb_store module>) with both methods present."""
    captured: dict = {}
    result = types.SimpleNamespace(requested_count=0, collected_count=0, skipped={}, history_key="k")
    monkeypatch.setattr(handler, "collect_history_shard", lambda **kwargs: captured.update(kwargs) or result)
    monkeypatch.setattr(handler, "S3HistoryStore", lambda bucket: object())
    monkeypatch.setattr(handler, "S3TrackingManifestStore", lambda bucket: object())
    monkeypatch.setenv("YOBI_HISTORY_BUCKET", BUCKET)
    _stub_handler_collaborators(monkeypatch, {})

    handler.lambda_handler(_event(), None)

    store = captured["video_master_store"]
    assert store is dynamodb_store and isinstance(store, types.ModuleType)
    assert all(callable(getattr(store, name, None)) for name in GUARD_METHODS)
    require_conditional_write_support(store)  # the deployed shape passes the check


def test_through_the_real_handler_an_unfinished_stream_is_written_with_the_conditional_put(world, monkeypatch):
    """End to end through lambda_handler with the real store module: one PutItem, no BatchWriteItem, and the observed start lands."""
    video = _stream()
    dynamodb_store.upsert_videos([video])
    publish_manifest_from_master(world)
    monkeypatch.setattr(history_worker_module, "get_video_statistics", lambda youtube, ids: ([{**STARTED, "videoId": i} for i in ids], {}))
    _stub_handler_collaborators(monkeypatch, {})
    counts: Counter = Counter()
    dynamodb_store._resource().meta.client.meta.events.register("before-call.dynamodb.*", lambda model, **kwargs: counts.update([model.name]))

    handler.lambda_handler(_event(), None)

    assert counts["PutItem"] == 1 and counts["BatchWriteItem"] == 0
    after = dynamodb_store.get_video(video.video_id)
    assert (after.live_status, after.actual_start_at) == ("completed", START)


@pytest.mark.parametrize("missing", [GUARD_METHODS, GUARD_METHODS[:1], GUARD_METHODS[1:]])
def test_a_new_worker_with_an_old_store_module_fails_before_any_youtube_history_or_master_write(world, monkeypatch, missing):
    """The mismatched deployment: nothing is requested from YouTube and nothing is written to S3 or Video Master, and the error names what is missing."""
    video = _stream()
    dynamodb_store.upsert_videos([video])
    publish_manifest_from_master(world)
    requested: list = []
    monkeypatch.setattr(history_worker_module, "get_video_statistics", lambda youtube, ids: requested.append(ids) or ([], {}))
    manifest_before = S3TrackingManifestStore(BUCKET, s3_client=world).read_shard(shard_for_video(video.video_id))
    master_before = dynamodb_store.get_video(video.video_id)

    with pytest.raises(VideoMasterStoreMismatchError) as caught:
        history_worker_module.collect_history_shard(
            youtube=object(), collection_date=yesterday_in_tokyo(), observed_at="2026-11-25T18:00:00+09:00", shard=shard_for_video(video.video_id),
            manifest_store=S3TrackingManifestStore(BUCKET, s3_client=world), history_store=S3HistoryStore(BUCKET, s3_client=world),
            video_master_store=_old_store_module(without=missing),
        )

    assert all(name in str(caught.value) for name in missing)
    assert requested == []
    assert not S3HistoryStore(BUCKET, s3_client=world).shard_exists(yesterday_in_tokyo(), shard_for_video(video.video_id))
    assert S3TrackingManifestStore(BUCKET, s3_client=world).read_shard(shard_for_video(video.video_id)) == manifest_before
    assert dynamodb_store.get_video(video.video_id) == master_before


def test_a_new_handler_with_an_old_store_module_fails_before_the_secret_or_the_youtube_client_is_touched(world, monkeypatch):
    """The same mismatch caught one level earlier, at the production entry point, before any secret read or client build."""
    calls: dict = {}
    _stub_handler_collaborators(monkeypatch, calls)
    monkeypatch.setattr(handler, "collect_history_shard", lambda **kwargs: calls.setdefault("worker_called", True))
    monkeypatch.setattr(handler, "dynamodb_store", _old_store_module())

    with pytest.raises(VideoMasterStoreMismatchError):
        handler.lambda_handler(_event(), None)

    assert calls == {}


def test_a_new_handler_with_an_old_worker_fails_at_import_instead_of_running_the_old_unprotected_worker(monkeypatch):
    """A patch zip carrying only the handler (and store): the old worker has no require_conditional_write_support, so the handler cannot even load."""
    old_worker = types.ModuleType("collection.history_worker")
    old_worker.collect_history_shard = lambda **kwargs: None
    monkeypatch.setitem(sys.modules, "collection.history_worker", old_worker)
    spec = importlib.util.spec_from_file_location("history_worker_handler_under_old_worker", handler.__file__)
    module = importlib.util.module_from_spec(spec)

    with pytest.raises(ImportError):
        spec.loader.exec_module(module)


def test_a_hand_written_double_keeps_the_plain_batch_and_is_never_rejected():
    """Compatibility: only a deployed MODULE is held to the requirement; a class, an instance, a namespace or no store at all is not."""

    class OnlyTheOldMethods:
        """A pre-F37 test double."""

        def get_video(self, video_id):
            """Unused."""

        def upsert_videos(self, videos):
            """Unused."""

    for double in (OnlyTheOldMethods, OnlyTheOldMethods(), types.SimpleNamespace(get_video=None, upsert_videos=None), None):
        require_conditional_write_support(double)
