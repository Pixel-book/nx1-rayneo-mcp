# SPDX-License-Identifier: Apache-2.0
"""Read the default RayNeo Android profile over a private, authenticated loopback port."""

import gzip
import hashlib
import hmac
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import re
import stat
import subprocess
import time
from urllib.parse import parse_qs, urlsplit

from official_android import OfficialAppError, import_official_note, official_ui, stage_official_note, sync_official_todo
from official_android import official_todo_state


from device_config import APP_FLUTTER, TOKEN_FILE, RECORDS_PORT
BASE = APP_FLUTTER
KEY = TOKEN_FILE.read_text(encoding='ascii').strip()
if not re.fullmatch(r'[A-Za-z0-9_-]{43,96}', KEY):
    raise SystemExit('invalid device credential')
RECORD = re.compile(r'[0-9a-f]{40}')
AUDIO = re.compile(r'[0-9a-f]{32}\.(?:opus|mp3)')
FIELDS = ('recording', 'cc', 'asr', 'meeting')


def directories():
    base = BASE.resolve()
    profiles = [p for p in base.glob('user_*') if re.fullmatch(r'user_\d+', p.name)
                and not p.is_symlink() and (p / 'session_detail_cache/v1').is_dir()]
    if len(profiles) != 1:
        raise LookupError('rayneo_profile_unavailable')
    folders = [profiles[0] / 'session_detail_cache/v1', profiles[0] / 'audio/recordSync']
    if any(folder.resolve() != folder for folder in folders):
        raise LookupError('rayneo_directory_unavailable')
    return folders


def open_file(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError('expected_regular_file')
    return os.fdopen(fd, 'rb')


def read_cache_json(path):
    with open_file(path) as source, gzip.GzipFile(fileobj=source) as doc:
        content = doc.read(4_000_001)
    if len(content) > 4_000_000:
        raise ValueError('record_cache_exceeds_limit')
    value = json.loads(content)
    if not isinstance(value, dict):
        raise ValueError('record_cache_invalid')
    return value


def record_data(directory, record):
    return read_cache_json(directory / f'{record}.cloud.json.gz')


INTAKE_RECENT_MS = 120_000


def recent_open_intake(folder, now_ms):
    """Use session-level flags to identify a recently active capture."""
    if folder.resolve() != folder:
        raise ValueError('unexpected_intake_location')
    if not folder.exists():
        return None
    for path in folder.iterdir():
        if not re.fullmatch(r'[a-f0-9]{40}\.json\.gz', path.name):
            continue
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_mtime_ns // 1_000_000 < now_ms - INTAKE_RECENT_MS:
                continue
            data = read_cache_json(path)
        except FileNotFoundError:
            continue
        except (ValueError, gzip.BadGzipFile, EOFError, RecursionError):
            # The companion may be replacing a live snapshot. Treat it as busy until it settles.
            return 'rayneo_capture_session_in_use'
        transcript = data.get('transcript')
        end = transcript.get('endedAtMs') if isinstance(transcript, dict) else None
        if not (type(end) is int and end > 0 or data.get('cloudEnded') is True or data.get('endReason')
                or any(data.get(flag) is True for flag in ('deleted', 'deletionPending', 'blocked'))):
            if data.get('sessionType') == 'caption':
                return 'rayneo_live_captions_in_use'
            return 'rayneo_capture_session_in_use'
    return None


def require_recording_idle():
    try:
        op = subprocess.run(['/system/bin/cmd', 'appops', 'get', 'com.rayneo.venus.pub', 'RECORD_AUDIO'],
                            capture_output=True, text=True, timeout=3, check=False)
        if (op.returncode or op.stderr.strip() or not op.stdout.strip()
                or re.search(r'(?i)exception|permission denial|unknown (?:operation|package)', op.stdout)):
            raise ValueError('appops_unavailable')
        if re.search(r'(?i)\(running\)|\brunning\s*[:=]\s*true\b', op.stdout):
            raise OfficialAppError('rayneo_recording_in_use')
        cache, _ = directories()
        folder = cache.parent.parent / 'session_realtime_intake' / 'v1'
        reason = recent_open_intake(folder, time.time_ns() // 1_000_000)
        if reason:
            raise OfficialAppError(reason)
    except (LookupError, OSError, ValueError, subprocess.TimeoutExpired):
        raise OfficialAppError('rayneo_recording_state_unavailable', 503) from None


def live_captions(cache, seconds, now_ms, *, from_ms=None, to_ms=None, anchor_ms=None,
                  before_seconds=None, after_seconds=None, offset=None, limit=None, snapshot_id=None):
    if type(seconds) is not int or not 1 <= seconds <= 10800:
        raise ValueError('invalid_live_caption_window')
    if anchor_ms is not None:
        if from_ms is not None or to_ms is not None or type(anchor_ms) is not int or anchor_ms < 0:
            raise ValueError('invalid_live_caption_window')
        before_seconds = 60 if before_seconds is None else before_seconds
        after_seconds = 0 if after_seconds is None else after_seconds
        if any(type(n) is not int or not 0 <= n <= 10800 for n in (before_seconds, after_seconds)) or not 1 <= before_seconds + after_seconds <= 10800:
            raise ValueError('invalid_live_caption_window')
        from_ms, to_ms = max(0, anchor_ms-before_seconds*1000), anchor_ms+after_seconds*1000
    elif before_seconds is not None or after_seconds is not None:
        raise ValueError('invalid_live_caption_window')
    upper = now_ms+1 if to_ms is None else to_ms
    lower = max(0, upper-(1 if to_ms is None else 0)-seconds*1000) if from_ms is None else from_ms
    if (any(type(n) is not int or not 0 <= n <= 4102444800000 for n in (lower,upper))
            or not 0 < upper-lower <= 10800001):
        raise ValueError('invalid_live_caption_window')
    paged = offset is not None or limit is not None or snapshot_id is not None
    offset = 0 if offset is None else offset
    limit = 100 if limit is None else limit
    if type(offset) is not int or not 0 <= offset <= 20000 or type(limit) is not int or not 1 <= limit <= 10000:
        raise ValueError('invalid_live_caption_pagination')
    if snapshot_id is not None and (not isinstance(snapshot_id,str) or not re.fullmatch('[a-f0-9]{64}',snapshot_id)):
        raise ValueError('invalid_live_caption_snapshot')
    folder = cache.parent.parent / 'session_realtime_intake' / 'v1'
    if folder.resolve() != folder:
        raise LookupError('rayneo_live_caption_directory_unavailable')
    result = {'state': 'no_active_session', 'as_of_ms': now_ms, 'seconds': seconds, 'segments': [],
              'window_from_ms':lower,'window_to_ms':upper,'coverage':'available_intake_only'}
    if not folder.exists():
        return result
    if not folder.is_dir():
        raise LookupError('rayneo_live_caption_directory_unavailable')
    latest = None
    for path in folder.iterdir():
        if not re.fullmatch(r'[a-f0-9]{40}\.json\.gz', path.name):
            continue
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                continue
            modified = info.st_mtime_ns // 1_000_000
            if modified < now_ms - INTAKE_RECENT_MS:
                result['state'] = 'no_recent_update'
                continue
            data = read_cache_json(path)
        except FileNotFoundError:
            continue  # The official app removes an intake after finishing the session.
        except (ValueError, gzip.BadGzipFile, EOFError, RecursionError):
            raise LookupError('rayneo_live_caption_snapshot_unavailable')
        if data.get('sessionType') != 'caption':
            continue
        transcript = data.get('transcript')
        if (not isinstance(transcript, dict) or 'endedAtMs' not in transcript
                or type(transcript.get('startedAtMs')) is not int or not isinstance(transcript.get('utterances'), list)):
            raise LookupError('rayneo_live_caption_snapshot_unavailable')
        started = transcript['startedAtMs']
        if latest is None or (started, modified) > latest[:2]:
            latest = (started, modified, data, transcript)
    if latest is None:
        return result
    started, modified, data, transcript = latest
    if transcript['endedAtMs'] is not None or any(data.get(k) for k in ('cloudEnded', 'endReason', 'deleted', 'deletionPending', 'blocked')):
        result['state'] = 'no_active_session'
        return result
    rows = []
    for row in transcript['utterances']:
        if not isinstance(row, dict):
            continue
        start, end, words = row.get('startTimeMs'), row.get('endTimeMs'), row.get('sourceText')
        if type(start) is not int or not isinstance(words, str) or not words.strip():
            continue
        if start > now_ms or start >= upper or (end if type(end) is int and end >= start else start) < lower:
            continue
        rows.append({'start_ms': start, 'end_ms': end if type(end) is int else None, 'text': words[:2000],
                     'is_final': row.get('isFinal') is True, 'text_truncated': len(words) > 2000})
    rows.sort(key=lambda row: row['start_ms'])
    identity = hashlib.sha256(json.dumps([started,modified,transcript.get('revision'),rows],ensure_ascii=False,
                                         separators=(',',':')).encode()).hexdigest()
    if snapshot_id is not None and snapshot_id != identity:
        raise LookupError('rayneo_live_caption_snapshot_changed')
    selected = rows[offset:offset+limit] if paged else rows[-100:]
    # Bound transfers even when the private collector asks for the full available three-hour window.
    size = 0; bounded = []
    for row in selected:
        width = len(json.dumps(row,ensure_ascii=False,separators=(',',':')).encode())
        if size+width > 1300000: break
        bounded.append(row); size += width
    selected = bounded
    omitted = offset if paged else max(0,len(rows)-100)
    next_offset = offset+len(selected) if paged and offset+len(selected)<len(rows) else None
    result.update(state='active', session_started_ms=started, cache_updated_ms=modified,
                  revision=transcript.get('revision'), matched=len(rows), segments=selected,
                  earlier_segments_omitted=omitted, next_offset=next_offset, snapshot_id=identity,
                  partial=bool(omitted or next_offset is not None or any(r['text_truncated'] for r in selected)),
                  session_prefix_unavailable=lower>started)
    return result


def clips_of(data):
    for field in FIELDS:
        item = data.get(field)
        clips = item.get('clips') if isinstance(item, dict) else None
        if isinstance(clips, list):
            for clip in clips:
                if isinstance(clip, dict) and isinstance(clip.get('content'), str) and clip['content'].strip():
                    yield clip


def clip_time(start, created):
    if type(start) is not int or start < 0:
        return None
    if start >= 1_000_000_000_000:
        return start
    if type(created) is int and created >= 1_000_000_000_000:
        return created + start
    return None


def class_context(cache, records, offset, limit, from_ms=None, to_ms=None, *, audio):
    if not 1 <= len(records) <= 8 or any(RECORD.fullmatch(r) is None for r in records):
        raise ValueError('invalid_class_record_ids')
    if any(bound is not None and not 0 <= bound <= 4102444800000 for bound in (from_ms, to_ms)):
        raise ValueError('invalid_class_time_range')
    if from_ms is not None and to_ms is not None and from_ms >= to_ms:
        raise ValueError('invalid_class_time_range')
    indexed = {}
    sources = []
    for record in dict.fromkeys(records):
        item = record_data(cache, record)
        task = item.get('aiTask')
        if not isinstance(task, dict):
            task = {}
        created = task.get('createTime')
        clips = list(clips_of(item))
        sources.append({'record_id': record, 'created_ms': created, 'segments': len(clips),
                        'transcript_status': 'available' if clips else 'no_cached_text', **record_audio(task.get('taskId'), audio)})
        for position, clip in enumerate(clips):
            start = clip_time(clip.get('startTime'), created)
            end = clip_time(clip.get('endTime'), created)
            text = clip['content'].strip()
            # Clipped or split sessions can repeat an identical word segment at the same absolute time.
            fingerprint = (start, end, text) if start is not None else (record, position)
            if fingerprint in indexed:
                origins = indexed[fingerprint]['source_records']
                if record not in origins:
                    origins.append(record)
                continue
            indexed[fingerprint] = {'record_id': record, 'source_records': [record], 'segment_index': position,
                                    'start_ms': start, 'end_ms': end, 'text': text[:1500], 'truncated': len(text) > 1500}
    merged = sorted(indexed.values(), key=lambda v: (v['start_ms'] is None, v['start_ms'] or 0,
                                                       v['record_id'], v['segment_index']))
    end_last = None
    for clip in merged:
        start, end = clip['start_ms'], clip['end_ms']
        clip['gap_before_ms'] = start - end_last if start is not None and end_last is not None and start - end_last >= 60000 else None
        if start is not None and (end is None or end < start):
            # An unfinished caption may extend into the next one. Its gap cannot be measured.
            end_last = None
        elif end is not None:
            end_last = max(end_last or 0, end)
    window = {}
    if from_ms is not None or to_ms is not None:
        window['time_window'] = {'from_ms': from_ms, 'to_ms': to_ms,
                                 'untimed_segments_excluded': sum(c['start_ms'] is None for c in merged)}
        # Keep overlapping speech, including a sentence still in progress at the lower bound.
        merged = [c for c in merged if c['start_ms'] is not None
                  and (to_ms is None or c['start_ms'] < to_ms)
                  and (from_ms is None or c['start_ms'] >= from_ms
                       or (c['end_ms'] is not None and c['end_ms'] > from_ms))]
    return {**window, 'sources': sources, 'total': len(merged), 'offset': offset,
            'next_offset': offset + limit if offset + limit < len(merged) else None,
            'clock': 'unix_ms_where_available', 'segments': merged[offset:offset + limit]}


def audio_file_error(file, path, size):
    if not 0 < size <= 256 * 1024 * 1024:
        return 'unsupported_audio_size'
    if path.suffix == '.opus' and file.read(4) != b'OggS':
        return 'unrecognized_opus_container'
    return None


def record_audio(code, directory):
    status = 'no_verified_local_match'
    if isinstance(code, str) and re.fullmatch(r'[0-9a-f]{32}', code):
        for suffix in ('.opus', '.mp3'):
            path = directory / (code + suffix)
            try:
                with open_file(path) as file:
                    if audio_file_error(file, path, os.fstat(file.fileno()).st_size) is None:
                        return {'local_audio_status': 'available', 'audio_id': path.name}
            except FileNotFoundError:
                continue
            except OSError:
                try:
                    path.lstat()
                except OSError:
                    continue
            except ValueError:
                pass
            status = 'matched_file_unavailable'
    return {'local_audio_status': status, 'audio_id': None}


def audio_items(directory):
    return sorted((p for p in directory.iterdir() if AUDIO.fullmatch(p.name) and not p.is_symlink()
                   and p.is_file()), key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True) if directory.is_dir() else []


def school_notice(data):
    if not isinstance(data, dict) or set(data) != {'event_key', 'title', 'expires_at_ms'}:
        raise OfficialAppError('school_notice_invalid', 400)
    key, title, expiry = data['event_key'], data['title'], data['expires_at_ms']
    if (not isinstance(key, str) or not re.fullmatch(r'[0-9a-f]{64}', key) or
            not isinstance(title, str) or not 1 <= len(title.strip()) <= len(title) <= 100 or
            not title.isprintable() or type(expiry) is not int):
        raise OfficialAppError('school_notice_invalid', 400)
    if not 0 < expiry - int(time.time() * 1000) <= 120000:
        raise OfficialAppError('school_notice_expired', 409)
    try:
        run = subprocess.run(['/system/bin/am', 'broadcast', '--user', '0',
                              '-a', 'io.seagull.nx1.display.SCHOOL_NOTICE',
                              '-n', 'io.seagull.nx1.display/.ClassNoticeReceiver',
                              '--es', 'event_key', key, '--es', 'title', title,
                              '--el', 'expires_at_ms', str(expiry)], capture_output=True, timeout=6)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OfficialAppError('school_notice_unconfirmed', 503) from exc
    match = re.search(rb'Broadcast completed: result=(\d+), data="([a-z_]+)"\s*$', run.stdout)
    if run.returncode or not match:
        raise OfficialAppError('school_notice_unconfirmed', 503)
    code, state = match[1], match[2].decode()
    if code == b'0' and state in ('posted_to_android', 'already_posted'):
        return {'state': 'posted_to_android', 'duplicate': state == 'already_posted',
                'glasses_confirmation': 'unobserved'}
    if state in ('school_notice_expired', 'school_notice_permission_required'):
        raise OfficialAppError(state, 409)
    raise OfficialAppError('school_notice_unconfirmed', 503)


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(12)

    def log_message(self, *_):
        # Personal file IDs, titles, text and Authorization stay out of transport logs.
        pass

    def respond(self, code, data):
        payload = json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def authorized(self):
        auth = self.headers.get('Authorization', '').encode('utf-8')
        if not hmac.compare_digest(auth, f'Bearer {KEY}'.encode('ascii')):
            self.respond(401, {'error': 'device_auth_required'})
            return False
        return True

    def do_POST(self):
        if not self.authorized():
            return
        if self.path == '/v1/todo-changes':
            from rayneo_todo_feed import TodoCacheUnavailable, todo_changes
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 1 <= length <= 320_000:
                    raise ValueError('invalid_body')
                self.respond(200, todo_changes(json.loads(self.rfile.read(length))))
            except (ValueError, UnicodeError):
                self.respond(400, {'error': 'rayneo_invalid_todo_feed_request'})
            except TodoCacheUnavailable as exc:
                self.respond(503, {'error': str(exc)})
            except OfficialAppError:
                self.respond(503, {'error': 'rayneo_todo_binding_store_unavailable'})
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                return
            return
        if self.path in ('/v1/local-todo/pull', '/v1/local-todo/push', '/v1/local-todo/ack', '/v1/local-todo/reconcile'):
            from local_todo_sync import (LocalTodoError, local_todo_ack, local_todo_pull,
                                         local_todo_push, local_todo_reconcile)
            handlers = {
                '/v1/local-todo/pull': (local_todo_pull, 4_096, 'local_todo_invalid_pull'),
                '/v1/local-todo/push': (local_todo_push, 120_000, 'local_todo_invalid_push'),
                '/v1/local-todo/ack': (local_todo_ack, 64_000, 'local_todo_invalid_ack'),
                '/v1/local-todo/reconcile': (local_todo_reconcile, 240_000, 'local_todo_invalid_reconcile'),
            }
            fn, max_len, err_code = handlers[self.path]
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 1 <= length <= max_len:
                    raise ValueError('invalid_body')
                self.respond(200, fn(json.loads(self.rfile.read(length))))
            except LocalTodoError as exc:
                self.respond(exc.status, {'error': exc.code})
            except (ValueError, UnicodeError):
                self.respond(400, {'error': err_code})
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                return
            return
        operation = {'/v1/school-notice': school_notice,
                     '/v1/note-stage': stage_official_note, '/v1/note-import': import_official_note,
                     '/v1/todo-sync': lambda data: sync_official_todo(data, before_ui=require_recording_idle)}.get(self.path)
        if operation is None:
            self.respond(404, {'error': 'route_not_found'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            # JSON may escape a 6,000-scalar expected title as UTF-16 surrogate pairs.
            max_length = 80_000 if self.path == '/v1/todo-sync' else 25_000
            if not 1 <= length <= max_length:
                raise ValueError('invalid_body')
            result = operation(json.loads(self.rfile.read(length)))
            self.respond(200, result)
        except OfficialAppError as exc:
            self.respond(exc.status, {'error': str(exc)})
        except (ValueError, UnicodeError):
            self.respond(400, {'error': 'rayneo_invalid_todo' if self.path == '/v1/todo-sync' else 'rayneo_invalid_note'})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return

    def do_GET(self):
        if not self.authorized():
            return
        try:
            route = urlsplit(self.path)
            if route.path == '/v1/diagnostics':
                from device_diagnostics import DiagnosticsError, read_diagnostics
                try:
                    query = parse_qs(route.query, keep_blank_values=True, strict_parsing=True, max_num_fields=3)
                    if query.keys() - {'after_ms', 'cursor', 'limit'} or any(len(v) != 1 for v in query.values()):
                        raise ValueError('invalid_diagnostics_query')
                    options = {k: (v[0] if k == 'cursor' else int(v[0])) for k, v in query.items()}
                    self.respond(200, read_diagnostics(key=KEY, **options))
                except DiagnosticsError as exc:
                    self.respond(exc.status, {'error': str(exc)})
                except ValueError:
                    self.respond(400, {'error': 'diagnostics_invalid_query'})
                return
            if route.path in ('/v1/caption-preserved', '/v1/caption-preserver'):
                from offline_captions import CaptionError, read_preserved_captions, caption_preserver_status
                try:
                    query = parse_qs(route.query, keep_blank_values=True, strict_parsing=True, max_num_fields=8)
                    allowed = {'view','session_id','offset','limit','snapshot_id','from_ms','to_ms'}
                    if query.keys() - allowed or any(len(v) != 1 for v in query.values()):
                        raise ValueError('caption_archive_invalid_query')
                    options = {k:(int(v[0]) if k in ('offset','limit','from_ms','to_ms') else v[0]) for k,v in query.items()}
                    if route.path == '/v1/caption-preserver':
                        if options: raise ValueError('caption_archive_invalid_query')
                        self.respond(200, caption_preserver_status())
                    else:
                        self.respond(200, read_preserved_captions(**options))
                except CaptionError as exc:
                    self.respond(exc.status, {'error':str(exc)})
                except ValueError:
                    self.respond(400, {'error':'caption_archive_invalid_query'})
                except Exception:
                    self.respond(503, {'error':'caption_archive_unavailable'})
                return
            if route.path == '/v1/lifelog-preserver':
                from offline_lifelog import preserver_status
                if route.query:
                    self.respond(400, {'error': 'lifelog_invalid_query'})
                else:
                    self.respond(200, preserver_status())
                return
            if route.path == '/v1/lifelog':
                from offline_lifelog_store import LifelogError as LifelogUnavailable
                from offline_lifelog import read_preserved_lifelog as read_lifelog
                try:
                    query = parse_qs(route.query, keep_blank_values=True, strict_parsing=True, max_num_fields=5)
                    if query.keys() - {'date', 'after_updated_ms', 'offset', 'limit', 'snapshot_id'} or any(len(v) != 1 for v in query.values()):
                        raise ValueError('invalid_lifelog_query')
                    options = {k: (v[0] if k in ('date', 'snapshot_id') else int(v[0])) for k, v in query.items()}
                    self.respond(200, read_lifelog(**options))
                except LifelogUnavailable as exc:
                    self.respond(exc.status, {'error': str(exc)})
                except ValueError:
                    self.respond(400, {'error': 'lifelog_invalid_query'})
                return
            if route.path == '/v1/local-todo/status':
                from local_todo_sync import LocalTodoError, local_todo_status
                if route.query:
                    self.respond(400, {'error': 'local_todo_invalid_query'})
                else:
                    try:
                        self.respond(200, local_todo_status())
                    except LocalTodoError as exc:
                        self.respond(exc.status, {'error': exc.code})
                return
            if route.path == '/v1/todo-native-row':
                from rayneo_todo_feed import TodoCacheUnavailable, todo_native_row
                try:
                    query = parse_qs(route.query, keep_blank_values=True, strict_parsing=True, max_num_fields=2)
                    if set(query) != {'profile_key', 'native_id'} or any(len(v) != 1 for v in query.values()):
                        raise ValueError('invalid_query')
                    row = todo_native_row(query['profile_key'][0], query['native_id'][0])
                    if row is None:
                        self.respond(404, {'error': 'rayneo_native_todo_not_found'})
                    else:
                        self.respond(200, row)
                except ValueError:
                    self.respond(400, {'error': 'rayneo_invalid_native_todo'})
                except TodoCacheUnavailable as exc:
                    self.respond(503, {'error': str(exc)})
                except OfficialAppError:
                    self.respond(503, {'error': 'rayneo_todo_binding_store_unavailable'})
                return
            if route.path == '/v1/todo-state':
                query = parse_qs(route.query, keep_blank_values=True, strict_parsing=True, max_num_fields=2)
                if (query.keys() - {'reference', 'readback'} or len(query.get('reference', [])) != 1
                        or not re.fullmatch(r'\[NX1-[a-f0-9]{10}\]', query['reference'][0])
                        or query.get('readback', ['ui']) not in (['ui'], ['cache'])):
                    raise OfficialAppError('rayneo_invalid_todo_reference', 400)
                if query.get('readback', ['ui']) == ['ui']:
                    require_recording_idle()
                self.respond(200, official_todo_state({k: v[0] for k, v in query.items()}))
                return
            query = parse_qs(route.query, max_num_fields=12)
            offset = int(query.get('offset', ['0'])[0])
            limit = int(query.get('limit', ['15'])[0])
            if route.path != '/v1/live-captions' and (not 0 <= offset <= 20_000 or not 1 <= limit <= 60):
                raise ValueError('invalid_pagination')
            if route.path == '/v1/status':
                uptime = float(Path('/proc/uptime').read_text().split()[0])
                result = {'online': True, 'model': 'BLUEFOX NX1', 'uptime_s': int(uptime)}
                if 'details' in query:
                    if query['details'] != ['glasses']:
                        raise ValueError('invalid_status_details')
                    from glasses_status import read_glasses_status
                    result['glasses'] = read_glasses_status()
                if 'notification_id' in query:
                    notification_id, = query['notification_id']
                    if not re.fullmatch(r'[0-9a-f]{32}', notification_id):
                        raise ValueError('invalid_notification_id')
                    # Inspect active keys only. Never read notification titles, bodies or other apps' content.
                    listing = subprocess.run(['/system/bin/cmd', 'notification', 'list'], capture_output=True,
                                             text=True, timeout=3, check=False)
                    if listing.returncode or 'Exception' in listing.stdout or listing.stderr.strip():
                        self.respond(503, {'error': 'rayneo_notification_status_unavailable'})
                        return
                    pattern = r'0\|dev\.yorozuya\.yorozuya\|-?\d+\|' + notification_id + r'\|\d+'
                    posted = any(re.fullmatch(pattern, line.strip()) for line in listing.stdout.splitlines())
                    result['notification'] = {'id': notification_id, 'source': 'android_notification_manager',
                                              'phone_state': 'posted' if posted else 'not_currently_listed',
                                              'glasses_confirmation': 'unobserved'}
                self.respond(200, result)
                return
            if route.path == '/v1/ui':
                self.respond(200, official_ui(query.get('view', ['home'])[0]))
                return
            cache, audio = directories()
            if route.path == '/v1/live-captions':
                allowed={'seconds','from_ms','to_ms','anchor_ms','before_seconds','after_seconds','offset','limit','snapshot_id'}
                if query.keys()-allowed or any(len(v)!=1 for v in query.values()):
                    raise ValueError('invalid_live_caption_query')
                options={k:(v[0] if k=='snapshot_id' else int(v[0])) for k,v in query.items() if k!='seconds'}
                self.respond(200, live_captions(cache, int(query.get('seconds', ['60'])[0]), time.time_ns() // 1_000_000, **options))
            elif route.path == '/v1/records':
                from_ms = int(query.get('from_ms', ['0'])[0])
                to_ms = int(query.get('to_ms', ['4102444800000'])[0])
                title = query.get('query', [''])[0].casefold()
                if not 0 <= from_ms < to_ms <= 4102444800000 or len(title) > 100:
                    raise ValueError('invalid_record_filter')
                self.list_records(cache, audio, offset, limit, from_ms, to_ms, title)
            elif route.path == '/v1/audio':
                items = audio_items(audio)
                self.respond(200, {'total': len(items), 'items': [{'audio_id': p.name, 'bytes': p.stat().st_size,
                              'modified_ms': p.stat().st_mtime_ns // 1_000_000} for p in items[offset:offset + limit]]})
            elif route.path == '/v1/class-context':
                lower = int(query['from_ms'][0]) if 'from_ms' in query else None
                upper = int(query['to_ms'][0]) if 'to_ms' in query else None
                self.respond(200, class_context(cache, query.get('record_id', []), offset, limit, lower, upper, audio=audio))
            elif route.path.startswith('/v1/transcript/') and RECORD.fullmatch(route.path.rsplit('/', 1)[1]):
                item = record_data(cache, route.path.rsplit('/', 1)[1])
                task = item.get('aiTask')
                if not isinstance(task, dict):
                    task = {}
                created = task.get('createTime')
                clips = list(clips_of(item))
                page = []
                for c in clips[offset:offset + limit]:
                    start = c.get('startTime')
                    epoch = type(start) is int and start >= 1_000_000_000_000
                    relative = None
                    if type(start) is int and 0 <= start < 1_000_000_000_000:
                        relative = start
                    elif epoch and type(created) is int and 1_000_000_000_000 <= created <= start:
                        relative = start - created
                    page.append({'text': c['content'][:2000], 'start_ms': start, 'end_ms': c.get('endTime'),
                                 'clock': 'unix_ms' if epoch else 'as_recorded', 'record_offset_ms': relative,
                                 'truncated': len(c['content']) > 2000})
                self.respond(200, {'total': len(clips), 'offset': offset, 'record_created_ms': created,
                                   'next_offset': offset + limit if offset + limit < len(clips) else None, 'segments': page,
                                   'transcript_status': 'available' if clips else 'no_cached_text',
                                   **record_audio(task.get('taskId'), audio)})
            elif route.path.startswith('/v1/audio/') and AUDIO.fullmatch(route.path.rsplit('/', 1)[1]):
                self.send_audio(audio / route.path.rsplit('/', 1)[1])
            else:
                self.respond(404, {'error': 'route_not_found'})
        except OfficialAppError as exc:
            self.respond(exc.status, {'error': str(exc)})
        except FileNotFoundError:
            self.respond(404, {'error': 'record_not_found'})
        except LookupError as exc:
            self.respond(503, {'error': str(exc)})
        except (ValueError, gzip.BadGzipFile, EOFError):
            self.respond(422, {'error': 'invalid_request_or_record'})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return
        except subprocess.TimeoutExpired:
            self.respond(503, {'error': 'rayneo_notification_status_unavailable'})
        except OSError:
            self.respond(503, {'error': 'storage_unavailable'})

    def list_records(self, cache, audio, offset, limit, from_ms, to_ms, title):
        paths = sorted((p for p in cache.glob('*.cloud.json.gz') if not p.is_symlink()
                        and RECORD.fullmatch(p.name.split('.')[0])),
                       key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
        result = []
        for path in paths[:300]:
            record = path.name.split('.')[0]
            try:
                item = record_data(cache, record)
            except (OSError, ValueError, EOFError):
                continue
            task = item.get('aiTask') or {}
            if not isinstance(task, dict):
                continue
            created = task.get('createTime')
            name = str(task.get('name') or '')[:180]
            if type(created) is not int or not from_ms <= created < to_ms or title not in name.casefold():
                continue
            row = {'record_id': record, 'title': name, 'type': task.get('taskType'), 'created_ms': created,
                   'segments': sum(1 for _ in clips_of(item))}
            result.append((row, task.get('taskId')))
        result.sort(key=lambda pair: (pair[0]['created_ms'], pair[0]['record_id']), reverse=True)
        next_offset = offset + limit
        records = [{**row, **record_audio(key, audio)} for row, key in result[offset:next_offset]]
        self.respond(200, {'total': len(result), 'records': records, 'scan_capped': len(paths) > 300,
                           'next_offset': next_offset if next_offset < len(result) else None})

    def send_audio(self, path):
        with open_file(path) as file:
            size = os.fstat(file.fileno()).st_size
            error = audio_file_error(file, path, size)
            if error:
                self.respond(422, {'error': error})
                return
            start, end = 0, size - 1
            header = self.headers.get('Range')
            if header:
                match = re.fullmatch(r'bytes=(\d{1,9})-(\d{0,9})', header)
                if not match or int(match[1]) >= size or (match[2] and int(match[2]) < int(match[1])):
                    self.respond(416, {'error': 'invalid_range'})
                    return
                start = int(match[1])
                end = min(end, int(match[2])) if match[2] else end
            remaining = end - start + 1
            self.send_response(206 if header else 200)
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Type', 'audio/ogg' if path.suffix == '.opus' else 'audio/mpeg')
            self.send_header('Content-Length', str(remaining))
            if header:
                self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
            self.end_headers()
            file.seek(start)
            while remaining:
                chunk = file.read(min(remaining, 65536))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)


if __name__ == '__main__':
    from offline_readers import start_offline_readers
    start_offline_readers()
    ThreadingHTTPServer(('127.0.0.1', RECORDS_PORT), Handler).serve_forever()
