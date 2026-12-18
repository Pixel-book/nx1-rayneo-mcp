"""Private, append-preserving journal of authenticated NX1 lifelog cache observations.

All times describe phone receipt or collection, never audio position. Missing polls
and original cache cleanup cannot be reconstructed by this journal.
"""

from server_config import DATA_ROOT
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid

HEX = re.compile(r'[a-f0-9]{64}\Z')
TZ = timezone(timedelta(hours=8))
MAX_TIME = 4102444800000
FULL_INTERVAL_MS = 600000
FULL_RETRY_MS = 180000
FULL_BUDGET_SECONDS = 12
SOURCE = 'official_active_lifelog_cache'
IDENTITY_ERRORS = {'lifelog_source_identity_changed', 'lifelog_account_changed',
                   'lifelog_account_mismatch', 'lifelog_profile_ambiguous', 'device_key_rejected'}


class LifelogError(Exception):
    def __init__(self, code, status=503):
        super().__init__(code)
        self.code, self.status = code, status


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _hash(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _int(value, low=0, high=MAX_TIME):
    if type(value) is not int or not low <= value <= high:
        raise LifelogError('lifelog_invalid_query', 400)
    return value


def _query(date=None, after_updated_ms=None, offset=0, limit=100, snapshot_id=None):
    try:
        if date is not None:
            if not isinstance(date, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date):
                raise ValueError()
            datetime.strptime(date, '%Y-%m-%d')
        if after_updated_ms is not None:
            _int(after_updated_ms)
        _int(offset, 0, 20000)
        _int(limit, 1, 100)
        if snapshot_id is not None and (not isinstance(snapshot_id, str) or not HEX.fullmatch(snapshot_id)):
            raise ValueError()
        if offset and snapshot_id is None:
            raise ValueError()
    except (TypeError, ValueError):
        raise LifelogError('lifelog_invalid_query', 400) from None


def _local_coverage(page):
    """Accept only the phone journal's bounded coverage contract, never arbitrary metadata."""
    if 'identity_current_verified' in page and page['identity_current_verified'] is not True:
        raise LifelogError('lifelog_account_mismatch', 409)
    try:
        coverage = page['coverage']
        assert isinstance(coverage, dict)
        stale = page.get('stale', False)
        local_stale = coverage.get('local_stale', False)
        paused = coverage.get('local_collection_paused', False)
        assert all(type(value) is bool for value in (stale, local_stale, paused))
        last = coverage.get('last_local_success_ms')
        if last is not None: _int(last)
        error = coverage.get('local_error')
        if error is not None:
            assert isinstance(error, dict) and isinstance(error.get('code'), str)
            assert re.fullmatch(r'lifelog_[a-z_]{1,60}', error['code'])
            error = {'code': error['code']}
        gaps = coverage.get('gaps', [])
        assert isinstance(gaps, list) and len(gaps) <= 100
        normal = []
        for gap in gaps:
            assert isinstance(gap, dict) and gap['reason'] == 'local_collection_failed'
            start, end = _int(gap['start_ms']), gap['end_ms']
            if end is not None: assert _int(end) >= start
            normal.append({'start_ms': start, 'end_ms': end, 'reason': gap['reason']})
        return {'local_stale': stale or local_stale, 'local_collection_paused': paused,
                'last_local_success_ms': last, 'local_error': error, 'gaps': normal,
                'gaps_omitted': _int(coverage.get('gaps_omitted', 0), 0, 1000000000)}
    except (AssertionError, KeyError, TypeError, LifelogError):
        raise LifelogError('lifelog_invalid_source', 502) from None


def _merge_local(first, current):
    """Segment snapshots are frozen; live phone coverage may change between pages."""
    if first is None: return current
    gaps = {}
    for gap in first['gaps'] + current['gaps']:
        key = (gap['start_ms'], gap['reason'])
        old = gaps.get(key)
        ends = [value for value in (old.get('end_ms') if old else None, gap['end_ms']) if value is not None]
        gaps[key] = dict(gap, end_ms=max(ends) if ends else None)
    rows = sorted(gaps.values(), key=lambda row: row['start_ms'], reverse=True)
    successes = [x for x in (first['last_local_success_ms'], current['last_local_success_ms']) if x is not None]
    return {'local_stale': first['local_stale'] or current['local_stale'],
            'local_collection_paused': first['local_collection_paused'] or current['local_collection_paused'],
            'last_local_success_ms': max(successes) if successes else None,
            'local_error': current['local_error'] or first['local_error'], 'gaps': rows[:100],
            'gaps_omitted': max(first['gaps_omitted'], current['gaps_omitted']) + max(0, len(rows)-100)}


def _normalise(page):
    if isinstance(page, dict): _local_coverage(page)
    try:
        assert isinstance(page, dict) and page['source'] == SOURCE
        assert page['state'] in ('available', 'empty')
        assert HEX.fullmatch(page['source_identity']) and HEX.fullmatch(page['snapshot_id'])
        _int(page['as_of_ms'])
        assert page['coverage']['complete_day'] is False and page['coverage']['retention_verified'] is False
        rows = page['segments']
        assert isinstance(rows, list) and len(rows) <= 20000
        assert type(page['has_more']) is bool
        assert _int(page['total'], 0, 20000) >= len(rows)
        assert _int(page['count'], 0, 20000) == len(rows)
        result, seen = [], set()
        for raw in rows:
            row = {key: raw[key] for key in ('segment_id', 'task_id', 'round_id', 'role', 'text', 'finished', 'first_seen_ms', 'updated_ms', 'revision')}
            assert all(isinstance(row[k], str) and HEX.fullmatch(row[k]) for k in ('segment_id', 'task_id', 'revision'))
            assert row['segment_id'] not in seen
            seen.add(row['segment_id'])
            for field, maximum in [('round_id', 512), ('role', 64), ('text', 65536)]:
                assert isinstance(row[field], str) and len(row[field]) <= maximum and '\0' not in row[field]
                row[field].encode('utf8')
            assert row['round_id'] and row['role'] and type(row['finished']) is bool
            assert _int(row['first_seen_ms']) <= _int(row['updated_ms'])
            result.append(row)
        return result
    except (AssertionError, KeyError, TypeError, UnicodeError, LifelogError):
        raise LifelogError('lifelog_invalid_source', 502) from None


class LifelogService:
    def __init__(self, root, reader=None, *, scope_id='nx1-records-v1', clock=None, refresh_seconds=20):
        self.root = Path(root).absolute()
        self.reader, self.scope_id = reader, scope_id
        self.clock = clock or (lambda: time.time_ns() // 1_000_000)
        self.refresh_seconds = refresh_seconds
        if not isinstance(scope_id, str) or not scope_id or len(scope_id) > 128:
            raise ValueError('invalid_scope_id')
        if self.root.is_symlink() or self.root.resolve() != self.root:
            raise LifelogError('lifelog_storage_unsafe')
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(self.root, 0o700)
        self.path = self.root / 'lifelog.sqlite3'
        if self.path.is_symlink() or self.path.exists() and not self.path.is_file():
            raise LifelogError('lifelog_storage_unsafe')
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
        except FileExistsError:
            pass
        os.chmod(self.path, 0o600)
        with self._db() as db:
            existing = db.execute('PRAGMA application_id').fetchone()[0]
            tables = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone()
            if existing not in (0, 0x4C4C4F47) or tables and existing != 0x4C4C4F47:
                raise LifelogError('lifelog_foreign_database')
            db.execute('PRAGMA application_id=1280069447')
            db.executescript('''CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS segments(id TEXT PRIMARY KEY, revision TEXT NOT NULL,
                first_seen INTEGER NOT NULL, updated INTEGER NOT NULL, received_date TEXT NOT NULL,
                observed_as_of INTEGER NOT NULL, payload TEXT NOT NULL);
              CREATE INDEX IF NOT EXISTS segment_date ON segments(received_date,first_seen,id);
              CREATE INDEX IF NOT EXISTS segment_updated ON segments(updated);
              CREATE TABLE IF NOT EXISTS gaps(id INTEGER PRIMARY KEY,start_ms INTEGER NOT NULL,end_ms INTEGER,reason TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS lease(id INTEGER PRIMARY KEY CHECK(id=1),token TEXT,until_ms INTEGER NOT NULL);
              INSERT OR IGNORE INTO lease VALUES(1,NULL,0);''')
            if self._get(db, 'scope_id') not in (None, scope_id):
                raise LifelogError('lifelog_scope_changed', 409)
            self._set(db, 'scope_id', scope_id)
            if self._get(db, 'collection_started_ms') is None:
                self._set(db, 'collection_started_ms', self.clock())

    @contextmanager
    def _db(self):
        for path in (self.path, Path(str(self.path)+'-journal'), Path(str(self.path)+'-wal'), Path(str(self.path)+'-shm')):
            if path.is_symlink():
                raise LifelogError('lifelog_storage_unsafe')
        db = None
        try:
            db = sqlite3.connect(self.path, timeout=5)
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA journal_mode=DELETE')
            db.execute('PRAGMA synchronous=FULL')
            with db:
                yield db
        except sqlite3.Error:
            raise LifelogError('lifelog_storage_unavailable') from None
        finally:
            if db is not None:
                db.close()

    @staticmethod
    def _get(db, key, default=None):
        row = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else default

    @staticmethod
    def _set(db, key, value):
        db.execute('INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, _json(value)))

    def _identity(self, identity):
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            old = self._get(db, 'source_identity')
            if old is not None and old != identity:
                self._set(db, 'identity_blocked', True)
                mismatch = True
            else:
                mismatch = False
        if mismatch:
            raise LifelogError('lifelog_source_identity_changed', 409)

    def _commit(self, page, rows, *, historical, token=None, local_coverage=None, full=False):
        self._identity(page['source_identity'])
        now, changed = self.clock(), 0
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            if token is not None and db.execute('SELECT token FROM lease WHERE id=1').fetchone()[0] != token:
                raise LifelogError('lifelog_collection_superseded', 409)
            bound = self._get(db, 'source_identity')
            if bound is not None and bound != page['source_identity']:
                raise LifelogError('lifelog_source_identity_changed', 409)
            self._set(db, 'source_identity', page['source_identity'])
            for row in rows:
                old = db.execute('SELECT * FROM segments WHERE id=?', (row['segment_id'],)).fetchone()
                if old:
                    original = json.loads(old['payload'])
                    if any(original[k] != row[k] for k in ('task_id', 'round_id', 'first_seen_ms')):
                        raise LifelogError('lifelog_segment_identity_conflict', 409)
                    if row['revision'] == old['revision'] or row['updated_ms'] < old['updated'] or page['as_of_ms'] < old['observed_as_of']:
                        continue
                date = datetime.fromtimestamp(row['first_seen_ms']/1000, TZ).date().isoformat()
                db.execute('''INSERT INTO segments VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                  revision=excluded.revision,updated=excluded.updated,observed_as_of=excluded.observed_as_of,payload=excluded.payload''',
                  (row['segment_id'], row['revision'], row['first_seen_ms'], row['updated_ms'], date, page['as_of_ms'], _json(row)))
                changed += 1
            if historical:
                self._set(db, 'historical_ingest_count', self._get(db, 'historical_ingest_count', 0)+changed)
            else:
                self._set(db, 'identity_blocked', False)
                self._set(db, 'last_success_at_ms', now)
                self._set(db, 'last_attempt_at_ms', now)
                self._set(db, 'last_error', None)
                self._set(db, 'last_upstream_as_of_ms', page['as_of_ms'])
                self._set(db, 'last_upstream_snapshot_id', page['snapshot_id'])
                self._set(db, 'last_upstream_local_coverage', local_coverage or _local_coverage(page))
                if full:
                    self._set(db, 'last_full_at_ms', now)
                    self._set(db, 'full_refresh_error', None)
                if rows:
                    self._set(db, 'watermark', max(self._get(db, 'watermark', 0), max(x['updated_ms'] for x in rows)))
                db.execute('UPDATE gaps SET end_ms=? WHERE end_ms IS NULL', (now,))
            total = db.execute('SELECT COUNT(*) FROM segments').fetchone()[0]
        return {'stored': total, 'changed': changed, 'historical': historical}

    def ingest(self, snapshot):
        """Local trusted-envelope backfill only. Does not claim a current online observation."""
        rows = _normalise(snapshot)
        if snapshot['has_more'] or snapshot['total'] != len(rows) or snapshot.get('offset', 0) != 0:
            raise LifelogError('lifelog_incomplete_ingest', 400)
        return self._commit(snapshot, rows, historical=True)

    def _collect(self, reader, token, after, deadline, *, limit=20):
        """Commit only one complete, consistent snapshot from one authenticated source."""
        rows, first, seen, offset = [], None, set(), 0
        local_coverage = None
        expand = limit == 20
        for _ in range(1000):
            remaining = deadline-time.monotonic()
            if remaining <= 0:
                raise LifelogError('lifelog_collection_timeout', 504)
            query = {'limit': limit, 'offset': offset}
            if after is not None:
                query['after_updated_ms'] = after
            if first:
                query['snapshot_id'] = first['snapshot_id']
            try:
                page = reader('/v1/lifelog', query, timeout=min(12, remaining))
            except Exception as exc:
                if str(exc) != 'result_too_large':
                    raise
                # The gateway enforces a byte limit independently of the row count.
                if limit == 1:
                    raise LifelogError('lifelog_response_too_large', 502) from None
                limit = max(1, limit//5)
                expand = False
                continue
            items = _normalise(page)
            local_coverage = _merge_local(local_coverage, _local_coverage(page))
            if len(items) > limit:
                raise LifelogError('lifelog_invalid_source', 502)
            self._identity(page['source_identity'])
            if first is None:
                first = page
                # Avoid hundreds of round trips on a cold start or after a long outage.
                if expand and first['total'] > 200:
                    limit = 100
            elif any(page[k] != first[k] for k in ('snapshot_id', 'source_identity', 'total')):
                raise LifelogError('lifelog_snapshot_changed', 409)
            if page.get('offset', offset) != offset or any(x['segment_id'] in seen for x in items):
                raise LifelogError('lifelog_invalid_source', 502)
            seen.update(x['segment_id'] for x in items)
            rows.extend(items)
            if not page['has_more']:
                if len(rows) != first['total'] or page.get('next_offset') is not None:
                    raise LifelogError('lifelog_invalid_source', 502)
                return self._commit(first, rows, historical=False, token=token,
                                    local_coverage=local_coverage, full=after is None)
            if not items or page.get('next_offset') != offset+len(items):
                raise LifelogError('lifelog_invalid_source', 502)
            offset = page['next_offset']
        raise LifelogError('lifelog_collection_limit', 503)

    def refresh(self, *, reconcile=True):
        token, now = uuid.uuid4().hex, self.clock()
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            lease = db.execute('SELECT * FROM lease WHERE id=1').fetchone()
            if lease['token'] and lease['until_ms'] > now:
                return {'ok': False, 'error': 'lifelog_refresh_in_progress', 'status': 409, 'device_online': None}
            db.execute('UPDATE lease SET token=?,until_ms=? WHERE id=1', (token, now+90000))
            watermark = self._get(db, 'watermark')
            full_due = now-self._get(db, 'last_full_at_ms', 0) >= FULL_INTERVAL_MS
            pending = self._get(db, 'full_refresh_error')
        deadline = time.monotonic()+self.refresh_seconds
        try:
            reader = self.reader
            if reader is None:
                from gateway import read_records
                reader = read_records
            # An overdue audit must never starve the live stream. A failed initial
            # bootstrap or incomplete incremental page is still a real poll failure.
            result = self._collect(reader, token, watermark, deadline)
            if watermark is None:
                pending = None
            elif reconcile and full_due and (not pending or now >= pending['retry_at_ms']):
                try:
                    full = self._collect(reader, token, None,
                                         min(deadline, time.monotonic()+FULL_BUDGET_SECONDS), limit=100)
                except Exception as exc:
                    code = getattr(exc, 'code', str(exc))
                    if isinstance(exc, (TimeoutError, ConnectionError)) or code == 'device_offline_or_timeout':
                        code = 'lifelog_full_transport_timeout'
                    elif code not in ('lifelog_collection_timeout', 'lifelog_snapshot_changed',
                                       'lifelog_collection_limit'):
                        # Identity, storage, lease and validation errors are never soft failures.
                        raise
                    pending = {'code': code, 'retry_at_ms': self.clock()+FULL_RETRY_MS}
                    with self._db() as db:
                        db.execute('BEGIN IMMEDIATE')
                        if db.execute('SELECT token FROM lease WHERE id=1').fetchone()[0] != token:
                            raise LifelogError('lifelog_collection_superseded', 409)
                        self._set(db, 'full_refresh_error', pending)
                else:
                    pending = None
                    full['changed'] += result['changed']
                    result = full
            if pending:
                result['full_refresh_error'] = pending
            return dict(result, ok=True, device_online=True)
        except Exception as exc:
            raw = getattr(exc, 'code', str(exc))
            safe = raw if isinstance(raw, str) and (re.fullmatch(r'lifelog_[a-z_]{1,60}', raw) or raw == 'device_key_rejected') else 'device_offline_or_timeout'
            status = getattr(exc, 'status', 503)
            if type(status) is not int or not 400 <= status <= 599:
                status = 503
            with self._db() as db:
                self._set(db, 'last_attempt_at_ms', self.clock())
                self._set(db, 'last_error', {'code': safe, 'status': status})
                if safe in IDENTITY_ERRORS:
                    self._set(db, 'identity_blocked', True)
                reason = 'device_offline' if safe == 'device_offline_or_timeout' else 'collection_failed'
                if not db.execute('SELECT 1 FROM gaps WHERE end_ms IS NULL AND reason=?', (reason,)).fetchone():
                    db.execute('INSERT INTO gaps(start_ms,reason) VALUES(?,?)', (now, reason))
            return {'ok': False, 'error': safe, 'status': status, 'device_online': False if safe == 'device_offline_or_timeout' else None}
        finally:
            with self._db() as db:
                db.execute('UPDATE lease SET token=NULL,until_ms=0 WHERE id=1 AND token=?', (token,))

    def read(self, *, date=None, after_updated_ms=None, offset=0, limit=100, snapshot_id=None):
        _query(date, after_updated_ms, offset, limit, snapshot_id)
        # The systemd collector handles historical reconciliation. MCP reads only
        # need a verified incremental refresh once the initial snapshot is available.
        outcome = self.refresh(reconcile=False)
        with self._db() as db:
            db.execute('BEGIN')
            if self._get(db, 'identity_blocked', False):
                raise LifelogError('lifelog_source_identity_changed', 409)
            stored = db.execute('SELECT COUNT(*) FROM segments').fetchone()[0]
            if not outcome['ok'] and not stored:
                raise LifelogError(outcome['error'], outcome['status'])
            filters, params = [], []
            if date is not None:
                filters.append('received_date=?'); params.append(date)
            if after_updated_ms is not None:
                filters.append('updated>=?'); params.append(after_updated_ms)
            where = ' WHERE '+' AND '.join(filters) if filters else ''
            rows = db.execute('SELECT id,revision,updated FROM segments'+where+' ORDER BY first_seen,id', params).fetchall()
            identity = self._get(db, 'source_identity')
            snapshot = _hash([self.scope_id, identity, date, after_updated_ms, [(r['id'],r['revision']) for r in rows]])
            if snapshot_id is not None and snapshot_id != snapshot:
                raise LifelogError('lifelog_snapshot_changed', 409)
            selected = [json.loads(r['payload']) for r in db.execute(
                'SELECT payload FROM segments'+where+' ORDER BY first_seen,id LIMIT ? OFFSET ?', params+[limit,offset])]
            more = offset+len(selected) < len(rows)
            gaps = [dict(r) for r in db.execute('SELECT start_ms,end_ms,reason FROM gaps ORDER BY id DESC LIMIT 100')]
            local = self._get(db, 'last_upstream_local_coverage', {})
            return {'state': 'available' if rows else 'empty', 'source': 'private_lifelog_journal',
              'source_identity': identity, 'upstream_source': SOURCE, 'timezone': 'Asia/Shanghai',
              'time_basis': 'phone_received_not_audio', 'as_of_ms': self.clock(),
              'device_online': outcome['device_online'], 'stale': not outcome['ok'] or local.get('local_stale', False),
              'identity_current_verified': outcome['ok'], 'last_success_at_ms': self._get(db, 'last_success_at_ms'),
              'error': None if outcome['ok'] else {'code': outcome['error'], 'status': outcome['status']},
              'snapshot_id': snapshot, 'date': date, 'after_updated_ms': after_updated_ms,
              'offset': offset, 'limit': limit, 'total': len(rows), 'count': len(selected),
              'has_more': more, 'next_offset': offset+len(selected) if more else None,
              'next_after_updated_ms': max((r['updated'] for r in rows), default=after_updated_ms),
              'incremental_semantics': 'inclusive_upsert_by_segment_id_and_revision_no_deletion_events',
              'segments': selected, 'coverage': {'complete_day': False, 'retention_verified': False,
                'scope': 'successfully_observed_cache_rows_only', 'collection_started_ms': self._get(db, 'collection_started_ms'),
                'missing': ['collection_started_late', 'possible_between_poll_gaps', 'historical_archive_not_read', 'audio_timestamps_unavailable'],
                'historical_backfill_rows': self._get(db, 'historical_ingest_count', 0), 'gaps': gaps,
                'last_full_at_ms': self._get(db, 'last_full_at_ms'),
                'full_refresh_error': self._get(db, 'full_refresh_error'),
                'local_stale': local.get('local_stale', False),
                'local_collection_paused': local.get('local_collection_paused', False),
                'last_local_success_ms': local.get('last_local_success_ms'), 'local_error': local.get('local_error'),
                'local_gaps': local.get('gaps', []), 'local_gaps_omitted': local.get('gaps_omitted', 0),
                'gaps_omitted': max(0, db.execute('SELECT COUNT(*) FROM gaps').fetchone()[0]-len(gaps)),
                'empty_means': 'no_matching_observed_rows_not_no_recording'}}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', default=os.environ.get('NX1_LIFELOG_JOURNAL_ROOT', str(DATA_ROOT / 'lifelog')))
    parser.add_argument('--ingest', type=Path, help='private trusted complete envelope; local backfill only')
    args = parser.parse_args()
    try:
        service = LifelogService(args.root)
        result = service.ingest(json.loads(args.ingest.read_text('utf8'))) if args.ingest else service.refresh()
        print(json.dumps({k:v for k,v in result.items() if k in
                          ('ok','stored','changed','historical','error','status','device_online','full_refresh_error')}))
        return 0 if result.get('ok', True) else 1
    except Exception as exc:
        code = exc.code if isinstance(exc, LifelogError) else 'lifelog_collection_failed'
        print(json.dumps({'ok': False, 'error': code}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
