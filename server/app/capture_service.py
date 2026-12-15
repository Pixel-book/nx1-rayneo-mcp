"""Bounded, owner-started caption capture using the existing read-only phone endpoint."""

from server_config import DATA_ROOT
from contextlib import contextmanager
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid


ACTIVE = ("running", "idle", "offline")
LEASE_MS = 90_000
KEEP_MS = 14 * 86_400_000
KEEP_COUNT = 12
CAPTURE_VERSION = "0.2.0"
CAPTURE_ID = re.compile(r"[0-9a-f]{32}\Z")
REQUEST_ID = re.compile(r"[A-Za-z0-9_.:-]{8,96}\Z")


class CaptureError(Exception):
    def __init__(self, code, status=400):
        super().__init__(code)
        self.code, self.status = code, status


class CaptureService:
    def __init__(self, root, clock=None):
        self.root = Path(root).absolute()
        self.clock = clock or (lambda: time.time_ns() // 1_000_000)
        try:
            if self.root.is_symlink():
                raise CaptureError("capture_storage_unsafe", 503)
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not self.root.is_dir():
                raise CaptureError("capture_storage_unsafe", 503)
            os.chmod(self.root, 0o700)
            self.database = self.root / "captures.sqlite3"
            self._safe_file(self.database)
            with self._db() as db:
                db.executescript("""
                CREATE TABLE IF NOT EXISTS captures (
                    capture_id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE,
                    duration_minutes INTEGER NOT NULL, poll_seconds INTEGER NOT NULL,
                    created_ms INTEGER NOT NULL, deadline_ms INTEGER NOT NULL,
                    next_poll_ms INTEGER, state TEXT NOT NULL, activity TEXT NOT NULL,
                    ended_ms INTEGER, last_poll_ms INTEGER, last_success_ms INTEGER,
                    error_code TEXT, failures INTEGER NOT NULL DEFAULT 0,
                    lease_token TEXT, lease_until_ms INTEGER,
                    journal_events INTEGER NOT NULL DEFAULT 0, journal_bytes INTEGER NOT NULL DEFAULT 0,
                    partial INTEGER NOT NULL DEFAULT 0, purged_ms INTEGER
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_capture ON captures ((1))
                    WHERE state IN ('running','idle','offline');
                CREATE TABLE IF NOT EXISTS auto_follow (
                    id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL DEFAULT 0,
                    duration_minutes INTEGER NOT NULL DEFAULT 180, next_check_ms INTEGER NOT NULL DEFAULT 0,
                    seen_session INTEGER, error_code TEXT);
                INSERT OR IGNORE INTO auto_follow(id) VALUES(1);
                """)
                columns={r[1] for r in db.execute('PRAGMA table_info(captures)')}
                if 'backfill_seconds' not in columns:
                    db.execute('ALTER TABLE captures ADD COLUMN backfill_seconds INTEGER NOT NULL DEFAULT 10800')
                if 'last_full_ms' not in columns:
                    db.execute('ALTER TABLE captures ADD COLUMN last_full_ms INTEGER')
        except CaptureError:
            raise
        except (OSError, sqlite3.Error):
            raise CaptureError("capture_storage_unavailable", 503) from None

    @staticmethod
    def _safe_file(path):
        if path.is_symlink() or path.exists() and not path.is_file():
            raise CaptureError("capture_storage_unsafe", 503)
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
        os.chmod(path, 0o600)

    @contextmanager
    def _db(self):
        if self.database.is_symlink():
            raise CaptureError("capture_storage_unsafe", 503)
        db = None
        try:
            db = sqlite3.connect(self.database, timeout=10, isolation_level=None)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA busy_timeout=10000")
            yield db
        except sqlite3.Error:
            if db is not None and db.in_transaction:
                db.rollback()
            raise CaptureError("capture_storage_unavailable", 503) from None
        finally:
            if db is not None:
                db.close()

    def _now(self):
        value = self.clock()
        if type(value) is not int or value < 0:
            raise CaptureError("capture_clock_invalid", 503)
        return value

    @staticmethod
    def _id(value):
        if not isinstance(value, str) or not CAPTURE_ID.fullmatch(value):
            raise CaptureError("invalid_capture_id")
        return value

    def _journal_path(self, capture_id):
        return self.root / (self._id(capture_id) + ".sqlite3")

    @contextmanager
    def _journal(self, capture_id):
        path = self._journal_path(capture_id)
        if path.is_symlink():
            raise CaptureError("capture_storage_unsafe", 503)
        journal = None
        try:
            from live_journal import LiveJournal
            self._safe_file(path)
            journal = LiveJournal(path, max_bytes=16 * 1024 * 1024, max_events=100000)
            yield journal
        except CaptureError:
            raise
        except Exception:
            raise CaptureError("capture_journal_unavailable", 503) from None
        finally:
            if journal is not None:
                try:
                    journal.close()
                except Exception:
                    raise CaptureError("capture_journal_unavailable", 503) from None

    @staticmethod
    def _expire(db, now):
        db.execute("""UPDATE captures SET state='expired',activity='duration_elapsed',ended_ms=deadline_ms,
            next_poll_ms=NULL,lease_token=NULL,lease_until_ms=NULL
            WHERE state IN ('running','idle','offline') AND deadline_ms<=?""", (now,))

    def _prune(self, db, now):
        rows = db.execute("""SELECT capture_id,ended_ms,activity FROM captures
            WHERE state NOT IN ('running','idle','offline') AND purged_ms IS NULL
            ORDER BY ended_ms DESC,created_ms DESC,capture_id DESC""").fetchall()
        groups = {False: 0, True: 0}
        for row in rows:
            historical = row['activity'] == 'device_preserved_history'
            index = groups[historical]; groups[historical] += 1
            if index < (128 if historical else KEEP_COUNT) and row["ended_ms"] is not None and row["ended_ms"] >= now - KEEP_MS:
                continue
            base = self._journal_path(row["capture_id"])
            for suffix in ("", "-wal", "-shm", "-journal"):
                path = Path(str(base) + suffix)
                if path.is_symlink():
                    raise CaptureError("capture_storage_unsafe", 503)
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    raise CaptureError("capture_storage_unavailable", 503) from None
            # Keep the tiny request tombstone: retrying an old request never starts another capture.
            db.execute("UPDATE captures SET purged_ms=? WHERE capture_id=?", (now, row["capture_id"]))

    @staticmethod
    def _view(row):
        if row is None:
            return {"capture_id": None, "state": "none", "active": False}
        return {"capture_id": row["capture_id"], "state": row["state"], "active": row["state"] in ACTIVE,
                "historical": row['activity'] == 'device_preserved_history',
                "activity": row["activity"], "duration_minutes": row["duration_minutes"], "poll_seconds": row["poll_seconds"],
                "created_ms": row["created_ms"], "deadline_ms": row["deadline_ms"], "next_poll_ms": row["next_poll_ms"],
                "ended_ms": row["ended_ms"], "last_poll_ms": row["last_poll_ms"], "last_success_ms": row["last_success_ms"],
                "error": row["error_code"], "consecutive_failures": row["failures"], "lease_active": bool(row["lease_token"]),
                "journal_events": row["journal_events"], "journal_bytes": row["journal_bytes"],
                "backfill_seconds":row['backfill_seconds'], "last_full_refresh_ms":row['last_full_ms'],
                "partial": bool(row["partial"]), "retained": row["purged_ms"] is None}

    @staticmethod
    def _find(db, capture_id=None):
        if capture_id is not None:
            row = db.execute("SELECT * FROM captures WHERE capture_id=?", (capture_id,)).fetchone()
            if row is None:
                raise CaptureError("capture_not_found", 404)
            return row
        return db.execute("""SELECT * FROM captures ORDER BY
            CASE WHEN state IN ('running','idle','offline') THEN 0 ELSE 1 END,created_ms DESC,rowid DESC LIMIT 1""").fetchone()

    def start(self, request_id, duration_minutes=90, poll_seconds=45, backfill_seconds=10800):
        if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
            raise CaptureError("invalid_capture_request_id")
        if type(duration_minutes) is not int or not 5 <= duration_minutes <= 720:
            raise CaptureError("invalid_capture_duration")
        if type(poll_seconds) is not int or not 20 <= poll_seconds <= 120:
            raise CaptureError("invalid_capture_poll_interval")
        if type(backfill_seconds) is not int or not 0 <= backfill_seconds <= 10800:
            raise CaptureError('invalid_capture_backfill')
        now = self._now()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire(db, now)
            self._prune(db, now)
            prior = db.execute("SELECT * FROM captures WHERE request_id=?", (request_id,)).fetchone()
            if prior is not None:
                if (prior["duration_minutes"], prior["poll_seconds"],prior['backfill_seconds']) != (duration_minutes, poll_seconds,backfill_seconds):
                    raise CaptureError("capture_request_conflict", 409)
                db.commit()
                return dict(self._view(prior), idempotent=True)
            if db.execute("SELECT 1 FROM captures WHERE state IN ('running','idle','offline')").fetchone():
                raise CaptureError("active_capture_exists", 409)
            capture_id = uuid.uuid4().hex
            db.execute("""INSERT INTO captures(capture_id,request_id,duration_minutes,poll_seconds,
                created_ms,deadline_ms,next_poll_ms,backfill_seconds,state,activity) VALUES(?,?,?,?,?,?,?,?,'running','awaiting_snapshot')""",
                       (capture_id, request_id, duration_minutes, poll_seconds, now, now + duration_minutes * 60_000, now,backfill_seconds))
            row = self._find(db, capture_id)
            db.commit()
            return dict(self._view(row), idempotent=False)

    def status(self, capture_id=None, *, offset=0, limit=20):
        if (type(offset) is not int or not 0 <= offset <= 20000 or type(limit) is not int or not 1 <= limit <= 30
                or capture_id is not None and (offset or limit != 20)):
            raise CaptureError('capture_history_pagination_requires_list')
        if capture_id is not None:
            self._id(capture_id)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire(db, self._now())
            row = self._find(db, capture_id)
            db.commit()
            result = self._view(row)
        if capture_id is None:
            from capture_preserved import history
            preserved = history(self, limit=limit, offset=offset)
            if preserved['configured']: result['preserved_history'] = preserved
        if row is not None or 'preserved_history' in result:
            result['capture_version'] = CAPTURE_VERSION
        return result

    def stop(self, capture_id):
        self._id(capture_id)
        now = self._now()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire(db, now)
            row = self._find(db, capture_id)
            changed = row["state"] in ACTIVE
            if changed:
                db.execute("""UPDATE captures SET state='stopped',activity='owner_stopped',ended_ms=?,
                    next_poll_ms=NULL,lease_token=NULL,lease_until_ms=NULL WHERE capture_id=?""", (now, capture_id))
            self._prune(db, now)
            row = self._find(db, capture_id)
            db.commit()
            return dict(self._view(row), idempotent=not changed)

    @contextmanager
    def retained(self, capture_id):
        """Guard every view of a retained journal, including course-scoped projections."""
        self._id(capture_id)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire(db, self._now())
            row = self._find(db, capture_id)
            if row["purged_ms"] is not None:
                raise CaptureError("capture_data_expired", 410)
            if row['activity'] == 'device_preserved_history':
                state = db.execute('SELECT identity_blocked FROM preserved_sync WHERE id=1').fetchone()
                if state is None or state[0]: raise CaptureError('caption_preserved_account_changed', 409)
            yield row
            db.commit()

    def read(self, capture_id, cursor=None, view="changes", limit=50, from_ms=None,to_ms=None,anchor_ms=None,
             before_seconds=None,after_seconds=None):
        self._id(capture_id)
        if view not in ("changes", "context", "timeline") or type(limit) is not int or not 1 <= limit <= 100:
            raise CaptureError("invalid_capture_read")
        if cursor is not None and (not isinstance(cursor, str) or not 1 <= len(cursor) <= 512):
            raise CaptureError("invalid_capture_cursor")
        if view == "context" and cursor is not None:
            raise CaptureError("invalid_capture_cursor")
        if view!='timeline' and any(v is not None for v in (from_ms,to_ms,anchor_ms,before_seconds,after_seconds)):
            raise CaptureError('capture_range_requires_timeline')
        with self.retained(capture_id) as row:
            with self._journal(capture_id) as journal:
                try:
                    if view=='timeline':
                        data=journal.timeline(capture_id,cursor,from_ms=from_ms,to_ms=to_ms,anchor_ms=anchor_ms,
                                              before_seconds=before_seconds,after_seconds=after_seconds,limit=limit)
                    else:
                        data = (journal.read(cursor=cursor, max_events=limit, max_chars=12000, max_tokens=12000)
                                if view == "changes" else journal.context(capture_id, max_chars=12000, max_tokens=12000))
                except ValueError as exc:
                    code=str(exc)
                    raise CaptureError(code if view=='timeline' and re.fullmatch('[a-z_]{1,60}',code) else 'invalid_capture_cursor') from None
            if not isinstance(data, dict):
                raise CaptureError("capture_journal_unavailable", 503)
            result = dict(data, capture=self._view(row), view=view)
            if row['activity'] == 'device_preserved_history':
                result.update(historical=True, original_activity='ended_or_unknown')
            return result

    def settings(self, mode='status', duration_minutes=None):
        if mode not in ('status','on','off') or duration_minutes is not None and (
                mode!='on' or type(duration_minutes) is not int or not 5<=duration_minutes<=180):
            raise CaptureError('invalid_capture_settings')
        with self._db() as db:
            if mode!='status':
                db.execute('UPDATE auto_follow SET enabled=?,duration_minutes=coalesce(?,duration_minutes),next_check_ms=0,error_code=NULL WHERE id=1',
                           (int(mode=='on'),duration_minutes))
            row=db.execute('SELECT * FROM auto_follow WHERE id=1').fetchone()
            return {'auto_follow':bool(row['enabled']),'duration_minutes':row['duration_minutes'],
                    'next_check_ms':row['next_check_ms'],'error':row['error_code'],
                    'trigger':'new_official_caption_session','microphone_control':False}

    def _auto_start(self, fetch_window, now):
        if fetch_window is None: return None
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            self._expire(db,now)
            policy=db.execute('SELECT * FROM auto_follow WHERE id=1').fetchone()
            if not policy['enabled'] or policy['next_check_ms']>now or db.execute("SELECT 1 FROM captures WHERE state IN ('running','idle','offline')").fetchone():
                db.commit(); return None
            db.execute('UPDATE auto_follow SET next_check_ms=? WHERE id=1',(now+120000,)); db.commit()
        try:
            snapshot=fetch_window(seconds=1,limit=1,offset=0)
            with self._db() as db: db.execute('UPDATE auto_follow SET error_code=NULL WHERE id=1')
            started=snapshot.get('session_started_ms')
            if snapshot.get('state')!='active' or type(started) is not int or started<0:
                return None
            if started==policy['seen_session']: return None
            request='auto-caption-'+hashlib.sha256(str(started).encode()).hexdigest()[:32]
            with self._db() as db:
                db.execute('BEGIN IMMEDIATE')
                latest=db.execute('SELECT * FROM auto_follow WHERE id=1').fetchone()
                if not latest['enabled'] or latest['seen_session']==started or db.execute("SELECT 1 FROM captures WHERE state IN ('running','idle','offline')").fetchone():
                    db.commit(); return None
                prior=db.execute('SELECT * FROM captures WHERE request_id=?',(request,)).fetchone()
                if prior is None:
                    self._prune(db,now)
                    capture_id=uuid.uuid4().hex
                    db.execute("""INSERT INTO captures(capture_id,request_id,duration_minutes,poll_seconds,
                        created_ms,deadline_ms,next_poll_ms,backfill_seconds,state,activity)
                        VALUES(?,?,?,45,?,?,?,10800,'running','awaiting_snapshot')""",
                               (capture_id,request,latest['duration_minutes'],now,now+latest['duration_minutes']*60000,now))
                    prior=self._find(db,capture_id)
                db.execute('UPDATE auto_follow SET seen_session=?,error_code=NULL WHERE id=1',(started,));db.commit()
            return self._view(prior)
        except Exception:
            with self._db() as db: db.execute("UPDATE auto_follow SET error_code='caption_detection_unavailable' WHERE id=1")
            return None

    def tick(self, fetch, now_ms=None, *, fetch_window=None):
        now = self._now() if now_ms is None else now_ms
        if type(now) is not int or now < 0 or not callable(fetch):
            raise CaptureError("invalid_capture_tick")
        self._auto_start(fetch_window,now)
        token = uuid.uuid4().hex
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire(db, now)
            self._prune(db, now)
            row = db.execute("SELECT * FROM captures WHERE state IN ('running','idle','offline') LIMIT 1").fetchone()
            if row is None or row["next_poll_ms"] > now or row["lease_until_ms"] is not None and row["lease_until_ms"] > now:
                db.commit()
                return {"polled": False, "capture": self._view(row)}
            capture_id = row["capture_id"]
            db.execute("UPDATE captures SET lease_token=?,lease_until_ms=?,last_poll_ms=? WHERE capture_id=?",
                       (token, now + LEASE_MS, now, capture_id))
            db.commit()
        snapshot, error = None, None
        full = row['last_full_ms'] is None or now-row['last_full_ms']>=600000 or row['failures']>0
        earliest=max(0,row['created_ms']-row['backfill_seconds']*1000,now-10800000)
        lower=earliest if full else max(earliest,(row['last_success_ms'] or now)-60000)
        try:
            snapshot = (fetch() if fetch_window is None else fetch_window(seconds=10800,from_ms=lower,to_ms=now+1,offset=0,limit=10000))
            if (not isinstance(snapshot, dict) or snapshot.get("state") not in ("active", "no_active_session", "no_recent_update")
                    or not isinstance(snapshot.get("segments"), list)):
                error = "capture_snapshot_invalid"
        except Exception as exc:
            reason=str(exc)
            error = ('capture_snapshot_changed' if reason in ('caption_backfill_changed','rayneo_live_caption_snapshot_changed') else
                     'capture_backfill_limit' if reason=='caption_backfill_limit' else 'records_unavailable')
        finished = max(now, self._now())
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire(db, finished)
            row = self._find(db, capture_id)
            if row["state"] not in ACTIVE or row["lease_token"] != token or row["lease_until_ms"] <= finished:
                if row["lease_token"] == token:
                    db.execute("UPDATE captures SET lease_token=NULL,lease_until_ms=NULL WHERE capture_id=?", (capture_id,))
                db.commit()
                return {"polled": True, "discarded": True, "capture": self._view(self._find(db, capture_id))}
            rejection = None
            try:
                with self._journal(capture_id) as journal:
                    if error:
                        if row["error_code"] != error and error!='capture_snapshot_changed':
                            journal.note_gap(capture_id, 'backfill_limit' if error=='capture_backfill_limit' else "device_offline", as_of_ms=finished)
                    else:
                        previous = row["last_success_ms"] if row["last_success_ms"] is not None else row["created_ms"]
                        coverage=snapshot.get('window_from_ms')
                        if finished - previous > 300_000 and (type(coverage) is not int or coverage>previous or snapshot.get('partial')):
                            journal.note_gap(capture_id, "poll_gap", as_of_ms=finished)
                        try:
                            applied = journal.apply(capture_id, snapshot)
                        except ValueError:
                            applied = None
                            error = "capture_snapshot_invalid"
                            journal.note_gap(capture_id, "snapshot_invalid", as_of_ms=finished)
                        if isinstance(applied, dict) and applied.get("accepted") is False:
                            rejection = applied.get("reason")
                            if rejection not in ("stale_snapshot", "snapshot_version_conflict", "storage_limit"):
                                rejection = "snapshot_rejected"
                        if isinstance(applied, dict) and applied.get("partial"):
                            journal.note_gap(capture_id, "journal_partial", as_of_ms=finished)
                    stats = journal.stats()
            except CaptureError:
                error = "capture_journal_unavailable"
                stats = {"events": row["journal_events"], "database_bytes": row["journal_bytes"], "partial": True}
            failures = row["failures"] + 1 if error else 0
            if error:
                state, activity = (("idle", "journal_unavailable") if error == "capture_journal_unavailable" else
                                   ("idle",error) if error in ('capture_snapshot_changed','capture_backfill_limit') else ("offline", "source_unavailable"))
                wait = row['poll_seconds'] if error=='capture_snapshot_changed' else min(300, row["poll_seconds"] * 2 ** min(failures, 5))
            elif rejection:
                state, activity, wait = "idle", rejection, 120
            else:
                activity = snapshot["state"]
                state = "running" if activity == "active" else "idle"
                wait = row["poll_seconds"] if activity == "active" else 120
            db.execute("""UPDATE captures SET state=?,activity=?,next_poll_ms=?,last_success_ms=?,error_code=?,failures=?,
                lease_token=NULL,lease_until_ms=NULL,journal_events=?,journal_bytes=?,partial=?,last_full_ms=? WHERE capture_id=?""",
                       (state, activity, min(row["deadline_ms"], finished + wait * 1000),
                        row["last_success_ms"] if error or rejection else finished, error, failures,
                        stats.get("events", 0), stats.get("database_bytes", 0),
                        int(bool(row["partial"] or stats.get("partial") or rejection in ("storage_limit", "snapshot_version_conflict", "snapshot_rejected"))),
                        finished if full and not error and not rejection else row['last_full_ms'],capture_id))
            row = self._find(db, capture_id)
            db.commit()
            return {"polled": True, "discarded": False, "capture": self._view(row)}


def _fetch_existing():
    import gateway
    return gateway.read_records("/v1/live-captions", {"seconds": 300}, timeout=5.0)


def _fetch_window(**query):
    import gateway
    first=gateway.read_records('/v1/live-captions',query,timeout=8.0)
    if query.get('limit')!=10000 or first.get('state')!='active':
        return first
    if (not isinstance(first.get('segments'), list)
            or ('matched' in first and type(first['matched']) is not int)
            or any(first.get(response, query[key]) != query[key] for key, response in
                   (('from_ms','window_from_ms'),('to_ms','window_to_ms')) if key in query)):
        raise ValueError('caption_backfill_changed')
    if len(first['segments']) > 10000 or first.get('matched', 0) > 10000:
        raise ValueError('caption_backfill_limit')
    if first.get('next_offset') is None:
        if first.get('matched',len(first['segments'])) != len(first['segments']):
            raise ValueError('caption_backfill_changed')
        return first
    if not first.get('snapshot_id') or not first['segments']:
        raise ValueError('caption_backfill_changed')
    rows=list(first['segments']);page=first
    for _ in range(7):
        offset=page.get('next_offset')
        if offset is None: break
        if type(offset) is not int or offset!=len(rows) or len(rows)>=10000:
            raise ValueError('caption_backfill_limit')
        page=gateway.read_records('/v1/live-captions',dict(query,offset=offset,snapshot_id=first['snapshot_id']),timeout=8.0)
        if (not isinstance(page.get('segments'), list) or not page['segments'] or page.get('state')!='active' or
                page.get('earlier_segments_omitted',offset)!=offset or
                any(page.get(field)!=first.get(field) for field in
                    ('snapshot_id','matched','session_started_ms','cache_updated_ms','revision',
                     'window_from_ms','window_to_ms'))):
            raise ValueError('caption_backfill_changed')
        rows.extend(page['segments'])
    if page.get('next_offset') is not None or len(rows)>10000: raise ValueError('caption_backfill_limit')
    if first.get('matched',len(rows))!=len(rows):raise ValueError('caption_backfill_changed')
    first.update(segments=rows,next_offset=None,earlier_segments_omitted=0,
                 partial=any(r.get('text_truncated') for r in rows))
    return first


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true")
    mode.add_argument("--loop", action="store_true")
    args = parser.parse_args()
    service = CaptureService(Path(os.environ.get("NX1_CLASS_CAPTURE_ROOT", str(DATA_ROOT / 'captures'))))
    while True:
        try:
            result = service.tick(_fetch_existing,fetch_window=_fetch_window)
        except CaptureError as error:
            result = {"error": error.code}
        if args.once or result.get("polled") or "error" in result:
            print(json.dumps(result, separators=(",", ":")), flush=True)
        if args.once:
            return
        job = result.get("capture", {})
        due = job.get("next_poll_ms")
        delay = min(60, max(1, (due - service._now()) / 1000)) if due is not None else 60
        time.sleep(delay)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
