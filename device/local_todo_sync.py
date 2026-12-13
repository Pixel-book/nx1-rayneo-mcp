# SPDX-License-Identifier: Apache-2.0
"""Phone-local real-time bidirectional todo hub between RayNeo cache and a local Yorozuya peer.

Changes observed from the official RayNeo Hive cache via inotify are durably queued for
immediate loopback pull by the on-device Yorozuya client before cloud sync. Edits pushed
from the local Yorozuya peer are deduplicated, queued durably, and written back to the
official RayNeo app via the existing recording-safe plain-todo writer.

No task text, credentials or personal paths are logged. Import has no side effects.
"""

from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading
import time

try:
    from device_config import STATE_DIR
except ImportError:
    STATE_DIR = Path(os.environ.get('NX1_STATE_DIR', '/data/adb/nx1-arc'))
from official_android import OfficialAppError
from rayneo_todo_cache import TodoCacheUnavailable, cache_location, read_native_todos
from rayneo_todo_feed import CacheWatch, delta as feed_delta


MAX_TITLE_CHARS = 6000
MAX_YOROZ_TITLE_CHARS = 240
MAX_PUSH_BODY_BYTES = 120_000
MAX_PULL_WAIT_SECONDS = 60
MAX_PULL_LIMIT = 100
MAX_RECEIPTS = 2000
WAKE_DEBOUNCE_SECONDS = 1.0

TASK_ID_RE = re.compile(r'^[A-Za-z0-9_.:-]{1,128}$')
OP_ID_RE = re.compile(r'^[A-Za-z0-9_.:-]{4,128}$')
NATIVE_ID_RE = re.compile(r'^[1-9][0-9]{0,19}$')
REF_RE = re.compile(r'^\[NX1-[a-f0-9]{10}\]$')

REQUEST_PREFIX = re.compile(
    r'^(?:(?:hey\s*(?:rayneo|reno))\b|请帮我|请(?=提醒我|给我)|麻烦(?:你)?帮我|麻烦你|请你|'
    r'(?:帮我|给我|替我|提醒我)(?![妈爸父母家哥姐弟妹们])(?:一下)?|记得提醒我)(?:\s*[，,：:]\s*|\s*)',
    re.IGNORECASE,
)
TIME_ONLY = re.compile(
    r'(?:在|到)?(?:本周|下周|这周|周|星期|礼拜|今天|明天|后天|今晚|明早|'
    r'上午|下午|晚上|中午|早上|\d{1,4}月|\d{1,2}点)'
    r'[周星期礼拜一二三四五六七八九十两零〇天日早中晚午上下点时分半前后月号\d:：\s]*'
)

HOLD_ERRORS = frozenset((
    'rayneo_todo_concurrent_change',
    'rayneo_todo_binding_conflict',
    'rayneo_todo_profile_changed',
    'rayneo_todo_bound_id_missing',
    'rayneo_todo_duplicate_title',
    'rayneo_todo_ambiguous_list_title',
    'rayneo_deletion_requires_review',
    'rayneo_todo_creation_unconfirmed',
    'rayneo_todo_list_title_unconfirmed',
    'rayneo_todo_bind_only_mismatch',
))

RETRYABLE_ERRORS = frozenset((
    'rayneo_recording_in_use',
    'rayneo_live_captions_in_use',
    'rayneo_capture_session_in_use',
    'rayneo_recording_state_unavailable',
    'rayneo_ui_not_ready',
    'rayneo_ui_busy',
    'rayneo_in_use_on_main_screen',
    'rayneo_official_app_launch_failed',
    'rayneo_todo_card_not_found',
    'rayneo_create_todo_unavailable',
    'rayneo_managed_todo_not_visible',
    'rayneo_todo_editor_in_use',
    'rayneo_todo_editor_not_observed',
    'rayneo_todo_cache_expired',
    'rayneo_todo_cache_unavailable',
    'rayneo_todo_cache_incomplete',
    'rayneo_todo_cache_ui_disagree',
    'rayneo_todo_write_unconfirmed',
    'rayneo_todo_state_unconfirmed',
    'rayneo_field_readback_unconfirmed',
    'rayneo_field_change_not_confirmed',
    'rayneo_set_text_rejected',
    'rayneo_field_precondition_failed',
    'rayneo_field_tree_incomplete',
    'rayneo_field_not_unique',
    'rayneo_virtual_display_unavailable',
    'rayneo_main_activity_changed',
))

UNOBSERVED = object()


class LocalTodoError(Exception):
    def __init__(self, code, status=400):
        super().__init__(code)
        self.code = code
        self.status = status


def _digest(*parts):
    raw = json.dumps(parts, separators=(',', ':'), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def reference_for(task_id):
    return '[NX1-' + hashlib.sha256(task_id.encode('utf-8')).hexdigest()[:10] + ']'


def task_display_title(title):
    first = re.split(r'[\r\n]+|(?<=[。！？!?；;])\s*|(?<=\.)\s+', title.strip(), maxsplit=1)[0]
    line = ' '.join(first.split())
    return line if len(line) <= 32 else line[:31] + '…'


def voice_list_title(raw):
    text = raw.strip()
    times = []
    for part in re.split(r'[，,。；;！？!?\n]|[：:](?!\d)', text):
        clean = part.strip()
        leading_time = TIME_ONLY.match(clean)
        if leading_time and REQUEST_PREFIX.match(clean[leading_time.end():]):
            times.append(leading_time[0])
            clean = clean[leading_time.end():].lstrip()
        while clean and (shorter := REQUEST_PREFIX.sub('', clean, count=1)) != clean:
            clean = shorter.strip()
        if not clean or clean in {'一下', '学习类', '项目类', '生活类'}:
            continue
        if TIME_ONLY.fullmatch(clean):
            times.append(clean)
            continue
        if clean.startswith(('如果', '要是', '假如', '等到')) and clean != text:
            times.append(clean + '，')
            continue
        if clean in {'学习', '项目', '生活', '工程项目'} and re.match(re.escape(clean) + '[：:]', text):
            continue
        return task_display_title(''.join(times) + clean)
    return task_display_title(text)


def proposed_domain(title):
    category = re.search(
        r'(?:^|[，,。；;：:\n])\s*(?:请)?(?:帮我)?(?:新增|新建|添加|记一条|加一条)?\s*'
        r'(学习|项目|生活)\s*(?:待办|任务|[：:])'
        r'|(?:归入|放入|归到|放到|记到|加入|放进|添加到|加到)\s*(学习|项目|生活)\s*(?:待办|任务|分类|清单)'
        r'|(?:^|[，,。；;：:\n])\s*(?:分类|类别)\s*[为是：:]\s*(学习|项目|生活)(?=$|[，,。；;：:\s])',
        title,
    )
    if category:
        name = next(item for item in category.groups() if item)
        return {'学习': 'study', '项目': 'project', '生活': 'life'}[name]
    if re.search('复习|作业|背诵|笔记|备考|上课|整理错题|学习', title):
        return 'study'
    if re.search('部署|提交代码|项目|修复程序|代码评审', title):
        return 'project'
    return 'life'


def _native_due(row):
    if row.get('native_due_state') == 'unset' and 'native_due_ms' not in row:
        return None
    value = row.get('native_due_ms')
    if row.get('native_due_state') == 'set' and type(value) is int and 0 <= value <= 253402300799999:
        return value
    return UNOBSERVED


def _project_rayneo_row(row):
    raw_title = row['title'].strip()
    if row.get('source_type') == 'voiceAssistant':
        display = voice_list_title(raw_title)
    else:
        display = task_display_title(raw_title)
    title = raw_title if len(raw_title) <= MAX_YOROZ_TITLE_CHARS else display
    body = raw_title if raw_title != display else ''
    return title, display, body


def _safe_error_code(exc):
    code = getattr(exc, 'code', str(exc))
    if isinstance(code, str) and re.fullmatch(r'[a-z][a-z0-9_]{1,80}', code):
        return code
    return 'local_todo_sync_failed'


def _ensure_private_dir(path):
    if path.is_symlink():
        raise LocalTodoError('local_todo_storage_unsafe', 503)
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise LocalTodoError('local_todo_storage_unsafe', 503)
    if os.name == 'posix':
        os.chmod(path, 0o700)


def _ensure_private_file(path):
    if path.is_symlink():
        raise LocalTodoError('local_todo_storage_unsafe', 503)
    if os.name == 'posix' and path.exists():
        os.chmod(path, 0o600)


def _default_outbound_state(profile_key):
    from plain_todo import outbound_todo_state
    return outbound_todo_state(profile_key)


def _default_binding_db_path():
    from plain_todo import DB_PATH
    return DB_PATH


def _default_sync_todo(payload):
    from official_android import sync_official_todo
    main_mod = sys.modules.get('__main__')
    guard = getattr(main_mod, 'require_recording_idle', None)
    if guard is None:
        from records import require_recording_idle as guard
    return sync_official_todo(payload, before_ui=guard)


def _default_binding_lookup(reference):
    db_path = _default_binding_db_path()
    if not db_path.is_file():
        return None
    try:
        with closing(sqlite3.connect(db_path, timeout=2.0)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                'SELECT profile, native_id, last_title, last_status FROM native_binding WHERE reference=?',
                (reference,),
            ).fetchone()
            return dict(row) if row and row['native_id'] is not None else None
    except sqlite3.DatabaseError:
        return None


def _default_wake_peer():
    """Send an empty explicit wakeup broadcast to the local Yorozuya app when opted in."""
    if os.environ.get('NX1_LOCAL_TODO_WAKE_APP', '').strip().lower() not in ('1', 'true', 'yes'):
        return False
    component = os.environ.get(
        'NX1_LOCAL_TODO_WAKE_COMPONENT',
        'dev.yorozuya.yorozuya/.LocalTodoBridgeReceiver',
    ).strip()
    action = os.environ.get(
        'NX1_LOCAL_TODO_WAKE_ACTION',
        'dev.yorozuya.yorozuya.LOCAL_TODO_WAKE',
    ).strip()
    if not re.fullmatch(r'[A-Za-z0-9_.]+/[A-Za-z0-9_.$]+', component):
        return False
    if not re.fullmatch(r'[A-Za-z0-9_.]{6,120}', action):
        return False
    try:
        run = subprocess.run(
            ['/system/bin/am', 'broadcast', '--user', '0', '-a', action, '-n', component],
            capture_output=True,
            timeout=4,
            check=False,
        )
        return run.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


class LocalTodoHub:
    """Durable, echo-safe phone-local hub connecting RayNeo Hive cache and Yorozuya app."""

    def __init__(
        self,
        root,
        *,
        read_todos=None,
        outbound_state=None,
        sync_todo=None,
        cache_path=None,
        binding_path=None,
        binding_lookup=None,
        wake_peer=None,
        clock=None,
        mono=None,
    ):
        self.root = Path(root)
        self.db_path = self.root / 'local-todo.sqlite'
        self._read_todos = read_todos or read_native_todos
        self._outbound_state = outbound_state or _default_outbound_state
        self._sync_todo = sync_todo or _default_sync_todo
        self._cache_path = cache_path or cache_location
        self._binding_path = binding_path or _default_binding_db_path
        self._binding_lookup = binding_lookup or _default_binding_lookup
        self._wake_peer = wake_peer or _default_wake_peer
        self.clock = clock or (lambda: time.time_ns() // 1_000_000)
        self.mono = mono or time.monotonic

        self._lock = threading.RLock()
        self._pull_cond = threading.Condition(self._lock)
        self._write_cond = threading.Condition(self._lock)
        self._stop = threading.Event()
        self._watch_thread = None
        self._write_thread = None
        self._last_wake_mono = -1e9
        self._initialized = False

    def paused(self):
        marker = self.root / 'paused'
        if marker.is_symlink():
            raise LocalTodoError('local_todo_storage_unsafe', 503)
        return marker.exists()

    @contextmanager
    def _db(self):
        _ensure_private_dir(self.root)
        _ensure_private_file(self.db_path)
        conn = sqlite3.connect(self.db_path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('PRAGMA synchronous=FULL')
            conn.execute('PRAGMA foreign_keys=ON')
            if not self._initialized:
                self._init_schema(conn)
                self._initialized = True
            _ensure_private_file(self.db_path)
            yield conn
        finally:
            conn.close()

    def _init_schema(self, conn):
        conn.execute('BEGIN IMMEDIATE')
        try:
            conn.execute('CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            conn.execute('''CREATE TABLE IF NOT EXISTS local_links (
                task_id TEXT PRIMARY KEY,
                profile_key TEXT NOT NULL,
                native_id TEXT NOT NULL,
                reference TEXT NOT NULL UNIQUE,
                source_type TEXT NOT NULL,
                rayneo_title TEXT NOT NULL,
                display_title TEXT NOT NULL,
                status TEXT NOT NULL,
                due_ms INTEGER,
                yorozuya_version INTEGER NOT NULL DEFAULT 0,
                cloud_synced INTEGER NOT NULL DEFAULT 0,
                cloud_version INTEGER NOT NULL DEFAULT 0,
                conflict_error TEXT,
                updated_ms INTEGER NOT NULL,
                UNIQUE(profile_key, native_id)
            )''')
            conn.execute('''CREATE TABLE IF NOT EXISTS peer_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL UNIQUE,
                operation_id TEXT NOT NULL,
                profile_key TEXT NOT NULL,
                task_id TEXT NOT NULL,
                native_id TEXT NOT NULL,
                reference TEXT NOT NULL,
                kind TEXT NOT NULL,
                title TEXT NOT NULL,
                display_title TEXT NOT NULL,
                body TEXT NOT NULL,
                domain TEXT NOT NULL,
                status TEXT NOT NULL,
                due_ms INTEGER,
                source_type TEXT NOT NULL,
                observed_at_ms INTEGER NOT NULL,
                acked INTEGER NOT NULL DEFAULT 0
            )''')
            conn.execute('''CREATE TABLE IF NOT EXISTS outbound_queue (
                task_id TEXT PRIMARY KEY,
                operation_id TEXT NOT NULL,
                yorozuya_version INTEGER NOT NULL,
                title TEXT NOT NULL,
                display_title TEXT NOT NULL,
                status TEXT NOT NULL,
                due_ms INTEGER,
                deleted INTEGER NOT NULL DEFAULT 0,
                origin TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                due_at REAL NOT NULL DEFAULT 0,
                state TEXT NOT NULL DEFAULT 'queued',
                error TEXT,
                updated_ms INTEGER NOT NULL
            )''')
            conn.execute('''CREATE TABLE IF NOT EXISTS push_receipts (
                operation_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                receipt TEXT NOT NULL,
                updated_ms INTEGER NOT NULL
            )''')
            conn.execute('COMMIT')
        except Exception:
            conn.execute('ROLLBACK')
            raise

    def _get_meta(self, conn, key, default=None):
        row = conn.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        return json.loads(row['value']) if row else default

    def _set_meta(self, conn, key, value):
        conn.execute(
            'INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)',
            (key, json.dumps(value, ensure_ascii=False, separators=(',', ':'))),
        )

    def _trigger_peer_wake(self):
        now_m = self.mono()
        if now_m - self._last_wake_mono < WAKE_DEBOUNCE_SECONDS:
            return
        self._last_wake_mono = now_m
        try:
            self._wake_peer()
        except Exception:
            pass

    def observe_rayneo(self):
        """Read current RayNeo Hive snapshot and enqueue any non-echo local changes for the peer."""
        with self._lock:
            if self.paused():
                return {'state': 'paused', 'enqueued': 0}
            now_ms = self.clock()
            try:
                snap = self._read_todos()
                bindings = self._outbound_state(snap['profile_key'])
                with self._db() as conn:
                    prev_cursor = self._get_meta(conn, 'phone_cursor')
                    pinned_profile = self._get_meta(conn, 'profile_key')
                    if pinned_profile and snap['profile_key'] != pinned_profile:
                        self._set_meta(conn, 'last_error', 'rayneo_todo_profile_changed')
                        raise LocalTodoError('rayneo_todo_profile_changed', 409)
                    result = feed_delta(snap, prev_cursor, now_ms, bindings)
                    state = result['state']
                    if state == 'pending_write':
                        return {'state': 'pending_write', 'enqueued': 0}
                    cursor = result['cursor']
                    profile = cursor['profile_key']
                    enqueued = 0
                    conn.execute('BEGIN IMMEDIATE')
                    try:
                        self._set_meta(conn, 'profile_key', profile)
                        self._set_meta(conn, 'phone_cursor', cursor)
                        self._set_meta(conn, 'last_rayneo_observe_ms', now_ms)
                        self._set_meta(conn, 'last_error', None)
                        for change in result['changes']:
                            if self._ingest_rayneo_change(conn, profile, change, snap['observed_at_ms']):
                                enqueued += 1
                        if enqueued:
                            self._set_meta(conn, 'last_rayneo_event_ms', now_ms)
                        conn.execute('COMMIT')
                    except Exception:
                        conn.execute('ROLLBACK')
                        raise
            except LocalTodoError:
                raise
            except (TodoCacheUnavailable, OfficialAppError, OSError, ValueError) as exc:
                code = _safe_error_code(exc)
                with self._db() as conn:
                    conn.execute('BEGIN IMMEDIATE')
                    self._set_meta(conn, 'last_error', code)
                    conn.execute('COMMIT')
                raise LocalTodoError(code, 503) from exc

            if enqueued:
                self._pull_cond.notify_all()
                self._trigger_peer_wake()
            return {'state': state, 'enqueued': enqueued, 'profile_key': profile}

    def _ingest_rayneo_change(self, conn, profile, change, observed_at_ms):
        native_id = change['native_id']
        raw_title = change['title'].strip()
        status = change['native_status']
        source_type = change['source_type']
        due = _native_due(change)
        kind = change['kind']
        if not raw_title or status not in ('open', 'done'):
            return False

        link = conn.execute(
            'SELECT * FROM local_links WHERE profile_key=? AND native_id=?',
            (profile, native_id),
        ).fetchone()
        if link is None and change.get('reference'):
            link = conn.execute(
                'SELECT * FROM local_links WHERE reference=?',
                (change['reference'],),
            ).fetchone()
            if link is None:
                # Guard the microsecond window between plain_todo.bind and local_links commit.
                for pending in conn.execute("SELECT * FROM outbound_queue WHERE state IN ('queued','retrying')"):
                    if reference_for(pending['task_id']) == change['reference']:
                        if raw_title in (pending['title'], pending['display_title']) and status == pending['status']:
                            return False
                        break

        if link is not None:
            task_id = link['task_id']
            reference = link['reference']
            due_same = (due is UNOBSERVED) or (due == link['due_ms'])
            title_same = raw_title in (link['rayneo_title'], link['display_title'])
            status_same = status == link['status']
            if title_same and status_same and due_same:
                # Echo of a write we already pushed or acknowledged.
                return False

            # Check whether an independent outbound write from Yorozuya is currently pending.
            pending = conn.execute(
                "SELECT * FROM outbound_queue WHERE task_id=? AND state IN ('queued','retrying')",
                (task_id,),
            ).fetchone()
            if pending is not None:
                if raw_title in (pending['title'], pending['display_title']) and status == pending['status']:
                    # Outbound write already landed in RayNeo before receipt returned.
                    return False
                conn.execute(
                    "UPDATE outbound_queue SET state='needs_review', error='rayneo_todo_concurrent_change', updated_ms=? WHERE task_id=?",
                    (observed_at_ms, task_id),
                )
                conn.execute(
                    "UPDATE local_links SET conflict_error='rayneo_todo_concurrent_change', updated_ms=? WHERE task_id=?",
                    (observed_at_ms, task_id),
                )
                return False
        else:
            if kind != 'created' and not change.get('reference'):
                # Unbound historical update: only import if explicitly newly created or already bound.
                return False
            task_id = 'rayneo-task-' + native_id
            reference = reference_for(task_id)

        title, display, body = _project_rayneo_row(change)
        domain = proposed_domain(raw_title)
        stored_due = (link['due_ms'] if link is not None else None) if due is UNOBSERVED else due
        event_id = _digest('rayneo-local-event-v1', profile, native_id, kind, raw_title, status, stored_due, observed_at_ms)
        operation_id = 'rayneo-local-' + native_id + '-' + event_id[:16]

        if link is None:
            conn.execute(
                '''INSERT INTO local_links(
                    task_id, profile_key, native_id, reference, source_type,
                    rayneo_title, display_title, status, due_ms,
                    yorozuya_version, cloud_synced, cloud_version, conflict_error, updated_ms
                ) VALUES (?,?,?,?,?,?,?,?,?,0,0,0,NULL,?)''',
                (task_id, profile, native_id, reference, source_type, raw_title, display, status, stored_due, observed_at_ms),
            )
        else:
            conn.execute(
                '''UPDATE local_links SET
                    rayneo_title=?, display_title=?, status=?, due_ms=?,
                    cloud_synced=0, conflict_error=NULL, updated_ms=?
                   WHERE task_id=?''',
                (raw_title, display, status, stored_due, observed_at_ms, task_id),
            )

        inserted = conn.execute(
            '''INSERT OR IGNORE INTO peer_events(
                event_id, operation_id, profile_key, task_id, native_id, reference,
                kind, title, display_title, body, domain, status, due_ms,
                source_type, observed_at_ms, acked
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)''',
            (
                event_id, operation_id, profile, task_id, native_id, reference,
                kind, title, display, body, domain, status, stored_due,
                source_type, observed_at_ms,
            ),
        )
        return inserted.rowcount == 1

    def pull(self, body):
        """Long-poll incremental RayNeo-originated todo events for the local Yorozuya peer."""
        if not isinstance(body, dict) or body.keys() - {'cursor', 'wait_seconds', 'limit'}:
            raise LocalTodoError('local_todo_invalid_pull', 400)
        cursor = body.get('cursor', 0)
        wait_seconds = body.get('wait_seconds', 0)
        limit = body.get('limit', 50)
        if (type(cursor) is not int or cursor < 0
                or type(wait_seconds) is not int or not 0 <= wait_seconds <= MAX_PULL_WAIT_SECONDS
                or type(limit) is not int or not 1 <= limit <= MAX_PULL_LIMIT):
            raise LocalTodoError('local_todo_invalid_pull', 400)

        if self.paused():
            return {
                'state': 'paused',
                'profile_key': self._read_meta('profile_key'),
                'cursor': cursor,
                'has_more': False,
                'events': [],
                'observed_at_ms': self.clock(),
            }

        try:
            self.observe_rayneo()
        except LocalTodoError as exc:
            if exc.status == 409:
                raise
            # Still allow reading already-queued local events if the official cache is momentarily busy.

        deadline = self.mono() + wait_seconds
        with self._pull_cond:
            while True:
                page = self._read_peer_events(cursor, limit)
                if page['events'] or self.paused() or self._stop.is_set():
                    break
                remaining = deadline - self.mono()
                if remaining <= 0:
                    break
                self._pull_cond.wait(timeout=min(remaining, 1.0))
                if not self.paused() and self._watch_thread is None:
                    # When running without a background watcher thread, poll on wakeup cadence.
                    try:
                        self.observe_rayneo()
                    except LocalTodoError:
                        pass

        with self._db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            self._set_meta(conn, 'last_peer_pull_ms', self.clock())
            conn.execute('COMMIT')
        return page

    def _read_peer_events(self, cursor, limit):
        with self._db() as conn:
            profile = self._get_meta(conn, 'profile_key')
            rows = conn.execute(
                '''SELECT seq, event_id, operation_id, profile_key, task_id, native_id, reference,
                          kind, title, display_title, body, domain, status, due_ms, source_type, observed_at_ms
                   FROM peer_events WHERE seq > ? ORDER BY seq ASC LIMIT ?''',
                (cursor, limit + 1),
            ).fetchall()
        has_more = len(rows) > limit
        items = [dict(r) for r in rows[:limit]]
        next_cursor = items[-1]['seq'] if items else cursor
        return {
            'state': 'changed' if items else 'unchanged',
            'profile_key': profile,
            'cursor': next_cursor,
            'has_more': has_more,
            'events': items,
            'observed_at_ms': self.clock(),
        }

    def push(self, body):
        """Accept a task mutation from the local Yorozuya peer and queue/apply it to RayNeo."""
        if not isinstance(body, dict):
            raise LocalTodoError('local_todo_invalid_push', 400)
        allowed = {
            'task_id', 'version', 'title', 'display_title', 'status',
            'due_ms', 'deleted', 'operation_id', 'origin',
        }
        if body.keys() - allowed or not {'task_id', 'version', 'operation_id'}.issubset(body.keys()):
            raise LocalTodoError('local_todo_invalid_push', 400)

        task_id = body['task_id']
        version = body['version']
        operation_id = body['operation_id']
        deleted = bool(body.get('deleted', False))
        origin = body.get('origin', 'local_app')
        status = body.get('status', 'open')
        due_ms = body.get('due_ms')
        if (not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id)
                or type(version) is not int or version < 1
                or not isinstance(operation_id, str) or not OP_ID_RE.fullmatch(operation_id)
                or origin not in ('local_app', 'cloud_pull')
                or status not in ('open', 'done', 'archived', 'trashed')
                or type(body.get('deleted', False)) is not bool
                or (due_ms is not None and (type(due_ms) is not int or not 0 <= due_ms <= 253402300799999))):
            raise LocalTodoError('local_todo_invalid_push', 400)

        raw_title = body.get('title')
        if not deleted and status in ('open', 'done'):
            if not isinstance(raw_title, str) or not raw_title.strip() or len(raw_title) > MAX_TITLE_CHARS:
                raise LocalTodoError('local_todo_invalid_push', 400)
            raw_title = raw_title.strip()
        else:
            raw_title = (raw_title.strip() if isinstance(raw_title, str) else '')[:MAX_TITLE_CHARS]

        display = body.get('display_title')
        if display is not None:
            if not isinstance(display, str) or not display.strip() or len(display) > MAX_TITLE_CHARS:
                raise LocalTodoError('local_todo_invalid_push', 400)
            display = task_display_title(display)
        elif raw_title:
            display = task_display_title(raw_title)
        else:
            display = ''

        fingerprint = _digest(task_id, version, raw_title, display, status, due_ms, deleted, origin)
        now_ms = self.clock()
        reference = reference_for(task_id)

        with self._lock:
            with self._db() as conn:
                conn.execute('BEGIN IMMEDIATE')
                try:
                    existing = conn.execute(
                        'SELECT fingerprint, receipt FROM push_receipts WHERE operation_id=?',
                        (operation_id,),
                    ).fetchone()
                    if existing is not None:
                        if existing['fingerprint'] != fingerprint:
                            conn.execute('ROLLBACK')
                            raise LocalTodoError('operation_id_conflict', 409)
                        conn.execute('COMMIT')
                        return json.loads(existing['receipt'])

                    link = conn.execute('SELECT * FROM local_links WHERE task_id=?', (task_id,)).fetchone()
                    if link is None:
                        link = self._adopt_existing_binding(conn, task_id, reference, now_ms)
                    self._set_meta(conn, 'last_peer_push_ms', now_ms)

                    if deleted or status in ('archived', 'trashed'):
                        if link is None:
                            receipt = {
                                'state': 'ignored_unbound_inactive',
                                'task_id': task_id,
                                'version': version,
                                'reference': reference,
                            }
                        else:
                            conn.execute(
                                '''INSERT INTO outbound_queue(
                                    task_id, operation_id, yorozuya_version, title, display_title,
                                    status, due_ms, deleted, origin, attempts, due_at, state, error, updated_ms
                                ) VALUES (?,?,?,?,?,?,?,1,?,0,-1,'needs_review','rayneo_deletion_requires_review',?)
                                ON CONFLICT(task_id) DO UPDATE SET
                                    operation_id=excluded.operation_id,
                                    yorozuya_version=excluded.yorozuya_version,
                                    deleted=1, origin=excluded.origin,
                                    due_at=-1, state='needs_review',
                                    error='rayneo_deletion_requires_review',
                                    updated_ms=excluded.updated_ms''',
                                (task_id, operation_id, version, raw_title, display, status, due_ms, origin, now_ms),
                            )
                            conn.execute(
                                "UPDATE local_links SET conflict_error='rayneo_deletion_requires_review', updated_ms=? WHERE task_id=?",
                                (now_ms, task_id),
                            )
                            receipt = {
                                'state': 'needs_review',
                                'error': 'rayneo_deletion_requires_review',
                                'task_id': task_id,
                                'native_id': link['native_id'],
                                'reference': link['reference'],
                                'version': version,
                            }
                        self._save_receipt(conn, operation_id, task_id, fingerprint, receipt, now_ms)
                        conn.execute('COMMIT')
                        return receipt

                    if link is None and status == 'done':
                        receipt = {
                            'state': 'ignored_unbound_completed',
                            'task_id': task_id,
                            'version': version,
                            'reference': reference,
                        }
                        self._save_receipt(conn, operation_id, task_id, fingerprint, receipt, now_ms)
                        conn.execute('COMMIT')
                        return receipt

                    if link is not None:
                        title_matches = display == link['display_title'] or raw_title == link['rayneo_title']
                        status_matches = status == link['status']
                        if title_matches and status_matches and not link['conflict_error']:
                            next_ver = max(link['yorozuya_version'], version)
                            cloud_synced = 1 if (origin == 'cloud_pull' or link['cloud_synced']) else 0
                            cloud_ver = max(link['cloud_version'], version) if origin == 'cloud_pull' else link['cloud_version']
                            conn.execute(
                                '''UPDATE local_links SET
                                    yorozuya_version=?, cloud_synced=?, cloud_version=?, due_ms=?, updated_ms=?
                                   WHERE task_id=?''',
                                (next_ver, cloud_synced, cloud_ver, due_ms if due_ms is not None else link['due_ms'], now_ms, task_id),
                            )
                            if origin == 'cloud_pull':
                                self._set_meta(conn, 'last_cloud_sync_ms', now_ms)
                            receipt = {
                                'state': 'noop_already_synced',
                                'task_id': task_id,
                                'native_id': link['native_id'],
                                'reference': link['reference'],
                                'version': next_ver,
                            }
                            self._save_receipt(conn, operation_id, task_id, fingerprint, receipt, now_ms)
                            conn.execute('COMMIT')
                            return receipt

                    conn.execute(
                        '''INSERT INTO outbound_queue(
                            task_id, operation_id, yorozuya_version, title, display_title,
                            status, due_ms, deleted, origin, attempts, due_at, state, error, updated_ms
                        ) VALUES (?,?,?,?,?,?,?,0,?,0,0,'queued',NULL,?)
                        ON CONFLICT(task_id) DO UPDATE SET
                            operation_id=excluded.operation_id,
                            yorozuya_version=excluded.yorozuya_version,
                            title=excluded.title,
                            display_title=excluded.display_title,
                            status=excluded.status,
                            due_ms=excluded.due_ms,
                            deleted=0,
                            origin=excluded.origin,
                            attempts=0,
                            due_at=0,
                            state='queued',
                            error=NULL,
                            updated_ms=excluded.updated_ms''',
                        (task_id, operation_id, version, raw_title, display, status, due_ms, origin, now_ms),
                    )
                    receipt = {
                        'state': 'queued',
                        'task_id': task_id,
                        'reference': link['reference'] if link else reference,
                        'version': version,
                    }
                    if link is not None:
                        receipt['native_id'] = link['native_id']
                    self._save_receipt(conn, operation_id, task_id, fingerprint, receipt, now_ms)
                    conn.execute('COMMIT')
                except Exception:
                    if conn.in_transaction:
                        conn.execute('ROLLBACK')
                    raise
            self._write_cond.notify_all()
        return receipt

    def _adopt_existing_binding(self, conn, task_id, reference, now_ms, *, snap=None, rows_by_id=None):
        """Inherit an existing confirmed plain_todo binding into local_links without recreating it."""
        profile = self._get_meta(conn, 'profile_key')
        saved = self._binding_lookup(reference)
        native_id = None
        source_type = 'manual'
        rayneo_title = None
        status = None
        due_ms = None

        if saved is not None:
            if profile and saved.get('profile') != profile:
                return None
            profile = profile or saved.get('profile')
            native_id = saved.get('native_id')
            rayneo_title = saved.get('last_title')
            status = saved.get('last_status')

        if rows_by_id is None and (native_id is not None or task_id.startswith('rayneo-task-')):
            try:
                snap = snap or self._read_todos()
                if not profile or snap['profile_key'] == profile:
                    profile = profile or snap['profile_key']
                    rows_by_id = {r['native_id']: r for r in snap['rows']}
            except Exception:
                rows_by_id = {}

        if native_id is None and task_id.startswith('rayneo-task-') and rows_by_id:
            candidate = task_id[len('rayneo-task-'):]
            if NATIVE_ID_RE.fullmatch(candidate) and candidate in rows_by_id:
                native_id = candidate

        if native_id is None or not profile:
            return None
        row = rows_by_id.get(native_id) if rows_by_id else None
        if row is not None:
            rayneo_title = row['title'].strip()
            status = row['native_status']
            source_type = row.get('source_type', 'manual')
            due = _native_due(row)
            due_ms = None if due is UNOBSERVED else due
        if not rayneo_title or status not in ('open', 'done'):
            return None

        _, display, _ = _project_rayneo_row({'title': rayneo_title, 'source_type': source_type})
        conn.execute(
            '''INSERT OR IGNORE INTO local_links(
                task_id, profile_key, native_id, reference, source_type,
                rayneo_title, display_title, status, due_ms,
                yorozuya_version, cloud_synced, cloud_version, conflict_error, updated_ms
            ) VALUES (?,?,?,?,?,?,?,?,?,0,0,0,NULL,?)''',
            (task_id, profile, native_id, reference, source_type, rayneo_title, display, status, due_ms, now_ms),
        )
        return conn.execute('SELECT * FROM local_links WHERE task_id=?', (task_id,)).fetchone()

    def reconcile(self, body):
        """Reconcile active Yorozuya tasks against RayNeo cache and existing plain_todo bindings."""
        if not isinstance(body, dict) or body.keys() - {'tasks'}:
            raise LocalTodoError('local_todo_invalid_reconcile', 400)
        tasks = body.get('tasks')
        if not isinstance(tasks, list) or len(tasks) > 250:
            raise LocalTodoError('local_todo_invalid_reconcile', 400)

        if self.paused():
            return {
                'state': 'paused',
                'profile_key': self._read_meta('profile_key'),
                'adopted_links': 0,
                'queued_outbound': 0,
                'results': [],
            }

        try:
            self.observe_rayneo()
            snap = self._read_todos()
        except LocalTodoError:
            raise
        except (TodoCacheUnavailable, OfficialAppError, OSError, ValueError) as exc:
            raise LocalTodoError(_safe_error_code(exc), 503) from exc

        profile = snap['profile_key']
        rows_by_id = {r['native_id']: r for r in snap['rows']}
        now_ms = self.clock()
        adopted = 0
        queued = 0
        results = []

        with self._lock:
            with self._db() as conn:
                conn.execute('BEGIN IMMEDIATE')
                try:
                    pinned = self._get_meta(conn, 'profile_key')
                    if pinned and pinned != profile:
                        conn.execute('ROLLBACK')
                        raise LocalTodoError('rayneo_todo_profile_changed', 409)
                    self._set_meta(conn, 'profile_key', profile)
                    self._set_meta(conn, 'last_peer_push_ms', now_ms)

                    for entry in tasks:
                        if not isinstance(entry, dict):
                            raise LocalTodoError('local_todo_invalid_reconcile', 400)
                        task_id = entry.get('task_id')
                        version = entry.get('version', 1)
                        status = entry.get('status', 'open')
                        raw_title = (entry.get('title') or '').strip() if isinstance(entry.get('title'), str) else ''
                        due_ms = entry.get('due_ms')
                        if (not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id)
                                or type(version) is not int or version < 1
                                or status not in ('open', 'done', 'archived', 'trashed')
                                or (due_ms is not None and (type(due_ms) is not int or not 0 <= due_ms <= 253402300799999))):
                            raise LocalTodoError('local_todo_invalid_reconcile', 400)
                        display = entry.get('display_title')
                        display = task_display_title(display) if isinstance(display, str) and display.strip() else (
                            task_display_title(raw_title) if raw_title else ''
                        )
                        reference = reference_for(task_id)
                        link = conn.execute('SELECT * FROM local_links WHERE task_id=?', (task_id,)).fetchone()
                        if link is None:
                            link = self._adopt_existing_binding(
                                conn, task_id, reference, now_ms, snap=snap, rows_by_id=rows_by_id
                            )
                            if link is not None:
                                adopted += 1

                        if link is not None:
                            live_row = rows_by_id.get(link['native_id'])
                            ray_title = live_row['title'].strip() if live_row else link['rayneo_title']
                            ray_status = live_row['native_status'] if live_row else link['status']
                            if status in ('archived', 'trashed'):
                                results.append({'task_id': task_id, 'action': 'needs_review', 'native_id': link['native_id']})
                                continue
                            if (display == link['display_title'] or raw_title == ray_title or display == ray_title) and status == ray_status:
                                conn.execute(
                                    'UPDATE local_links SET yorozuya_version=MAX(yorozuya_version, ?), updated_ms=? WHERE task_id=?',
                                    (version, now_ms, task_id),
                                )
                                results.append({'task_id': task_id, 'action': 'already_synced', 'native_id': link['native_id']})
                                continue
                            op_id = 'reconcile-' + _digest(task_id, version, display, status)[:24]
                            conn.execute(
                                '''INSERT INTO outbound_queue(
                                    task_id, operation_id, yorozuya_version, title, display_title,
                                    status, due_ms, deleted, origin, attempts, due_at, state, error, updated_ms
                                ) VALUES (?,?,?,?,?,?,?,0,'local_app',0,0,'queued',NULL,?)
                                ON CONFLICT(task_id) DO UPDATE SET
                                    operation_id=excluded.operation_id,
                                    yorozuya_version=excluded.yorozuya_version,
                                    title=excluded.title,
                                    display_title=excluded.display_title,
                                    status=excluded.status,
                                    due_ms=excluded.due_ms,
                                    attempts=0, due_at=0, state='queued', error=NULL, updated_ms=excluded.updated_ms''',
                                (task_id, op_id, version, raw_title, display, status, due_ms, now_ms),
                            )
                            queued += 1
                            results.append({'task_id': task_id, 'action': 'queued', 'native_id': link['native_id']})
                            continue

                        # Unbound task: sync active open tasks immediately; skip historical done/inactive tasks.
                        if status != 'open' or not raw_title or not display:
                            results.append({'task_id': task_id, 'action': 'ignored_unbound_inactive'})
                            continue
                        op_id = 'reconcile-' + _digest(task_id, version, display, status)[:24]
                        conn.execute(
                            '''INSERT INTO outbound_queue(
                                task_id, operation_id, yorozuya_version, title, display_title,
                                status, due_ms, deleted, origin, attempts, due_at, state, error, updated_ms
                            ) VALUES (?,?,?,?,?,?,?,0,'local_app',0,0,'queued',NULL,?)
                            ON CONFLICT(task_id) DO UPDATE SET
                                operation_id=excluded.operation_id,
                                yorozuya_version=excluded.yorozuya_version,
                                title=excluded.title,
                                display_title=excluded.display_title,
                                status=excluded.status,
                                due_ms=excluded.due_ms,
                                attempts=0, due_at=0, state='queued', error=NULL, updated_ms=excluded.updated_ms''',
                            (task_id, op_id, version, raw_title, display, status, due_ms, now_ms),
                        )
                        queued += 1
                        results.append({'task_id': task_id, 'action': 'queued'})
                    conn.execute('COMMIT')
                except Exception:
                    if conn.in_transaction:
                        conn.execute('ROLLBACK')
                    raise
            if queued:
                self._write_cond.notify_all()
        return {
            'state': 'reconciled',
            'profile_key': profile,
            'adopted_links': adopted,
            'queued_outbound': queued,
            'results': results,
        }

    def _save_receipt(self, conn, operation_id, task_id, fingerprint, receipt, now_ms):
        conn.execute(
            'INSERT OR REPLACE INTO push_receipts VALUES (?,?,?,?,?)',
            (operation_id, task_id, fingerprint, json.dumps(receipt, ensure_ascii=False, separators=(',', ':')), now_ms),
        )
        count = conn.execute('SELECT COUNT(*) FROM push_receipts').fetchone()[0]
        if count > MAX_RECEIPTS:
            conn.execute(
                '''DELETE FROM push_receipts WHERE operation_id IN (
                    SELECT operation_id FROM push_receipts ORDER BY updated_ms ASC LIMIT ?
                )''',
                (count - MAX_RECEIPTS,),
            )

    def ack(self, body):
        """Acknowledge pulled RayNeo events and optionally record Yorozuya local/cloud sync state."""
        if not isinstance(body, dict) or body.keys() - {'cursor', 'links'}:
            raise LocalTodoError('local_todo_invalid_ack', 400)
        cursor = body.get('cursor')
        links = body.get('links', [])
        if cursor is not None and (type(cursor) is not int or cursor < 0):
            raise LocalTodoError('local_todo_invalid_ack', 400)
        if not isinstance(links, list) or len(links) > 100:
            raise LocalTodoError('local_todo_invalid_ack', 400)

        now_ms = self.clock()
        acked_events = 0
        updated_links = 0
        with self._lock, self._db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                if cursor is not None:
                    res = conn.execute('UPDATE peer_events SET acked=1 WHERE seq <= ? AND acked=0', (cursor,))
                    acked_events = res.rowcount
                    prev_ack = self._get_meta(conn, 'acked_cursor', 0)
                    if cursor > prev_ack:
                        self._set_meta(conn, 'acked_cursor', cursor)
                for entry in links:
                    if not isinstance(entry, dict) or entry.keys() - {
                        'task_id', 'yorozuya_version', 'display_title', 'status',
                        'due_ms', 'cloud_synced', 'cloud_version',
                    }:
                        raise LocalTodoError('local_todo_invalid_ack', 400)
                    task_id = entry.get('task_id')
                    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
                        raise LocalTodoError('local_todo_invalid_ack', 400)
                    row = conn.execute('SELECT * FROM local_links WHERE task_id=?', (task_id,)).fetchone()
                    if row is None:
                        continue
                    ver = entry.get('yorozuya_version', row['yorozuya_version'])
                    cloud_synced = entry.get('cloud_synced', bool(row['cloud_synced']))
                    cloud_ver = entry.get('cloud_version', row['cloud_version'])
                    if (type(ver) is not int or ver < 0 or type(cloud_synced) is not bool
                            or type(cloud_ver) is not int or cloud_ver < 0):
                        raise LocalTodoError('local_todo_invalid_ack', 400)
                    next_ver = max(row['yorozuya_version'], ver)
                    next_cloud_ver = max(row['cloud_version'], cloud_ver if cloud_synced else 0)
                    next_cloud_flag = 1 if (cloud_synced and next_cloud_ver >= next_ver) else 0
                    conn.execute(
                        '''UPDATE local_links SET yorozuya_version=?, cloud_synced=?, cloud_version=?, updated_ms=?
                           WHERE task_id=?''',
                        (next_ver, next_cloud_flag, next_cloud_ver, now_ms, task_id),
                    )
                    if next_cloud_flag:
                        self._set_meta(conn, 'last_cloud_sync_ms', now_ms)
                    updated_links += 1
                self._set_meta(conn, 'last_peer_ack_ms', now_ms)
                conn.execute('COMMIT')
            except Exception:
                conn.execute('ROLLBACK')
                raise
        return {
            'state': 'acknowledged',
            'acked_events': acked_events,
            'updated_links': updated_links,
            'acked_cursor': self._read_meta('acked_cursor', 0),
        }

    def process_one_outbound(self):
        """Deliver one due Yorozuya -> RayNeo task mutation to the official RayNeo app."""
        if self.paused():
            return False
        now_m = self.mono()
        with self._lock, self._db() as conn:
            job = conn.execute(
                '''SELECT * FROM outbound_queue
                   WHERE state='queued' AND due_at >= 0 AND due_at <= ?
                   ORDER BY due_at ASC, updated_ms ASC LIMIT 1''',
                (now_m,),
            ).fetchone()
            if job is None:
                return False
            link = conn.execute('SELECT * FROM local_links WHERE task_id=?', (job['task_id'],)).fetchone()
            profile = self._get_meta(conn, 'profile_key')
            if profile is None:
                # Establish profile key from RayNeo cache before first outbound write.
                pass

        if profile is None:
            try:
                self.observe_rayneo()
                profile = self._read_meta('profile_key')
            except LocalTodoError as exc:
                self._defer_outbound(job, exc.code)
                return True

        task_id = job['task_id']
        reference = link['reference'] if link else reference_for(task_id)
        managed = link is not None
        payload = {
            'title': job['display_title'],
            'reference': reference,
            'previously_synced': managed,
            'title_mode': 'plain',
        }
        if profile:
            payload['expected_profile'] = profile
        if link is not None:
            payload['native_id'] = link['native_id']
            payload['expected_native'] = {'title': link['rayneo_title'], 'status': link['status']}
            payload['desired_status'] = job['status']

        try:
            receipt = self._sync_todo(payload)
            if (not isinstance(receipt, dict)
                    or receipt.get('state') != 'synced_to_official_app'
                    or receipt.get('reference') != reference
                    or not isinstance(receipt.get('native_id'), str)
                    or not NATIVE_ID_RE.fullmatch(receipt['native_id'])
                    or receipt.get('native_status') != job['status']
                    or not (receipt.get('official_app_readback') is True or receipt.get('official_cache_readback') is True)):
                raise OfficialAppError('rayneo_todo_state_unconfirmed', 409)
            if link is not None and receipt['native_id'] != link['native_id']:
                raise OfficialAppError('rayneo_todo_binding_conflict', 409)
        except (OfficialAppError, TodoCacheUnavailable, OSError, ValueError) as exc:
            self._defer_outbound(job, _safe_error_code(exc))
            return True

        now_ms = self.clock()
        confirmed_title = receipt.get('title', job['display_title'])
        confirmed_status = receipt['native_status']
        native_id = receipt['native_id']
        with self._lock, self._db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                current_job = conn.execute('SELECT operation_id FROM outbound_queue WHERE task_id=?', (task_id,)).fetchone()
                # Preserve link update even if a newer edit already replaced the queued job.
                existing_link = conn.execute('SELECT * FROM local_links WHERE task_id=?', (task_id,)).fetchone()
                cloud_synced = 1 if job['origin'] == 'cloud_pull' else (existing_link['cloud_synced'] if existing_link else 0)
                cloud_ver = max(existing_link['cloud_version'] if existing_link else 0,
                                job['yorozuya_version'] if job['origin'] == 'cloud_pull' else 0)
                if existing_link is None:
                    conn.execute(
                        '''INSERT INTO local_links(
                            task_id, profile_key, native_id, reference, source_type,
                            rayneo_title, display_title, status, due_ms,
                            yorozuya_version, cloud_synced, cloud_version, conflict_error, updated_ms
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,NULL,?)''',
                        (
                            task_id, profile or '', native_id, reference, 'manual',
                            confirmed_title, job['display_title'], confirmed_status, job['due_ms'],
                            job['yorozuya_version'], cloud_synced, cloud_ver, now_ms,
                        ),
                    )
                else:
                    conn.execute(
                        '''UPDATE local_links SET
                            rayneo_title=?, display_title=?, status=?, due_ms=?,
                            yorozuya_version=MAX(yorozuya_version, ?),
                            cloud_synced=?, cloud_version=?, conflict_error=NULL, updated_ms=?
                           WHERE task_id=?''',
                        (
                            confirmed_title, job['display_title'], confirmed_status,
                            job['due_ms'] if job['due_ms'] is not None else existing_link['due_ms'],
                            job['yorozuya_version'], cloud_synced, cloud_ver, now_ms, task_id,
                        ),
                    )
                if current_job is not None and current_job['operation_id'] == job['operation_id']:
                    conn.execute('DELETE FROM outbound_queue WHERE task_id=?', (task_id,))
                self._set_meta(conn, 'last_rayneo_write_ms', now_ms)
                self._set_meta(conn, 'last_error', None)
                conn.execute('COMMIT')
            except Exception:
                conn.execute('ROLLBACK')
                raise
        return True

    def _defer_outbound(self, job, reason):
        now_ms = self.clock()
        attempts = job['attempts'] + 1
        hold = reason in HOLD_ERRORS
        state = 'needs_review' if hold else 'queued'
        due_at = -1.0 if hold else self.mono() + min(300.0, 3.0 * (2 ** min(attempts - 1, 6)))
        with self._lock, self._db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute(
                '''UPDATE outbound_queue SET attempts=?, due_at=?, state=?, error=?, updated_ms=?
                   WHERE task_id=? AND operation_id=?''',
                (attempts, due_at, state, reason, now_ms, job['task_id'], job['operation_id']),
            )
            if hold:
                conn.execute(
                    'UPDATE local_links SET conflict_error=?, updated_ms=? WHERE task_id=?',
                    (reason, now_ms, job['task_id']),
                )
            self._set_meta(conn, 'last_error', reason)
            conn.execute('COMMIT')

    def _read_meta(self, key, default=None):
        with self._db() as conn:
            return self._get_meta(conn, key, default)

    def status(self):
        """Return privacy-safe status summary without task text or credentials."""
        paused = self.paused()
        with self._db() as conn:
            profile = self._get_meta(conn, 'profile_key')
            links_total = conn.execute('SELECT COUNT(*) FROM local_links').fetchone()[0]
            cloud_pending = conn.execute('SELECT COUNT(*) FROM local_links WHERE cloud_synced=0').fetchone()[0]
            conflicts = conn.execute('SELECT COUNT(*) FROM local_links WHERE conflict_error IS NOT NULL').fetchone()[0]
            unacked_events = conn.execute('SELECT COUNT(*) FROM peer_events WHERE acked=0').fetchone()[0]
            latest_seq = conn.execute('SELECT COALESCE(MAX(seq), 0) FROM peer_events').fetchone()[0]
            queued_out = conn.execute("SELECT COUNT(*) FROM outbound_queue WHERE state='queued'").fetchone()[0]
            review_out = conn.execute("SELECT COUNT(*) FROM outbound_queue WHERE state='needs_review'").fetchone()[0]
            meta = {
                k: self._get_meta(conn, k)
                for k in (
                    'acked_cursor', 'last_rayneo_observe_ms', 'last_rayneo_event_ms',
                    'last_rayneo_write_ms', 'last_peer_pull_ms', 'last_peer_push_ms',
                    'last_peer_ack_ms', 'last_cloud_sync_ms', 'last_error',
                )
            }
        return {
            'mode': 'phone_local_first',
            'active': bool(self._watch_thread and self._watch_thread.is_alive()) and not paused,
            'paused': paused,
            'profile_bound': bool(profile),
            'profile_key': profile,
            'links_total': links_total,
            'cloud_pending_links': cloud_pending,
            'conflict_links': conflicts,
            'inbound_unacked_events': unacked_events,
            'inbound_latest_seq': latest_seq,
            'outbound_queued': queued_out,
            'outbound_needs_review': review_out,
            'as_of_ms': self.clock(),
            **meta,
        }

    def start(self):
        with self._lock:
            if self._watch_thread and self._watch_thread.is_alive():
                return
            self._stop.clear()
            self._watch_thread = threading.Thread(target=self._watch_loop, name='nx1-local-todo-watch', daemon=True)
            self._write_thread = threading.Thread(target=self._write_loop, name='nx1-local-todo-write', daemon=True)
            self._watch_thread.start()
            self._write_thread.start()

    def stop(self, timeout=3.0):
        self._stop.set()
        with self._pull_cond:
            self._pull_cond.notify_all()
        with self._write_cond:
            self._write_cond.notify_all()
        for t in (self._watch_thread, self._write_thread):
            if t is not None and t.is_alive():
                t.join(timeout)

    def _watch_loop(self):
        while not self._stop.is_set():
            if self.paused():
                self._stop.wait(5.0)
                continue
            try:
                self.observe_rayneo()
            except LocalTodoError:
                self._stop.wait(5.0)
                continue
            watcher = None
            try:
                path, _ = self._cache_path()
                watcher = CacheWatch(path, self._binding_path())
                while not self._stop.is_set() and not self.paused():
                    if watcher.wait(self.mono() + 30.0):
                        # Short coalesce window for multi-file Hive writes.
                        self._stop.wait(0.15)
                        self.observe_rayneo()
                    else:
                        self.observe_rayneo()
            except Exception:
                self._stop.wait(5.0)
            finally:
                if watcher is not None:
                    try:
                        watcher.close()
                    except OSError:
                        pass

    def _write_loop(self):
        while not self._stop.is_set():
            if self.paused():
                self._stop.wait(5.0)
                continue
            try:
                worked = self.process_one_outbound()
            except Exception:
                worked = False
                self._stop.wait(5.0)
            if worked:
                continue
            wait = self._next_outbound_wait()
            with self._write_cond:
                if not self._stop.is_set():
                    self._write_cond.wait(timeout=wait)

    def _next_outbound_wait(self):
        try:
            with self._db() as conn:
                row = conn.execute(
                    "SELECT MIN(due_at) AS next_due FROM outbound_queue WHERE state='queued' AND due_at >= 0"
                ).fetchone()
            if row and row['next_due'] is not None:
                return max(0.2, min(15.0, row['next_due'] - self.mono()))
        except Exception:
            pass
        return 15.0


_HUB = None
_HUB_LOCK = threading.Lock()


def configure_local_todo(root=None, **kwargs):
    global _HUB
    with _HUB_LOCK:
        if _HUB is not None:
            _HUB.stop()
        _HUB = LocalTodoHub(root or (STATE_DIR / 'todo-local'), **kwargs)
        return _HUB


def get_local_todo_hub():
    global _HUB
    with _HUB_LOCK:
        if _HUB is None:
            _HUB = LocalTodoHub(STATE_DIR / 'todo-local')
        return _HUB


def start_local_todo(root=None, **kwargs):
    hub = configure_local_todo(root, **kwargs) if (root is not None or kwargs) else get_local_todo_hub()
    hub.start()
    return hub


def local_todo_status():
    return get_local_todo_hub().status()


def local_todo_pull(body):
    return get_local_todo_hub().pull(body)


def local_todo_push(body):
    return get_local_todo_hub().push(body)


def local_todo_ack(body):
    return get_local_todo_hub().ack(body)


def local_todo_reconcile(body):
    return get_local_todo_hub().reconcile(body)
