# SPDX-License-Identifier: Apache-2.0
"""Private phone-to-Ubuntu changes from the official RayNeo list, woken by file updates."""

import ctypes
import os
import re
import select
import struct
import time
from threading import BoundedSemaphore

from rayneo_todo_cache import MAX_ROWS, TodoCacheUnavailable, cache_location, digest, read_native_todos


ORIGINS = ('manual', 'voiceAssistant')
SLOTS = BoundedSemaphore(2)


def check_request(body):
    if not isinstance(body, dict) or set(body) != {'cursor', 'wait_seconds'}:
        raise ValueError('invalid_todo_feed_request')
    wait, cursor = body['wait_seconds'], body['cursor']
    if type(wait) is not int or not 0 <= wait <= 300:
        raise ValueError('invalid_todo_feed_wait')
    if cursor is None:
        return cursor, wait
    if not isinstance(cursor, dict) or set(cursor) != {
            'profile_key', 'started_at_ms', 'observed_at_ms', 'snapshot_revision', 'versions'}:
        raise ValueError('invalid_todo_feed_cursor')
    for name in ('profile_key', 'snapshot_revision'):
        if not isinstance(cursor[name], str) or not re.fullmatch(r'[0-9a-f]{64}', cursor[name]):
            raise ValueError('invalid_todo_feed_cursor')
    for name in ('observed_at_ms', 'started_at_ms'):
        if type(cursor[name]) is not int or not 0 < cursor[name] <= 0x1fffffffffffff:
            raise ValueError('invalid_todo_feed_cursor')
    versions = cursor['versions']
    if (not isinstance(versions, dict) or len(versions) > MAX_ROWS or any(
            not re.fullmatch(r'[1-9][0-9]{0,19}', key) or not isinstance(version, str)
            or not re.fullmatch(r'[a-f0-9]{64}', version) for key, version in versions.items())):
        raise ValueError('invalid_todo_feed_cursor')
    return cursor, wait


def delta(snapshot, cursor, now_ms, bindings):
    if snapshot.get('complete') is not True or snapshot.get('expired') is not False:
        raise TodoCacheUnavailable('rayneo_todo_cache_expired_or_incomplete')
    if cursor and snapshot['profile_key'] != cursor['profile_key']:
        raise TodoCacheUnavailable('rayneo_todo_profile_changed')
    if cursor and snapshot['observed_at_ms'] < cursor['observed_at_ms']:
        raise TodoCacheUnavailable('rayneo_todo_cache_regressed')
    changes, versions = [], {}
    started = cursor['started_at_ms'] if cursor else now_ms
    previous = cursor['versions'] if cursor else {}
    deferred = False
    for row in snapshot['rows']:
        if row['source_type'] not in ORIGINS:
            continue
        key = row['native_id']
        reference = bindings['by_id'].get(key)
        # An unresolved UI create can only be a new manual row. Do not consume its
        # ID until the binding settles. First-install rows always belong to history.
        if (cursor is not None and bindings['pending'] and row['source_type'] == 'manual'
                and reference is None and key not in previous and row['created_at_ms'] >= started):
            deferred = True
            continue
        # Row order, unrelated AI suggestions, and refresh times cannot create another task.
        old_fields = [row['title'], row['native_status'], row['source_type'], row['updated_at_ms']]
        versions[key] = digest([*old_fields, row['native_due_state'], row.get('native_due_ms')])
        if cursor is None or versions[key] == previous.get(key):
            continue
        # An old cursor has never observed dueDate. Establish its first due
        # observation without declaring that an existing task changed at rollout.
        if key in previous and previous[key] == digest(old_fields):
            continue
        if key in previous:
            kind = 'updated'
        elif row['created_at_ms'] >= started:
            kind = 'created'
        elif reference:
            kind = 'updated'
        else:
            # A previously hidden, older completed row can re-enter the list. Never import history.
            continue
        changes.append({**row, 'kind': kind, 'reference': reference})
    current = {'profile_key': snapshot['profile_key'], 'snapshot_revision': snapshot['snapshot_revision'],
               'observed_at_ms': snapshot['observed_at_ms'], 'started_at_ms': started, 'versions': versions}
    if deferred and current == cursor:
        return {'state': 'pending_write', 'cursor': cursor, 'changes': [], 'retry_after_seconds': 10}
    state = 'baseline' if cursor is None else 'changed' if changes else 'unchanged'
    result = {'state': state, 'cursor': current, 'changes': changes}
    if deferred:
        result['pending_manual_write'] = True
    return result


def todo_native_row(profile_key, native_id):
    if (not isinstance(profile_key, str) or not re.fullmatch(r'[0-9a-f]{64}', profile_key)
            or not isinstance(native_id, str) or not re.fullmatch(r'[1-9][0-9]{0,19}', native_id)):
        raise ValueError('invalid_todo_native_row')
    snap = read_native_todos()
    if snap['profile_key'] != profile_key:
        raise TodoCacheUnavailable('rayneo_todo_profile_changed')
    if snap['expired'] or not snap['complete']:
        raise TodoCacheUnavailable('rayneo_todo_cache_expired_or_incomplete')
    from plain_todo import outbound_todo_state
    bindings = outbound_todo_state(profile_key)
    for row in snap['rows']:
        if row['native_id'] == native_id and row['source_type'] in ORIGINS:
            reference = bindings['by_id'].get(native_id)
            if bindings['pending'] and row['source_type'] == 'manual' and reference is None:
                raise TodoCacheUnavailable('rayneo_todo_pending_write')
            return {**row, 'reference': reference, 'profile_key': profile_key,
                    'observed_at_ms': snap['observed_at_ms']}
    return None


class CacheWatch:
    # Android/Linux inotify. Watch the directory so Hive compaction may replace the file.
    EVENT = struct.Struct('iIII')
    MASK = 0x2 | 0x8 | 0x80 | 0x100 | 0x200 | 0x400 | 0x800

    def __init__(self, path, binding_path):
        libc = ctypes.CDLL(None, use_errno=True)
        self.fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0:
            raise TodoCacheUnavailable('rayneo_todo_watch_unavailable')
        self.name = os.fsencode(path.name)
        binding_name = os.fsencode(binding_path.name)
        self.binding_names = {binding_name, binding_name + b'-journal', binding_name + b'-wal'}
        self.cache_watch = libc.inotify_add_watch(self.fd, os.fsencode(path.parent), self.MASK)
        # SQLite opens the DB read/write for queries. IN_CLOSE_WRITE alone would
        # let an idle reader wake itself. Journal deletion and WAL writes signal commits.
        self.binding_watch = libc.inotify_add_watch(self.fd, os.fsencode(binding_path.parent), self.MASK & ~0x8)
        if self.cache_watch < 0 or self.binding_watch < 0:
            os.close(self.fd)
            raise TodoCacheUnavailable('rayneo_todo_watch_unavailable')

    def close(self):
        os.close(self.fd)

    def wait(self, deadline):
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self.fd], [], [], remaining)[0]:
                return False
            events = os.read(self.fd, 65536)
            offset = 0
            while offset < len(events):
                wd, flags, _, n = self.EVENT.unpack_from(events, offset)
                offset += self.EVENT.size
                name = events[offset:offset + n].rstrip(b'\0')
                offset += n
                if flags & (0x4000 | 0x8000 | 0x400 | 0x800):
                    raise TodoCacheUnavailable('rayneo_todo_watch_reset')
                if wd == self.cache_watch and (name == self.name or name.startswith(b'user_')):
                    return True
                if wd == self.binding_watch and name in self.binding_names:
                    return True


def todo_changes(body):
    cursor, wait = check_request(body)
    if not SLOTS.acquire(blocking=False):
        raise TodoCacheUnavailable('rayneo_todo_feed_busy')
    watcher = None
    try:
        # Both the file change and the watch may occur before the initial read.
        # Installing the watch first closes the read-to-wait notification race.
        from plain_todo import outbound_todo_state
        if cursor is not None and wait:
            from plain_todo import DB_PATH
            watcher = CacheWatch(cache_location()[0], DB_PATH)
        deadline = time.monotonic() + wait
        while True:
            snap = read_native_todos()
            result = delta(snap, cursor, time.time_ns() // 1_000_000, outbound_todo_state(snap['profile_key']))
            if result['state'] not in ('unchanged', 'pending_write') or watcher is None or result['cursor'] != cursor:
                return result
            if not watcher.wait(deadline):
                return result
            # Hive may append in several writes. Coalesce events without reading continuously.
            time.sleep(min(0.2, max(0, deadline - time.monotonic())))
    finally:
        if watcher is not None:
            watcher.close()
        SLOTS.release()
