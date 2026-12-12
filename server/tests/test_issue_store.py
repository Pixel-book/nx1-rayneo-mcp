"""Synthetic-only regression tests for the production store; no device data."""
import concurrent.futures
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from issue_store import IncidentStore, IssueStoreError, RETENTION_MS, safe_record


class IncidentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "private" / "issues.sqlite3"
        self.now = 1800000000.0
        self.store = IncidentStore(self.path, clock=lambda: self.now)

    def tearDown(self):
        self.tmp.cleanup()

    def event(self, **changes):
        event = {"source": "voice", "event_id": "fixture-turn-1:timeout",
                 "turn_id": "fixture-turn-1", "request_id": "fixture-request-1",
                 "phase": "provider", "module": "display", "error_code": "read_timeout",
                 "elapsed_ms": 12000, "versions": {"official": "579", "module": "0.3.3"},
                 "stages": [{"tool": "wechat_get_voice_inbox_page", "elapsed_ms": 12000, "ok": False}],
                 "metadata": {"active_transport": "cellular", "validated": False, "vpn": True}}
        return {**event, **changes}

    def assertCode(self, code, call):
        with self.assertRaises(IssueStoreError) as caught:
            call()
        self.assertEqual(str(caught.exception), code)

    def test_record_duplicate_reopen_and_hashed_keys(self):
        first = self.store.record(self.event())
        self.assertTrue(first["created"])
        other = IncidentStore(self.path, clock=lambda: self.now)
        duplicate = other.record(self.event())
        self.assertEqual(first["id"], duplicate["id"])
        self.assertTrue(duplicate["duplicate"])
        item = self.store.read(first["id"])
        serialized = json.dumps(item)
        self.assertNotIn("fixture-turn-1", serialized)
        self.assertNotIn("fixture-request-1", serialized)
        self.assertEqual(len(item["correlation"]["turn_id"]), 64)
        self.assertEqual(self.store.list()["total"], 1)

    def test_idempotency_conflict_never_overwrites(self):
        first = self.store.record(self.event())
        self.assertCode("idempotency_conflict", lambda: self.store.record(self.event(elapsed_ms=3)))
        self.assertEqual(self.store.read(first["id"])["elapsed_ms"], 12000)

    def test_one_turn_multiple_phases_and_sources(self):
        first = self.event()
        first.pop("event_id")
        self.store.record(first)
        self.store.record({**first, "phase": "renderer"})
        self.store.record({**first, "source": "bluetooth"})
        self.assertEqual(self.store.list()["total"], 3)

    def test_validation_rejects_unknown_or_private_fields(self):
        for field in ("messages", "wechat_body", "token", "stacktrace", "url", "status", "keep", "resolved"):
            with self.subTest(field=field):
                self.assertCode("invalid_event", lambda: self.store.record(self.event(**{field: "DO_NOT_STORE"})))
        for change in ({"metadata": {"ssid": "DO_NOT_STORE"}},
                       {"metadata": {"ip": "192.0.2.1"}},
                       {"versions": {"token": "DO_NOT_STORE"}},
                       {"stages": [{"name": "x", "body": "DO_NOT_STORE"}]},
                       {"source": []}, {"elapsed_ms": True},
                       {"metadata": {"active_transport": []}},
                       {"metadata": {"temp_c": float("nan")}},
                       {"metadata": {"battery_pct": 101}},
                       {"error_code": "https://secret.invalid/?token=x"}):
            with self.subTest(change=change):
                self.assertCode("invalid_event", lambda: self.store.record(self.event(**change)))
        self.assertEqual(self.store.list()["total"], 0)

    def test_metadata_full_device_categories(self):
        for source in ("device_network", "bluetooth", "captions", "lifelog", "process", "mcp", "gateway"):
            self.store.record(self.event(source=source, metadata={
                "active_transport": "cellular", "vpn": True, "validated": False,
                "battery_pct": 48, "temp_c": 42.1, "process_alive": True,
                "segments_count": 6, "gap_reason": "offline_buffering_timeout",
                "reported_app_version": "579", "occurrences": 2,
                "gap_from_ms": 1000, "gap_to_ms": 2000, "time_basis": "device_wall"}))
        self.assertEqual(self.store.list()["total"], 7)
        self.assertCode("invalid_event", lambda: self.store.record(self.event(metadata={"gap_from_ms": 5, "gap_to_ms": 1})))

    def test_redaction_runs_before_length_limit_and_database_write(self):
        secrets = ["abcdefghijklmnopSECRET", "secondsecret123", "thirdsecret123", "supersecret123",
                   "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ123456", "sk-proj-ABCDEFGHIJKLMN123456789", "dontretainprivate"]
        text = ("Authorization: Bearer " + secrets[0] + "\naccess_token=" + secrets[1]
            + " api_key='" + secrets[2] + "' 密码是" + secrets[3]
            + "\n" + secrets[4] + "\n" + secrets[5]
            + "\nhttps://private.invalid/path?token=unsafe"
            + "\n-----BEGIN PRIVATE KEY-----\n" + secrets[6] + "\n-----END PRIVATE KEY-----")
        first = self.store.record(self.event(user_utterance=text, assistant_display="尚未连接"))
        self.store.annotate(first["id"], text, 1, "annotation-token-not-raw")
        read = self.store.read(first["id"])
        output = json.dumps(read, ensure_ascii=False)
        for secret in secrets + ["private.invalid", "annotation-token-not-raw"]:
            self.assertNotIn(secret, output)
            self.assertNotIn(secret.encode(), self.path.read_bytes())
        self.assertIn("REDACTED", output)

    def test_text_bounded_and_list_has_no_text(self):
        first = self.store.record(self.event(user_utterance="口述" * 1500, assistant_display="显示正文"))
        self.store.annotate(first["id"], "用户现场说明" * 1000, 1, "note")
        read = self.store.read(first["id"])
        self.assertEqual(len(read["user_utterance"]), 2000)
        self.assertEqual(len(read["revisions"][0]["description"]), 4000)
        self.assertTrue(read["revisions"][0]["truncated"])
        self.assertEqual(read["text_truncated"], ["user_utterance"])
        for metadata in (self.store.list(), self.store.read(first["id"], include_text=False)):
            rendered = json.dumps(metadata, ensure_ascii=False)
            self.assertNotIn("口述", rendered)
            self.assertNotIn("显示正文", rendered)
            self.assertNotIn("用户现场说明", rendered)

    def test_annotation_revision_idempotency_and_version(self):
        key = self.store.record(self.event())["id"]
        second = self.store.annotate(key, "使用移动网络时发生", 1, "n1")
        duplicate = self.store.annotate(key, "使用移动网络时发生", 1, "n1")
        self.assertEqual(second["version"], duplicate["version"])
        self.assertTrue(duplicate["duplicate"])
        self.assertCode("idempotency_conflict", lambda: self.store.annotate(key, "别的内容", 2, "n1"))
        self.assertCode("version_conflict", lambda: self.store.annotate(key, "新的内容", 1, "n2"))
        self.store.annotate(key, "恢复后仍偶发", 2, "n2", keep=False)
        read = self.store.read(key)
        self.assertEqual([r["description"] for r in read["revisions"]], ["使用移动网络时发生", "恢复后仍偶发"])
        self.assertTrue(read["user_annotated"])
        self.assertEqual(read["version"], 3)

    def test_ai_cannot_mark_resolved(self):
        key = self.store.record(self.event())["id"]
        self.assertCode("user_status_authorization_required", lambda: self.store.annotate(key, "猜测恢复", 1, "ai", status="resolved"))
        self.assertEqual(self.store.read(key)["status"], "open")
        self.store.annotate(key, "本人确认解决", 1, "explicit-user", status="resolved", human_requested_status=True)
        self.assertEqual(self.store.read(key)["status"], "resolved")

    def test_retention_preserves_annotations_and_keep(self):
        old = self.store.record(self.event(event_id="old"))["id"]
        note = self.store.record(self.event(event_id="described"))["id"]
        kept = self.store.record(self.event(event_id="kept"))["id"]
        self.store.annotate(note, "需要长期查", 1, "n1", keep=False)
        self.store.annotate(kept, "保留", 1, "n2", keep=True)
        self.now += 15 * 86400
        fresh = self.store.record(self.event(event_id="fresh"))["id"]
        self.assertEqual(self.store.prune()["removed"], 1)
        self.assertCode("incident_not_found", lambda: self.store.read(old))
        self.assertEqual({v["id"] for v in self.store.list()["items"]}, {note, kept, fresh})
        self.assertEqual(self.store.prune()["removed"], 0)

    def test_backfill_uses_event_time_and_boundary(self):
        cutoff = int(self.now * 1000) - RETENTION_MS
        self.store.record(self.event(event_id="old", occurred_at_ms=cutoff - 1))
        boundary = self.store.record(self.event(event_id="boundary", occurred_at_ms=cutoff))["id"]
        self.assertEqual(self.store.prune()["removed"], 1)
        self.assertEqual(self.store.list()["items"][0]["id"], boundary)
        self.assertCode("invalid_event", lambda: self.store.record(self.event(occurred_at_ms=int(self.now * 1000) + 300001)))

    def test_concurrent_event_writes_exactly_once(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.store.safe_record(self.event()), range(32)))
        self.assertTrue(all(r["ok"] for r in results), results)
        self.assertEqual(sum(r["created"] for r in results), 1)
        self.assertEqual(self.store.list()["total"], 1)

    def test_concurrent_notes_only_one_wins(self):
        key = self.store.record(self.event())["id"]
        def add(i):
            try:
                return self.store.annotate(key, "说明" + str(i), 1, "note" + str(i))
            except IssueStoreError as exc:
                return str(exc)
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(add, range(4)))
        self.assertEqual(sum(isinstance(v, dict) for v in results), 1)
        self.assertEqual(results.count("version_conflict"), 3)
        self.assertEqual(self.store.read(key)["annotation_count"], 1)

    def test_lock_timeout_is_bounded_and_never_raises_from_safe_record(self):
        db = sqlite3.connect(self.path)
        db.execute("BEGIN IMMEDIATE")
        try:
            started = time.monotonic()
            result = self.store.safe_record(self.event(user_utterance="token=NO_LEAK"))
            elapsed = time.monotonic() - started
        finally:
            db.rollback()
            db.close()
        self.assertEqual(result, {"ok": False, "error": "diagnostics_busy"})
        self.assertLess(elapsed, 1.0)
        self.assertGreater(elapsed, 0.05)
        self.assertTrue(self.store.safe_record(self.event())["ok"])

    def test_safe_record_initialization_and_unexpected_failures_do_not_leak(self):
        bad = Path(self.tmp.name) / "file-not-directory"
        bad.write_text("test")
        self.assertEqual(safe_record(bad / "issues.db", self.event()), {"ok": False, "error": "storage_unavailable"})
        with patch.object(self.store, "record", side_effect=RuntimeError("secret=NEVER_PRINT")):
            self.assertEqual(self.store.safe_record(self.event()), {"ok": False, "error": "storage_unavailable"})
        self.assertEqual(self.store.safe_record(self.event(token="NEVER_PRINT")), {"ok": False, "error": "invalid_event"})

    def test_filters_pagination_and_invalid_ids(self):
        for i in range(5):
            self.store.record(self.event(event_id=str(i), source="voice" if i < 3 else "lifelog"))
        one = self.store.list(source="voice", limit=2)
        two = self.store.list(source="voice", offset=2, limit=2)
        self.assertEqual(one["total"], 3)
        self.assertTrue(one["has_more"])
        self.assertFalse(two["has_more"])
        self.assertEqual(len({v["id"] for v in one["items"] + two["items"]}), 3)
        self.assertCode("invalid_incident_id", lambda: self.store.read("'; DROP TABLE incidents;"))
        self.assertCode("invalid_filter", lambda: self.store.list(source=[]))

    def test_machine_observations_do_not_resolve_or_break_note_version(self):
        key = self.store.record(self.event(source="device_network"))["id"]
        first = {"observed_at_ms": 1000, "outcome": "persistent", "occurrences": 2}
        self.store.observe(key, first, "ob1")
        self.assertTrue(self.store.observe(key, first, "ob1")["duplicate"])
        self.store.observe(key, {"observed_at_ms": 2000, "outcome": "recovered", "occurrences": 3}, "ob2")
        self.store.observe(key, {"observed_at_ms": 1500, "outcome": "persistent", "occurrences": 2}, "ob-late")
        read = self.store.read(key)
        self.assertEqual(read["machine_outcome"], "recovered")
        self.assertEqual(read["machine_occurrences"], 3)
        self.assertEqual(read["status"], "open")
        self.assertEqual(read["version"], 1)
        self.assertEqual(read["observation_count"], 3)
        self.store.annotate(key, "重启后恢复", 1, "note")
        self.assertCode("idempotency_conflict", lambda: self.store.observe(key, {**first, "outcome": "recovered"}, "ob1"))
        self.assertCode("invalid_observation", lambda: self.store.observe(key, {**first, "token": "x"}, "ob3"))

    def test_machine_history_is_bounded_in_read(self):
        key = self.store.record(self.event())["id"]
        for i in range(105):
            self.store.observe(key, {"observed_at_ms": 1000 + i, "outcome": "persistent", "occurrences": i}, "ob" + str(i))
        read = self.store.read(key, include_text=False)
        self.assertEqual(len(read["observations"]), 100)
        self.assertEqual(read["observation_count"], 105)
        self.assertTrue(read["observations_truncated"])

    def test_active_old_issue_remains_and_same_time_recovery_wins(self):
        key = self.store.record(self.event())["id"]
        self.now += 15 * 86400
        current = int(self.now * 1000)
        self.store.observe(key, {"observed_at_ms": current, "outcome": "persistent", "occurrences": 5}, "ongoing")
        self.store.observe(key, {"observed_at_ms": current, "outcome": "recovered", "occurrences": 4}, "recovery")
        self.store.observe(key, {"observed_at_ms": current, "outcome": "persistent", "occurrences": 4}, "same-time-late")
        self.assertEqual(self.store.prune()["removed"], 0)
        read = self.store.read(key)
        self.assertEqual(read["machine_outcome"], "recovered")
        self.assertEqual(read["machine_occurrences"], 5)
        self.now += 15 * 86400
        self.assertEqual(self.store.prune()["removed"], 1)

    @unittest.skipUnless(os.name == "posix", "Unix deployment permissions are not represented by Windows chmod")
    def test_unix_permissions_and_private_wal(self):
        self.store.record(self.event())
        self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(self.path) + suffix)
            if sidecar.exists():
                self.assertEqual(sidecar.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main(verbosity=2)
