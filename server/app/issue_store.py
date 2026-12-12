"""Private, bounded device incident journal. No collection or network access.

Use ``store.safe_record(event)`` on a diagnostic side path; never require it for
the original operation to succeed. The caller must authenticate MCP access.
Only pass this user's diagnostic utterance and the display reply for that turn;
never pass a conversation dump, contact message body, credential, or raw log.
SQLite lock waiting is bounded; disk I/O should still run off a request thread.
"""
from __future__ import annotations

import hashlib
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Callable


SOURCES = frozenset({"device", "device_network", "bluetooth", "captions", "lifelog",
                     "voice", "wechat", "gateway", "process", "mcp"})
STATUSES = frozenset({"open", "acknowledged", "resolved"})
RETENTION_MS = 14 * 86400 * 1000
EVENT_FIELDS = frozenset({"source", "event_id", "request_id", "turn_id", "error_code",
    "phase", "module", "versions", "elapsed_ms", "stages", "metadata",
    "user_utterance", "assistant_display", "occurred_at_ms"})
VERSION_FIELDS = frozenset({"app", "official", "module", "display", "extension",
                          "gateway", "server", "android", "arc", "hook"})
METADATA_FIELDS = frozenset({"active_transport", "vpn", "validated", "battery_pct",
    "temp_c", "process_alive", "segments_count", "gap_reason", "reported_app_version",
    "occurrences", "gap_from_ms", "gap_to_ms", "time_basis"})
STAGE_FIELDS = frozenset({"name", "tool", "phase", "elapsed_ms", "error_code", "ok"})
_CODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,95}\Z")
_SECRET = re.compile(
    r"(?i)(?:\bBearer\s+[^\s,;]+|\bBasic\s+[A-Za-z0-9+/=]+|"
    r"\b(?:sk|pk)-(?:proj-|svcacct-)?[A-Za-z0-9_-]{12,}|"
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{15,}|github_pat_[A-Za-z0-9_]{15,})|"
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})")
_ASSIGNMENT = re.compile(
    r"(?i)([\"']?(?:authorization|proxy-authorization|api[_ -]?key|access[_ -]?token|"
    r"refresh[_ -]?token|id[_ -]?token|client[_ -]?secret|password|passwd|cookie|"
    r"set-cookie|secret|token|密钥|口令|密码)[\"']?\s*(?:[:=：]|\bis\b|是)\s*)"
    r"(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s,;，；\n]+)")
_PEM = re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-]*PRIVATE KEY-----|\Z)")
_URL = re.compile(r"(?i)\b(?:https?|wss?|ftp)://[^\s<>\"']+")
_LONG_SECRET = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z0-9_+/=-]{40,}(?![A-Za-z0-9_])")


class IssueStoreError(ValueError):
    """A fixed error code only: never include caller input or SQLite messages."""


def _invalid(code: str = "invalid_event") -> None:
    raise IssueStoreError(code)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _text(value: Any, limit: int, *, empty: bool = True) -> tuple[str, bool]:
    if not isinstance(value, str) or len(value) > 65536:
        _invalid()
    value = _PEM.sub("[REDACTED_PRIVATE_KEY]", value)
    value = _SECRET.sub("[REDACTED]", value)
    value = _ASSIGNMENT.sub(lambda m: m.group(1) + "[REDACTED]", value)
    value = _URL.sub("[REDACTED_URL]", value)
    value = _LONG_SECRET.sub("[REDACTED_SECRET]", value)
    value = "".join(c for c in value if c in "\n\t" or ord(c) >= 32).strip()
    if not empty and not value:
        _invalid()
    return value[:limit], len(value) > limit


def _code(value: Any, *, empty: bool = False) -> str:
    if empty and value == "":
        return ""
    if not isinstance(value, str) or not _CODE.fullmatch(value):
        _invalid()
    # Codes/versions are machine labels, not another route for free-form logs.
    if _SECRET.search(value) or _LONG_SECRET.search(value) or "://" in value:
        _invalid()
    return value


def _number(value: Any, low: float, high: float, *, integer: bool = False) -> Any:
    kind = type(value)
    if kind not in ((int,) if integer else (int, float)) or not low <= value <= high:
        _invalid()
    return value


def _key(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 512:
        _invalid()
    # Keys are correlation identifiers; do not retain the source value.
    return _digest(value)


def _event(raw: Any, now_ms: int) -> tuple[str, dict[str, Any]]:
    if not isinstance(raw, dict) or set(raw) - EVENT_FIELDS:
        _invalid()
    source = raw.get("source")
    if not isinstance(source, str) or source not in SOURCES:
        _invalid()
    keys = {k: _key(raw[k]) for k in ("event_id", "request_id", "turn_id") if k in raw}
    if not keys:
        _invalid()
    data: dict[str, Any] = {"source": source, "correlation": keys,
        "module": _code(raw.get("module", ""), empty=True),
        "phase": _code(raw.get("phase", ""), empty=True),
        "error_code": _code(raw.get("error_code", "unknown")),
        "elapsed_ms": _number(raw.get("elapsed_ms", 0), 0, 86400000, integer=True)}
    versions = raw.get("versions", {})
    if not isinstance(versions, dict) or set(versions) - VERSION_FIELDS:
        _invalid()
    data["versions"] = {k: _code(v) for k, v in versions.items()}
    stages = raw.get("stages", [])
    if not isinstance(stages, list) or len(stages) > 32:
        _invalid()
    checked_stages = []
    for stage in stages:
        if not isinstance(stage, dict) or set(stage) - STAGE_FIELDS or not ("name" in stage or "tool" in stage or "phase" in stage):
            _invalid()
        checked = {}
        for k, v in stage.items():
            if k == "elapsed_ms":
                checked[k] = _number(v, 0, 86400000, integer=True)
            elif k == "ok":
                if type(v) is not bool:
                    _invalid()
                checked[k] = v
            else:
                checked[k] = _code(v)
        checked_stages.append(checked)
    data["stages"] = checked_stages
    metadata = raw.get("metadata", {})
    if not isinstance(metadata, dict) or set(metadata) - METADATA_FIELDS:
        _invalid()
    checked_metadata = {}
    for k, v in metadata.items():
        if k == "active_transport":
            if not isinstance(v, str) or v not in {"wifi", "cellular", "ethernet", "none", "unknown", "other"}:
                _invalid()
        elif k in {"vpn", "validated", "process_alive"}:
            if type(v) is not bool:
                _invalid()
        elif k == "battery_pct":
            _number(v, 0, 100)
        elif k == "temp_c":
            _number(v, -50, 150)
        elif k in {"segments_count", "occurrences"}:
            _number(v, 0, 10000000, integer=True)
        elif k in {"gap_from_ms", "gap_to_ms"}:
            _number(v, 0, now_ms + 300000, integer=True)
        elif k == "time_basis":
            if not isinstance(v, str) or v not in {"device_wall", "server_wall", "monotonic_correlated", "unknown"}:
                _invalid()
        else:
            _code(v)
        checked_metadata[k] = v
    if ("gap_from_ms" in checked_metadata and "gap_to_ms" in checked_metadata
            and checked_metadata["gap_from_ms"] > checked_metadata["gap_to_ms"]):
        _invalid()
    data["metadata"] = checked_metadata
    data["text_truncated"] = []
    for k in ("user_utterance", "assistant_display"):
        if k in raw:
            data[k], truncated = _text(raw[k], 2000)
            if truncated:
                data["text_truncated"].append(k)
    if "occurred_at_ms" in raw:
        data["occurred_at_ms"] = _number(raw["occurred_at_ms"], 0, now_ms + 300000, integer=True)
    # A turn contains several phases. A request fallback key includes the phase
    # and error; an explicit event_id always identifies exactly one event.
    if "event_id" in keys:
        identity = [source, "event", keys["event_id"]]
    else:
        key_name = "request_id" if "request_id" in keys else "turn_id"
        identity = [source, key_name, keys[key_name], data["module"], data["phase"], data["error_code"]]
    return _digest(_json(identity)), data


class IncidentStore:
    def __init__(self, path: str | Path, *, busy_timeout_ms: int = 150,
                 clock: Callable[[], float] = time.time):
        self.path = Path(path).absolute()
        self.clock = clock
        self.busy_timeout_ms = _number(busy_timeout_ms, 1, 2000, integer=True)
        if self.path.is_symlink() or self.path.parent.is_symlink():
            _invalid("unsafe_storage_path")
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(self.path.parent, 0o700)
            # Create the database with private permissions before SQLite writes.
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
            self._permissions()
            with self._connect() as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS incidents (
                        id TEXT PRIMARY KEY, dedupe_key TEXT NOT NULL UNIQUE,
                        payload_hash TEXT NOT NULL, payload TEXT NOT NULL,
                        source TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open',
                        version INTEGER NOT NULL DEFAULT 1, keep INTEGER NOT NULL DEFAULT 0,
                        user_annotated INTEGER NOT NULL DEFAULT 0,
                        occurred_at_ms INTEGER NOT NULL, created_at_ms INTEGER NOT NULL,
                        updated_at_ms INTEGER NOT NULL,
                        machine_outcome TEXT NOT NULL DEFAULT 'unknown',
                        machine_observed_at_ms INTEGER NOT NULL DEFAULT 0,
                        machine_occurrences INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE INDEX IF NOT EXISTS incidents_time ON incidents(occurred_at_ms DESC,id);
                    CREATE INDEX IF NOT EXISTS incidents_source ON incidents(source,status,occurred_at_ms);
                    CREATE TABLE IF NOT EXISTS revisions (
                        incident_id TEXT NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
                        version INTEGER NOT NULL, request_key TEXT NOT NULL,
                        payload_hash TEXT NOT NULL, description TEXT NOT NULL,
                        truncated INTEGER NOT NULL, keep INTEGER NOT NULL, status TEXT,
                        created_at_ms INTEGER NOT NULL,
                        PRIMARY KEY(incident_id,version), UNIQUE(incident_id,request_key)
                    );
                    CREATE TABLE IF NOT EXISTS observations (
                        incident_id TEXT NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
                        request_key TEXT NOT NULL, payload_hash TEXT NOT NULL,
                        observed_at_ms INTEGER NOT NULL, outcome TEXT NOT NULL,
                        occurrences INTEGER NOT NULL, created_at_ms INTEGER NOT NULL,
                        PRIMARY KEY(incident_id,request_key)
                    );
                """)
            self._permissions()
        except IssueStoreError:
            raise
        except (OSError, sqlite3.Error) as exc:
            raise self._storage_error(exc) from None

    @staticmethod
    def _storage_error(exc: Exception) -> IssueStoreError:
        if isinstance(exc, sqlite3.OperationalError) and ("locked" in str(exc).lower() or "busy" in str(exc).lower()):
            return IssueStoreError("diagnostics_busy")
        return IssueStoreError("storage_unavailable")

    def _permissions(self) -> None:
        for name in (str(self.path), str(self.path) + "-wal", str(self.path) + "-shm"):
            if os.path.exists(name):
                os.chmod(name, 0o600)

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=self.busy_timeout_ms / 1000)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("PRAGMA secure_delete=ON")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _now(self) -> int:
        return int(self.clock() * 1000)

    def record(self, event: dict[str, Any]) -> dict[str, Any]:
        now = self._now()
        dedupe, data = _event(event, now)
        payload = _json(data)
        fingerprint = _digest(payload)
        incident_id = "inc_" + dedupe[:32]
        try:
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                prior = db.execute("SELECT id,payload_hash,version FROM incidents WHERE dedupe_key=?", (dedupe,)).fetchone()
                if prior:
                    if prior["payload_hash"] != fingerprint:
                        _invalid("idempotency_conflict")
                    return {"id": prior["id"], "version": prior["version"], "created": False, "duplicate": True}
                db.execute("INSERT INTO incidents(id,dedupe_key,payload_hash,payload,source,occurred_at_ms,created_at_ms,updated_at_ms) VALUES(?,?,?,?,?,?,?,?)",
                    (incident_id, dedupe, fingerprint, payload, data["source"], data.get("occurred_at_ms", now), now, now))
            self._permissions()
            return {"id": incident_id, "version": 1, "created": True, "duplicate": False}
        except (sqlite3.Error, OSError) as exc:
            raise self._storage_error(exc) from None

    def safe_record(self, event: dict[str, Any]) -> dict[str, Any]:
        """Diagnostic-only failure: return no raw exception and never raise."""
        try:
            return {"ok": True, **self.record(event)}
        except IssueStoreError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception:
            return {"ok": False, "error": "storage_unavailable"}

    @staticmethod
    def _id(incident_id: Any) -> str:
        if not isinstance(incident_id, str) or not re.fullmatch(r"inc_[a-f0-9]{32}", incident_id):
            _invalid("invalid_incident_id")
        return incident_id

    @staticmethod
    def _summary(row: sqlite3.Row) -> dict[str, Any]:
        payload = json.loads(row["payload"])
        result = {k: row[k] for k in ("id", "source", "status", "version", "occurred_at_ms", "created_at_ms", "updated_at_ms",
                    "machine_outcome", "machine_observed_at_ms", "machine_occurrences")}
        result.update({k: payload[k] for k in ("module", "phase", "error_code", "elapsed_ms", "versions", "stages", "metadata", "correlation", "text_truncated")})
        result.update(keep=bool(row["keep"]), user_annotated=bool(row["user_annotated"]),
                      annotation_count=row["version"] - 1,
                      has_user_utterance=bool(payload.get("user_utterance")),
                      has_assistant_display=bool(payload.get("assistant_display")))
        return result

    def list(self, *, status: str | None = None, source: str | None = None,
             offset: int = 0, limit: int = 30) -> dict[str, Any]:
        """Metadata index only: no utterances, replies, or annotation bodies."""
        _number(offset, 0, 1000000, integer=True)
        _number(limit, 1, 100, integer=True)
        if (status is not None and (not isinstance(status, str) or status not in STATUSES)
                or source is not None and (not isinstance(source, str) or source not in SOURCES)):
            _invalid("invalid_filter")
        clauses, args = [], []
        for key, value in (("status", status), ("source", source)):
            if value is not None:
                clauses.append(key + "=?")
                args.append(value)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        try:
            with self._connect() as db:
                db.execute("BEGIN")
                total = db.execute("SELECT count(*) FROM incidents" + where, args).fetchone()[0]
                rows = db.execute("SELECT * FROM incidents" + where + " ORDER BY occurred_at_ms DESC,id LIMIT ? OFFSET ?", args + [limit, offset]).fetchall()
            return {"items": [self._summary(row) for row in rows], "offset": offset,
                    "limit": limit, "total": total, "has_more": offset + len(rows) < total}
        except sqlite3.Error as exc:
            raise self._storage_error(exc) from None

    def read(self, incident_id: str, *, include_text: bool = True) -> dict[str, Any]:
        incident_id = self._id(incident_id)
        if type(include_text) is not bool:
            _invalid()
        try:
            with self._connect() as db:
                db.execute("BEGIN")
                row = db.execute("SELECT * FROM incidents WHERE id=?", (incident_id,)).fetchone()
                if row is None:
                    _invalid("incident_not_found")
                revisions = db.execute("SELECT version,description,truncated,keep,status,created_at_ms FROM revisions WHERE incident_id=? ORDER BY version", (incident_id,)).fetchall()
                observations = db.execute("SELECT observed_at_ms,outcome,occurrences,created_at_ms FROM observations WHERE incident_id=? ORDER BY observed_at_ms DESC,created_at_ms DESC LIMIT 100", (incident_id,)).fetchall()
                observation_count = db.execute("SELECT count(*) FROM observations WHERE incident_id=?", (incident_id,)).fetchone()[0]
            result = self._summary(row)
            result["observations"] = [dict(r) for r in reversed(observations)]
            result["observation_count"] = observation_count
            result["observations_truncated"] = observation_count > len(observations)
            if include_text:
                payload = json.loads(row["payload"])
                for key in ("user_utterance", "assistant_display"):
                    if key in payload:
                        result[key] = payload[key]
                result["revisions"] = [{**dict(r), "truncated": bool(r["truncated"]), "keep": bool(r["keep"])} for r in revisions]
            return result
        except (sqlite3.Error, OSError) as exc:
            raise self._storage_error(exc) from None

    def observe(self, incident_id: str, observation: dict[str, Any], request_id: str) -> dict[str, Any]:
        """Machine recovery is evidence, never a user status change. Does not
        advance annotation version; late observations cannot overwrite newer
        machine state. A request key is idempotent for an exact observation.
        """
        incident_id = self._id(incident_id)
        request_key = _key(request_id)
        if not isinstance(observation, dict) or set(observation) != {"observed_at_ms", "outcome", "occurrences"}:
            _invalid("invalid_observation")
        now = self._now()
        observed = _number(observation["observed_at_ms"], 0, now + 300000, integer=True)
        outcome = observation["outcome"]
        if not isinstance(outcome, str) or outcome not in {"detected", "persistent", "recovered", "unknown"}:
            _invalid("invalid_observation")
        occurrences = _number(observation["occurrences"], 0, 10000000, integer=True)
        fingerprint = _digest(_json(observation))
        try:
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                prior = db.execute("SELECT payload_hash FROM observations WHERE incident_id=? AND request_key=?", (incident_id, request_key)).fetchone()
                if prior:
                    if prior[0] != fingerprint:
                        _invalid("idempotency_conflict")
                    return {"id": incident_id, "duplicate": True}
                row = db.execute("SELECT machine_observed_at_ms,machine_outcome,machine_occurrences FROM incidents WHERE id=?", (incident_id,)).fetchone()
                if row is None:
                    _invalid("incident_not_found")
                db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?)", (incident_id, request_key, fingerprint, observed, outcome, occurrences, now))
                if observed > row[0] or (observed == row[0] and outcome == "recovered" and row[1] != "recovered"):
                    db.execute("UPDATE incidents SET machine_outcome=?,machine_observed_at_ms=?,machine_occurrences=? WHERE id=?",
                        (outcome, observed, max(occurrences, row[2]), incident_id))
            self._permissions()
            return {"id": incident_id, "duplicate": False}
        except (sqlite3.Error, OSError) as exc:
            raise self._storage_error(exc) from None

    def annotate(self, incident_id: str, description: str, expected_version: int,
                 request_id: str, keep: bool = True, *, status: str | None = None,
                 human_requested_status: bool = False) -> dict[str, Any]:
        """The gateway must derive human_requested_status from an explicit user
        action, never expose that switch as an AI-controlled MCP argument.
        Ordinary annotations cannot change status or automatically resolve it.
        """
        incident_id = self._id(incident_id)
        _number(expected_version, 1, 1000000000, integer=True)
        request_key = _key(request_id)
        description, truncated = _text(description, 4000, empty=False)
        if type(keep) is not bool or type(human_requested_status) is not bool:
            _invalid()
        if status is not None:
            if not isinstance(status, str) or status not in STATUSES:
                _invalid("invalid_status")
            if not human_requested_status:
                _invalid("user_status_authorization_required")
        fingerprint = _digest(_json([description, truncated, keep, status]))
        now = self._now()
        try:
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                prior = db.execute("SELECT version,payload_hash FROM revisions WHERE incident_id=? AND request_key=?", (incident_id, request_key)).fetchone()
                if prior:
                    if prior["payload_hash"] != fingerprint:
                        _invalid("idempotency_conflict")
                    return {"id": incident_id, "version": prior["version"], "duplicate": True}
                row = db.execute("SELECT version,status FROM incidents WHERE id=?", (incident_id,)).fetchone()
                if row is None:
                    _invalid("incident_not_found")
                if row["version"] != expected_version:
                    _invalid("version_conflict")
                version = expected_version + 1
                db.execute("INSERT INTO revisions VALUES(?,?,?,?,?,?,?,?,?)", (incident_id, version, request_key,
                    fingerprint, description, int(truncated), int(keep), status, now))
                db.execute("UPDATE incidents SET version=?,keep=?,user_annotated=1,status=?,updated_at_ms=? WHERE id=?",
                    (version, int(keep), status or row["status"], now, incident_id))
            self._permissions()
            return {"id": incident_id, "version": version, "duplicate": False}
        except (sqlite3.Error, OSError) as exc:
            raise self._storage_error(exc) from None

    def prune(self) -> dict[str, Any]:
        """Call periodically; retained/described issues have no automatic expiry."""
        cutoff = self._now() - RETENTION_MS
        try:
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                result = db.execute("DELETE FROM incidents WHERE max(occurred_at_ms,machine_observed_at_ms)<? AND keep=0 AND user_annotated=0", (cutoff,))
                removed = result.rowcount
            return {"removed": removed, "retention_days": 14, "cutoff_ms": cutoff}
        except sqlite3.Error as exc:
            raise self._storage_error(exc) from None


def safe_record(path: str | Path, event: dict[str, Any], **options: Any) -> dict[str, Any]:
    """Also guard initial open/create failures for lazy diagnostic integrations."""
    try:
        return IncidentStore(path, **options).safe_record(event)
    except IssueStoreError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception:
        return {"ok": False, "error": "storage_unavailable"}
