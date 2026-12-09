"""F37 backfill: a completed livestream whose channel hides its view count still gets YouTube's own start (get_backfill_statistics)."""

from __future__ import annotations

import pytest

from collection.youtube_client import SKIP_REASON_NO_DATA, QuotaExhaustedError, YouTubeAPIError
from scripts.backfill import backfill_video_actual_start as backfill
from scripts.backfill.backfill_video_actual_start import HIDDEN_VIEW_COUNT_REASON, CatalogRow, get_backfill_statistics, run_backfill


class _FakeYouTube:
    """videos().list(...).execute() answered from a queue; every request is recorded."""

    def __init__(self, answers):
        """Init."""
        self.calls: list[dict] = []
        self._answers = list(answers)

    def videos(self):
        """Chain like the real client."""
        return self

    def list(self, **kwargs):
        """Record the request; execute() yields (or raises) the next answer."""
        self.calls.append(kwargs)
        answer = self._answers.pop(0)

        class _Request:
            def execute(self_inner):
                """Execute."""
                if isinstance(answer, Exception):
                    raise answer
                return answer

        return _Request()


def _item(video_id, *, views=True, published="2026-10-15T08:00:00Z", start="2026-10-15T09:00:00Z", end="2026-10-15T11:00:00Z"):
    """One videos.list item of a livestream archive; `views=False` hides the count as YouTube does (statistics without viewCount)."""
    details = {key: value for key, value in (("actualStartTime", start), ("actualEndTime", end), ("scheduledStartTime", "2026-10-15T08:55:00Z")) if value}
    return {"id": video_id, "snippet": {"title": f"t {video_id}", "channelId": "UC_x", "publishedAt": published, "liveBroadcastContent": "none"},
            "liveStreamingDetails": details, "contentDetails": {"duration": "PT2H"}, "status": {"privacyStatus": "public"},
            "statistics": {"viewCount": "42"} if views else {"likeCount": "3"}}


def test_a_hidden_count_livestream_is_read_again_and_dated_by_its_real_start_never_publishedat(capsys):
    """Only the hidden-count ids are asked again; a Premiere, a still-running stream and a deleted video keep their skips."""
    youtube = _FakeYouTube([
        {"items": [_item("ok"), _item("hid", views=False), _item("prem", views=False, published="2026-10-15T09:00:30Z"), _item("running", views=False, end=None)]},
        {"items": [_item("hid", views=False), _item("prem", views=False, published="2026-10-15T09:00:30Z"), _item("running", views=False, end=None)]},
    ])

    videos, skipped = get_backfill_statistics(youtube, ["ok", "hid", "prem", "running", "gone"])

    assert len(youtube.calls) == 2 and youtube.calls[1]["id"] == "hid,prem,running"
    by_id = {v["videoId"]: v for v in videos}
    assert set(by_id) == {"ok", "hid"}
    assert by_id["hid"]["contentType"] == "live" and by_id["hid"]["liveStatus"] == "completed"
    assert by_id["hid"]["actualStartTime"] == "2026-10-15T09:00:00Z" != by_id["hid"]["publishedAt"]
    assert skipped == {"prem": HIDDEN_VIEW_COUNT_REASON, "running": HIDDEN_VIEW_COUNT_REASON, "gone": SKIP_REASON_NO_DATA}


def test_the_reason_matches_what_the_production_parser_reports():
    """If the production parser's wording changed, the hidden-count ids would silently stay undated: pin it."""
    youtube = _FakeYouTube([{"items": [_item("hid", views=False)]}])
    _videos, skipped = backfill.get_video_statistics(youtube, ["hid"])
    assert skipped == {"hid": HIDDEN_VIEW_COUNT_REASON}


def test_no_hidden_count_means_no_extra_request():
    """The extra request is spent only for a batch that has a hidden-count video."""
    youtube = _FakeYouTube([{"items": [_item("ok")]}])
    videos, skipped = get_backfill_statistics(youtube, ["ok", "gone"])
    assert len(youtube.calls) == 1 and [v["videoId"] for v in videos] == ["ok"] and skipped == {"gone": SKIP_REASON_NO_DATA}


def test_a_failed_extra_request_keeps_the_first_answer_and_the_skips(monkeypatch, capsys):
    """An API failure of the re-read changes nothing: the video stays undated (eligible for a later run), the others are kept."""
    monkeypatch.setattr(backfill, "get_archive_probe", lambda youtube, ids: (_ for _ in ()).throw(YouTubeAPIError("boom")))
    youtube = _FakeYouTube([{"items": [_item("ok"), _item("hid", views=False)]}])
    videos, skipped = get_backfill_statistics(youtube, ["ok", "hid"])
    assert [v["videoId"] for v in videos] == ["ok"] and skipped == {"hid": HIDDEN_VIEW_COUNT_REASON}
    assert "could not re-read 1 video(s)" in capsys.readouterr().out


def test_quota_exhaustion_on_the_extra_request_is_raised():
    """Exhausted quota stops the run as on the first request (never swallowed as a mere API failure)."""
    def exhausted(youtube, ids):
        raise QuotaExhaustedError("quota")

    youtube = _FakeYouTube([{"items": [_item("hid", views=False)]}])
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(backfill, "get_archive_probe", exhausted)
        with pytest.raises(QuotaExhaustedError):
            get_backfill_statistics(youtube, ["hid"])


def test_run_backfill_uses_it_by_default_and_writes_the_hidden_count_start():
    """End to end through run_backfill's default: the hidden-count livestream is written once, conditionally, with its real start."""
    youtube = _FakeYouTube([{"items": [_item("hid", views=False)]}, {"items": [_item("hid", views=False)]}])
    master: dict[str, str] = {}

    def write_start(video_id, start, run_id):
        """First write wins."""
        if video_id in master:
            return False
        master[video_id] = start
        return True

    rows = [CatalogRow("hid", "live", "completed", None, "2026"), CatalogRow("dated", "live", "completed", "2024-01-01T00:00:00+00:00", "2024")]
    summary = run_backfill(rows, execute=True, manifest_store=object(), youtube_factory=lambda: youtube, write_start=write_start,
                           patch=lambda store, shard, apply: None, read_start_now=lambda v: (master.get(v), None))
    assert master == {"hid": "2026-10-15T09:00:00+00:00"} and len(youtube.calls) == 2
    assert summary["startsWritten"] == 1 and summary["unparseable"] == 0 and summary["youtubeRequests"] == 1
