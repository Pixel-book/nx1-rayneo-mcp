# SPDX-License-Identifier: Apache-2.0
"""Read only the official active lifelog collection from an isolated stable copy.

Never open the live Isar environment or its lock file through MDBX.  The public
libmdbx engine owns the read-only transaction on our private copy.
Isar value layout follows upstream 713001bf's isar_deserializer.rs/schema_manager.rs.
This is an active conversation cache, not an archive or an audio time line.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import struct
import tempfile
import time

from device_config import APP_FLUTTER, STATE_DIR
ROOT = APP_FLUTTER
TEMP = STATE_DIR / 'lifelog-readonly'
COLLECTION = 'LifelogActiveConversationRoundCache'
PROPERTIES = [('accountId', 'Long'), ('taskId', 'String'), ('roundId', 'String'),
              ('taskRoundKey', 'String'), ('role', 'String'), ('text', 'String'),
              ('finished', 'Bool'), ('firstSeenAtMs', 'Long'), ('updatedAtMs', 'Long')]
SIZES = {'Long': 8, 'String': 3, 'Bool': 1}
MAX_BYTES = 32 * 1024 * 1024
MAX_ROWS = 20000
SHANGHAI = timezone(timedelta(hours=8))


class LifelogUnavailable(RuntimeError):
    def __init__(self, code, status=503):
        super().__init__(code)
        self.status = status


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':')).encode()).hexdigest()


def location(root=ROOT):
    profiles = [p for p in root.glob('user_*') if re.fullmatch(r'user_\d+', p.name)
                and p.is_dir() and not p.is_symlink()]
    if len(profiles) != 1:
        raise LifelogUnavailable('lifelog_profile_ambiguous')
    account = profiles[0].name[5:]
    path = profiles[0] / ('venus_app_db_user_' + account + '.isar')
    if path.resolve() != path or root.resolve() != root:
        raise LifelogUnavailable('lifelog_source_unavailable')
    return path, account


def stable_bytes(path):
    for _ in range(2):
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as source:
            before = os.fstat(source.fileno())
            if not stat.S_ISREG(before.st_mode) or not 1 <= before.st_size <= MAX_BYTES:
                raise LifelogUnavailable('lifelog_source_size_unsupported')
            blob = source.read(MAX_BYTES + 1)
            source.seek(0)
            second = source.read(MAX_BYTES + 1)
            after = os.fstat(source.fileno())
        current = path.lstat()
        identity = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns)
        if identity(before) == identity(after) == identity(current) and len(blob) == before.st_size and blob == second:
            return blob, before.st_mtime_ns // 1000000
    raise LifelogUnavailable('lifelog_source_changing_retry')


def decode_value(value):
    if len(value) < 43 or len(value) > 100000:
        raise LifelogUnavailable('lifelog_value_schema_changed')
    size = int.from_bytes(value[:3], 'little')
    body = value[3:]
    if size != sum(SIZES[t] for _, t in PROPERTIES) or size > len(body):
        raise LifelogUnavailable('lifelog_value_schema_changed')
    result, offset = {}, 0
    try:
        for name, kind in PROPERTIES:
            if kind == 'Long':
                item = struct.unpack_from('<q', body, offset)[0]
            elif kind == 'Bool':
                if body[offset] not in (0, 1):
                    raise ValueError('nullable_bool')
                item = bool(body[offset])
            else:
                start = int.from_bytes(body[offset:offset + 3], 'little')
                if start < size or start + 3 > len(body):
                    raise ValueError('string_offset')
                length = int.from_bytes(body[start:start + 3], 'little')
                if length > 65536 or start + 3 + length > len(body):
                    raise ValueError('string_length')
                item = body[start + 3:start + 3 + length].decode('utf8')
            result[name] = item
            offset += SIZES[kind]
    except (ValueError, UnicodeError, struct.error):
        raise LifelogUnavailable('lifelog_value_schema_changed') from None
    if (not all(1 <= len(result[k]) <= 512 for k in ('taskId', 'roundId', 'taskRoundKey'))
            or not 1 <= len(result['role']) <= 64
            or not 0 <= result['firstSeenAtMs'] <= result['updatedAtMs'] <= 4102444800000):
        raise LifelogUnavailable('lifelog_value_schema_changed')
    return result


def read_rows(path, account, temp=TEMP):
    from lifelog_mdbx import read_collection
    blob, modified_ms = stable_bytes(path)
    temp.mkdir(mode=0o700, parents=True, exist_ok=True)
    if temp.resolve() != temp or stat.S_IMODE(temp.stat().st_mode) & 0o077:
        raise LifelogUnavailable('lifelog_snapshot_directory_unavailable')
    rows, seen = [], set()
    try:
        with tempfile.TemporaryDirectory(prefix='read-', dir=temp) as folder:
            snapshot = Path(folder) / 'snapshot.isar'
            with snapshot.open('xb') as output:
                os.chmod(snapshot, 0o600)
                output.write(blob)
            schema_bytes, values = read_collection(snapshot, COLLECTION, MAX_ROWS)
            schema = json.loads(schema_bytes)
            if (not isinstance(schema, dict) or schema.get('version') != 3
                    or [(p.get('name'), p.get('type')) for p in schema.get('properties', [])] != PROPERTIES):
                raise LifelogUnavailable('lifelog_collection_schema_changed')
            for key, value in values:
                row = decode_value(value)
                if str(row.pop('accountId')) != account:
                    raise LifelogUnavailable('lifelog_account_mismatch')
                if row['taskRoundKey'] in seen:
                    raise LifelogUnavailable('lifelog_duplicate_round')
                seen.add(row['taskRoundKey'])
                rows.append(row)
            if hashlib.sha256(snapshot.read_bytes()).digest() != hashlib.sha256(blob).digest():
                raise LifelogUnavailable('lifelog_snapshot_changed_by_reader')
    except LifelogUnavailable:
        raise
    except Exception:
        # Never put a decoder error containing private values or account paths in logs.
        raise LifelogUnavailable('lifelog_snapshot_read_failed') from None
    return rows, modified_ms


def page(rows, *, account, source_modified_ms, date=None, after_updated_ms=None,
         offset=0, limit=100, snapshot_id=None, now_ms=None):
    if date is not None:
        try:
            if not isinstance(date, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date):
                raise ValueError('date')
            datetime.strptime(date, '%Y-%m-%d')
        except (ValueError, TypeError):
            raise LifelogUnavailable('lifelog_invalid_date', 400) from None
    if (type(offset) is not int or not 0 <= offset <= MAX_ROWS or type(limit) is not int or not 1 <= limit <= 100
            or after_updated_ms is not None and (type(after_updated_ms) is not int or not 0 <= after_updated_ms <= 4102444800000)
            or snapshot_id is not None and (not isinstance(snapshot_id, str) or not re.fullmatch('[a-f0-9]{64}', snapshot_id))
            or offset > 0 and snapshot_id is None):
        raise LifelogUnavailable('lifelog_invalid_pagination', 400)
    items = []
    for row in rows:
        if date is not None and datetime.fromtimestamp(row['firstSeenAtMs'] / 1000, SHANGHAI).date().isoformat() != date:
            continue
        if after_updated_ms is not None and row['updatedAtMs'] < after_updated_ms:
            continue
        item = {'segment_id': digest([account, row['taskRoundKey']]),
                'task_id': digest([account, row['taskId']]), 'round_id': row['roundId'],
                'role': row['role'], 'text': row['text'], 'finished': row['finished'],
                'first_seen_ms': row['firstSeenAtMs'], 'updated_ms': row['updatedAtMs']}
        item['revision'] = digest(item)
        items.append(item)
    items.sort(key=lambda x: (x['first_seen_ms'], x['segment_id']))
    current = digest([account, date, after_updated_ms, [(x['segment_id'], x['revision']) for x in items]])
    if snapshot_id is not None and snapshot_id != current:
        raise LifelogUnavailable('lifelog_snapshot_changed', 409)
    selected = items[offset:offset + limit]
    more = offset + len(selected) < len(items)
    return {'state': 'available' if items else 'empty', 'source': 'official_active_lifelog_cache',
            'source_identity': digest(['rayneo_lifelog_account_v1', account]),
            'timezone': 'Asia/Shanghai', 'time_basis': 'phone_received_not_audio',
            'as_of_ms': time.time_ns() // 1000000 if now_ms is None else now_ms,
            'source_modified_ms': source_modified_ms, 'snapshot_id': current,
            'date': date, 'after_updated_ms': after_updated_ms, 'total': len(items),
            'offset': offset, 'count': len(selected), 'has_more': more,
            'next_offset': offset + len(selected) if more else None,
            'next_after_updated_ms': max((x['updated_ms'] for x in items), default=after_updated_ms),
            'incremental_semantics': 'inclusive_upsert_by_segment_id_and_revision_no_deletion_events',
            'segments': selected,
            'coverage': {'scope': 'available_active_cache_only', 'complete_day': False,
                         'retention_verified': False, 'source_rows': len(rows),
                         'snapshot_method': 'stable_copy_then_readonly_transaction',
                         'missing': ['historical_archive_not_read', 'audio_timestamps_unavailable'],
                         'empty_means': 'no_matching_cached_rows_not_no_recording'}}


def read_lifelog(*, root=ROOT, temp=TEMP, **options):
    try:
        path, account = location(root)
        rows, modified_ms = read_rows(path, account, temp)
        if location(root) != (path, account):
            raise LifelogUnavailable('lifelog_account_changed')
        return page(rows, account=account, source_modified_ms=modified_ms, **options)
    except LifelogUnavailable:
        raise
    except (OSError, ValueError):
        raise LifelogUnavailable('lifelog_source_unavailable') from None
