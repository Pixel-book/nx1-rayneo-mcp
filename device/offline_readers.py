# SPDX-License-Identifier: Apache-2.0
"""Local composition of the public readers; no endpoint, account or path accepted from HTTP."""
import time
from device_config import STATE_DIR
from rayneo_lifelog import location, read_rows, page, digest, LifelogUnavailable
from offline_lifelog import configure_preserver, start_preserver
from offline_captions import start_caption_preserver
from local_todo_sync import start_local_todo

def source_identity():
    path, account = location()
    return path, digest(['rayneo_lifelog_account_v1', account])


def current_snapshot():
    # One immutable, already validated copy; never reread the live DB per page.
    path, account = location()
    rows, modified = read_rows(path, account)
    if location() != (path, account):
        raise LifelogUnavailable('lifelog_account_changed')
    result = page([], account=account, source_modified_ms=modified)
    items = []
    for row in rows:
        item = {'segment_id': digest([account, row['taskRoundKey']]),
                'task_id': digest([account, row['taskId']]), 'round_id': row['roundId'],
                'role': row['role'], 'text': row['text'], 'finished': row['finished'],
                'first_seen_ms': row['firstSeenAtMs'], 'updated_ms': row['updatedAtMs']}
        item['revision'] = digest(item)
        items.append(item)
    items.sort(key=lambda x: (x['first_seen_ms'], x['segment_id']))
    result.update(state='available' if items else 'empty', total=len(items), count=len(items),
                  segments=items, snapshot_id=digest([account, None, None,
                    [(x['segment_id'], x['revision']) for x in items]]),
                  next_after_updated_ms=max((x['updated_ms'] for x in items), default=None))
    result['coverage']['source_rows'] = len(items)
    return result


def _offline_caption_snapshot():
    from records import directories, live_captions
    cache, _ = directories()
    now = time.time_ns() // 1000000
    first = live_captions(cache, 10800, now, offset=0, limit=10000)
    if first.get('next_offset') is None: return first
    rows = list(first['segments']); current = first
    for _ in range(7):
        offset = current.get('next_offset')
        if offset is None: break
        if offset != len(rows) or len(rows) >= 10000: raise ValueError('caption_backfill_limit')
        current = live_captions(cache, 10800, now, offset=offset, limit=10000, snapshot_id=first['snapshot_id'])
        rows.extend(current['segments'])
    if current.get('next_offset') is not None: raise ValueError('caption_backfill_limit')
    first.update(segments=rows,next_offset=None,earlier_segments_omitted=0,
                 partial=any(x.get('text_truncated') for x in rows))
    return first


def caption_identity():
    path, identity = source_identity()
    return path.parent / 'session_realtime_intake' / 'v1' / '_events', identity


def start_offline_readers():
    configure_preserver(STATE_DIR / 'lifelog-offline', current_snapshot, source_identity)
    start_preserver()
    start_caption_preserver(_offline_caption_snapshot, STATE_DIR / 'caption-offline', caption_identity,
                           filename_pattern=r'[a-f0-9]{40}\.json\.gz')
    import sys
    from official_android import sync_official_todo
    main_mod = sys.modules.get('__main__')
    guard = getattr(main_mod, 'require_recording_idle', None)
    if guard is None:
        from records import require_recording_idle as guard
    start_local_todo(STATE_DIR / 'todo-local', sync_todo=lambda data: sync_official_todo(data, before_ui=guard))
