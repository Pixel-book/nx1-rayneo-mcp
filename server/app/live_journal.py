"""Bounded, local caption journal. Consumers apply upsert/delete by segment_id, never append text blindly.

session_started_ms is an approximate capture identity. Windows are authoritative only where the
helper's available-intake window and explicit clipping bound observed coverage. No missing speech is invented.
max_bytes caps the main SQLite file; DELETE-mode rollback journals can temporarily use similar
space during a transaction. max_tokens uses UTF-8 bytes as a conservative tokenizer-free bound.
"""

from __future__ import annotations

import hashlib
import base64
from contextlib import contextmanager
import json
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid


APP_ID = 0x53474C4A


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _integer(value, name, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError("invalid_" + name)
    return value


def _text(value, name, maximum):
    if not isinstance(value, str) or not value or len(value) > maximum or "\x00" in value:
        raise ValueError("invalid_" + name)
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ValueError("invalid_" + name) from None
    return value


class LiveJournal:
    def __init__(self, path, *, max_bytes=16 * 1024 * 1024, max_events=100000,
                 max_sessions=32, max_text_chars=2000, max_segments=10000, clock=None):
        self.max_bytes = _integer(max_bytes, "max_bytes", 262144)
        self.max_events = _integer(max_events, "max_events", 1)
        self.max_sessions = _integer(max_sessions, "max_sessions", 1)
        self.max_text_chars = _integer(max_text_chars, "max_text_chars", 1)
        self.max_segments = _integer(max_segments, "max_segments", 1)
        if self.max_text_chars > 200000:
            raise ValueError("invalid_max_text_chars")
        self.clock = clock or (lambda: time.time_ns() // 1_000_000)
        self.path = str(path)
        self._lock = threading.RLock()
        self._closed = False
        if self.path != ":memory:":
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        existing = self.db.execute("PRAGMA application_id").fetchone()[0]
        has_tables = self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone()
        if existing not in (0, APP_ID) or (has_tables and existing != APP_ID):
            self.db.close()
            raise ValueError("foreign_journal_database")
        self.db.execute("PRAGMA journal_mode=DELETE")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA foreign_keys=ON")
        if not has_tables:
            self.db.execute("PRAGMA auto_vacuum=FULL")
            self.db.execute(f"PRAGMA application_id={APP_ID}")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS sources(
                source TEXT PRIMARY KEY, latest_session TEXT, last_as_of INTEGER NOT NULL,
                state TEXT NOT NULL, epoch INTEGER NOT NULL, reasons TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS sessions(
                ordinal INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
                source TEXT NOT NULL REFERENCES sources(source), started INTEGER NOT NULL,
                cache_updated INTEGER NOT NULL, revision INTEGER, as_of INTEGER NOT NULL,
                lower_ms INTEGER, fingerprint TEXT NOT NULL, reasons TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS segments(
                session TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                key TEXT NOT NULL, start_ms INTEGER NOT NULL, end_ms INTEGER, occurrence INTEGER NOT NULL,
                text TEXT NOT NULL, is_final INTEGER NOT NULL, truncated INTEGER NOT NULL,
                PRIMARY KEY(session,key));
            CREATE INDEX IF NOT EXISTS segments_order ON segments(session,start_ms,occurrence);
            CREATE TABLE IF NOT EXISTS events(
                seq INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, session TEXT,
                kind TEXT NOT NULL, as_of INTEGER NOT NULL, payload TEXT NOT NULL);
        """)
        with self.db:
            for key, value in (("generation", uuid.uuid4().hex), ("head", "0"), ("floor", "0"), ("pruned", "0")):
                self.db.execute("INSERT OR IGNORE INTO meta VALUES(?,?)", (key, value))
            self._prune()
        self.generation = self._meta("generation")
        page_size = self.db.execute("PRAGMA page_size").fetchone()[0]
        self.db.execute(f"PRAGMA max_page_count={self.max_bytes // page_size}")
        if self.path != ":memory:":
            Path(self.path).chmod(0o600)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        with self._lock:
            if not self._closed:
                self.db.close()
                self._closed = True

    def _meta(self, key):
        return self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()[0]

    def _set(self, key, value):
        self.db.execute("UPDATE meta SET value=? WHERE key=?", (str(value), key))

    def _cursor(self, seq=None):
        return f"v1:{self.generation}:{int(self._meta('head')) if seq is None else seq}"

    def _event(self, source, session, kind, as_of, data):
        row = self.db.execute("INSERT INTO events(source,session,kind,as_of,payload) VALUES(?,?,?,?,?)",
                              (source, session, kind, as_of, _json(data)))
        self._set("head", row.lastrowid)

    def _reason(self, source, session, reason, as_of, *, emit=True):
        table, column, identity = ("sessions", "id", session) if session else ("sources", "source", source)
        row = self.db.execute(f"SELECT reasons FROM {table} WHERE {column}=?", (identity,)).fetchone()
        if row is None:
            return
        reasons = json.loads(row[0])
        if reason in reasons:
            return
        if len(reasons) >= 24:
            reason = "additional_gaps_omitted"
            if reason in reasons:
                return
        reasons.append(reason)
        self.db.execute(f"UPDATE {table} SET reasons=? WHERE {column}=?", (_json(reasons), identity))
        if emit:
            self._event(source, session, "gap", as_of, {"reason": reason})

    def _source(self, source, as_of):
        row = self.db.execute("SELECT * FROM sources WHERE source=?", (source,)).fetchone()
        if row is None:
            if self.db.execute("SELECT count(*) FROM sources").fetchone()[0] >= 64:
                raise ValueError("source_limit")
            self.db.execute("INSERT INTO sources VALUES(?,NULL,?,'unknown',0,'[]')", (source, as_of))
            row = self.db.execute("SELECT * FROM sources WHERE source=?", (source,)).fetchone()
        return row

    def _normalise(self, snapshot):
        if not isinstance(snapshot, dict):
            raise ValueError("invalid_snapshot")
        state = _text(snapshot.get("state"), "state", 64)
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", state):
            raise ValueError("invalid_state")
        as_of = _integer(snapshot.get("as_of_ms"), "as_of_ms")
        rows = snapshot.get("segments", [])
        if not isinstance(rows, list):
            raise ValueError("invalid_segments")
        result = {"state": state, "as_of": as_of, "rows": [], "reasons": []}
        if state != "active":
            if rows:
                raise ValueError("inactive_snapshot_has_segments")
            return result
        started = _integer(snapshot.get("session_started_ms"), "session_started_ms")
        modified = _integer(snapshot.get("cache_updated_ms"), "cache_updated_ms")
        if started > as_of:
            raise ValueError("future_session_start")
        revision = snapshot.get("revision")
        if revision is not None:
            revision = _integer(revision, "revision")
        seconds = snapshot.get("seconds")
        if seconds is not None and (type(seconds) is not int or not 1 <= seconds <= 10800):
            raise ValueError("invalid_seconds")
        omitted = snapshot.get("earlier_segments_omitted", 0)
        if type(omitted) is bool:
            omitted = int(omitted)
        omitted = _integer(omitted, "earlier_segments_omitted")
        if len(rows) > 10000:
            result["reasons"].append("local_segment_limit")
            omitted += len(rows) - 10000
            rows = rows[-10000:]
        occurrences = {}
        for item in rows:
            if not isinstance(item, dict):
                raise ValueError("invalid_segment")
            start = _integer(item.get("start_ms"), "start_ms")
            if start > as_of:
                raise ValueError("future_segment")
            end = item.get("end_ms")
            if end is not None:
                end = _integer(end, "end_ms")
            if end is not None and end < start:
                result["reasons"].append("invalid_segment_end")
            words = _text(item.get("text"), "segment_text", max(2000, self.max_text_chars * 4))
            final, truncated = item.get("is_final", False), item.get("text_truncated", False)
            if type(final) is not bool or type(truncated) is not bool:
                raise ValueError("invalid_segment_flags")
            if len(words) > self.max_text_chars:
                words, truncated = words[:self.max_text_chars], True
                result["reasons"].append("local_text_truncated")
            if truncated:
                result["reasons"].append("text_truncated")
            occurrence = occurrences.get(start, 0)
            occurrences[start] = occurrence + 1
            result["rows"].append({"key": f"{start}:{occurrence}", "start_ms": start, "end_ms": end,
                                   "occurrence": occurrence, "text": words, "is_final": final,
                                   "text_truncated": truncated})
        result["rows"].sort(key=lambda row: (row["start_ms"], row["occurrence"]))
        if any(count > 1 for count in occurrences.values()):
            result["reasons"].append("same_start_ambiguous")
        byte_budget = min(self.max_bytes // 3, 4 * 1024 * 1024)
        # Bound long lessons without serializing the entire window again for each
        # dropped prefix row. The compact array has two brackets and n-1 commas.
        width = 2
        for index in range(len(result["rows"]) - 1, -1, -1):
            width += len(_json(result["rows"][index]).encode()) + (index < len(result["rows"]) - 1)
            if width > byte_budget:
                omitted += index + 1
                result["rows"] = result["rows"][index+1:]
                result["reasons"].append("local_snapshot_limit")
                break
        lower = as_of - seconds * 1000 if seconds is not None else None
        upper = as_of+1
        if 'window_from_ms' in snapshot or 'window_to_ms' in snapshot:
            lower = _integer(snapshot.get('window_from_ms'), 'window_from_ms')
            upper = _integer(snapshot.get('window_to_ms'), 'window_to_ms')
            # Internal phone recovery may assemble four independently checked
            # windows. Public live reads and timeline requests stay at three hours.
            historical = snapshot.get("historical") is True and snapshot.get("source") == "device_caption_journal"
            if not lower < upper <= as_of+1 or upper-lower > (43200001 if historical else 10800001):
                raise ValueError('invalid_snapshot_window')
            if any(row['start_ms'] >= upper for row in result['rows']):
                raise ValueError('segment_outside_window')
        if seconds is None:
            result["reasons"].append("window_scope_unknown")
        if omitted:
            result["reasons"].append("earlier_segments_omitted")
        if snapshot.get("partial") is True:
            result["reasons"].append("upstream_partial")
        result.update(started=started, modified=modified, revision=revision, seconds=seconds,
                      lower=lower, upper=upper, omitted=omitted, partial=snapshot.get("partial") is True)
        result["reasons"] = sorted(set(result["reasons"]))
        result["fingerprint"] = hashlib.sha256(_json({key: result[key] for key in
            ("rows", "modified", "revision", "omitted", "partial")}).encode()).hexdigest()
        return result

    @staticmethod
    def _segment(row):
        return {"key": row["key"], "start_ms": row["start_ms"], "end_ms": row["end_ms"],
                "occurrence": row["occurrence"], "text": row["text"],
                "is_final": bool(row["is_final"]), "text_truncated": bool(row["truncated"])}

    @staticmethod
    def _segment_data(session, row):
        return {"segment_id": session + ":" + row["key"], **{key: value for key, value in row.items() if key != "key"}}

    def apply(self, source_id, snapshot):
        source = _text(source_id, "source_id", 128)
        parsed = self._normalise(snapshot)
        with self._lock:
            head = self.db.execute("SELECT * FROM sources WHERE source=?", (source,)).fetchone()
            session = None if head is None else self.db.execute("SELECT * FROM sessions WHERE id=?", (head["latest_session"],)).fetchone()
            stale = head is not None and parsed["as_of"] < head["last_as_of"]
            if session is not None and parsed["state"] == "active":
                stale = stale or parsed["modified"] < session["cache_updated"]
                stale = stale or (parsed["started"] < session["started"] and parsed["modified"] <= session["cache_updated"])
                stale = stale or (parsed["started"] == session["started"] and parsed["revision"] is not None
                                  and session["revision"] is not None and parsed["revision"] < session["revision"]
                                  and parsed["modified"] <= session["cache_updated"])
            if stale:
                return {"accepted": False, "reason": "stale_snapshot", "cursor": self._cursor(),
                        "session_id": head["latest_session"], "changed": 0, "upserts": 0, "deletes": 0, "events": 0,
                        "partial": bool(self._gaps(source)), "gaps": self._gaps(source)}
            for attempt in range(2):
                try:
                    with self.db:
                        self._prune(reserve=min(len(_json(parsed).encode()) * 3 + 8192, 1024*1024), force=bool(attempt))
                        result = self._apply(source, parsed)
                        self._prune()
                    result.update(cursor=self._cursor(), partial=bool(self._gaps(source)), gaps=self._gaps(source))
                    return result
                except sqlite3.OperationalError as error:
                    if "full" not in str(error).lower():
                        raise
                    if attempt:
                        return {"accepted": False, "reason": "storage_limit", "cursor": self._cursor(),
                                "session_id": None, "changed": 0, "upserts": 0, "deletes": 0, "events": 0,
                                "partial": True, "gaps": ["storage_limit"]}

    def _apply(self, source, snap):
        head = self._source(source, snap["as_of"])
        before_seq = int(self._meta("head"))
        answer = {"accepted": False, "reason": "stale_snapshot", "session_id": head["latest_session"],
                  "changed": 0, "upserts": 0, "deletes": 0, "events": 0}
        if snap["as_of"] < head["last_as_of"]:
            return answer
        session = self.db.execute("SELECT * FROM sessions WHERE id=?", (head["latest_session"],)).fetchone()
        if snap["state"] != "active":
            if head["state"] != snap["state"]:
                self._event(source, head["latest_session"], "status", snap["as_of"], {"state": snap["state"], "closed": False})
                self._reason(source, head["latest_session"] if session else None,
                             "no_recent_update" if snap["state"] == "no_recent_update" else "activity_unavailable", snap["as_of"])
            self.db.execute("UPDATE sources SET last_as_of=?,state=? WHERE source=?", (snap["as_of"], snap["state"], source))
            answer.update(accepted=True, reason="status", events=int(self._meta("head")) - before_seq)
            return answer
        new_session = session is None or snap["started"] != session["started"]
        reset_ambiguous = False
        if session is not None:
            if snap["modified"] < session["cache_updated"]:
                return answer
            if snap["started"] < session["started"]:
                if snap["modified"] <= session["cache_updated"]:
                    return answer
                reset_ambiguous = True
            if snap["started"] == session["started"] and snap["revision"] is not None and session["revision"] is not None:
                if snap["revision"] < session["revision"]:
                    if snap["modified"] <= session["cache_updated"]:
                        return answer
                    new_session = reset_ambiguous = True
        if new_session:
            epoch = head["epoch"] + 1
            identity = hashlib.sha256(f"{source}\0{snap['started']}\0{epoch}".encode()).hexdigest()[:32]
            self.db.execute("INSERT INTO sessions(id,source,started,cache_updated,revision,as_of,lower_ms,fingerprint,reasons) VALUES(?,?,?,?,?,?,?,'','[]')",
                            (identity, source, snap["started"], snap["modified"], snap["revision"], snap["as_of"], snap["lower"]))
            self._event(source, identity, "session", snap["as_of"], {"session_started_ms": snap["started"],
                        "identity": "approximate_started_ms", "previous_session_id": head["latest_session"]})
            self.db.execute("UPDATE sources SET latest_session=?,epoch=? WHERE source=?", (identity, epoch, source))
            if reset_ambiguous:
                self._reason(source, identity, "session_reset_ambiguous", snap["as_of"])
            if snap["lower"] is not None and snap["lower"] > snap["started"]:
                self._reason(source, identity, "initial_window_missing", snap["as_of"])
            session = self.db.execute("SELECT * FROM sessions WHERE id=?", (identity,)).fetchone()
        identity = session["id"]
        answer["session_id"] = identity
        old = {row["key"]: self._segment(row) for row in self.db.execute("SELECT * FROM segments WHERE session=?", (identity,))}
        new = {row["key"]: row for row in snap["rows"]}
        old_counts = {}
        for row in old.values():
            old_counts[row["start_ms"]] = old_counts.get(row["start_ms"], 0) + 1
        new_counts = {}
        for row in new.values():
            new_counts[row["start_ms"]] = new_counts.get(row["start_ms"], 0) + 1
        boundary = min((row["start_ms"] for row in new.values()), default=None)
        deletes, upserts = [], []
        for key, row in old.items():
            effective_end = row["end_ms"] if row["end_ms"] is not None and row["end_ms"] >= row["start_ms"] else row["start_ms"]
            covered = not snap["partial"] and row["start_ms"] < snap["upper"]
            covered = covered and (effective_end >= snap["lower"] if snap["lower"] is not None else False)
            if snap["omitted"]:
                covered = covered and boundary is not None and row["start_ms"] > boundary and old_counts[row["start_ms"]] == 1 and new_counts.get(row["start_ms"], 0) <= 1
            if key not in new and covered:
                deletes.append(row)
        for key, row in new.items():
            if key not in old or old[key] != row:
                if snap["omitted"] and row["start_ms"] == boundary and key in old and old[key] != row:
                    self._reason(source, identity, "clipped_boundary_ambiguous", snap["as_of"])
                    continue
                upserts.append(row)
        same_version = not new_session and snap["modified"] == session["cache_updated"] and snap["revision"] == session["revision"]
        if same_version and (deletes or any(row["key"] in old for row in upserts)):
            self._reason(source, identity, "snapshot_version_conflict", snap["as_of"])
            answer.update(reason="snapshot_version_conflict", events=int(self._meta("head")) - before_seq)
            return answer
        if snap["lower"] is not None and not new_session and snap["lower"] > session["as_of"]:
            self._reason(source, identity, "unobserved_window_gap", snap["as_of"])
        if not new:
            self._reason(source, identity, "empty_active_window", snap["as_of"])
        if head["state"] not in ("active", "unknown"):
            self._event(source, identity, "status", snap["as_of"], {"state": "active", "reconnected": True})
        for reason in snap["reasons"]:
            self._reason(source, identity, reason, snap["as_of"])
        for row in deletes:
            self.db.execute("DELETE FROM segments WHERE session=? AND key=?", (identity, row["key"]))
            self._event(source, identity, "delete", snap["as_of"], {"segment_id": identity + ":" + row["key"], "reason": "visible_window_rewrite"})
        for row in upserts:
            self.db.execute("INSERT OR REPLACE INTO segments VALUES(?,?,?,?,?,?,?,?)", (identity, row["key"], row["start_ms"],
                            row["end_ms"], row["occurrence"], row["text"], int(row["is_final"]), int(row["text_truncated"])))
            self._event(source, identity, "upsert", snap["as_of"], self._segment_data(identity, row))
        self.db.execute("UPDATE sessions SET cache_updated=?,revision=?,as_of=?,lower_ms=?,fingerprint=? WHERE id=?",
                        (snap["modified"], snap["revision"], snap["as_of"], snap["lower"], snap["fingerprint"], identity))
        self.db.execute("UPDATE sources SET last_as_of=?,state='active' WHERE source=?", (snap["as_of"], source))
        answer.update(accepted=True, reason="applied" if deletes or upserts or new_session else "duplicate",
                      changed=len(deletes) + len(upserts), upserts=len(upserts), deletes=len(deletes), events=int(self._meta("head")) - before_seq)
        return answer

    def note_gap(self, source_id, reason, *, as_of_ms=None):
        source = _text(source_id, "source_id", 128)
        if not isinstance(reason, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", reason):
            raise ValueError("invalid_gap_reason")
        as_of = _integer(self.clock() if as_of_ms is None else as_of_ms, "as_of_ms")
        with self._lock, self.db:
            self._prune(reserve=8192)
            head = self._source(source, 0)
            session = self.db.execute("SELECT id FROM sessions WHERE id=?", (head["latest_session"],)).fetchone()
            self._reason(source, session[0] if session else None, reason, as_of)
            self._prune()
            return {"cursor": self._cursor(), "partial": True, "gaps": self._gaps(source)}

    def _gaps(self, source=None):
        reasons = set()
        clause, args = (" WHERE source=?", (source,)) if source is not None else ("", ())
        for row in self.db.execute("SELECT reasons FROM sources" + clause, args):
            reasons.update(json.loads(row[0]))
        for row in self.db.execute("SELECT reasons FROM sessions" + clause, args):
            reasons.update(json.loads(row[0]))
        if int(self._meta("pruned")):
            reasons.add("retention_pruned")
        return sorted(reasons)

    def _size_estimate(self):
        event = self.db.execute("SELECT count(*),coalesce(sum(length(CAST(payload AS BLOB))),0) FROM events").fetchone()
        segment = self.db.execute("SELECT count(*),coalesce(sum(length(CAST(text AS BLOB))),0) FROM segments").fetchone()
        return 65536 + event[1] + event[0] * 160 + segment[1] + segment[0] * 320

    def _drop_events(self, count):
        last = self.db.execute("SELECT seq FROM events ORDER BY seq LIMIT 1 OFFSET ?", (count - 1,)).fetchone()
        if last:
            self.db.execute("DELETE FROM events WHERE seq<=?", (last[0],))
            self._set("floor", max(int(self._meta("floor")), last[0]))
            self._set("pruned", int(self._meta("pruned")) + 1)

    def _prune(self, reserve=0, force=False):
        count = self.db.execute("SELECT count(*) FROM events").fetchone()[0]
        if count > self.max_events:
            self._drop_events(count - self.max_events)
        sessions = list(self.db.execute("SELECT id FROM sessions ORDER BY ordinal"))
        for row in sessions[:-self.max_sessions]:
            self.db.execute("DELETE FROM sessions WHERE id=?", (row[0],))
            self._set("pruned", int(self._meta("pruned")) + 1)
        count = self.db.execute("SELECT count(*) FROM segments").fetchone()[0]
        extra = max(0, count - self.max_segments)
        if extra:
            self.db.execute("DELETE FROM segments WHERE rowid IN (SELECT g.rowid FROM segments g JOIN sessions s ON g.session=s.id ORDER BY s.ordinal,g.start_ms,g.occurrence LIMIT ?)", (extra,))
            self._set("pruned", int(self._meta("pruned")) + 1)
        target = int(self.max_bytes * (0.45 if force else 0.65))
        while self._size_estimate() + reserve > target:
            count = self.db.execute("SELECT count(*) FROM events").fetchone()[0]
            if count:
                self._drop_events(max(1, min(count, max(64, count // 4))))
                continue
            count = self.db.execute("SELECT count(*) FROM segments").fetchone()[0]
            if not count:
                break
            self.db.execute("DELETE FROM segments WHERE rowid IN (SELECT g.rowid FROM segments g JOIN sessions s ON g.session=s.id ORDER BY s.ordinal,g.start_ms,g.occurrence LIMIT ?)",
                            (max(1, min(count, max(16, count // 4))),))
            self._set("pruned", int(self._meta("pruned")) + 1)

    @staticmethod
    def _fits(value, max_chars, max_tokens):
        encoded = _json(value)
        return len(encoded) <= max_chars and len(encoded.encode("utf-8")) <= max_tokens

    @staticmethod
    def _budget(max_chars, max_tokens):
        _integer(max_chars, "max_chars", 512)
        _integer(max_tokens, "max_tokens", 512)
        if max_chars > 1000000 or max_tokens > 1000000:
            raise ValueError("output_budget_too_large")

    def _bounded_first(self, answer, items_key, item, max_chars, max_tokens):
        target = item.get("data", item)
        if "text" not in target:
            return False
        original = target["text"]
        full = _json(answer)
        target["required_max_chars"] = len(full)
        target["required_max_tokens"] = len(full.encode("utf-8"))
        low, high, best = 0, len(original), None
        target["output_truncated"] = True
        target["text_truncated"] = True
        answer["partial"] = True
        answer["gaps"] = sorted(set(answer["gaps"] + ["output_truncated"]))
        while low <= high:
            middle = (low + high) // 2
            target["text"] = original[:middle]
            if self._fits(answer, max_chars, max_tokens):
                best, low = middle, middle + 1
            else:
                high = middle - 1
        if best is None:
            answer[items_key].pop()
            return False
        target["text"] = original[:best]
        return True

    @contextmanager
    def _read_snapshot(self):
        with self._lock:
            self.db.execute("BEGIN")
            try:
                yield
            finally:
                self.db.rollback()

    def read(self, cursor=None, *, max_events=100, max_chars=12000, max_tokens=12000):
        self._budget(max_chars, max_tokens)
        _integer(max_events, "max_events", 1)
        max_events = min(max_events, 10000)
        with self._read_snapshot():
            floor, head = int(self._meta("floor")), int(self._meta("head"))
            position, gaps = 0, self._gaps()
            if cursor is not None:
                if not isinstance(cursor, str) or not re.fullmatch(r"v1:[0-9a-f]{32}:[0-9]{1,20}", cursor):
                    raise ValueError("invalid_cursor")
                _, generation, number = cursor.split(":")
                position = int(number)
                if generation != self.generation:
                    gaps.append("cursor_generation_mismatch")
                    position = floor
                elif position > head:
                    raise ValueError("cursor_ahead_of_journal")
            if position < floor:
                position = floor
                gaps.append("cursor_expired")
            answer = {"events": [], "next_cursor": self._cursor(position), "head_cursor": self._cursor(head),
                      "has_more": position < head, "partial": bool(gaps), "gaps": sorted(set(gaps)),
                      "token_bound": "utf8_bytes"}
            if not self._fits(answer, max_chars, max_tokens):
                answer["gaps"] = ["gap_details_omitted"]
                answer["partial"] = True
            if not self._fits(answer, max_chars, max_tokens):
                raise ValueError("output_budget_too_small")
            for row in self.db.execute("SELECT * FROM events WHERE seq>? ORDER BY seq LIMIT ?", (position, max_events + 1)):
                if len(answer["events"]) >= max_events:
                    break
                item = {"seq": row["seq"], "kind": row["kind"], "source_id": row["source"], "session_id": row["session"],
                        "as_of_ms": row["as_of"], "data": json.loads(row["payload"])}
                previous_cursor = answer["next_cursor"]
                answer["events"].append(item)
                answer["next_cursor"] = self._cursor(row["seq"])
                answer["has_more"] = row["seq"] < head
                if not self._fits(answer, max_chars, max_tokens):
                    if len(answer["events"]) == 1 and self._bounded_first(answer, "events", item, max_chars, max_tokens):
                        break
                    if len(answer["events"]) <= 1:
                        raise ValueError("output_budget_too_small_for_event")
                    if answer["events"] and answer["events"][-1] is item:
                        answer["events"].pop()
                    answer["next_cursor"] = previous_cursor
                    break
            position = int(answer["next_cursor"].rsplit(":", 1)[1])
            answer["has_more"] = position < head
            return answer

    def context(self, source_id=None, *, max_chars=12000, max_tokens=12000):
        self._budget(max_chars, max_tokens)
        if source_id is not None:
            _text(source_id, "source_id", 128)
        with self._read_snapshot():
            clause, args = (" WHERE s.source=?", (source_id,)) if source_id is not None else ("", ())
            total = self.db.execute("SELECT count(*) FROM segments g JOIN sessions s ON g.session=s.id" + clause, args).fetchone()[0]
            answer = {"sessions": [], "segments": [], "cursor": self._cursor(), "partial": bool(self._gaps(source_id)),
                      "gaps": self._gaps(source_id), "earlier_segments_omitted": total, "token_bound": "utf8_bytes"}
            if not self._fits(answer, max_chars, max_tokens):
                answer.update(gaps=["gap_details_omitted"], partial=True)
            if not self._fits(answer, max_chars, max_tokens):
                raise ValueError("output_budget_too_small")
            included = set()
            query = "SELECT g.*,s.source,s.started,s.ordinal FROM segments g JOIN sessions s ON g.session=s.id" + clause + " ORDER BY s.ordinal DESC,g.start_ms DESC,g.occurrence DESC"
            for row in self.db.execute(query, args):
                item = {"session_id": row["session"], "source_id": row["source"], **self._segment_data(row["session"], self._segment(row))}
                added_session = row["session"] not in included
                if added_session:
                    answer["sessions"].append({"session_id": row["session"], "source_id": row["source"],
                        "session_started_ms": row["started"], "identity": "approximate_started_ms", "closed": False})
                answer["segments"].append(item)
                answer["earlier_segments_omitted"] = total - len(answer["segments"])
                if not self._fits(answer, max_chars, max_tokens):
                    if len(answer["segments"]) == 1 and self._bounded_first(answer, "segments", item, max_chars, max_tokens):
                        included.add(row["session"])
                        break
                    if answer["segments"] and answer["segments"][-1] is item:
                        answer["segments"].pop()
                    if added_session:
                        answer["sessions"].pop()
                    break
                included.add(row["session"])
            answer["segments"].reverse()
            answer["sessions"].reverse()
            answer["earlier_segments_omitted"] = total - len(answer["segments"])
            if answer["earlier_segments_omitted"]:
                answer["partial"] = True
            if any(not row["is_final"] for row in answer["segments"]):
                answer["partial"] = True
            return answer

    def timeline(self, source_id, cursor=None, *, from_ms=None, to_ms=None, anchor_ms=None,
                 before_seconds=None, after_seconds=None, limit=50, max_chars=12000, max_tokens=12000):
        """Page the latest segment revisions at one fixed event head, while capture continues."""
        source = _text(source_id, 'source_id', 128)
        self._budget(max_chars, max_tokens)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('invalid_timeline_limit')
        bounds = (from_ms,to_ms,anchor_ms,before_seconds,after_seconds)
        with self._read_snapshot():
            floor, current = int(self._meta('floor')), int(self._meta('head'))
            position = None
            if cursor is not None:
                if any(x is not None for x in bounds) or not isinstance(cursor,str) or not cursor.startswith('t1:') or len(cursor)>512:
                    raise ValueError('invalid_timeline_cursor')
                try:
                    data=json.loads(base64.urlsafe_b64decode(cursor[3:]+'='*(-len(cursor[3:])%4)))
                    if (set(data) != {'g','s','h','f','t','p','r'} or data['g']!=self.generation or data['s']!=source
                            or type(data['r']) is not int or floor!=data['r']
                            or type(data['h']) is not int or not floor<=data['h']<=current
                            or floor and data['h'] != current
                            or type(data['f']) is not int or type(data['t']) is not int
                            or not 0<=data['f']<data['t'] or data['t']-data['f']>10800001
                            or not isinstance(data['p'],list) or len(data['p'])!=3
                            or type(data['p'][0]) is not int or not isinstance(data['p'][1],str)
                            or not re.fullmatch('[a-f0-9]{32}',data['p'][1]) or type(data['p'][2]) is not int):
                        raise ValueError
                    head,lower,upper,position=data['h'],data['f'],data['t'],data['p']
                except (ValueError,TypeError,KeyError,UnicodeError):
                    raise ValueError('invalid_or_expired_timeline_cursor') from None
            else:
                head=current
                if anchor_ms is not None:
                    anchor_ms=_integer(anchor_ms,'anchor_ms')
                    if from_ms is not None or to_ms is not None: raise ValueError('invalid_timeline_range')
                    before_seconds=60 if before_seconds is None else before_seconds
                    after_seconds=0 if after_seconds is None else after_seconds
                    if (any(type(x) is not int or not 0<=x<=10800 for x in (before_seconds,after_seconds))
                            or not 1<=before_seconds+after_seconds<=10800):
                        raise ValueError('invalid_timeline_range')
                    lower,upper=max(0,anchor_ms-before_seconds*1000),anchor_ms+after_seconds*1000
                else:
                    if before_seconds is not None or after_seconds is not None: raise ValueError('invalid_timeline_range')
                    latest=self.db.execute('SELECT last_as_of FROM sources WHERE source=?',(source,)).fetchone()
                    upper=(latest[0]+1 if latest else self.clock()+1) if to_ms is None else _integer(to_ms,'to_ms')
                    lower=max(0,upper-10800000-int(to_ms is None)) if from_ms is None else _integer(from_ms,'from_ms')
                # The implicit upper limit includes the final observation itself.
                maximum = 10800001 if all(b is None for b in bounds) else 10800000
                if not 0<=lower<upper<=4102444800000 or upper-lower>maximum:
                    raise ValueError('invalid_timeline_range')
            gaps=self._gaps(source)
            answer={'segments':[], 'from_ms':lower,'to_ms':upper,'clock':'unix_ms',
                    'snapshot_cursor':self._cursor(head),'next_cursor':None,'has_more':False,
                    'partial':bool(gaps),'gaps':gaps,'gap_scope':'whole_capture_not_selected_range',
                    'retention_floor':floor,'coverage':'observed_segments_only',
                    'token_bound':'utf8_bytes'}
            # Seek by the page key on settled lessons. Fall back to event revisions only
            # if a live update advanced the head after the caller fetched the first page.
            if head == current:
                query='''SELECT g.* FROM segments g JOIN sessions s ON g.session=s.id
                  WHERE s.source=? AND g.start_ms<? AND max(g.start_ms,coalesce(g.end_ms,0))>=?
                    AND (g.start_ms,g.session,g.occurrence)>(?,?,?)
                  ORDER BY g.start_ms,g.session,g.occurrence LIMIT ?'''
                params=(source,upper,lower,*(position or [-1,'',-1]),limit+1)
            else:
                query='''WITH versions AS (
              SELECT seq,session,kind,payload,row_number() OVER (
                PARTITION BY json_extract(payload,'$.segment_id') ORDER BY seq DESC) rank
              FROM events WHERE source=? AND seq<=? AND kind IN ('upsert','delete'))
              SELECT session,payload FROM versions WHERE rank=1 AND kind='upsert'
                AND json_extract(payload,'$.start_ms')<?
                AND max(json_extract(payload,'$.start_ms'),coalesce(json_extract(payload,'$.end_ms'),0))>=?
              ORDER BY json_extract(payload,'$.start_ms'),session,json_extract(payload,'$.occurrence')'''
                params=(source,head,upper,lower)
            last=None
            for row in self.db.execute(query,params):
                item=(self._segment_data(row['session'], self._segment(row))
                      if head == current else json.loads(row['payload']))
                key=[item['start_ms'],row['session'],item['occurrence']]
                if position is not None and key<=position: continue
                if len(answer['segments'])>=limit:
                    answer['has_more']=True; break
                item.update(session_id=row['session'],source_id=source)
                answer['segments'].append(item)
                if not self._fits(answer,max_chars-600,max_tokens-600):
                    answer['segments'].pop()
                    if not answer['segments']: raise ValueError('timeline_budget_too_small')
                    answer['has_more']=True; break
                last=key
            if answer['has_more']:
                data={'g':self.generation,'s':source,'h':head,'f':lower,'t':upper,'p':last,'r':floor}
                answer['next_cursor']='t1:'+base64.urlsafe_b64encode(_json(data).encode()).decode().rstrip('=')
            if any(not x['is_final'] or x['text_truncated'] for x in answer['segments']): answer['partial']=True
            return answer

    def stats(self):
        with self._read_snapshot():
            pages = self.db.execute("PRAGMA page_count").fetchone()[0]
            size = self.db.execute("PRAGMA page_size").fetchone()[0]
            return {"events": self.db.execute("SELECT count(*) FROM events").fetchone()[0],
                    "segments": self.db.execute("SELECT count(*) FROM segments").fetchone()[0],
                    "sessions": self.db.execute("SELECT count(*) FROM sessions").fetchone()[0],
                    "database_bytes": pages * size, "head_cursor": self._cursor(),
                    "retention_floor": int(self._meta("floor")), "partial": bool(self._gaps())}
