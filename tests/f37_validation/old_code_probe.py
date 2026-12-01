"""Runs the PRE-F37 code (the develop tree exported to a scratch directory, passed as argv[1]) against NEW-format data. TEST-ONLY helper for
test_rolling_deploy_old_code.py; prints one JSON object. argv[2]: path of a NEW-format manifest shard (parquet); argv[3]: where to write the bytes
the old writer would produce from it; argv[4]: path of a NEW-format ranking-result JSON."""

import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "src"))

from tracking import tracking_manifest as manifest  # noqa: E402  (the OLD module: its ManifestEntry has no actual_start_at)

out: dict = {"oldManifestHasField": hasattr(manifest.ManifestEntry, "actual_start_at") or "actual_start_at" in getattr(manifest.ManifestEntry, "__dataclass_fields__", {})}

entries = manifest.deserialize_manifest(Path(sys.argv[2]).read_bytes())
out["oldReaderEntryCount"] = len(entries)
Path(sys.argv[3]).write_bytes(manifest.serialize_manifest(entries))  # what an old patch_shard writer would put back

from api import read_api  # noqa: E402

payload = json.loads(Path(sys.argv[4]).read_text(encoding="utf-8"))


class _Store:
    def read_result(self, report_date, creator_id):
        return payload


class _StoreClass:
    @classmethod
    def from_environment_or_default(cls, *, s3_client=None):
        return _Store()


read_api.S3VideoRankingStore = _StoreClass
read_api._leaderboard_report_dates = lambda raw: [date.fromisoformat(payload["reportDate"])]
try:
    recent = read_api.get_recent_creator_videos({"creatorId": payload["creatorId"]}, now=datetime(2026, 11, 25, 3, 0, tzinfo=timezone.utc))
    out["oldRecentOk"] = True
    out["oldRecentKeys"] = sorted({key for row in recent["videos"] for key in row})
    out["oldRecentCount"] = len(recent["videos"])
except Exception as exc:  # noqa: BLE001
    out["oldRecentOk"] = False
    out["oldRecentError"] = repr(exc)
out["oldHasOnThisDay"] = hasattr(read_api, "get_creator_videos_on_this_day")

from tracking import video_master  # noqa: E402

# A Video Master item as the backfill leaves it (the start and the run that wrote it).
marked = video_master._parse_video({"videoId": "ls-1", "creatorId": payload["creatorId"], "title": "t", "publishedAt": "2025-03-15T05:00:00+00:00",
                                    "contentType": "live", "liveStatus": "completed", "actualStartAt": "2025-03-15T01:00:00+00:00", "actualStartBackfillRun": "r"})
out["oldReadsMarkedRecord"] = marked.video_id
print(json.dumps(out))
