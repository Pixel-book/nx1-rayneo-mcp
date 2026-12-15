"""Persist device write receipts and reject duplicate or conflicting submissions."""

from server_config import DATA_ROOT

import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager, closing
from pathlib import Path


BOUND_RENAME_ERRORS = frozenset(('rayneo_field_readback_unconfirmed', 'rayneo_todo_editor_not_observed'))


@contextmanager
def todo_sync_guard(task_id):
    """Serialize one task before its canonical read, including across overlapping gateway processes."""
    directory = Path(os.environ.get('NX1_OPERATION_DB', str(DATA_ROOT / 'operations.sqlite'))).parent
    stripe = hashlib.sha256(task_id.encode('utf-8')).digest()[0]
    # A bounded set of separate SQLite lock files keeps the main receipts DB and other stripes available.
    # Closing the connection releases the OS lock even when a process exits without a receipt.
    with closing(sqlite3.connect(directory / f'todo-guard-{stripe:02x}.sqlite', timeout=0)) as guard:
        try:
            guard.execute('BEGIN IMMEDIATE')
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                yield False
                return
            raise
        yield True


@contextmanager
def database():
    path = os.environ.get('NX1_OPERATION_DB', str(DATA_ROOT / 'operations.sqlite'))
    with closing(sqlite3.connect(path, timeout=5.0)) as db, db:
        db.execute('''CREATE TABLE IF NOT EXISTS writes (
                    id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, receipt TEXT
                   )''')
        db.execute('''CREATE TABLE IF NOT EXISTS todo_links (
                    task_id TEXT PRIMARY KEY, native_id TEXT NOT NULL UNIQUE, reference TEXT NOT NULL UNIQUE,
                    version INTEGER NOT NULL, title TEXT NOT NULL, status TEXT NOT NULL
                   )''')
        yield db


def reserve(name, args, *, retry_prewrite_errors=(), lookup_only=False):
    from gateway import DeviceError

    fingerprint = hashlib.sha256(json.dumps([name, args], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    with database() as db:
        if not lookup_only:
            inserted = db.execute('INSERT OR IGNORE INTO writes VALUES (?, ?, NULL)', (args['request_id'], fingerprint))
            if inserted.rowcount:
                return None
        row = db.execute('SELECT fingerprint,receipt FROM writes WHERE id=?', (args['request_id'],)).fetchone()
        if not row:
            return None
        known, receipt = row
        if known != fingerprint:
            raise DeviceError('operation_id_conflict', 409)
        if not receipt:
            return None if lookup_only else {'state': 'unconfirmed', 'error': 'submission_in_progress_or_interrupted'}
        confirmed = json.loads(receipt)
        if name == 'workbench_task_sync_rayneo' and confirmed.get('error') in BOUND_RENAME_ERRORS:
            return confirmed  # A verified bound rename must use reserve_bound_rename_retry.
        if confirmed.get('retryable') or (confirmed.get('state') == 'unconfirmed'
                                           and confirmed.get('error') in retry_prewrite_errors):
            if not lookup_only:
                db.execute('UPDATE writes SET receipt=NULL WHERE id=?', (args['request_id'],))
            return None
        return confirmed


def reserve_bound_rename_retry(operation, *, reason='rayneo_field_readback_unconfirmed'):
    """Allow only one recovery write for this task revision, including after a restart."""
    if reason not in BOUND_RENAME_ERRORS:
        return False
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS todo_rename_retries (operation TEXT PRIMARY KEY)')
        row = db.execute('SELECT receipt FROM writes WHERE id=?', (operation,)).fetchone()
        if not row or not row[0]:
            return False
        receipt = json.loads(row[0])
        if (receipt.get('state'), receipt.get('error')) != ('unconfirmed', reason):
            return False
        inserted = db.execute('INSERT OR IGNORE INTO todo_rename_retries VALUES (?)', (operation,))
        if not inserted.rowcount:
            return False
        db.execute('UPDATE writes SET receipt=NULL WHERE id=?', (operation,))
        return True


def finish(operation, receipt):
    with database() as db:
        saved = db.execute('UPDATE writes SET receipt=? WHERE id=?', (json.dumps(receipt, ensure_ascii=False), operation))
        task_id, version = receipt.get('workbench_task_id'), receipt.get('workbench_version')
        if (saved.rowcount == 1 and receipt.get('state') == 'synced_to_official_app' and isinstance(task_id, str)
                and type(version) is int
                and (receipt.get('official_cache_readback') is True or receipt.get('official_app_readback') is True)
                and operation == 'rayneo-todo:' + hashlib.sha256(task_id.encode()).hexdigest() + ':plain:v' + str(version)
                and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_queue'").fetchone()):
            # A successful explicit retry also acknowledges a delayed delivery of this exact revision.
            db.execute("""DELETE FROM task_queue WHERE source='canonical' AND entity=?
                          AND json_extract(event,'$.version')=? AND json_extract(event,'$.deleted')=0
                          AND EXISTS(SELECT 1 FROM todo_links WHERE task_id=? AND version=?
                                     AND native_id=? AND reference=?)""",
                       (task_id, version, task_id, version, receipt.get('native_id'), receipt.get('reference')))


def previous_todo_sync(base_id):
    """Find a confirmed native row, including receipts saved before per-version IDs."""
    with database() as db:
        rows = db.execute('SELECT receipt FROM writes WHERE (id=? OR id GLOB ? OR id GLOB ?) AND receipt IS NOT NULL',
                          (base_id, base_id + ':v[0-9]*', base_id + ':plain:v[0-9]*'))
        for (raw,) in rows:
            receipt = json.loads(raw)
            if receipt.get('official_app_readback') is True or receipt.get('official_cache_readback') is True:
                return True
    return False


def todo_link(*, task_id=None, native_id=None):
    field, value = ('task_id', task_id) if task_id is not None else ('native_id', native_id)
    with database() as db:
        db.row_factory = sqlite3.Row
        row = db.execute('SELECT * FROM todo_links WHERE ' + field + '=?', (value,)).fetchone()
        return dict(row) if row else None


def bound_phone_profile():
    with database() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_feed'").fetchone():
            return None
        row = db.execute("SELECT cursor FROM task_feed WHERE name='phone'").fetchone()
        return json.loads(row[0])['profile_key'] if row else None


def todo_sync_status(task_id, version):
    """Read the saved receipt and queue for this task without waking the phone."""
    stable = hashlib.sha256(task_id.encode('utf-8')).hexdigest()
    with database() as db:
        linked = db.execute('SELECT native_id,reference FROM todo_links WHERE task_id=?', (task_id,)).fetchone()
        proof = db.execute('SELECT receipt FROM writes WHERE id=?', (f'rayneo-todo:{stable}:plain:v{version}',)).fetchone()
        status = {'state': 'no_confirmation_for_version', 'workbench_version': version,
                  'glasses_confirmation': 'unobserved'}
        if linked:
            status.update(native_id=linked[0], reference=linked[1])
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_queue'").fetchone():
            pending = db.execute("""SELECT source,error,due FROM task_queue
                WHERE (source='canonical' AND entity=?) OR (source='phone' AND entity=?)
                ORDER BY due ASC""", (task_id, linked[0] if linked else None)).fetchall()
            if pending:
                status.update(state='needs_review' if any(due < 0 for _, _, due in pending) else 'queued',
                              pending=[{'source': source, 'reason': error} for source, error, _ in pending])
                return status
        if proof and proof[0]:
            row = json.loads(proof[0])
            if (linked and row.get('state') == 'synced_to_official_app' and row.get('workbench_task_id') == task_id
                    and row.get('workbench_version') == version and row.get('native_id') == linked[0]
                    and row.get('reference') == linked[1] and row.get('native_status') in ('open', 'done')
                    and (row.get('official_app_readback') is True or row.get('official_cache_readback') is True)):
                status.update(state='official_app_confirmed_at_sync', native_status=row['native_status'])
                status.update({k: row[k] for k in ('readback_source', 'cache_observed_at_ms') if k in row})
            elif row.get('state') == 'unconfirmed':
                status.update(state='unconfirmed', reason=row.get('error'))
        elif proof:
            status['state'] = 'submission_in_progress_or_interrupted'
        return status


def remember_todo_link(task_id, native_id, reference, version, title, status):
    from gateway import DeviceError

    with database() as db:
        try:
            change = db.execute('''INSERT INTO todo_links VALUES (?,?,?,?,?,?)
                ON CONFLICT(task_id) DO UPDATE SET version=excluded.version, title=excluded.title, status=excluded.status
                WHERE todo_links.native_id=excluded.native_id AND todo_links.reference=excluded.reference
                  AND todo_links.version<=excluded.version''', (task_id, native_id, reference, version, title, status))
        except sqlite3.IntegrityError as exc:
            raise DeviceError('rayneo_todo_binding_conflict', 409) from exc
        if not change.rowcount:
            existing = db.execute('SELECT native_id,reference FROM todo_links WHERE task_id=?', (task_id,)).fetchone()
            if existing != (native_id, reference):
                raise DeviceError('rayneo_todo_binding_conflict', 409)


def bind_todo_request(request_id, task_id, operation):
    """Pin a caller's retry to the exact canonical revision first requested."""
    from gateway import DeviceError

    with database() as db:
        db.execute('''CREATE TABLE IF NOT EXISTS todo_requests (
                   id TEXT PRIMARY KEY, task_id TEXT NOT NULL, operation TEXT NOT NULL)''')
        db.execute('INSERT OR IGNORE INTO todo_requests VALUES (?, ?, ?)', (request_id, task_id, operation))
        bound_task, bound_operation = db.execute(
            'SELECT task_id,operation FROM todo_requests WHERE id=?', (request_id,)).fetchone()
        if bound_task != task_id:
            raise DeviceError('operation_id_conflict', 409)
        if bound_operation != operation:
            old = db.execute('SELECT receipt FROM writes WHERE id=?', (bound_operation,)).fetchone()
            if old and old[0]:
                return json.loads(old[0])
            raise DeviceError('workbench_task_changed_use_new_request_id', 409)
    return None
