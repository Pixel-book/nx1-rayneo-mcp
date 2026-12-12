# SPDX-License-Identifier: Apache-2.0
"""Read the official app's current, account-scoped todo cache on the phone.

Only the task-list value is decoded. Hive 2 frame layout:
https://github.com/isar/hive/blob/v2.2.3/hive/lib/src/binary/binary_reader_impl.dart
"""

from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import struct
import time
from urllib.parse import parse_qsl, urlsplit
import zlib


from device_config import APP_FLUTTER
ROOT = APP_FLUTTER
MAX_FILE = 64 * 1024 * 1024
MAX_VALUE = 4 * 1024 * 1024
MAX_ROWS = 3000
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
DUE_ISO = re.compile(r'([0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2})'
                     r'(?:\.([0-9]{1,9}))?(Z|[+-](?:[01][0-9]|2[0-3])(?::?[0-5][0-9])?)?')


class TodoCacheUnavailable(RuntimeError):
    pass


def digest(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    return hashlib.sha256(encoded).hexdigest()


def cache_location(root=ROOT):
    profiles = [p for p in root.glob('user_*') if re.fullmatch(r'user_[0-9]+', p.name)
                and not p.is_symlink() and (p / 'session_detail_cache/v1').is_dir()]
    if len(profiles) != 1:
        raise TodoCacheUnavailable('rayneo_todo_profile_ambiguous')
    account = profiles[0].name[5:]
    return root / ('api_cache_user_' + account + '.hive'), account


def take(reader, n):
    data = reader.read(n)
    if len(data) != n:
        raise TodoCacheUnavailable('rayneo_todo_cache_incomplete')
    return data


def parse_value(reader, depth=0):
    if depth > 12:
        raise TodoCacheUnavailable('rayneo_todo_cache_schema_changed')
    kind = take(reader, 1)[0]
    if kind == 0:
        return None
    if kind in (1, 2):
        return struct.unpack('<d', take(reader, 8))[0]
    if kind == 3:
        flag = take(reader, 1)[0]
        if flag > 1:
            raise TodoCacheUnavailable('rayneo_todo_cache_schema_changed')
        return bool(flag)
    if kind in (4, 10, 11):
        count = int.from_bytes(take(reader, 4), 'little')
        if kind == 4 and count <= MAX_VALUE:
            return take(reader, count).decode()
        if kind == 10 and count <= MAX_ROWS:
            return [parse_value(reader, depth + 1) for _ in range(count)]
        if kind == 11 and count <= 128:
            values = {}
            for _ in range(count):
                key = parse_value(reader, depth + 1)
                if not isinstance(key, str) or key in values:
                    raise TodoCacheUnavailable('rayneo_todo_cache_schema_changed')
                values[key] = parse_value(reader, depth + 1)
            return values
    raise TodoCacheUnavailable('rayneo_todo_cache_schema_changed')


def is_task_key(key, account):
    # Compare the local cache key only. This module never connects to the vendor API.
    url = urlsplit(key)
    return (url.scheme == 'https' and url.netloc == 'xr-api-p.rayneo.cn'
            and url.path == '/action/api/v2/tasks' and not url.fragment
            and sorted(parse_qsl(url.query, keep_blank_values=True)) == [('accountId', account), ('sources', 'rayneoTasks')])


def latest_frame(reader, size, account):
    latest = None
    while reader.tell() < size:
        start = reader.tell()
        length = int.from_bytes(take(reader, 4), 'little')
        end = start + length
        if length < 9 or end > size:
            raise TodoCacheUnavailable('rayneo_todo_cache_incomplete')
        key_type = take(reader, 1)[0]
        target = False
        if key_type == 0:
            take(reader, 4)
        elif key_type == 1:
            key_size = take(reader, 1)[0]
            target = is_task_key(take(reader, key_size).decode(), account)
        else:
            raise TodoCacheUnavailable('rayneo_todo_cache_schema_changed')
        value_position = reader.tell()
        if value_position > end - 4:
            raise TodoCacheUnavailable('rayneo_todo_cache_incomplete')
        if target:
            if length > MAX_VALUE:
                raise TodoCacheUnavailable('rayneo_todo_cache_too_large')
            latest = start, length, value_position
        reader.seek(end)
    if latest is None:
        raise TodoCacheUnavailable('rayneo_todo_cache_missing')
    start, length, value_position = latest
    reader.seek(start)
    frame = take(reader, length - 4)
    if zlib.crc32(frame) != int.from_bytes(take(reader, 4), 'little'):
        raise TodoCacheUnavailable('rayneo_todo_cache_invalid_checksum')
    value = io.BytesIO(frame[value_position - start:])
    if not value.getbuffer().nbytes:
        raise TodoCacheUnavailable('rayneo_todo_cache_missing')
    result = parse_value(value)
    if value.read(1):
        raise TodoCacheUnavailable('rayneo_todo_cache_schema_changed')
    return result


def timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}[T ][\d:.+-]{8,30}Z?', value):
        raise ValueError('invalid timestamp')
    return int(datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp() * 1000)


def native_due_fields(item):
    if 'dueDate' in item and item['dueDate'] is None:
        return {'native_due_state': 'unset'}
    unknown = {'native_due_state': 'unknown'}
    value = item.get('dueDate')
    match = DUE_ISO.fullmatch(value) if isinstance(value, str) else None
    if not match:
        return unknown
    local, fraction, offset = match.groups()
    if fraction and any(char != '0' for char in fraction[3:]):
        return unknown  # The upstream millisecond field cannot express this instant exactly.
    if offset in ('-00', '-0000', '-00:00'):
        return unknown
    try:
        if fraction:
            local += '.' + fraction[:3].ljust(3, '0')
        if offset:
            if offset == 'Z':
                offset = '+00:00'
            else:
                digits = offset[1:].replace(':', '').ljust(4, '0')
                offset = offset[0] + digits[:2] + ':' + digits[2:]
            instant = datetime.fromisoformat(local + offset).astimezone(timezone.utc)
        else:
            # On builds without an IANA database, offset-bearing dates still work.
            name = item.get('dueTimeZone')
            if (not isinstance(name, str) or len(name) > 128 or name.startswith(('posix/', 'right/'))
                    or not re.fullmatch(r'(?:UTC|GMT|[A-Za-z][A-Za-z0-9_+\-]*(?:/[A-Za-z][A-Za-z0-9_+\-]*)+)', name)):
                return unknown
            if name in ('UTC', 'GMT'):
                zone = timezone.utc
            else:
                from zoneinfo import ZoneInfo
                zone = ZoneInfo(name)
            wall = datetime.fromisoformat(local)
            earlier = wall.replace(tzinfo=zone, fold=0)
            if earlier.utcoffset() != wall.replace(tzinfo=zone, fold=1).utcoffset():
                return unknown  # Spring-forward gaps and fall-back folds have no unique mapping.
            instant = earlier.astimezone(timezone.utc)
            if instant.astimezone(zone).replace(tzinfo=None) != wall:
                return unknown
        delta = instant - EPOCH
    except (ImportError, KeyError, ValueError, OverflowError, OSError):
        return unknown
    return {'native_due_state': 'set',
            'native_due_ms': (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000}


def project(value, account):
    response = value['response']
    if type(response['code']) not in (int, float) or response['code'] != 0:
        raise TodoCacheUnavailable('rayneo_todo_cache_response_failed')
    data = response['data']
    observed = timestamp(value['createdAt'])
    valid_until = timestamp(value['expireAt'])
    if valid_until <= observed:
        raise ValueError('invalid expiry')
    rows, ids = [], set()
    for group, done in (('pending', False), ('completed', True)):
        items = data[group]
        count = data[group + 'Count']
        if (not isinstance(items, list) or type(count) not in (int, float)
                or len(items) != count or len(rows) + len(items) > MAX_ROWS):
            raise TodoCacheUnavailable('rayneo_todo_cache_incomplete')
        for item in items:
            key, title, origin = item['id'], item['content'], item['sourceType']
            if (not isinstance(key, str) or not re.fullmatch(r'[1-9][0-9]{0,19}', key) or key in ids
                    or item['source'] != 'rayneoTasks' or item['completed'] is not done
                    or item['completedTask'] is not done or not isinstance(title, str)
                    or not title.strip() or len(title) > 6000 or not isinstance(origin, str)):
                raise TodoCacheUnavailable('rayneo_todo_cache_schema_changed')
            ids.add(key)
            rows.append({'native_id': key, 'title': title, 'source_type': origin,
                         'native_status': 'done' if done else 'open', 'created_at_ms': timestamp(item['createTime']),
                         'updated_at_ms': timestamp(item['updateTime']), **native_due_fields(item)})
    rows.sort(key=lambda row: row['native_id'])
    return {'rows': rows, 'complete': True, 'profile_key': digest(['rayneo-todos-v1', account]),
            'snapshot_revision': digest(rows), 'observed_at_ms': observed, 'expires_at_ms': valid_until}


def read_native_todos(root=ROOT):
    path, account = cache_location(root)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as reader:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= MAX_FILE:
                raise TodoCacheUnavailable('rayneo_todo_cache_too_large')
            value = latest_frame(reader, before.st_size, account)
            after = path.lstat()
            if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                    after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
                raise TodoCacheUnavailable('rayneo_todo_cache_changed_during_read')
            result = project(value, account)
            result['expired'] = time.time_ns() // 1_000_000 >= result['expires_at_ms']
            return result
    except (OSError, UnicodeError, ValueError, TypeError, KeyError, OverflowError) as exc:
        raise TodoCacheUnavailable('rayneo_todo_cache_unavailable') from exc
