# SPDX-License-Identifier: Apache-2.0
"""Private offline preservation of observations from the existing read-only reader.

No network, microphone, original-app writes or hook. Source text is never logged.
The unchanged server journal supplies SQLite FULL transactions and upsert checks.
"""
import ctypes
from datetime import datetime
import json
import os
from pathlib import Path
import select
import struct
import threading
import time

from offline_lifelog_store import LifelogService, LifelogError, _normalise, _query, _hash

MAX_STORAGE = 64 * 1024 * 1024
MAX_SEGMENTS = 20000


class DeviceJournal:
    def __init__(self, root, snapshot, identity, clock=None):
        self.root = Path(root)
        self.clock = clock or (lambda: time.time_ns() // 1000000)
        self.snapshot, self.identity = snapshot, identity
        self.store = LifelogService(self.root, scope_id='nx1-records-v1', clock=self.clock)
        self.lock = threading.RLock()
        self.fingerprint = None

    def _current(self):
        path, identity = self.identity()
        if not isinstance(identity, str) or len(identity) != 64:
            raise LifelogError('lifelog_source_identity_invalid')
        self.store._identity(identity)
        return path, identity

    def paused(self):
        marker = self.root / 'paused'
        if marker.is_symlink():
            raise LifelogError('lifelog_storage_unsafe')
        return marker.exists()

    def observe(self, *, force=False):
        with self.lock:
            path, identity = self._current()
            if self.paused():
                return {'changed': 0, 'paused': True}
            info = path.stat()
            fingerprint = (identity, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
            if not force and fingerprint == self.fingerprint:
                return {'changed': 0, 'unchanged': True}
            snap = self.snapshot()
            if snap.get('source_identity') != identity or self._current()[1] != identity:
                raise LifelogError('lifelog_account_changed', 409)
            rows = _normalise(snap)
            if snap['has_more'] or snap['total'] != len(rows) or snap.get('offset', 0) != 0:
                raise LifelogError('lifelog_incomplete_ingest', 409)
            with self.store._db() as db:
                existing = {r[0] for r in db.execute('SELECT id FROM segments')}
            # Preserve prior observations when full; do not silently evict unuploaded data.
            if len(existing | {x['segment_id'] for x in rows}) > MAX_SEGMENTS:
                raise LifelogError('lifelog_local_capacity', 507)
            estimated = sum(len(json.dumps(x, ensure_ascii=False).encode('utf8')) + 512 for x in rows)
            if self.store.path.stat().st_size + estimated > MAX_STORAGE:
                raise LifelogError('lifelog_local_capacity', 507)
            result = self.store._commit(snap, rows, historical=False)
            self.fingerprint = fingerprint
            return result

    def failure(self, exc):
        code = getattr(exc, 'code', str(exc))
        import re
        if not isinstance(code, str) or not re.fullmatch(r'lifelog_[a-z_]{1,60}', code):
            code = 'lifelog_local_collection_failed'
        with self.lock, self.store._db() as db:
            self.fingerprint = None
            self.store._set(db, 'last_error', {'code': code})
            self.store._set(db, 'last_attempt_at_ms', self.clock())
            if not db.execute('SELECT 1 FROM gaps WHERE end_ms IS NULL').fetchone():
                db.execute('INSERT INTO gaps(start_ms,reason) VALUES(?,?)', (self.clock(), 'local_collection_failed'))

    def read(self, **options):
        _query(**options)
        date, after = options.get('date'), options.get('after_updated_ms')
        offset, limit = options.get('offset', 0), options.get('limit', 100)
        with self.lock:
            stale = False
            try:
                self.observe()
                _, identity = self._current()
            except Exception as exc:
                self.failure(exc)
                # The profile can still verify identity when the active cache was deleted.
                # Never infer identity from archived text, and never cross an account switch.
                _, identity = self._current()
                with self.store._db() as db:
                    if self.store._get(db, 'source_identity') != identity or not db.execute('SELECT 1 FROM segments LIMIT 1').fetchone():
                        raise exc
                stale = True
            with self.store._db() as db:
                db.execute('BEGIN')
                if self.store._get(db, 'identity_blocked', False):
                    raise LifelogError('lifelog_source_identity_changed', 409)
                filters, args = [], []
                if date is not None:
                    filters.append('received_date=?'); args.append(date)
                if after is not None:
                    filters.append('updated>=?'); args.append(after)
                where = ' WHERE ' + ' AND '.join(filters) if filters else ''
                versions = db.execute('SELECT id,revision,updated FROM segments' + where + ' ORDER BY first_seen,id', args).fetchall()
                snap = _hash(['phone-lifelog-preserved-v1', identity, date, after,
                              [(r['id'], r['revision']) for r in versions]])
                if options.get('snapshot_id') not in (None, snap):
                    raise LifelogError('lifelog_snapshot_changed', 409)
                rows = [json.loads(r[0]) for r in db.execute('SELECT payload FROM segments' + where +
                         ' ORDER BY first_seen,id LIMIT ? OFFSET ?', args + [limit, offset])]
                gaps = [dict(r) for r in db.execute('SELECT start_ms,end_ms,reason FROM gaps ORDER BY id DESC LIMIT 100')]
                more = offset + len(rows) < len(versions)
                return {'state': 'available' if versions else 'empty',
                    'source': 'official_active_lifelog_cache', 'storage': 'device_persistent_lifelog_journal',
                    'stale': stale or self.paused(), 'identity_current_verified': True,
                    'source_identity': identity, 'timezone': 'Asia/Shanghai', 'time_basis': 'phone_received_not_audio',
                    'as_of_ms': self.clock(), 'snapshot_id': snap, 'date': date, 'after_updated_ms': after,
                    'offset': offset, 'total': len(versions), 'count': len(rows), 'has_more': more,
                    'next_offset': offset + len(rows) if more else None,
                    'next_after_updated_ms': max((r['updated'] for r in versions), default=after),
                    'incremental_semantics': 'inclusive_upsert_by_segment_id_and_revision_no_deletion_events',
                    'segments': rows, 'coverage': {'complete_day': False, 'retention_verified': False,
                        'scope': 'locally_preserved_observations_only', 'collection_started_ms': self.store._get(db, 'collection_started_ms'),
                        'last_local_success_ms': self.store._get(db, 'last_success_at_ms'),
                        'local_stale': stale or self.paused(),
                        'local_collection_paused': self.paused(), 'local_error': self.store._get(db, 'last_error'),
                        'gaps': gaps, 'gaps_omitted': max(0, db.execute('SELECT COUNT(*) FROM gaps').fetchone()[0]-len(gaps)),
                        'missing': ['before_local_collection', 'possible_between_observation_cleanup',
                                    'historical_archive_not_read', 'audio_timestamps_unavailable'],
                        'empty_means': 'no_matching_observed_rows_not_no_recording'}}


class Watch:
    """Watch the source parent, including atomic replacement. No original lock file."""
    EVENT = struct.Struct('iIII')
    MASK = 0x2 | 0x8 | 0x80 | 0x100 | 0x200 | 0x400 | 0x800

    def __init__(self, path):
        libc = ctypes.CDLL(None, use_errno=True)
        self.fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0:
            raise OSError('watch_unavailable')
        self.name = os.fsencode(path.name)
        if libc.inotify_add_watch(self.fd, os.fsencode(path.parent), self.MASK) < 0:
            os.close(self.fd); raise OSError('watch_unavailable')

    def close(self):
        os.close(self.fd)

    def wait(self, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if not select.select([self.fd], [], [], max(0, deadline-time.monotonic()))[0]:
                return False
            data, at = os.read(self.fd, 65536), 0
            while at + self.EVENT.size <= len(data):
                _, mask, _, size = self.EVENT.unpack_from(data, at); at += self.EVENT.size
                name = data[at:at+size].rstrip(b'\0'); at += size
                if mask & (0x4000 | 0x8000 | 0x400 | 0x800):
                    raise OSError('watch_reset')
                if name == self.name:
                    return True
        return False


def worker(journal, stop, watcher=Watch, minimum_seconds=5, idle_seconds=60):
    watch, watched, last = None, None, 0.0
    try:
        while not stop.is_set():
            try:
                path, _ = journal._current()
                if watch is None or watched != path:
                    if watch is not None: watch.close()
                    watch, watched = None, None
                    try: watch, watched = watcher(path), path
                    except (OSError, AttributeError): pass
                # Install the watch before taking the snapshot; queued changes are not lost.
                if stop.wait(max(0, minimum_seconds-(time.monotonic()-last))): break
                journal.observe(); last = time.monotonic()
            except Exception as exc:
                try: journal.failure(exc)
                except Exception: pass  # Fixed codes only; no original exception is logged.
                if watch is not None: watch.close()
                watch, watched = None, None
            if watch is None:
                stop.wait(idle_seconds)
            else:
                try: watch.wait(idle_seconds)
                except (OSError, ValueError):
                    watch.close(); watch, watched = None, None
    finally:
        if watch is not None: watch.close()


_journal = None
_factory = None
_thread = None
_init_lock = threading.Lock()


def get_journal():
    global _journal
    with _init_lock:
        if _journal is None:
            if _factory is None: raise LifelogError('lifelog_reader_not_configured')
            _journal = _factory()
        return _journal


def configure_preserver(root, snapshot, identity):
    global _factory
    with _init_lock:
        if _journal is not None or _thread is not None: raise LifelogError('lifelog_already_configured')
        _factory = lambda: DeviceJournal(root, snapshot, identity)


def start_preserver():
    global _thread
    with _init_lock:
        if _thread is not None and _thread.is_alive(): return
        def run():
            # A storage fault must not take down other authenticated records tools.
            while True:
                try: worker(get_journal(), threading.Event())
                except Exception: time.sleep(60)
        _thread = threading.Thread(target=run, name='lifelog-offline', daemon=True)
        _thread.start()


def read_preserved_lifelog(**options):
    try:
        return get_journal().read(**options)
    except LifelogError as exc:
        raise LifelogError(exc.code, exc.status) from None
    except Exception:
        raise LifelogError('lifelog_local_collection_failed') from None


def preserver_status():
    try:
        journal = get_journal()
        with journal.lock, journal.store._db() as db:
            return {'implementation': 1, 'worker_alive': bool(_thread and _thread.is_alive()),
                'paused': journal.paused(), 'stored_segments': db.execute('SELECT COUNT(*) FROM segments').fetchone()[0],
                'bytes': journal.store.path.stat().st_size,
                'last_success_ms': journal.store._get(db, 'last_success_at_ms'),
                'last_error': journal.store._get(db, 'last_error'),
                'identity_blocked': journal.store._get(db, 'identity_blocked', False),
                'open_gaps': db.execute('SELECT COUNT(*) FROM gaps WHERE end_ms IS NULL').fetchone()[0],
                'minimum_interval_seconds': 5, 'fallback_interval_seconds': 60,
                'microphone_control': False, 'network_required_for_preservation': False}
    except Exception:
        return {'implementation': 1, 'worker_alive': bool(_thread and _thread.is_alive()),
                'error': 'lifelog_local_status_unavailable'}
