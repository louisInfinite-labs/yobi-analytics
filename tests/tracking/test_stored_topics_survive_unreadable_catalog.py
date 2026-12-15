"""A Topic Catalog that cannot be read must never drop rankings or reject stored rows.

On a cold start with DynamoDB unreadable, tracking.video_topics serves the 8-id fallback taxonomy, which cannot tell a retired id from a
real one: every already-stored topic is then kept exactly as stored. New values from clients stay as strict as before.
"""

from __future__ import annotations

import pytest

from analytics import ranking_reducer
from notifications import live_reminder
from stores.video_ranking_store import S3VideoRankingStore
from tests.analytics.test_video_ranking_reducer_wiring import (
    BUCKET,
    REPORT_DATE,
    _row,
    _video,
    _write_all_history_shards,
)
from tests.conftest import load_global_topic_catalog_fixture
from tracking import tracking_manifest, video_master
from tracking.video_topics import current_taxonomy, set_catalog_loader

STORED = "ark"  # a real catalog id the fallback taxonomy does not hold


def _unreadable_catalog():
    raise RuntimeError("DynamoDB unavailable")


def _entry(topic: str | None = STORED) -> tracking_manifest.ManifestEntry:
    return tracking_manifest.ManifestEntry(video_id="v1", creator_id="creator_a", active=True, topic=topic)


def _break_catalog() -> None:
    set_catalog_loader(_unreadable_catalog)
    assert current_taxonomy().source == "fallback" and STORED not in current_taxonomy().ids


def test_the_stored_id_used_here_is_a_real_catalog_id():
    assert STORED in {item["topic_tag"] for item in load_global_topic_catalog_fixture()}


def test_a_stored_manifest_is_read_and_rewritten_with_its_topic():
    payload = tracking_manifest.serialize_manifest([_entry()])
    _break_catalog()

    entries = tracking_manifest.deserialize_manifest(payload)

    assert [entry.topic for entry in entries] == [STORED]
    assert tracking_manifest.deserialize_manifest(tracking_manifest.serialize_manifest(entries)) == entries


def test_a_stored_video_master_record_is_loaded_and_saved_with_its_topic():
    _break_catalog()

    assert video_master._validated_topic(STORED, "v1") == STORED


@pytest.mark.parametrize("bad", ["", 7])
def test_a_value_that_is_not_a_topic_string_is_still_rejected(bad):
    _break_catalog()

    with pytest.raises(video_master.VideoMasterError):
        video_master._validated_topic(bad, "v1")
    with pytest.raises(tracking_manifest.TrackingManifestError):
        tracking_manifest.serialize_manifest([_entry(bad)])


def test_a_readable_catalog_still_rejects_an_unknown_stored_topic():
    with pytest.raises(video_master.VideoMasterError):
        video_master._validated_topic("not_a_topic", "v1")
    with pytest.raises(tracking_manifest.TrackingManifestError):
        tracking_manifest.serialize_manifest([_entry("not_a_topic")])


def test_the_reducer_still_writes_rankings_and_keeps_stored_topics(aws_credentials, monkeypatch):
    import boto3
    from moto import mock_aws

    from stores.history_store import S3HistoryStore
    from tracking.tracking_manifest import S3TrackingManifestStore, publish_tracking_manifest

    monkeypatch.setenv("YOBI_HISTORY_BUCKET", BUCKET)
    with mock_aws():
        client = boto3.client("s3", region_name="ap-northeast-1")
        client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "ap-northeast-1"})
        _write_all_history_shards(S3HistoryStore(BUCKET, s3_client=client), REPORT_DATE, [_row("v1", "creator_a", 500)])
        publish_tracking_manifest([_video("v1", "creator_a", STORED)], S3TrackingManifestStore(BUCKET, s3_client=client))
        _break_catalog()

        ranking_reducer._build_and_persist_video_rankings(report_date=REPORT_DATE, generated_at="2026-09-29T18:05:00+09:00")

        result = S3VideoRankingStore(BUCKET, s3_client=client).read_result(REPORT_DATE, "creator_a")

    assert result is not None
    assert [row["topic"] for row in result["videos"]] == [STORED]


def test_the_history_worker_keeps_a_stored_topic():
    from collection.history_worker import _resolve_manifest_topics

    _break_catalog()

    assert _resolve_manifest_topics([_entry()]) == {"v1": STORED}


def test_a_stored_stream_schedule_and_reminder_items_are_still_read():
    _break_catalog()

    snapshot = live_reminder.parse_stream_schedule_snapshot(
        {
            "refreshedAt": "2026-12-10T18:00:00+09:00",
            "entries": {"v1": {"creatorId": "creator_a", "scheduledStartMs": 1_800_000_000_000, "topic": STORED}},
        }
    )
    settings = live_reminder.parse_reminder_settings(
        [{"key": f"creatorReminder#creator_a#{STORED}", "value": {"notifyAtStart": True, "advanceReminder": "10min"}}], []
    )

    assert snapshot.entries["v1"].topic == STORED
    assert list(settings.creator_topics) == [("creator_a", STORED)]
    assert settings.invalid_keys == ()
    # the key of a stored stream's topic can still be built, so the dispatcher can look its reminder up
    assert live_reminder.creator_reminder_key("creator_a", STORED, stored=True).endswith(f"#{STORED}")


def test_a_client_cannot_write_an_unverifiable_scope_during_the_outage():
    _break_catalog()

    with pytest.raises(live_reminder.ClientError):
        live_reminder.creator_reminder_key("creator_a", STORED)


def test_other_is_never_a_reminder_topic():
    _break_catalog()

    with pytest.raises(live_reminder.ClientError):
        live_reminder.parse_reminder_scope("other", stored=True)


def test_a_topic_retired_once_the_catalog_recovers_does_not_stop_candidate_collection(monkeypatch):
    """A schedule read during the outage keeps its topic; if the catalog is readable again by the time the keys are built and no longer
    holds it, that one topic lookup is skipped and every other reminder of the invocation is still collected."""
    from notifications import reminder_candidates

    queried: list[str] = []
    monkeypatch.setattr(reminder_candidates.remote_config_store, "list_by_key", lambda key: queried.append(key) or [])
    streams = {
        "v1": live_reminder.StreamScheduleEntry("creator_a", 1_800_000_000_000, topic="not_a_topic"),
        "v2": live_reminder.StreamScheduleEntry("creator_b", 1_800_000_000_000),
    }

    reminder_candidates.find_candidates(streams, set(), now_ms=1_800_000_000_000, window_ms=60_000)

    assert queried == [
        "creatorReminder#creator_a#all",
        "streamOverride#v1",
        "creatorReminder#creator_b#all",
        "streamOverride#v2",
    ]
