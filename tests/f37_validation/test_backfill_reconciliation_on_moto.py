"""F37 finding F2 on fake AWS (TEST-ONLY, moto): lost confirmations, interrupted runs, partial failures, repeated rollback, duplicate processing and
data integrity. The real Video Master writer, history worker, manifest patch, backfill and rollback are used; YouTube is a scripted fake."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from botocore.client import BaseClient
from botocore.exceptions import ReadTimeoutError
from moto import mock_aws

from scripts.backfill import backfill_video_actual_start as backfill
from scripts.backfill import rollback_video_actual_start as rollback
from scripts.backfill.backfill_video_actual_start import Checkpoint, Ledger, rows_from_master_items, run_backfill
from stores import dynamodb_store
from stores.history_store import HISTORY_SHARD_COUNT, shard_for_video
from tests.f37_validation.pipeline_env import BUCKET, CREATOR, create_world, publish_manifest_from_master, run_daily_shards, yesterday_in_tokyo
from tracking.tracking_manifest import S3TrackingManifestStore, patch_shard, publish_tracking_manifest
from tracking.video_master import Video

pytestmark = pytest.mark.usefixtures("frozen_clock", "no_waiting_time")  # the tests build videos on fixed dates: the clock stands still on the day they were written against

START = "2024-03-14T16:30:00+00:00"
RAW_START = "2024-03-14T16:30:00Z"
OWN = "2023-01-01T00:00:00+00:00"
IDS = [f"ls-{i:03d}" for i in range(12)]


@pytest.fixture
def world(monkeypatch):
    """Fake S3 + Video Master: 12 completed livestreams without a start, one with its own start and one upload."""
    monkeypatch.setenv("YOBI_HISTORY_BUCKET", BUCKET)
    with mock_aws():
        s3 = create_world()
        videos = [Video(video_id=video_id, creator_id=CREATOR, title=video_id, published_at="2024-03-15T05:00:00+00:00", activity_state="Hot",
                        content_type="live", live_status="completed", topic="chatting") for video_id in IDS]
        videos.append(Video(video_id="own", creator_id=CREATOR, title="own", published_at="2024-03-15T05:00:00+00:00", activity_state="Warm",
                            content_type="live", live_status="completed", actual_start_at=OWN))
        videos.append(Video(video_id="upload", creator_id=CREATOR, title="u", published_at="2024-03-15T05:00:00+00:00", activity_state="Warm", content_type="upload"))
        dynamodb_store.upsert_videos(videos)
        publish_manifest_from_master(s3)
        yield s3


def _youtube(youtube, ids):
    """Every id is a completed livestream with the same start."""
    return [{"videoId": i, "contentType": "live", "liveStatus": "completed", "actualStartTime": RAW_START} for i in ids], {}


def _store(world) -> S3TrackingManifestStore:
    """The manifest store on fake S3."""
    return S3TrackingManifestStore(BUCKET, s3_client=world)


def _backfill(world, tmp_path, *, ledger: str = "ledger.jsonl", **kwargs):
    """One executing backfill run over the current catalog."""
    kwargs.setdefault("write_start", dynamodb_store.set_video_actual_start)
    return run_backfill(rows_from_master_items(dynamodb_store.scan_video_actual_start_items()), execute=True,
                        checkpoint=Checkpoint.load(tmp_path / (ledger + ".checkpoint")), manifest_store=_store(world), youtube_factory=lambda: object(),
                        get_statistics=_youtube, ledger=Ledger(tmp_path / ledger), **kwargs)


def _rollback(world, tmp_path, *, ledger: str = "ledger.jsonl", **kwargs):
    """One rollback run from the named ledger."""
    path = tmp_path / ledger
    kwargs.setdefault("ledger", Ledger(path))
    return rollback.run_rollback(rollback.planned_entries(path), manifest_store=_store(world), **kwargs)


def _items() -> dict[str, dict]:
    """Every raw Video Master item: the full data, so any unintended change shows."""
    table = rollback._video_master_table()
    return {item["videoId"]: item for item in table.scan(ConsistentRead=True)["Items"]}


def _manifest(world) -> dict[str, str | None]:
    """videoId -> start for every manifest entry."""
    found: dict[str, str | None] = {}
    for shard in range(HISTORY_SHARD_COUNT):
        found.update({entry.video_id: entry.actual_start_at for entry in _store(world).read_shard_for_patch(shard)[0]})
    return found


def _everything(world):
    """Video Master items and manifest starts together."""
    return _items(), _manifest(world)


def _records(tmp_path, ledger: str = "ledger.jsonl") -> list[dict]:
    """The ledger's write records (run records left out)."""
    records = [json.loads(line) for line in (tmp_path / ledger).read_text(encoding="utf-8").splitlines()]
    return [record for record in records if "record" not in record]


def _lose_answers(ids):
    """The write really happens; its answer never arrives."""

    def write(video_id, start, run_id):
        """Write, then lose the answer for the chosen ids."""
        result = dynamodb_store.set_video_actual_start(video_id, start, run_id)
        if video_id in ids:
            raise ReadTimeoutError(endpoint_url="http://dynamodb.invalid")
        return result

    return write


# --- lost confirmations ------------------------------------------------------------------------------------------------------------------------


def test_a_write_whose_answer_was_lost_is_recorded_failed_and_still_rolled_back(world, tmp_path):
    """The finding as reproduced: after the rollback nothing of the backfill is left, in Video Master or in the manifest."""
    before = _everything(world)
    lost = set(IDS[::3])
    summary = _backfill(world, tmp_path, write_start=_lose_answers(lost))
    assert summary["writeFailed"] == len(lost)
    assert {r["videoId"] for r in _records(tmp_path) if r["state"] == "failed"} == lost
    assert _items()[IDS[0]]["actualStartAt"] == START  # it landed

    result = _rollback(world, tmp_path)

    assert (result["status"], result["removed"], result["unproven"], result["failed"]) == ("COMPLETE", len(IDS), 0, 0)
    assert _everything(world) == before


def test_a_retried_write_that_is_answered_with_a_rejection_is_still_rolled_back(world, tmp_path):
    """An answer lost, then a rejection (a retry layer that does not recognise its own write): recorded "rejected", removed all the same."""
    before = _everything(world)

    def rejected_after_landing(video_id, start, run_id):
        """The write lands; the answer says it was rejected."""
        dynamodb_store.set_video_actual_start(video_id, start, run_id)
        return False

    summary = _backfill(world, tmp_path, write_start=rejected_after_landing)
    assert (summary["startsWritten"], summary["masterRejected"]) == (0, len(IDS))

    result = _rollback(world, tmp_path)

    assert (result["status"], result["removed"]) == ("COMPLETE", len(IDS))
    assert _everything(world) == before


def test_a_client_that_resends_the_same_request_gets_success(world, tmp_path, monkeypatch):
    """boto3 resending an UpdateItem whose first answer was lost: the second delivery is accepted, so the outcome is "written"."""
    real = BaseClient._make_api_call

    def deliver_twice(client, operation, params):
        """Send every UpdateItem twice and answer with the second delivery."""
        if operation == "UpdateItem":
            real(client, operation, params)
        return real(client, operation, params)

    monkeypatch.setattr(BaseClient, "_make_api_call", deliver_twice)
    summary = _backfill(world, tmp_path)
    assert (summary["startsWritten"], summary["masterRejected"], summary["writeFailed"]) == (len(IDS), 0, 0)


def test_a_write_that_never_happened_stays_untouched(world, tmp_path):
    """Recorded "failed" and really failed: there is nothing to remove and nothing is reported."""
    before = _everything(world)

    def throttled(video_id, start, run_id):
        """Refuse before anything is written."""
        raise RuntimeError("ThrottlingException")

    _backfill(world, tmp_path, write_start=throttled, max_batches=1)
    result = _rollback(world, tmp_path)
    assert (result["status"], result["removed"], result["unproven"]) == ("COMPLETE", 0, 0) and result["notLanded"] > 0
    assert _everything(world) == before


# --- interrupted runs --------------------------------------------------------------------------------------------------------------------------


class _Killed(BaseException):
    """Stands for the process disappearing: nothing may catch it."""


def test_a_backfill_killed_between_its_writes_and_its_records_is_rolled_back(world, tmp_path):
    """Writes happened, no outcome and no checkpoint was saved: the intent records are enough."""
    before = _everything(world)

    class _DiesBeforeOutcomes(Ledger):
        """A ledger whose process disappears before it records any outcome."""
        def append(self, records):
            """Keep intent records; die on anything later."""
            records = list(records)
            if records and records[0].get("state", "intent") != "intent":  # the run record and intents get through
                raise _Killed()
            super().append(records)

    with pytest.raises(_Killed):
        run_backfill(rows_from_master_items(dynamodb_store.scan_video_actual_start_items()), execute=True, checkpoint=Checkpoint.load(tmp_path / "cp"),
                     manifest_store=_store(world), youtube_factory=lambda: object(), get_statistics=_youtube,
                     write_start=dynamodb_store.set_video_actual_start, ledger=_DiesBeforeOutcomes(tmp_path / "ledger.jsonl"))
    assert {r["state"] for r in _records(tmp_path)} == {"intent"} and any("actualStartBackfillRun" in item for item in _items().values())

    result = _rollback(world, tmp_path)

    assert result["status"] == "COMPLETE" and result["removed"] > 0 and result["unproven"] == 0
    assert _everything(world) == before


def test_an_interrupted_backfill_run_again_is_rolled_back_completely(world, tmp_path):
    """First run lost every answer and mirrored nothing; the second mirrors what landed and finishes. One ledger undoes both."""
    before = _everything(world)
    _backfill(world, tmp_path, write_start=_lose_answers(set(IDS)), max_batches=3)
    second = _backfill(world, tmp_path)
    assert second["manifestReconciled"] > 0 and all(_manifest(world)[i] == START for i in IDS)

    result = _rollback(world, tmp_path)

    assert (result["status"], result["removed"]) == ("COMPLETE", len(IDS))
    assert _everything(world) == before


@pytest.mark.parametrize("complete_line", [False, True])
def test_a_ledger_cut_off_in_its_last_line_is_still_usable(world, tmp_path, complete_line):
    """A process stopped while appending: the unfinished line is ignored, and the next append does not glue onto it."""
    before = _everything(world)
    _backfill(world, tmp_path)
    path = tmp_path / "ledger.jsonl"
    run_id = next(iter(rollback.planned_entries(path)[0].run_ids))
    tail = json.dumps({"videoId": "zz", "actualStartAt": START, "state": "intent", "runId": run_id})
    with path.open("a", encoding="utf-8") as handle:
        handle.write(tail if complete_line else tail[:25])

    entries = rollback.planned_entries(path)
    assert len(entries) == len(IDS) + complete_line
    result = _rollback(world, tmp_path)

    assert (result["status"], result["removed"]) == ("COMPLETE", len(IDS))
    assert _everything(world) == before
    assert all(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines())  # no broken line is left behind


def test_damage_anywhere_else_in_the_ledger_is_refused(world, tmp_path):
    """Only an unfinished LAST line is forgiven."""
    _backfill(world, tmp_path)
    path = tmp_path / "ledger.jsonl"
    path.write_text('{"videoId": "a"\n' + path.read_text(encoding="utf-8"), encoding="utf-8")
    before = _everything(world)
    assert rollback.main(["--ledger", str(path), "--execute", "--yes"]) == 2
    assert _everything(world) == before


def test_a_rollback_killed_between_video_master_and_the_manifest_is_finished_by_the_next_run(world, tmp_path):
    """The "removing" record written first lets the second run clear the manifest although Video Master no longer shows anything."""
    before = _everything(world)
    _backfill(world, tmp_path, write_start=_lose_answers(set(IDS)))
    _backfill(world, tmp_path)  # mirrors the landed values into the manifest

    def dies(*args, **kwargs):
        """The process disappears at the manifest patch."""
        raise _Killed()

    with pytest.raises(_Killed):
        _rollback(world, tmp_path, patch=dies)
    assert any(value == START for value in _manifest(world).values())

    result = _rollback(world, tmp_path)

    assert result["status"] == "COMPLETE" and result["unproven"] == 0
    assert _everything(world) == before


# --- partial failures ---------------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("fault", ["read", "remove", "answer_lost_on_remove", "manifest_read", "manifest_patch"])
def test_each_failing_step_of_a_rollback_is_reported_and_repaired_by_running_again(world, tmp_path, fault):
    """Nothing is half-reported: the run says PARTIAL, the next one completes, and the data ends exactly as it was before the backfill."""
    before = _everything(world)
    _backfill(world, tmp_path)
    bad_shard = shard_for_video(IDS[4])
    kwargs: dict = {}
    store = _store(world)
    if fault == "read":
        def read(video_id):
            """Fail, or change the item, for one video."""
            if video_id == IDS[4]:
                raise RuntimeError("throttled")
            return rollback.read_start(video_id)

        kwargs["read"] = read
    elif fault in ("remove", "answer_lost_on_remove"):
        def remove(video_id, value, run_id):
            """Fail one video's removal, optionally after it happened."""
            if video_id == IDS[4]:
                if fault == "answer_lost_on_remove":
                    rollback.remove_actual_start(video_id, value, run_id)
                raise ReadTimeoutError(endpoint_url="http://dynamodb.invalid")
            return rollback.remove_actual_start(video_id, value, run_id)

        kwargs["remove"] = remove
    elif fault == "manifest_read":
        real_read = store.read_shard_for_patch

        def read_shard(shard):
            """Fail for one manifest shard."""
            if shard == bad_shard:
                raise RuntimeError("S3 unavailable")
            return real_read(shard)

        store.read_shard_for_patch = read_shard
    else:
        def patch(manifest_store, shard, apply):
            """Fail for one manifest shard."""
            if shard == bad_shard:
                raise RuntimeError("precondition failed")
            return patch_shard(manifest_store, shard, apply)

        kwargs["patch"] = patch

    path = tmp_path / "ledger.jsonl"
    first = rollback.run_rollback(rollback.planned_entries(path), manifest_store=store, ledger=Ledger(path), **kwargs)
    assert first["status"].startswith("PARTIAL") and first["failed"] + first["manifestFailed"] >= 1

    second = _rollback(world, tmp_path)
    assert second["status"] == "COMPLETE" and second["unproven"] == 0
    assert _everything(world) == before


def test_a_value_that_changes_between_the_read_and_the_removal_is_not_removed(world, tmp_path):
    """The removal is conditional on exactly what was read."""
    _backfill(world, tmp_path)
    newer = "2024-03-14T17:00:00+00:00"

    def read(video_id):
        """Fail, or change the item, for one video."""
        stored = rollback.read_start(video_id)
        if video_id == IDS[2]:
            dynamodb_store.upsert_videos([replace(dynamodb_store.get_video(video_id), actual_start_at=newer, actual_start_backfill_run=None)])
        return stored

    result = _rollback(world, tmp_path, read=read)
    assert result["status"].startswith("PARTIAL") and result["failed"] == 1
    assert _items()[IDS[2]]["actualStartAt"] == newer
    assert _rollback(world, tmp_path)["status"] == "COMPLETE" and _items()[IDS[2]]["actualStartAt"] == newer


@pytest.mark.parametrize("value, run, asked_run, removed", [
    (START, "mine", "mine", True),
    (START, "other", "mine", False),                          # the same time, stored meanwhile by another run
    (START, None, "mine", False),                             # the same time, stored meanwhile by another writer
    ("2024-03-14T17:00:00+00:00", "mine", "mine", False),     # this run's id on a different time
    ("2024-03-14T17:00:00+00:00", "other", "mine", False),
])
def test_a_removal_needs_both_the_value_and_the_run_to_be_as_read(world, value, run, asked_run, removed):
    """The whole condition of the conditional update, case by case: neither the time nor the run id alone is enough."""
    video = dynamodb_store.get_video(IDS[0])
    dynamodb_store.upsert_videos([replace(video, actual_start_at=value, actual_start_backfill_run=run)])
    before = _items()[IDS[0]]

    assert rollback.remove_actual_start(IDS[0], START, asked_run) is removed

    after = _items()[IDS[0]]
    assert after == ({k: v for k, v in before.items() if k not in ("actualStartAt", "actualStartBackfillRun")} if removed else before)


@pytest.mark.parametrize("run", [None, ""])
def test_there_is_no_way_to_remove_a_value_without_a_run_id(world, run):
    """The removal itself refuses, whatever the caller thinks it knows."""
    dynamodb_store.upsert_videos([replace(dynamodb_store.get_video(IDS[0]), actual_start_at=START)])
    before = _items()[IDS[0]]
    with pytest.raises(ValueError):
        rollback.remove_actual_start(IDS[0], START, run)
    assert _items()[IDS[0]] == before


def test_a_start_another_run_stores_between_the_read_and_the_removal_survives(world, tmp_path):
    """Same time, different run, in the window: the removal is refused, reported, and the next run sees whose it is."""
    _backfill(world, tmp_path)

    def read(video_id):
        """Fail, or change the item, for one video."""
        stored = rollback.read_start(video_id)
        if video_id == IDS[2]:
            dynamodb_store.upsert_videos([replace(dynamodb_store.get_video(video_id), actual_start_backfill_run="another-run")])
        return stored

    result = _rollback(world, tmp_path, read=read)
    assert result["status"].startswith("PARTIAL") and result["failed"] == 1
    assert _items()[IDS[2]]["actualStartBackfillRun"] == "another-run" and _manifest(world)[IDS[2]] == START
    again = _rollback(world, tmp_path)
    # The manifest copy still carries this ledger's run id, so it is this ledger's to clear; the other run's Video Master value stays.
    assert again["status"] == "COMPLETE" and _items()[IDS[2]]["actualStartBackfillRun"] == "another-run"
    assert _manifest(world)[IDS[2]] is None
    assert _rollback(world, tmp_path)["status"] == "COMPLETE" and _items()[IDS[2]]["actualStartAt"] == START


# --- repeated rollback and duplicate processing ----------------------------------------------------------------------------------------------


def test_running_the_rollback_again_changes_nothing(world, tmp_path):
    """Neither the data nor the ledger moves on a second and third run."""
    _backfill(world, tmp_path)
    _rollback(world, tmp_path)
    after, ledger = _everything(world), (tmp_path / "ledger.jsonl").read_bytes()
    versions = {item["Key"]: item["ETag"] for item in world.list_objects_v2(Bucket=BUCKET)["Contents"]}

    for _ in range(2):
        result = _rollback(world, tmp_path)
        assert (result["status"], result["removed"], result["alreadyRolledBack"]) == ("COMPLETE", 0, len(IDS))

    assert _everything(world) == after and (tmp_path / "ledger.jsonl").read_bytes() == ledger
    assert {item["Key"]: item["ETag"] for item in world.list_objects_v2(Bucket=BUCKET)["Contents"]} == versions


def test_a_start_observed_again_after_the_rollback_is_never_removed(world, tmp_path):
    """The daily worker stores the same value again (no run id): repeated rollbacks leave it and report it until an operator accepts it."""
    _backfill(world, tmp_path)
    _rollback(world, tmp_path)
    video = dynamodb_store.get_video(IDS[1])
    dynamodb_store.upsert_videos([replace(video, actual_start_at=START)])

    for _ in range(2):
        result = _rollback(world, tmp_path)
        assert (result["status"], result["reobserved"], result["removed"], result["unproven"]) == (rollback.STATUS_NEEDS_REVIEW, 1, 0, 1)
    assert _items()[IDS[1]]["actualStartAt"] == START


def test_a_marked_start_that_a_stale_writer_puts_back_is_removed_by_the_next_run(world, tmp_path):
    """A writer that read before the removal and wrote after it restores value and run id together; the id still identifies it."""
    before = _everything(world)
    _backfill(world, tmp_path)
    stale = dynamodb_store.get_video(IDS[3])
    _rollback(world, tmp_path)
    dynamodb_store.upsert_videos([stale])

    result = _rollback(world, tmp_path)

    assert (result["status"], result["removed"]) == ("COMPLETE", 1)
    assert _everything(world) == before


def test_two_backfill_runs_over_the_same_plan_write_each_video_once_and_undo_only_their_own(world, tmp_path):
    """Duplicate processing: both runs planned the same videos. Each ledger removes exactly what its own run stored."""
    before = _everything(world)
    stale_rows = rows_from_master_items(dynamodb_store.scan_video_actual_start_items())
    first = _backfill(world, tmp_path, ledger="a.jsonl", batch_size=1, max_batches=5)
    second = run_backfill(stale_rows, execute=True, checkpoint=Checkpoint.load(tmp_path / "b.cp"), manifest_store=_store(world),
                          youtube_factory=lambda: object(), get_statistics=_youtube, write_start=dynamodb_store.set_video_actual_start,
                          ledger=Ledger(tmp_path / "b.jsonl"))
    assert first["startsWritten"] + second["startsWritten"] == len(IDS) and second["masterRejected"] == first["startsWritten"] == 5

    only_b = _rollback(world, tmp_path, ledger="b.jsonl")
    assert (only_b["status"], only_b["removed"], only_b["otherRun"], only_b["unproven"]) == ("COMPLETE", len(IDS) - 5, 5, 0)
    assert sum(item.get("actualStartAt") == START for item in _items().values()) == 5

    only_a = _rollback(world, tmp_path, ledger="a.jsonl")
    assert (only_a["status"], only_a["removed"]) == ("COMPLETE", 5)
    assert _everything(world) == before


# --- data integrity against other writers --------------------------------------------------------------------------------------------------


def test_the_same_value_stored_by_another_writer_is_left_and_not_mistaken_for_the_backfills(world, tmp_path):
    """The backfill was refused because the lifecycle got there first with the same time: the refusal proves the value is not the backfill's."""

    def beaten(video_id, start, run_id):
        """Another writer stores the same start just before the backfill's write."""
        if video_id == IDS[0]:
            assert dynamodb_store.set_video_live_status(video_id, "completed", start)
        return dynamodb_store.set_video_actual_start(video_id, start, run_id)

    summary = _backfill(world, tmp_path, write_start=beaten)
    assert summary["masterRejected"] == 1

    result = _rollback(world, tmp_path)

    assert (result["status"], result["removed"], result["independent"], result["unproven"]) == ("COMPLETE", len(IDS) - 1, 1, 0)
    assert _items()[IDS[0]]["actualStartAt"] == START and "actualStartBackfillRun" not in _items()[IDS[0]]


def test_a_manifest_only_value_of_an_unconfirmed_write_is_left_for_review(world, tmp_path):
    """The daily worker saves a start on the manifest before Video Master: a failed backfill write must not clear it."""

    def worker_saved_it(video_id, start, run_id):
        """The start reaches the manifest while the backfill's write fails."""
        if video_id == IDS[0]:
            patch_shard(_store(world), shard_for_video(video_id),
                        lambda entries: [replace(e, actual_start_at=start) if e.video_id == video_id else e for e in entries])
            raise RuntimeError("ThrottlingException")
        return dynamodb_store.set_video_actual_start(video_id, start, run_id)

    _backfill(world, tmp_path, write_start=worker_saved_it)
    for _ in range(2):
        result = _rollback(world, tmp_path)
        assert result["status"].startswith("NEEDS REVIEW") and result["unprovenVideos"][0]["storedIn"] == "manifestOnly"
        assert _manifest(world)[IDS[0]] == START


def test_the_daily_worker_keeps_the_run_id_so_the_rollback_still_works(world, tmp_path, monkeypatch):
    """The real history worker rewrites every backfilled item (switch on); the rollback still proves and removes the values."""
    monkeypatch.setenv("YOBI_ACTUAL_START_WRITES", "true")
    _backfill(world, tmp_path)
    observed = {"title": "t", "publishedAt": "2024-03-15T05:00:00Z", "viewCount": 5, "contentType": "live", "liveStatus": "completed", "actualStartTime": RAW_START}
    run_daily_shards(world, monkeypatch, {video_id: observed for video_id in IDS}, yesterday_in_tokyo())
    rewritten = _items()
    assert all(rewritten[i]["snapshotCount"] == 1 and "actualStartBackfillRun" in rewritten[i] for i in IDS)

    result = _rollback(world, tmp_path)

    assert (result["status"], result["removed"], result["unproven"]) == ("COMPLETE", len(IDS), 0)
    after = _items()
    assert all("actualStartAt" not in after[i] and "actualStartBackfillRun" not in after[i] and after[i]["snapshotCount"] == 1 for i in IDS)
    assert all(_manifest(world)[i] is None for i in IDS)
    assert after["own"]["actualStartAt"] == OWN


def test_nothing_but_the_backfilled_attributes_ever_changes(world, tmp_path):
    """Across backfill and rollback every other attribute of every item stays byte for byte, the other writer's start and the upload included."""
    before = _items()
    _backfill(world, tmp_path, write_start=_lose_answers(set(IDS[:4])))
    during = _items()
    assert {k: {a: v for a, v in item.items() if a not in ("actualStartAt", "actualStartBackfillRun")} for k, item in during.items() if k in IDS} == {
        k: item for k, item in before.items() if k in IDS}
    assert during["own"] == before["own"] and during["upload"] == before["upload"]
    _rollback(world, tmp_path)
    assert _items() == before


# --- the command line ----------------------------------------------------------------------------------------------------------------------------


def test_dry_run_and_reconcile_write_nothing(world, tmp_path, capsys):
    """The dry run reads only the ledger; --reconcile reads the data and says what would happen."""
    _backfill(world, tmp_path, write_start=_lose_answers(set(IDS[:2])))
    path, report = str(tmp_path / "ledger.jsonl"), tmp_path / "report.json"
    data, ledger = _everything(world), (tmp_path / "ledger.jsonl").read_bytes()

    assert rollback.main(["--ledger", path]) == 0
    assert "recorded failed: 2" in capsys.readouterr().out
    assert rollback.main(["--ledger", path, "--reconcile", "--report-file", str(report), "--max-reads-per-second", "10000"]) == 0
    assert "RECONCILED" in capsys.readouterr().out
    assert json.loads(report.read_text(encoding="utf-8"))["removed"] == len(IDS)
    assert _everything(world) == data and (tmp_path / "ledger.jsonl").read_bytes() == ledger


def test_unproven_values_make_the_command_exit_1(world, tmp_path, capsys):
    """An operator or a script cannot mistake a rollback with something left for a clean one."""

    def lost_beside_another_writer(video_id, start, run_id):
        """The write fails without an answer while another writer stores the same start."""
        dynamodb_store.set_video_live_status(video_id, "completed", start)
        raise ReadTimeoutError(endpoint_url="http://dynamodb.invalid")

    _backfill(world, tmp_path, write_start=lost_beside_another_writer, max_batches=1)
    path = str(tmp_path / "ledger.jsonl")
    args = ["--ledger", path, "--max-writes-per-second", "1000", "--max-reads-per-second", "1000"]
    before = _items()
    assert rollback.main([*args, "--reconcile"]) == 1
    assert rollback.main([*args, "--execute", "--yes"]) == 1
    assert rollback.main([*args, "--verify"]) == 1
    assert "NEEDS REVIEW" in capsys.readouterr().out and _items() == before


def test_a_value_restored_after_the_rollback_is_caught_by_verify(world, tmp_path, capsys):
    """A writer holding an older read puts the removed start and its run id back although the rollback reported COMPLETE: --verify refuses to call
    the rollback finished until another --execute has removed it."""
    _backfill(world, tmp_path)
    path = str(tmp_path / "ledger.jsonl")
    args = ["--ledger", path, "--max-writes-per-second", "1000", "--max-reads-per-second", "1000"]
    assert rollback.main([*args, "--verify"]) == 1  # nothing removed yet
    stale = dynamodb_store.get_video(IDS[0])  # read before the removal

    assert rollback.main([*args, "--execute", "--yes"]) == 0
    assert rollback.NOT_FINAL_NOTE in capsys.readouterr().out
    assert rollback.main([*args, "--verify"]) == 0
    dynamodb_store.upsert_videos([stale])  # the late whole-item write

    data, ledger = _everything(world), (tmp_path / "ledger.jsonl").read_bytes()
    assert rollback.main([*args, "--verify"]) == 1
    assert "NOT VERIFIED" in capsys.readouterr().out
    assert _everything(world) == data and (tmp_path / "ledger.jsonl").read_bytes() == ledger  # --verify writes nothing
    assert rollback.main([*args, "--execute", "--yes"]) == 0
    assert rollback.main([*args, "--verify"]) == 0
    assert _items()[IDS[0]].get("actualStartAt") is None


def test_a_manifest_copy_restored_after_the_rollback_is_caught_and_cleared(world, tmp_path):
    """A collector package that predates the consistency protocol publishes an older Video Master read as it stands and brings back only the
    manifest copy: --verify must refuse, --execute must clear it. The current collector refuses to do this (test_manifest_consistency_on_moto)."""
    _backfill(world, tmp_path)
    args = ["--ledger", str(tmp_path / "ledger.jsonl"), "--max-writes-per-second", "1000", "--max-reads-per-second", "1000"]
    stale = dynamodb_store.load_videos()  # read before the removal
    as_listed = {video.video_id: (video.actual_start_at, video.actual_start_backfill_run) for video in stale}

    assert rollback.main([*args, "--execute", "--yes"]) == 0
    publish_tracking_manifest(stale, S3TrackingManifestStore(BUCKET, s3_client=world), current_starts=lambda: as_listed)

    assert _items()[IDS[0]].get("actualStartAt") is None and _manifest(world)[IDS[0]] == START
    assert rollback.main([*args, "--verify"]) == 1
    assert rollback.main([*args, "--execute", "--yes"]) == 0
    assert rollback.main([*args, "--verify"]) == 0
    assert all(_manifest(world)[video_id] is None for video_id in IDS)


def test_a_manifest_copy_of_a_write_that_never_landed_is_not_cleared_by_a_later_run(world, tmp_path):
    """A write that never happened is settled by the first rollback. A start a writer saves to the manifest afterwards (before its own Video Master
    write, which is what a retry recovers from) was never this tool's, so later runs leave it and say so."""

    def throttled(video_id, start, run_id):
        """Refuse before anything is written."""
        raise RuntimeError("ThrottlingException")

    _backfill(world, tmp_path, write_start=throttled, max_batches=1)
    assert _rollback(world, tmp_path)["notLanded"] > 0
    attempted = sorted(entry.video_id for entry in rollback.planned_entries(tmp_path / "ledger.jsonl"))[0]
    patch_shard(S3TrackingManifestStore(BUCKET, s3_client=world), shard_for_video(attempted),
                lambda entries: [replace(e, actual_start_at=START) if e.video_id == attempted else e for e in entries])
    args = ["--ledger", str(tmp_path / "ledger.jsonl"), "--max-writes-per-second", "1000", "--max-reads-per-second", "1000"]

    assert rollback.main([*args, "--verify"]) == 1
    assert rollback.main([*args, "--execute", "--yes"]) == 1
    assert _manifest(world)[attempted] == START


@pytest.mark.parametrize("argv", [
    ["--execute", "--yes", "--reconcile"], ["--verify", "--reconcile"], ["--execute", "--yes", "--verify"], ["--max-reads-per-second", "0"],
    ["--accept-kept", "f.json"], ["--accept-kept", "f.json", "--yes", "--verify"], ["--accept-kept", "f.json", "--yes", "--execute"],
])
def test_contradictory_or_unsafe_options_are_refused(world, tmp_path, argv):
    """Exit 2, nothing read or written."""
    (tmp_path / "l.jsonl").write_text("", encoding="utf-8")
    assert rollback.main(["--ledger", str(tmp_path / "l.jsonl"), *argv]) == 2


@pytest.mark.parametrize("option", ["--remove-unproven", "--include-unconfirmed"])
def test_no_option_removes_unattributed_values(world, tmp_path, option):
    """The options that once did are gone: the command refuses to start."""
    with pytest.raises(SystemExit) as refused:
        rollback.main(["--ledger", str(tmp_path / "l.jsonl"), "--execute", "--yes", option])
    assert refused.value.code == 2


def test_reconcile_needs_an_explicit_bucket(world, tmp_path, monkeypatch):
    """No default bucket is ever assumed."""
    (tmp_path / "l.jsonl").write_text("", encoding="utf-8")
    monkeypatch.delenv("YOBI_HISTORY_BUCKET")
    assert rollback.main(["--ledger", str(tmp_path / "l.jsonl"), "--reconcile"]) == 2


def test_a_ledger_without_run_ids_is_refused(world, tmp_path):
    """Without a run id nothing can be proven, so such a file is not accepted as evidence at all."""
    for video_id in IDS[:3]:
        dynamodb_store.upsert_videos([replace(dynamodb_store.get_video(video_id), actual_start_at=START)])
    Ledger(tmp_path / "ledger.jsonl").append({"videoId": v, "actualStartAt": START, "state": "written"} for v in IDS[:3])
    before = _everything(world)
    for mode in (["--execute", "--yes"], ["--verify"], ["--reconcile"], []):
        assert rollback.main(["--ledger", str(tmp_path / "ledger.jsonl"), *mode]) == 2
    assert _everything(world) == before


def test_the_backfill_counts_stored_starts_it_cannot_use_and_leaves_them(world, tmp_path):
    """F4: a stored start without an offset is not eligible, not rewritten, and reported."""
    dynamodb_store.upsert_videos([replace(dynamodb_store.get_video("own"), actual_start_at="2023-01-01T00:00:00")])
    before = _items()["own"]
    summary = _backfill(world, tmp_path)
    assert (summary["completedWithUnusableStart"], summary["completedWithActualStart"], summary["startsWritten"]) == (1, 1, len(IDS))
    assert _items()["own"] == before
    assert backfill.plan_backfill(rows_from_master_items(dynamodb_store.scan_video_actual_start_items()))["eligible"] == 0
