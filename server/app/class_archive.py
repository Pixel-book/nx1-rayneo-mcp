"""One user-selected lesson, its caption cursor and its existing Workbench AI note.

This projection reads only retained observations. No recording, task, review,
study duration or mastery event is created here. Network I/O stays outside the
capture transactions.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re

from capture_service import CaptureError
import workbench_bridge as wb


CURSOR_TAG = '字幕进度:'
COVERAGE = '\n\n### 字幕覆盖\n'
SUPPLEMENT = '\n\n### 已补充的转写片段\n'
ZONE = timezone(timedelta(hours=8))
SUBJECTS = ('语文', '数学', '日语', '历史', '政治', '地理')


def _digest(data):
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def _periods(start, end):
    from school_schedule import SOURCE
    events = wb.workbench(wb.MEMORY, {'action': 'list_calendar_events', 'from_ms': start, 'to_ms': end})
    if not isinstance(events, list):
        raise CaptureError('class_schedule_unavailable', 502)
    periods = []
    for event in events:
        if (not isinstance(event, dict) or event.get('domain') != 'study'
                or event.get('enabled') is not True or event.get('all_day') is not False
                or not any(isinstance(tag, str) and tag.lstrip('#') == '课表'
                           for tag in (event.get('category_tags') or []))):
            continue
        a, b = event.get('occurrence_start_ms'), event.get('occurrence_end_ms')
        if (not event.get('id') or not isinstance(event.get('title'), str)
                or type(a) is not int or type(b) is not int or b <= a):
            raise CaptureError('class_schedule_incomplete', 409)
        title = event.get('title') or ''
        if b <= start or a >= end or re.search('休息|课间|午休|放假|停课', title):
            continue
        subject = event.get('subject')
        named = [s for s in SUBJECTS if s in title]
        if not subject and len(named) == 1:
            subject = named[0]
        periods.append({'calendar_id': event['id'], 'start_ms': a, 'end_ms': b,
                        'title': title[:100], 'subject': subject,
                        'source': 'uploaded_timetable' if SOURCE.match(event.get('description') or '')
                                  else 'calendar_timetable_tag'})
    return periods


def _scope(service, args):
    cid = args['capture_id']
    start, end = args.get('from_ms'), args.get('to_ms')
    if (start is None) != (end is None) or start is not None and not 0 < end-start <= 10_800_000:
        raise CaptureError('class_requires_from_and_to_within_three_hours')
    with service.retained(cid), service._journal(cid) as journal, journal._read_snapshot():
        choices = [dict(r) for r in journal.db.execute('''
            SELECT s.id, s.started, min(g.start_ms) first_ms, max(g.start_ms) last_ms
            FROM sessions s JOIN segments g ON g.session=s.id
            WHERE s.source=? AND g.start_ms>=? AND g.start_ms<?
            GROUP BY s.id ORDER BY s.started''', (cid, start or 0, end or 4_102_444_800_000))]
    if not choices:
        raise CaptureError('class_no_observed_captions', 409)
    if len(choices) > 1:
        return {'state': 'needs_selection', 'reason': 'multiple_caption_sessions',
                'choose': ['from_ms', 'to_ms'], 'ranges': [
                    {'from_ms': row['first_ms'], 'to_ms': row['last_ms']+1} for row in choices[:8]]}
    session = choices[0]
    periods = _periods(session['first_ms'], session['last_ms'] + 1)
    if len(periods) > 1:
        return {'state': 'needs_selection', 'reason': 'multiple_periods',
                'choose': ['from_ms', 'to_ms'], 'periods': periods[:8]}
    period = periods[0] if periods else None
    if period:
        key = ['period', period['calendar_id'], period['start_ms']]
        lower, upper = period['start_ms'], period['end_ms']
    elif start is not None:
        key = ['manual', start, end]
        lower, upper = start, end
    else:
        # Never guess that an entire multi-period recording is a single lesson.
        return {'state': 'needs_selection', 'reason': 'no_matching_timetable',
                'choose': ['from_ms', 'to_ms'], 'observed_first_ms': session['first_ms'],
                'observed_last_ms': session['last_ms']}
    note_id = 'rayneo-class-' + _digest(key)[:32]
    return {'note_id': note_id, 'capture_id': cid, 'session_id': session['id'],
            'period': period, 'from_ms': max(lower, start or 0), 'to_ms': min(upper, end or upper)}


def _note(note_id):
    from gateway import DeviceError
    try:
        note = wb.workbench(wb.MEMORY, {'action': 'read_item', 'item_id': note_id})
    except DeviceError as exc:
        if str(exc) == 'workbench_not_found':
            return None
        raise
    if (not isinstance(note, dict) or note.get('id') != note_id or note.get('kind') != 'note'
            or note.get('space') != 'ai_summary' or note.get('domain') != 'study'
            or note.get('status') != 'open' or type(note.get('version')) is not int):
        raise CaptureError('class_note_binding_conflict', 409)
    return note


def _previous(note):
    for tag in (note or {}).get('topic_tags', []):
        if tag.lstrip('#').startswith(CURSOR_TAG):
            return tag.lstrip('#')[len(CURSOR_TAG):]
    return None


def script_text(note_id, version):
    from gateway import DeviceError
    try:
        note = _note(note_id)
    except CaptureError as exc:
        raise DeviceError(exc.code, exc.status) from None
    if not note or note['version'] != version:
        raise DeviceError('class_note_version_conflict', 409)
    body = note['body'].partition(COVERAGE)[0].strip()
    if not 1 <= len(body) <= 4500:
        raise DeviceError('class_select_shorter_script', 400)
    return body


def _coverage(rows, gaps):
    holes, known_end = [], None
    for row in rows:
        start, end = row['start_ms'], row['end_ms']
        if known_end is not None and start-known_end >= 60_000:
            holes.append({'from_ms': known_end, 'to_ms': start})
        known_end = None if end is None or end < start else max(known_end or 0, end)
    return {'scope': 'observed_segments_only', 'complete': False,
            'segments': len(rows), 'first_ms': rows[0]['start_ms'], 'last_start_ms': rows[-1]['start_ms'],
            'unfinished': sum(not r['is_final'] for r in rows), 'truncated': sum(r['truncated'] for r in rows),
            'capture_gaps': gaps, 'gap_scope': 'whole_capture_not_selected_range',
            'unobserved_intervals': holes[:5], 'interval_count': len(holes),
            'silence_or_missing': 'unknown'}


def _cursor_position(cursor):
    head, _, offset = cursor.rsplit(':', 1)[1].partition('.')
    # A cursor at head means the entire retained snapshot has been reviewed.
    return int(head), int(offset) if offset else 10001


def _projection(service, scope, note, requested, limit):
    cid, sid = scope['capture_id'], scope['session_id']
    a, b = scope['from_ms'], scope['to_ms']
    with service.retained(cid), service._journal(cid) as journal, journal._read_snapshot():
        selected = journal.db.execute('''SELECT * FROM segments WHERE session=? AND start_ms>=? AND start_ms<?
                                         ORDER BY start_ms,occurrence''', (sid, a, b)).fetchall()
        if not selected:
            raise CaptureError('class_selection_changed', 409)
        rows = [r for r in selected if r['end_ms'] is None or r['end_ms'] <= b]
        if not rows:
            raise CaptureError('class_boundary_review_required', 409)
        head, floor = int(journal._meta('head')), int(journal._meta('floor'))
        prefix = 'l1:' + _digest([scope['note_id'], cid, sid, a, b, journal.generation])[:24] + ':'
        cursor = requested or _previous(note)
        position, reset, offset = floor, None, 0 if floor else None
        if cursor:
            if not re.fullmatch(prefix + r'[0-9]{1,20}(?:\.[0-9]{1,5})?', cursor):
                if requested:
                    raise CaptureError('class_cursor_scope_changed', 409)
                reset = 'class_cursor_scope_changed'
            else:
                seq, start = _cursor_position(cursor)
                if not floor <= seq <= head or '.' in cursor and (seq != head or not 0 < start < len(rows)):
                    if requested:
                        raise CaptureError('class_cursor_expired', 409)
                    reset = 'class_cursor_expired'
                else:
                    position, offset = seq, start if '.' in cursor else None
        coverage = _coverage(rows, journal._gaps(cid))
        coverage['cross_boundary_excluded'] = len(selected) - len(rows)
        if floor:
            coverage['replay_history_pruned'] = True
        changes, size, more = [], 0, False
        if limit and offset is not None:
            # Compaction can remove original upsert events while the actual segments
            # remain. Replay those retained values once, then resume by event sequence.
            coverage['replaying_current_snapshot'] = True
            for row in rows[offset:]:
                data = journal._segment_data(sid, journal._segment(row))
                width = len(json.dumps(data, ensure_ascii=False).encode())
                if changes and (len(changes) >= limit or size + width > 8500):
                    more = True
                    break
                changes.append({'kind': 'upsert', **data})
                size += width
            position = f'{head}.{offset+len(changes)}' if more else head
        elif limit:
            for event in journal.db.execute('''SELECT seq,kind,payload FROM events
                    WHERE session=? AND seq>? AND kind IN ('upsert','delete') ORDER BY seq''', (sid, position)):
                data = json.loads(event['payload'])
                # Delete events carry the original start only in the stable segment ID.
                at = int(data['segment_id'].rsplit(':', 2)[1])
                if a <= at < b:
                    kind = event['kind']
                    if (data.get('end_ms') or at) > b:
                        kind = 'delete'
                        data = {'segment_id': data['segment_id'], 'reason': 'crosses_class_boundary'}
                    width = len(event['payload'].encode('utf-8'))
                    if changes and (len(changes) >= limit or size + width > 8500):
                        more = True
                        break
                    changes.append({'kind': kind, **data})
                    size += width
                position = event['seq']
            if not more:
                position = head
    return {'coverage': coverage, 'changes': changes, 'next_cursor': prefix + str(position),
            'has_more': more, 'cursor_reset': reset}, rows


def preview(service, args):
    from gateway import DeviceError
    if any(k in args for k in ('anchor_ms', 'before_seconds', 'after_seconds')):
        raise CaptureError('class_requires_from_and_to_within_three_hours')
    scope = _scope(service, args)
    if scope.get('state'):
        return scope
    note = _note(scope['note_id'])
    page, _ = _projection(service, scope, note, args.get('cursor'), min(30, args.get('limit', 12)))
    result = {'state': 'ready', **scope, **page, 'expected_version': (note or {}).get('version', 0)}
    if note:
        result['note'] = {k: note.get(k) for k in ('id', 'title', 'subject', 'version')}
    subject = (note or {}).get('subject') or (scope['period'] or {}).get('subject')
    if subject in SUBJECTS:
        try:
            checkpoint = wb.workbench(wb.MEMORY, {'action': 'learning_resume', 'subject': subject,
                                                  'compact': 'next'}, timeout=3)
            result['learning'] = {k: checkpoint.get(k) for k in
                                  ('subject', 'session_id', 'state', 'writable', 'next_step_basis')}
            result['learning']['next_step'] = (checkpoint.get('next_step') or '')[:180]
        except (DeviceError, ValueError, AttributeError, TypeError):
            result['learning'] = {'state': 'unavailable'}
    return result


def _compare(scope, rows, args, offset, limit, old, *, preview=False):
    from gateway import read_records
    a, b = scope['from_ms'], scope['to_ms']
    records = list(dict.fromkeys(args['record_ids']))
    page = read_records('/v1/class-context', {'record_id': records, 'from_ms': a, 'to_ms': b,
                                             'offset': offset, 'limit': limit})
    if not isinstance(page, dict) or not isinstance(page.get('time_window'), dict):
        raise CaptureError('class_transcript_page_changed', 409)
    window = page['time_window']
    clips = page.get('segments')
    if (window.get('from_ms') != a or window.get('to_ms') != b or page.get('offset') != offset
            or not isinstance(clips, list) or len(clips) > limit or type(page.get('total')) is not int
            or offset + len(clips) > page['total'] or (not clips and offset < page['total'])
            or page.get('next_offset') != (offset + len(clips) if offset + len(clips) < page['total'] else None)):
        raise CaptureError('class_transcript_page_changed', 409)
    observed = {(r['start_ms'], r['end_ms'], r['text'].strip()) for r in rows}
    prior = (old or {}).get('body', '').partition(SUPPLEMENT)[2].splitlines()
    candidates, extra, review, duplicate, outside = [], [], [], 0, 0
    next_offset = page.get('next_offset')
    width = 0
    for index, clip in enumerate(clips):
        if not isinstance(clip, dict):
            raise CaptureError('class_transcript_page_changed', 409)
        start, end, text = clip.get('start_ms'), clip.get('end_ms'), clip.get('text')
        if clip.get('record_id') not in records or not isinstance(text, str) or not text.strip():
            raise CaptureError('class_transcript_page_changed', 409)
        if preview:
            width += len(json.dumps(clip, ensure_ascii=False).encode())
            if index and width > 8500:
                next_offset = offset + index
                break
        if type(start) is not int or not a <= start < b or type(end) is int and end > b:
            outside += 1
            continue
        if end is not None and type(end) is not int:
            raise CaptureError('class_transcript_page_changed', 409)
        key = (start, end, text.strip())
        prefix = '> [' + _clock(start) + '] '
        line = prefix + ' '.join(text.strip().splitlines())
        if key in observed or line in prior:
            duplicate += 1
            continue
        observed.add(key)
        row = {'start_ms': start, 'end_ms': end, 'text': text.strip(),
               'record_id': clip['record_id'], 'segment_index': clip.get('segment_index')}
        if (end is None or end < start or clip.get('truncated')
                or any(saved.startswith(prefix) for saved in prior)
                or any(t['start_ms'] == start or
                       t['start_ms'] < end and (t['end_ms'] or t['start_ms']) > start for t in rows)):
            review.append(row)
        else:
            candidates.append(row)
    for row in candidates:
        if any(t is not row and (t['start_ms'] == row['start_ms'] or
               t['start_ms'] < row['end_ms'] and (t['end_ms'] or t['start_ms']) > row['start_ms'])
               for t in candidates + review):
            review.append(row)
        else:
            extra.append(row)
    return {'supplements': extra, 'possible_revisions': review, 'duplicates': duplicate,
            'outside_window': outside, 'untimed_excluded': window.get('untimed_segments_excluded'),
            'offset': offset, 'next_offset': next_offset, 'total': page['total'],
            'complete': False, 'snapshot_verified': False}


def compare(service, args):
    scope = _scope(service, args)
    if scope.get('state'):
        return scope
    projection, rows = _projection(service, scope, None, None, 0)
    old = _note(scope['note_id'])
    return {**scope, 'coverage': projection['coverage'], 'expected_version': (old or {}).get('version', 0),
            **_compare(scope, rows, args, args.get('offset', 0), min(30, args.get('limit', 10)), old, preview=True)}


def _clock(ms):
    return datetime.fromtimestamp(ms/1000, ZONE).strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]


def _body(args, scope, coverage, old, comparison):
    def parts(text):
        text = text.partition(COVERAGE)[0].strip()
        result = re.split(r'\n\n### (知识点|例题|明确作业)\n', text)
        return result[0], dict(zip(result[1::2], result[2::2]))

    prior, fields = parts((old or {}).get('body', ''))
    body, edited = parts(args['body']) if args.get('body') else (prior, {})
    fields.update(edited)
    sections = [body]
    for field, heading in [('key_points', '知识点'), ('examples', '例题'), ('homework', '明确作业')]:
        value = args.get(field) or fields.get(heading)
        if value:
            sections.append('### ' + heading + '\n' + value.strip())
    sections.append(f"### 字幕覆盖\n仅含已观察片段，共 {coverage['segments']} 段。"
                    f"首段开始于 {_clock(coverage['first_ms'])}，末段开始于 {_clock(coverage['last_start_ms'])}。"
                    f"未定稿 {coverage['unfinished']} 段，截断 {coverage['truncated']} 段。"
                    f"跨界排除 {coverage['cross_boundary_excluded']} 段。"
                    f"可测间隔 {coverage['interval_count']} 处，可能是静音或漏采，无法证明全课完整。"
                    f"\n采集记录中的缺口标记为 {', '.join(coverage['capture_gaps']) or '暂无'}。"
                    f"\n采集编号 {scope['capture_id']}")
    body = '\n\n'.join(sections)
    # Retain explicitly imported excerpts on subsequent pages. Never silently overwrite
    # a previous text with a different revision at the same timestamp.
    previous = (old or {}).get('body', '').partition(SUPPLEMENT)[2]
    lines = previous.splitlines() if previous else []
    for clip in comparison.get('supplements', []):
        prefix = '> [' + _clock(clip['start_ms']) + '] '
        line = prefix + ' '.join(clip['text'].splitlines())
        lines.append(line)
    if lines:
        body += SUPPLEMENT + '\n'.join(lines)
    if len(body) > 50_000:
        raise CaptureError('class_note_limit_review_supplements', 409)
    return body


def save(service, args):
    from gateway import DeviceError
    from operation_store import finish, reserve
    operation = args['request_id']
    if 'record_offset' in args and not args.get('record_ids'):
        raise CaptureError('class_record_ids_required')
    # Retry from the durable receipt even if the selected recording is now
    # unreachable, but never bypass a change of account or a retention purge.
    with service.retained(args['capture_id']):
        prior = reserve('workbench_class_note_save', args, lookup_only=True)
    if prior:
        return prior
    scope = _scope(service, args)
    if scope.get('state'):
        return {**scope, 'state': 'failed', 'error': 'class_selection_required'}
    note_id = scope['note_id']
    old = _note(note_id)
    planned = (scope['period'] or {}).get('subject')
    subject = args.get('subject') or (old or {}).get('subject') or (planned if planned in SUBJECTS else None)
    title = args.get('title') or (old or {}).get('title')
    if not title or not subject or not (args.get('body') or old):
        raise CaptureError('class_requires_title_subject_and_body')
    if planned in SUBJECTS and planned != subject:
        raise CaptureError('class_subject_mismatch', 409)
    if old and old.get('subject') != subject:
        raise CaptureError('class_note_subject_changed', 409)
    cursor = args.get('reviewed_cursor')
    page, rows = _projection(service, scope, old, cursor, 0)
    coverage = page['coverage']
    comparison = (_compare(scope, rows, args, args.get('record_offset', 0), 30, old)
                  if args.get('record_ids') else {})
    note = {'id': note_id, 'space': 'ai_summary', 'domain': 'study', 'title': title,
            'body': _body(args, scope, coverage, old, comparison), 'subject': subject}
    if old:
        note.update({k: old[k] for k in ('priority', 'due_ms', 'category_tags', 'topic_tags') if k in old})
    if args.get('folder_path'):
        note['metadata'] = {'folder_paths': [args['folder_path']]}
    previous = _previous(old)
    if cursor:
        if (previous and re.fullmatch(r'l1:[a-f0-9]{24}:[0-9]{1,20}(?:\.[0-9]{1,5})?', previous)
                and previous.rsplit(':', 1)[0] == cursor.rsplit(':', 1)[0]
                and _cursor_position(previous) > _cursor_position(cursor)):
            raise CaptureError('class_cursor_would_regress', 409)
        note['topic_tags'] = [x for x in note.get('topic_tags', [])
                              if not x.lstrip('#').startswith(CURSOR_TAG)] + [CURSOR_TAG + cursor]
    expected = args.get('expected_version', 0)
    prior = reserve('workbench_class_note_save', args)
    if prior and prior.get('error') != 'submission_in_progress_or_interrupted':
        return prior

    def confirmed(value, version):
        return (isinstance(value, dict) and value.get('id') == note_id
                and value.get('version') == version and value.get('kind') == 'note'
                and value.get('space') == 'ai_summary' and value.get('title') == note['title']
                and value.get('body') == note['body'] and value.get('subject') == subject
                and (not cursor or _previous(value) == cursor)
                and (not args.get('folder_path') or
                     value.get('metadata', {}).get('folder_paths') == [args['folder_path']]))

    unchanged = confirmed(old, expected)
    if unchanged or confirmed(old, expected + 1):
        saved = old
    elif (old or {}).get('version', 0) != expected:
        result = {'state': 'failed', 'error': 'class_note_version_conflict',
                  'note_id': note_id, 'current_version': (old or {}).get('version', 0)}
        finish(operation, result)
        return result
    else:
        try:
            saved = wb.workbench(wb.MEMORY, {'action': 'save_ai_note', 'item': note,
                                'expected_version': expected, 'operation_id': operation})
            if not confirmed(saved, expected + 1):
                raise DeviceError('workbench_invalid_note_receipt', 502)
        except DeviceError as exc:
            # A timeout can occur after the canonical transaction committed. CAS
            # and the same Workbench operation ID also cover a gateway restart.
            rejected = str(exc) in {'workbench_unknown_folder', 'workbench_version_conflict',
                                    'workbench_operation_id_conflict', 'workbench_kind_conflict',
                                    'workbench_folder_path_conflict'}
            result = {'state': 'failed' if rejected else 'unconfirmed',
                      'error': str(exc), 'note_id': note_id, 'retryable': not rejected}
            try:
                saved = _note(note_id) if not rejected else None
            except DeviceError:
                saved = None
            if not confirmed(saved, expected + 1):
                finish(operation, result)
                return result
    receipt = {'state': 'saved', 'source': '万事屋 v2',
               'note': {k: saved[k] for k in ('id', 'kind', 'version', 'title')},
               'unchanged': unchanged,
               'reviewed_cursor': _previous(saved), 'coverage': coverage,
               'next_record_offset': comparison.get('next_offset'),
               'possible_revisions': len(comparison.get('possible_revisions', []))}
    if comparison:
        receipt.update(imported_segments=len(comparison['supplements']),
                       duplicates=comparison['duplicates'], outside_window=comparison['outside_window'],
                       untimed_excluded=comparison['untimed_excluded'], transcript_snapshot_verified=False)
    finish(operation, receipt)
    return receipt
