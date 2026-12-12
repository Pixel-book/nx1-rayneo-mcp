import json
from contextlib import closing
from pathlib import Path
import random
import sqlite3
import tempfile
import threading
import unittest

from live_journal import LiveJournal


def segment(start, text, *, end=None, final=True, truncated=False):
    return {"start_ms": start, "end_ms": end, "text": text, "is_final": final, "text_truncated": truncated}


def snapshot(rows, *, as_of=100000, started=90000, modified=None, revision=1, seconds=60, omitted=0):
    value = {"state": "active", "as_of_ms": as_of, "session_started_ms": started,
             "cache_updated_ms": as_of if modified is None else modified, "revision": revision,
             "segments": rows, "earlier_segments_omitted": omitted}
    if seconds is not None:
        value["seconds"] = seconds
    return value


class LiveJournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="caption-journal-", dir=Path(__file__).parent)
        self.path = Path(self.temp.name) / "captions.sqlite3"
        self.journal = LiveJournal(self.path)

    def tearDown(self):
        self.journal.close()
        self.temp.cleanup()

    def texts(self, journal=None):
        return [row["text"] for row in (journal or self.journal).context(max_chars=100000, max_tokens=100000)["segments"]]

    def test_reconnect_update_delete_and_durable_cursor(self):
        initial = snapshot([segment(95000, "第一句"), segment(97000, "还在识别", final=False)])
        first = self.journal.apply("phone", initial)
        changes = self.journal.read(max_tokens=10000)
        ids = [event["data"]["segment_id"] for event in changes["events"] if event["kind"] == "upsert"]
        self.assertEqual(len(ids), 2)
        duplicate = self.journal.apply("phone", initial)
        self.assertTrue(duplicate["accepted"])
        self.assertEqual((duplicate["changed"], duplicate["events"], duplicate["cursor"]), (0, 0, first["cursor"]))
        cursor = changes["next_cursor"]
        self.journal.close()
        self.journal = LiveJournal(self.path)
        revised = self.journal.apply("phone", snapshot([segment(97000, "定稿第二句"), segment(99000, "第三句")], as_of=101000, revision=2))
        self.assertEqual((revised["upserts"], revised["deletes"]), (2, 1))
        delta = self.journal.read(cursor, max_tokens=10000)
        self.assertEqual([item["kind"] for item in delta["events"]], ["delete", "upsert", "upsert"])
        self.assertEqual(delta["events"][1]["data"]["segment_id"], ids[1])
        self.assertEqual(self.texts(), ["定稿第二句", "第三句"])
        self.assertEqual(self.journal.read(delta["next_cursor"])["events"], [])

    def test_window_is_not_whole_session_and_uses_effective_end(self):
        self.journal.apply("phone", snapshot([segment(10000, "已归档"), segment(50000, "跨窗长句", end=99000),
                                               segment(80000, "错误结束时间", end=70000), segment(98000, "可删句")], started=10000, seconds=300))
        result = self.journal.apply("phone", snapshot([segment(100000, "新句")], as_of=105000, started=10000, seconds=10, revision=2))
        self.assertEqual(result["deletes"], 2)
        self.assertEqual(self.texts(), ["已归档", "错误结束时间", "新句"])

    def test_empty_active_deletes_only_provably_visible_and_unknown_preserves(self):
        self.journal.apply("phone", snapshot([segment(10000, "窗前归档"), segment(95000, "窗内一"), segment(97000, "窗内二")], started=10000, seconds=300))
        result = self.journal.apply("phone", snapshot([], as_of=101000, started=10000, seconds=10, revision=2))
        self.assertEqual(result["deletes"], 2)
        self.assertIn("empty_active_window", result["gaps"])
        self.assertEqual(self.texts(), ["窗前归档"])
        result = self.journal.apply("phone", snapshot([segment(94000, "窗口不明")], as_of=102000, started=10000, revision=3, seconds=None))
        self.assertEqual(result["deletes"], 0)
        self.assertIn("window_scope_unknown", result["gaps"])
        self.assertEqual(self.texts(), ["窗前归档", "窗口不明"])
        result = self.journal.apply("phone", snapshot([], as_of=103000, started=10000, revision=4, seconds=60, omitted=3))
        self.assertEqual(result["deletes"], 0)
        self.assertEqual(self.texts(), ["窗前归档", "窗口不明"])

    def test_clipped_same_start_boundary_and_partial_window(self):
        self.journal.apply("phone", snapshot([segment(95000, "边界一"), segment(95000, "边界二"),
                                               segment(96000, "可见旧句"), segment(97000, "另句一"), segment(97000, "另句二")]))
        changed = self.journal.apply("phone", snapshot([segment(95000, "边界二改写"), segment(98000, "最新")],
                                                       as_of=101000, revision=2, omitted=20))
        self.assertEqual(changed["deletes"], 1)
        self.assertEqual(self.texts(), ["边界一", "边界二", "另句一", "另句二", "最新"])
        self.assertIn("same_start_ambiguous", changed["gaps"])
        self.assertIn("clipped_boundary_ambiguous", changed["gaps"])
        value = snapshot([segment(99000, "部分更新")], as_of=102000, revision=3)
        value["partial"] = True
        self.assertEqual(self.journal.apply("phone", value)["deletes"], 0)

    def test_old_snapshot_does_not_overwrite_new_or_consume_retention(self):
        self.journal.apply("phone", snapshot([segment(95000, "新稿")], modified=200000, revision=3))
        before = self.journal.stats()
        result = self.journal.apply("phone", snapshot([segment(95000, "旧稿")], as_of=101000, modified=199999, revision=99))
        self.assertFalse(result["accepted"])
        self.assertEqual(result["reason"], "stale_snapshot")
        self.assertEqual(before, self.journal.stats())
        self.assertEqual(self.texts(), ["新稿"])
        result = self.journal.apply("phone", snapshot([segment(95000, "同版本冲突")], as_of=101000, modified=200000, revision=3))
        self.assertFalse(result["accepted"])
        self.assertEqual(result["reason"], "snapshot_version_conflict")
        self.assertEqual(self.texts(), ["新稿"])

    def test_same_version_window_sliding_does_not_append_or_delete_archive(self):
        self.journal.apply("phone", snapshot([segment(95000, "甲"), segment(99000, "乙")], seconds=10))
        result = self.journal.apply("phone", snapshot([segment(99000, "乙")], as_of=106000, modified=100000, seconds=10))
        self.assertTrue(result["accepted"])
        self.assertEqual(result["changed"], 0)
        self.assertEqual(self.texts(), ["甲", "乙"])

    def test_rewritten_timestamp_is_delete_plus_upsert(self):
        self.journal.apply("phone", snapshot([segment(95000, "临时", final=False)]))
        changed = self.journal.apply("phone", snapshot([segment(95100, "修正时间后的定稿")], as_of=101000, revision=2))
        self.assertEqual((changed["upserts"], changed["deletes"]), (1, 1))
        self.assertEqual(self.texts(), ["修正时间后的定稿"])

    def test_session_switch_revision_reset_and_late_old_session(self):
        first = self.journal.apply("phone", snapshot([segment(95000, "第一轮")], revision=7))
        second = self.journal.apply("phone", snapshot([segment(195000, "第二轮")], as_of=200000, started=190000))
        self.assertNotEqual(first["session_id"], second["session_id"])
        old = self.journal.apply("phone", snapshot([segment(95000, "迟来的旧包")], as_of=201000, modified=101000, revision=8))
        self.assertFalse(old["accepted"])
        reset = self.journal.apply("phone", snapshot([segment(196000, "同起点重置")], as_of=202000, started=190000, revision=0))
        self.assertNotEqual(reset["session_id"], second["session_id"])
        self.assertIn("session_reset_ambiguous", reset["gaps"])
        self.assertEqual(self.texts(), ["第一轮", "第二轮", "同起点重置"])
        self.assertEqual(len(self.journal.context()["sessions"]), 3)

    def test_stale_inactive_is_not_closed_and_reconnect_preserves_context(self):
        self.journal.apply("phone", snapshot([segment(95000, "课堂原文")]))
        for state, now in (("no_recent_update", 101000), ("no_active_session", 102000)):
            self.journal.apply("phone", {"state": state, "as_of_ms": now, "segments": []})
            self.assertEqual(self.texts(), ["课堂原文"])
        self.assertTrue(all(not item["closed"] for item in self.journal.context()["sessions"]))
        result = self.journal.apply("phone", snapshot([segment(95000, "课堂原文"), segment(102000, "恢复")], as_of=103000, revision=2))
        self.assertTrue(result["accepted"])
        self.assertIn("no_recent_update", result["gaps"])
        self.assertIn("activity_unavailable", result["gaps"])
        self.assertEqual(self.texts(), ["课堂原文", "恢复"])

    def test_gap_detection_and_gap_observation_clock_does_not_block_device(self):
        self.journal.note_gap("phone", "device_offline", as_of_ms=999999999)
        self.journal.apply("phone", snapshot([segment(95000, "开始")]))
        cursor = self.journal.note_gap("phone", "poll_gap", as_of_ms=999999999)["cursor"]
        again = self.journal.note_gap("phone", "poll_gap", as_of_ms=999999999)
        self.assertEqual(cursor, again["cursor"])
        result = self.journal.apply("phone", snapshot([segment(499000, "重连")], as_of=500000, seconds=60, revision=2))
        self.assertTrue(result["accepted"])
        self.assertIn("unobserved_window_gap", result["gaps"])
        self.assertIn("device_offline", result["gaps"])

    def test_text_truncation_and_output_budgets_advance_event_cursor(self):
        value = snapshot([segment(95000, "知识点" * 600, truncated=True)])
        result = self.journal.apply("phone", value)
        self.assertTrue(result["partial"])
        cursor, seen = None, []
        for _ in range(20):
            page = self.journal.read(cursor, max_events=1, max_chars=1800, max_tokens=1800)
            encoded = json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode()
            self.assertLessEqual(len(encoded), 1800)
            seen.extend(item["seq"] for item in page["events"])
            if page["events"] and page["events"][0]["kind"] == "upsert":
                self.assertTrue(page["events"][0]["data"]["output_truncated"])
                self.assertTrue(page["partial"])
            self.assertNotEqual(cursor, page["next_cursor"])
            cursor = page["next_cursor"]
            if not page["has_more"]:
                break
        else:
            self.fail("cursor failed to finish")
        self.assertEqual(len(seen), len(set(seen)))
        context = self.journal.context(max_chars=1800, max_tokens=1800)
        self.assertLessEqual(len(json.dumps(context, ensure_ascii=False, separators=(",", ":")).encode()), 1800)
        self.assertTrue(context["segments"][0]["output_truncated"])
        self.assertEqual(self.texts()[0], "知识点" * 600)

    def test_default_budget_preserves_full_2000_chinese_or_emoji_characters(self):
        for index, text in enumerate(("课" * 2000, "😀" * 2000)):
            source = "source_" + str(index)
            before = self.journal.stats()["head_cursor"]
            self.journal.apply(source, snapshot([segment(95000, text)]))
            answer = self.journal.read(before)
            upsert = next(event for event in answer["events"] if event["kind"] == "upsert")
            self.assertEqual(upsert["data"]["text"], text)
            self.assertNotIn("output_truncated", upsert["data"])
            self.assertEqual(self.journal.context(source)["segments"][0]["text"], text)
            self.assertLessEqual(len(json.dumps(answer, ensure_ascii=False, separators=(",", ":")).encode()), 12000)

    def test_retention_is_bounded_and_expired_cursor_is_explicit(self):
        self.journal.close()
        self.journal = LiveJournal(self.path, max_bytes=262144, max_events=8, max_sessions=2, max_segments=12)
        first_cursor = None
        for number in range(35):
            start = 100000 + number * 10000
            rows = [segment(start + offset, f"{number}:{offset}:" + "内容" * 200) for offset in (100, 200, 300)]
            result = self.journal.apply("phone", snapshot(rows, as_of=start+1000, started=start, revision=1))
            self.assertTrue(result["accepted"], result)
            if first_cursor is None:
                first_cursor = result["cursor"]
            stats = self.journal.stats()
            self.assertLessEqual(stats["database_bytes"], 262144)
            self.assertLessEqual(stats["events"], 8)
            self.assertLessEqual(stats["sessions"], 2)
            self.assertLessEqual(stats["segments"], 12)
        page = self.journal.read(first_cursor, max_tokens=12000)
        self.assertTrue(page["partial"])
        self.assertIn("cursor_expired", page["gaps"])
        self.assertIn("retention_pruned", page["gaps"])
        self.assertLessEqual(self.path.stat().st_size, 262144)

    def test_source_isolation_and_cursor_generation(self):
        self.journal.apply("one", snapshot([segment(95000, "账号一")]))
        self.journal.apply("two", snapshot([segment(95000, "账号二")]))
        self.assertEqual([s["text"] for s in self.journal.context("one")["segments"]], ["账号一"])
        with LiveJournal(Path(self.temp.name) / "other.sqlite3") as other:
            other.apply("one", snapshot([segment(95000, "另一个日志")]))
            answer = other.read(self.journal.stats()["head_cursor"], max_tokens=10000)
            self.assertIn("cursor_generation_mismatch", answer["gaps"])
            self.assertTrue(answer["events"])
        with self.assertRaises(ValueError):
            self.journal.read("v1:" + self.journal.generation + ":999999")

    def test_incremental_replay_matches_rewritten_materialised_context(self):
        rng = random.Random(4621)
        current = [segment(95000, "first", final=False)]
        replay, seen, cursor = {}, set(), None
        for turn in range(40):
            action = rng.randrange(3)
            if action == 0 or not current:
                current.append(segment(96000 + turn * 10, "added-" + str(turn), final=bool(turn % 2)))
            elif action == 1:
                chosen = rng.randrange(len(current))
                current[chosen] = {**current[chosen], "text": "revised-" + str(turn), "is_final": True}
            elif len(current) > 1:
                current.pop(rng.randrange(len(current)))
            current.sort(key=lambda row: row["start_ms"])
            self.journal.apply("phone", snapshot(current, as_of=100000+turn*1000, revision=turn+1, seconds=300))
            while True:
                page = self.journal.read(cursor, max_events=2)
                for event in page["events"]:
                    self.assertNotIn(event["seq"], seen)
                    seen.add(event["seq"])
                    if event["kind"] == "upsert":
                        replay[event["data"]["segment_id"]] = event["data"]["text"]
                    elif event["kind"] == "delete":
                        replay.pop(event["data"]["segment_id"], None)
                cursor = page["next_cursor"]
                if not page["has_more"]:
                    break
            materialised = self.journal.context(max_tokens=100000, max_chars=100000)
            self.assertEqual(replay, {row["segment_id"]: row["text"] for row in materialised["segments"]})

    def test_context_cursor_and_rows_share_one_sqlite_snapshot(self):
        first = self.journal.apply("phone", snapshot([segment(95000, "before")]))
        with LiveJournal(self.path) as writer:
            entered, pending = threading.Event(), threading.Event()
            errors = []
            def write():
                entered.set()
                try:
                    writer.apply("phone", snapshot([segment(95000, "after")], as_of=101000, revision=2))
                except Exception as error:
                    errors.append(error)
            writer.db.set_trace_callback(lambda sql: pending.set() if sql.startswith("INSERT OR REPLACE INTO segments") else None)
            thread = threading.Thread(target=write)
            triggered = []
            def interleave(sql):
                if not triggered and sql.startswith("SELECT value FROM meta WHERE key='head'"):
                    triggered.append(True)
                    thread.start()
                    self.assertTrue(entered.wait(1))
                    self.assertTrue(pending.wait(1))
            self.journal.db.set_trace_callback(interleave)
            try:
                observed = self.journal.context()
            finally:
                self.journal.db.set_trace_callback(None)
                if triggered:
                    thread.join(3)
            self.assertTrue(triggered)
            self.assertFalse(thread.is_alive())
            self.assertFalse(errors, errors)
            self.assertEqual(observed["cursor"], first["cursor"])
            self.assertEqual(observed["segments"][0]["text"], "before")
            self.assertEqual(self.texts(), ["after"])

    def test_bad_snapshot_is_atomic_and_foreign_database_not_modified(self):
        self.journal.apply("phone", snapshot([segment(95000, "保留")]))
        before = self.journal.stats()
        for value in (snapshot([segment(True, "坏")]), snapshot([segment(95000, "\ud800")]),
                      snapshot([segment(999999, "未来")]), snapshot([], seconds=0),
                      {"state": "no_active_session", "as_of_ms": 999999, "segments": [segment(1, "坏")]}):
            with self.assertRaises(ValueError):
                self.journal.apply("phone", value)
            self.assertEqual(before, self.journal.stats())
        foreign = Path(self.temp.name) / "foreign.sqlite3"
        with closing(sqlite3.connect(foreign)) as db:
            db.execute("CREATE TABLE user_data(value TEXT)")
            db.execute("INSERT INTO user_data VALUES('original')")
            db.commit()
        with self.assertRaises(ValueError):
            LiveJournal(foreign)
        with closing(sqlite3.connect(foreign)) as db:
            self.assertEqual(db.execute("SELECT value FROM user_data").fetchone()[0], "original")


if __name__ == "__main__":
    unittest.main(verbosity=2)
