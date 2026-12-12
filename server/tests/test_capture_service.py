"""Collector tests use actual SQLite/temp directories and synthetic fetch/journal boundaries only."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

from capture_service import CaptureError, CaptureService, LEASE_MS, KEEP_MS


class Clock:
    def __init__(self):
        self.now = 1_700_000_000_000

    def __call__(self):
        return self.now

    def advance(self, milliseconds):
        self.now += milliseconds


class JournalDouble:
    """Actual independent SQLite, so collector file/transaction/restart behavior is exercised."""
    def __init__(self, path, **limits):
        assert limits == {"max_bytes": 16 * 1024 * 1024, "max_events": 100000}
        self.path = Path(path)
        self.db = sqlite3.connect(self.path)
        self.db.execute("CREATE TABLE IF NOT EXISTS events(kind TEXT, source TEXT, payload TEXT)")

    def apply(self, source, snapshot):
        self.db.execute("INSERT INTO events VALUES('snapshot',?,?)", (source, json.dumps(snapshot)))
        self.db.commit()
        return {"accepted": True}

    def note_gap(self, source, reason, *, as_of_ms=None):
        self.db.execute("INSERT INTO events VALUES('gap',?,?)", (source, json.dumps({"reason": reason})))
        self.db.commit()

    def stats(self):
        return {"events": self.db.execute("SELECT COUNT(*) FROM events").fetchone()[0],
                "database_bytes": self.path.stat().st_size,
                "partial": bool(self.db.execute("SELECT 1 FROM events WHERE kind='gap'").fetchone())}

    def read(self, cursor=None, max_events=50, max_chars=12000, max_tokens=4000):
        rows = self.db.execute("SELECT rowid,kind,payload FROM events WHERE rowid>? ORDER BY rowid LIMIT ?",
                               (int(cursor or 0), max_events)).fetchall()
        return {"events": [{"seq": row[0], "kind": row[1], "value": json.loads(row[2])} for row in rows],
                "next_cursor": str(rows[-1][0]) if rows else cursor,
                "budget": {"max_events": max_events, "max_chars": max_chars, "max_tokens": max_tokens}}

    def context(self, source_id=None, *, max_chars=12000, max_tokens=4000):
        return dict(self.read(), source_id=source_id)

    def close(self):
        self.db.close()


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "captures"
        self.clock = Clock()
        self.journal_patch = patch.dict(sys.modules, {"live_journal": types.SimpleNamespace(LiveJournal=JournalDouble)})
        self.journal_patch.start()
        self.service = CaptureService(self.root, clock=self.clock)

    def tearDown(self):
        self.journal_patch.stop()
        self.temp.cleanup()

    def active(self, revision=1, text="LOCAL_SYNTHETIC_CAPTION"):
        return {"state": "active", "as_of_ms": self.clock.now, "seconds": 300,
                "session_started_ms": 1_700_000_000_000, "cache_updated_ms": self.clock.now,
                "revision": revision, "matched": 1, "earlier_segments_omitted": 0,
                "segments": [{"start_ms": self.clock.now, "end_ms": self.clock.now,
                              "text": text, "is_final": True, "text_truncated": False}]}

    def start(self, request="capture-fixture-1", duration=5, poll=45):
        return self.service.start(request, duration, poll)

    def error(self, code, action, status=400):
        with self.assertRaises(CaptureError) as caught:
            action()
        self.assertEqual((code, status), (caught.exception.code, caught.exception.status))

    def test_validation_and_no_job(self):
        self.assertEqual(self.service.status(), {"capture_id": None, "state": "none", "active": False})
        for request in (None, "short", "../bad-request", "x" * 97, "invalid~request"):
            self.error("invalid_capture_request_id", lambda request=request: self.start(request))
        for duration in (True, 4, 721, 5.0):
            self.error("invalid_capture_duration", lambda duration=duration: self.start(duration=duration))
        for poll in (True, 19, 121, 45.0):
            self.error("invalid_capture_poll_interval", lambda poll=poll: self.start(poll=poll))
        for invalid in ("../records.py", "a" * 31, "A" * 32):
            self.error("invalid_capture_id", lambda invalid=invalid: self.service.stop(invalid))
        self.error("capture_not_found", lambda: self.service.status("f" * 32), 404)
        self.assertTrue(self.start("capture:valid-id")["active"])

    def test_idempotency_and_single_active(self):
        first = self.start()
        self.assertRegex(first["capture_id"], r"^[0-9a-f]{32}$")
        self.assertFalse(first["idempotent"])
        self.assertEqual(first["capture_id"], self.start()["capture_id"])
        self.assertTrue(self.start()["idempotent"])
        self.error("capture_request_conflict", lambda: self.start(duration=6), 409)
        self.error("active_capture_exists", lambda: self.start("capture-fixture-2"), 409)
        self.service.stop(first["capture_id"])
        second = self.start("capture-fixture-2")
        self.assertNotEqual(first["capture_id"], second["capture_id"])
        self.assertEqual(self.start()["state"], "stopped")

    def test_concurrent_same_and_distinct_start(self):
        other = CaptureService(self.root, clock=self.clock)
        barrier = threading.Barrier(2)
        def start(service):
            barrier.wait()
            return service.start("capture-concurrent", 5, 45)
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(start, (self.service, other)))
        self.assertEqual(outcomes[0]["capture_id"], outcomes[1]["capture_id"])
        self.assertEqual(sorted(row["idempotent"] for row in outcomes), [False, True])
        self.service.stop(outcomes[0]["capture_id"])
        barrier = threading.Barrier(2)
        def distinct(index):
            barrier.wait()
            try:
                return other.start("capture-distinct-" + str(index), 5, 45)["state"]
            except CaptureError as error:
                return error.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(distinct, range(2))), ["active_capture_exists", "running"])

    def test_polling_read_and_context(self):
        job = self.start()
        result = self.service.tick(self.active)
        self.assertTrue(result["polled"])
        self.assertEqual(result["capture"]["next_poll_ms"], self.clock.now + 45_000)
        self.assertFalse(self.service.tick(lambda: self.fail("early poll"))["polled"])
        result = self.service.read(job["capture_id"])
        self.assertEqual(len(result["events"]), 1)
        self.assertEqual(result["events"][0]["value"]["seconds"], 300)
        self.assertEqual(result["budget"], {"max_events": 50, "max_chars": 12000, "max_tokens": 12000})
        self.assertEqual(self.service.read(job["capture_id"], view="context")["source_id"], job["capture_id"])
        self.error("invalid_capture_cursor", lambda: self.service.read(job["capture_id"], cursor="1", view="context"))
        self.error("invalid_capture_read", lambda: self.service.read(job["capture_id"], limit=101))

    def test_idle_and_stale_are_not_end_of_class(self):
        job = self.start(duration=90)
        for state in ("no_active_session", "no_recent_update"):
            result = self.service.tick(lambda state=state: {"state": state, "segments": [], "seconds": 300})["capture"]
            self.assertEqual((result["state"], result["activity"], result["active"]), ("idle", state, True))
            self.assertEqual(result["next_poll_ms"], self.clock.now + 120_000)
            self.clock.advance(120_000)
        self.assertTrue(self.service.status(job["capture_id"])["active"])

    def test_offline_backoff_is_bounded_and_no_transcript_invented(self):
        job = self.start(duration=90)
        def offline():
            raise TimeoutError("PRIVATE_FAILURE_MUST_NOT_ESCAPE")
        for expected in (90, 180, 300, 300, 300):
            result = self.service.tick(offline)["capture"]
            self.assertEqual(result["state"], "offline")
            self.assertEqual(result["error"], "records_unavailable")
            self.assertEqual(result["next_poll_ms"], self.clock.now + expected * 1000)
            self.assertNotIn("PRIVATE", json.dumps(result))
            self.clock.advance(expected * 1000)
        events = self.service.read(job["capture_id"])["events"]
        self.assertEqual([event["kind"] for event in events], ["gap"])
        result = self.service.tick(self.active)["capture"]
        self.assertEqual((result["state"], result["consecutive_failures"]), ("running", 0))
        self.assertIsNone(result["error"])
        self.assertTrue(result["partial"])

    def test_invalid_snapshot_is_gap_not_text(self):
        job = self.start()
        result = self.service.tick(lambda: {"state": "active", "segments": "PRIVATE_INVALID"})["capture"]
        self.assertEqual(result["error"], "capture_snapshot_invalid")
        self.assertEqual([row["kind"] for row in self.service.read(job["capture_id"])["events"]], ["gap"])

    def test_stop_discards_inflight_fetch(self):
        job = self.start()
        entered, release = threading.Event(), threading.Event()
        def slow():
            entered.set()
            self.assertTrue(release.wait(3))
            return self.active()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.service.tick, slow)
            self.assertTrue(entered.wait(2))
            other = CaptureService(self.root, clock=self.clock)
            self.assertFalse(other.tick(lambda: self.fail("leased job fetched twice"))["polled"])
            self.assertEqual(other.stop(job["capture_id"])["state"], "stopped")
            release.set()
            result = future.result(3)
        self.assertTrue(result["discarded"])
        self.assertFalse(self.service._journal_path(job["capture_id"]).exists())
        self.assertTrue(self.service.stop(job["capture_id"])["idempotent"])

    def test_expired_fetch_is_discarded(self):
        job = self.start()
        def late():
            self.clock.advance(300_001)
            return self.active()
        result = self.service.tick(late)
        self.assertTrue(result["discarded"])
        self.assertEqual(result["capture"]["state"], "expired")
        self.assertFalse(self.service._journal_path(job["capture_id"]).exists())

    def test_expired_lease_cannot_write_over_new_worker(self):
        job = self.start(duration=90)
        entered, release = threading.Event(), threading.Event()
        def old_fetch():
            entered.set()
            self.assertTrue(release.wait(3))
            return self.active(text="OLD_WORKER")
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.service.tick, old_fetch)
            self.assertTrue(entered.wait(2))
            self.clock.advance(LEASE_MS + 1)
            other = CaptureService(self.root, clock=self.clock)
            self.assertFalse(other.tick(lambda: self.active(text="NEW_WORKER"))["discarded"])
            release.set()
            self.assertTrue(future.result(3)["discarded"])
        events = self.service.read(job["capture_id"])["events"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["value"]["segments"][0]["text"], "NEW_WORKER")

    def test_restart_and_expiry_without_backfill(self):
        job = self.start()
        self.service.tick(self.active)
        other = CaptureService(self.root, clock=self.clock)
        self.assertEqual(other.status()["capture_id"], job["capture_id"])
        self.clock.advance(45_000)
        other.tick(lambda: self.active(2))
        self.assertEqual(len(other.read(job["capture_id"])["events"]), 2)
        self.clock.advance(300_000)
        fresh = CaptureService(self.root, clock=self.clock)
        self.assertFalse(fresh.tick(lambda: self.fail("expired job backfilled"))["polled"])
        self.assertEqual(fresh.status()["state"], "expired")

    def test_expired_lease_alone_does_not_apply(self):
        job = self.start(duration=90)
        def late():
            self.clock.advance(LEASE_MS)
            return self.active()
        self.assertTrue(self.service.tick(late)["discarded"])
        self.assertFalse(self.service.status()["lease_active"])
        self.assertTrue(self.service.tick(self.active)["polled"])
        self.assertEqual(len(self.service.read(job["capture_id"])["events"]), 1)

    def test_retention_count_keeps_tombstone_and_active(self):
        completed = []
        for index in range(13):
            job = self.start("capture-retain-" + str(index))
            self.service.tick(self.active)
            self.service.stop(job["capture_id"])
            completed.append(job["capture_id"])
            self.clock.advance(1)
        self.assertFalse(self.service._journal_path(completed[0]).exists())
        self.assertFalse(self.service.status(completed[0])["retained"])
        self.error("capture_data_expired", lambda: self.service.read(completed[0]), 410)
        self.assertEqual(self.start("capture-retain-0")["capture_id"], completed[0])
        self.assertEqual(sum(self.service._journal_path(value).exists() for value in completed), 12)
        active = self.start("capture-still-active")
        self.service.tick(self.active)
        self.assertTrue(self.service._journal_path(active["capture_id"]).exists())

    def test_retention_age(self):
        job = self.start()
        self.service.tick(self.active)
        self.service.stop(job["capture_id"])
        self.clock.advance(KEEP_MS + 1)
        self.service.tick(lambda: self.fail("no active job"))
        self.assertFalse(self.service._journal_path(job["capture_id"]).exists())
        self.assertFalse(self.service.status(job["capture_id"])["retained"])

    def test_journal_errors_are_fixed_and_lease_released(self):
        self.start()
        class Broken:
            def __init__(self, path, **limits):
                raise ValueError("PRIVATE_JOURNAL_ERROR")
        with patch.dict(sys.modules, {"live_journal": types.SimpleNamespace(LiveJournal=Broken)}):
            result = self.service.tick(self.active)["capture"]
        self.assertEqual(result["error"], "capture_journal_unavailable")
        self.assertFalse(result["lease_active"])
        self.assertNotIn("PRIVATE", json.dumps(result))

    @unittest.skipIf(os.name == "nt", "POSIX mode semantics only")
    def test_permissions(self):
        job = self.start()
        self.service.tick(self.active)
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.service.database.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.service._journal_path(job["capture_id"]).stat().st_mode & 0o777, 0o600)

    def test_cli_once_idle_never_imports_gateway_or_fetches(self):
        env = dict(os.environ, NX1_CLASS_CAPTURE_ROOT=str(Path(self.temp.name) / "cli"))
        result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve().parents[1]/"app/capture_service.py"), "--once"],
                                env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0)
        self.assertFalse(json.loads(result.stdout)["polled"])


class RealJournalCaptureTests(unittest.TestCase):
    """No journal replacement: exercise the shipped LiveJournal through the collector."""
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.clock = Clock()
        self.root = Path(self.temp.name) / "real"
        self.service = CaptureService(self.root, clock=self.clock)
        self.job = self.service.start("real-journal:fixture", 90, 45)

    def tearDown(self):
        self.temp.cleanup()

    def active(self, revision=1, text="LOCAL_SYNTHETIC_CAPTION"):
        return CaptureTests.active(self, revision, text)

    def test_duplicate_correction_and_cursor_restart(self):
        first = self.active()
        self.assertEqual(self.service.tick(lambda: first)["capture"]["state"], "running")
        before = self.service.read(self.job["capture_id"])
        self.assertTrue(before["events"])
        cursor = before["next_cursor"]
        count = self.service.status()["journal_events"]
        self.clock.advance(45_000)
        duplicate = dict(first, as_of_ms=self.clock.now)
        duplicate_job = self.service.tick(lambda: duplicate)["capture"]
        self.assertEqual((duplicate_job["state"], duplicate_job["error"]), ("running", None))
        self.assertEqual(duplicate_job["journal_events"], count)
        self.assertEqual(self.service.read(self.job["capture_id"], cursor=cursor)["events"], [])
        self.clock.advance(45_000)
        changed = json.loads(json.dumps(first))
        changed.update(as_of_ms=self.clock.now, cache_updated_ms=self.clock.now, revision=2)
        changed["segments"][0]["text"] = "LOCAL_CORRECTED_CAPTION"
        self.service.tick(lambda: changed)
        restarted = CaptureService(self.root, clock=self.clock)
        delta = restarted.read(self.job["capture_id"], cursor=cursor)
        self.assertEqual([event["kind"] for event in delta["events"]], ["upsert"])
        context = restarted.read(self.job["capture_id"], view="context")
        self.assertEqual([segment["text"] for segment in context["segments"]], ["LOCAL_CORRECTED_CAPTION"])

    def test_stale_snapshot_does_not_mean_offline(self):
        first = self.active()
        self.service.tick(lambda: first)
        self.clock.advance(45_000)
        current = self.active(2)
        self.service.tick(lambda: current)
        count = self.service.status()["journal_events"]
        self.clock.advance(45_000)
        state = self.service.tick(lambda: first)["capture"]
        self.assertEqual((state["state"], state["activity"], state["error"]), ("idle", "stale_snapshot", None))
        self.assertEqual(state["journal_events"], count)
        self.assertEqual(state["next_poll_ms"], self.clock.now + 120_000)
        self.assertTrue(state["active"])

    def test_version_conflict_is_partial_without_overwrite(self):
        first = self.active()
        self.service.tick(lambda: first)
        self.clock.advance(45_000)
        conflict = json.loads(json.dumps(first))
        conflict["as_of_ms"] = self.clock.now
        conflict["segments"][0]["text"] = "MUST_NOT_OVERWRITE"
        state = self.service.tick(lambda: conflict)["capture"]
        self.assertEqual((state["state"], state["activity"]), ("idle", "snapshot_version_conflict"))
        self.assertTrue(state["partial"])
        context = self.service.read(self.job["capture_id"], view="context")
        self.assertEqual(context["segments"][0]["text"], "LOCAL_SYNTHETIC_CAPTION")
        self.assertIn("snapshot_version_conflict", context["gaps"])

    def test_real_status_and_offline_gaps_keep_sessions_open(self):
        self.service.tick(self.active)
        self.clock.advance(45_000)
        no_active = {"state": "no_active_session", "as_of_ms": self.clock.now, "seconds": 300, "segments": []}
        state = self.service.tick(lambda: no_active)["capture"]
        self.assertEqual((state["state"], state["active"]), ("idle", True))
        context = self.service.read(self.job["capture_id"], view="context")
        self.assertFalse(context["sessions"][0]["closed"])
        self.clock.advance(120_000)
        def offline():
            raise TimeoutError("NO_PRIVATE_ERROR_OUTPUT")
        self.service.tick(offline)
        context = self.service.read(self.job["capture_id"], view="context")
        self.assertIn("device_offline", context["gaps"])
        self.assertEqual(len(context["segments"]), 1)

    def test_limits_fixed_and_bad_cursor_is_client_error(self):
        with self.service._journal(self.job["capture_id"]) as journal:
            self.assertEqual(journal.max_bytes, 16 * 1024 * 1024)
            self.assertEqual(journal.max_events, 100000)
        self.service.tick(self.active)
        self.assertLessEqual(self.service.status()["journal_bytes"], 16 * 1024 * 1024)
        for cursor in ("invalid", "a" * 513):
            with self.assertRaises(CaptureError) as caught:
                self.service.read(self.job["capture_id"], cursor=cursor)
            self.assertEqual((caught.exception.code, caught.exception.status), ("invalid_capture_cursor", 400))

    def test_full_length_chinese_and_emoji_events_do_not_skip_suffix(self):
        for text in ("汉" * 1999 + "尾", "😀" * 1999 + "尾"):
            self.clock.advance(45_000)
            self.service.tick(lambda: self.active(self.clock.now, text))
            cursor=None;found=[]
            for _ in range(10):
                page=self.service.read(self.job["capture_id"],cursor=cursor,limit=1)
                found += [e["data"]["text"] for e in page["events"] if e["kind"]=="upsert"]
                if not page["has_more"]:break
                cursor=page["next_cursor"]
            self.assertIn(text,found)
            self.assertEqual(self.service.read(self.job["capture_id"],view="context")["segments"][0]["text"],text)

    def test_real_journal_late_fetch_after_stop_is_not_written(self):
        self.service.tick(self.active)
        cursor = self.service.read(self.job["capture_id"])["next_cursor"]
        self.clock.advance(45_000)
        def stop_during_fetch():
            other = CaptureService(self.root, clock=self.clock)
            other.stop(self.job["capture_id"])
            return self.active(2, "MUST_NOT_BE_SAVED")
        self.assertTrue(self.service.tick(stop_during_fetch)["discarded"])
        self.assertEqual(self.service.read(self.job["capture_id"], cursor=cursor)["events"], [])
        self.assertEqual(self.service.read(self.job["capture_id"], view="context")["segments"][0]["text"], "LOCAL_SYNTHETIC_CAPTION")


if __name__ == "__main__":
    unittest.main(verbosity=2)
