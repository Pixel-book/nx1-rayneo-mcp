"""Move committed task changes between the official phone cache and the canonical workbench."""

from server_config import CONFIG_ROOT

import hashlib
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event, Thread

import gateway
import school_bells
import school_schedule as school
import workbench_bridge as wb
from operation_store import database, remember_todo_link, todo_link, todo_sync_guard


IMPORT_KEY = Path(str(CONFIG_ROOT / 'yorozuya-rayneo-import-token'))
WAKE = Event()
LOG = logging.getLogger('nx1-todo-relay')
READ_FAILURES = (OSError, ValueError, gateway.DeviceError)
UNOBSERVED = object()
TODAY_COMMAND = '工具查询今天待办'
BEIJING = timezone(timedelta(hours=8))


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


def initialize():
    with database() as db:
        db.execute('CREATE TABLE IF NOT EXISTS task_feed (name TEXT PRIMARY KEY, cursor TEXT NOT NULL)')
        db.execute('''CREATE TABLE IF NOT EXISTS native_creates (
                   profile TEXT NOT NULL, native_id TEXT NOT NULL, body TEXT NOT NULL,
                   PRIMARY KEY(profile,native_id))''')
        db.execute('''CREATE TABLE IF NOT EXISTS native_due_observations (
                   profile TEXT NOT NULL, native_id TEXT NOT NULL, due_ms INTEGER,
                   PRIMARY KEY(profile,native_id))''')
        db.execute('''CREATE TABLE IF NOT EXISTS task_queue (
                   source TEXT NOT NULL, entity TEXT NOT NULL, ticket INTEGER NOT NULL, event TEXT NOT NULL,
                   attempts INTEGER NOT NULL, due REAL NOT NULL, error TEXT, PRIMARY KEY(source,entity))''')
        db.execute('CREATE TABLE IF NOT EXISTS relay_features (name TEXT PRIMARY KEY, since_ms INTEGER NOT NULL)')
        db.execute('INSERT OR IGNORE INTO relay_features VALUES (?,?)', ('today_command', time.time_ns() // 1_000_000))
        db.execute('INSERT OR IGNORE INTO relay_features VALUES (?,?)', ('school_commands', time.time_ns() // 1_000_000))
        db.execute('''CREATE TABLE IF NOT EXISTS native_command_results (
                   profile TEXT NOT NULL, native_id TEXT NOT NULL, reply TEXT NOT NULL, PRIMARY KEY(profile,native_id))''')
        db.execute('''CREATE TABLE IF NOT EXISTS native_baselines (
                   profile TEXT PRIMARY KEY, baseline_id TEXT NOT NULL UNIQUE, state TEXT NOT NULL, created_ms INTEGER NOT NULL)''')
        db.execute('''CREATE TABLE IF NOT EXISTS native_baseline_versions (
                   baseline_id TEXT NOT NULL, task_id TEXT NOT NULL, version INTEGER NOT NULL,
                   disposition TEXT NOT NULL, PRIMARY KEY(baseline_id,task_id))''')
        db.execute('''CREATE TABLE IF NOT EXISTS native_baseline_queue (
                   baseline_id TEXT NOT NULL, source TEXT NOT NULL, entity TEXT NOT NULL,
                   ticket INTEGER NOT NULL, event TEXT NOT NULL, attempts INTEGER NOT NULL,
                   due REAL NOT NULL, error TEXT, PRIMARY KEY(baseline_id,source,entity))''')


def baseline_active(profile):
    with database() as db:
        return db.execute('SELECT 1 FROM native_baselines WHERE profile=? AND state=?',
                          (profile, 'complete')).fetchone() is not None


def baseline_revision(entity, event):
    """A one-time adoption must not echo its own imports/archives to the glasses."""
    with database() as db:
        row = db.execute('''SELECT max(v.version) FROM native_baseline_versions v
                            JOIN native_baselines b ON b.baseline_id=v.baseline_id
                            WHERE v.task_id=? AND b.state IN ('applying','complete')''', (entity,)).fetchone()
    return bool(row and row[0] is not None and event.get('version', -1) <= row[0])


def cursor(source):
    with database() as db:
        row = db.execute('SELECT cursor FROM task_feed WHERE name=?', (source,)).fetchone()
        return json.loads(row[0]) if row else None


def save_page(source, before, after, changes):
    """Commit queue entries and the feed cursor together. Keep 'created' through an offline rename."""
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT cursor FROM task_feed WHERE name=?', (source,)).fetchone()
        if before != (json.loads(row[0]) if row else None):
            return
        for entity, change in changes:
            previous = db.execute('SELECT event FROM task_queue WHERE source=? AND entity=?', (source, entity)).fetchone()
            if source == 'phone' and previous and json.loads(previous[0]).get('kind') == 'created':
                creation = json.loads(previous[0])
                # An edit into the command cannot create a witness. An edit away cancels it.
                if change.get('kind') == 'updated' and (
                        change.get('matching_command_ms') != creation.get('command_created_ms')
                        or change.get('command_title',TODAY_COMMAND) != creation.get('command_title',TODAY_COMMAND)):
                    creation.pop('command_created_ms', None)
                change = creation
            db.execute('''INSERT INTO task_queue VALUES (?,?,1,?,0,0,NULL) ON CONFLICT(source,entity)
                       DO UPDATE SET ticket=ticket+1,event=excluded.event,attempts=0,due=0,error=NULL''',
                       (source, entity, json.dumps(change, ensure_ascii=False)))
        if before != after:
            db.execute('INSERT OR REPLACE INTO task_feed VALUES (?,?)', (source, json.dumps(after)))
    if changes:
        WAKE.set()


def canonical_feed(before):
    args = {'action': 'task_changes', 'compact': True}
    if before is not None:
        args.update(after_seq=before, limit=100)
    page = wb.workbench(wb.MEMORY, args)
    if (not isinstance(page, dict) or not isinstance(page.get('changes'), list)
            or type(page.get('has_more')) is not bool or type(page.get('next_cursor')) is not int):
        raise ValueError('invalid_canonical_page')
    after = page['next_cursor']
    if (before is not None and after < before) or (before is None and page['changes']):
        raise ValueError('invalid_canonical_cursor')
    for c in page['changes']:
        if (not isinstance(c, dict) or not isinstance(c.get('id'), str) or type(c.get('version')) is not int
                or type(c.get('deleted')) is not bool):
            raise ValueError('invalid_canonical_change')
    changes = [(c['id'], {'version': c['version'], 'deleted': c['deleted']}) for c in page['changes']]
    save_page('canonical', before, after, changes)
    return 0 if page['has_more'] else 30


def phone_feed(before):
    wait = 240 if before is not None else 0
    _, raw = gateway.private_fetch(gateway.RECORDS_PORT, '/v1/todo-changes', gateway.RECORDS_KEY,
                                  body={'cursor': before, 'wait_seconds': wait}, timeout=wait + 15,
                                  todo_long_poll=wait > 0)
    page = json.loads(raw)
    if not isinstance(page, dict) or not isinstance(page.get('state'), str):
        raise ValueError('invalid_phone_page')
    if page['state'] == 'pending_write':
        return max(3, min(60, int(page.get('retry_after_seconds', 10))))
    if (not isinstance(page.get('cursor'), dict) or not isinstance(page.get('changes'), list)
            or page['state'] not in ('baseline', 'unchanged', 'changed')):
        raise ValueError('invalid_phone_page')
    after = page['cursor']
    if not after.get('profile_key') or (before and after['profile_key'] != before['profile_key']):
        raise gateway.DeviceError('rayneo_profile_changed', 409)
    if before is None and (page['state'] != 'baseline' or page['changes']):
        raise ValueError('invalid_phone_baseline')
    # Persist only event identity. Re-read the current phone business record before a write.
    changes = []
    for c in page['changes']:
        if (not isinstance(c, dict) or c.get('kind') not in ('created', 'updated')
                or not isinstance(c.get('native_id'), str) or not re.fullmatch(r'[1-9][0-9]{0,19}', c['native_id'])):
            raise ValueError('invalid_phone_change')
        event = {'kind': c['kind'], 'profile_key': after['profile_key']}
        command = c.get('title')
        if (command in (TODAY_COMMAND, *school.COMMANDS) and c.get('source_type') in ('manual', 'voiceAssistant')
                and c.get('native_status') == 'open'
                and type(c.get('created_at_ms')) is int):
            if c['kind'] == 'created' and c.get('reference') is None and c.get('updated_at_ms') == c['created_at_ms']:
                with database() as db:
                    feature = 'today_command' if command == TODAY_COMMAND else 'school_commands'
                    since, = db.execute('SELECT since_ms FROM relay_features WHERE name=?',(feature,)).fetchone()
                if since <= c['created_at_ms'] <= time.time_ns() // 1_000_000:
                    event['command_created_ms'] = c['created_at_ms']
                    event['command_title'] = command
            elif c['kind'] == 'updated':
                event['matching_command_ms'] = c['created_at_ms']
                event['command_title'] = command
        changes.append((c['native_id'], event))
    save_page('phone', before, after, changes)
    return 1 if before is not None and page['state'] == 'unchanged' else 0


def consume(source, fetch_page):
    delay = 2
    while True:
        try:
            pause = fetch_page(cursor(source))
            delay = 2
        except READ_FAILURES as exc:
            # Log only a component/status label; no task text, credential or device identifier.
            LOG.warning('%s feed unavailable (%s)', source, safe_reason(exc))
            pause, delay = delay, min(delay * 2, 120)
        if pause:
            time.sleep(pause)


def safe_reason(exc):
    msg = str(exc)
    return msg if re.fullmatch(r'[a-z][a-z0-9_]{1,80}', msg) else 'relay_request_failed'


def native_task_write(method, body):
    status, _, data = gateway.fetch(wb.API, method, '/v1/integrations/rayneo/tasks',
                                    headers={'Authorization': 'Bearer ' + gateway.read_token(wb.KEY),
                                             'X-RayNeo-Import-Token': gateway.read_token(IMPORT_KEY),
                                             'Content-Type': 'application/json'},
                                    body=json.dumps(body, ensure_ascii=False).encode(), timeout=8)
    try:
        obj = json.loads(data)
    except ValueError as exc:
        raise gateway.DeviceError('workbench_invalid_task_response', 502) from exc
    if status not in (200, 201):
        reason = obj.get('error') if isinstance(obj, dict) else None
        code = reason.get('code') if isinstance(reason, dict) else None
        if status == 409 and reason == 'version_conflict':
            code = reason  # Canonical 0.9.7 REST returns this code directly.
        valid_code = isinstance(code, str) and re.fullmatch(r'[a-z][a-z0-9_]{0,64}', code)
        raise gateway.DeviceError('workbench_' + code if valid_code else 'workbench_http_' + str(status), status)
    return obj.get('data', obj)


def proposed_domain(title):
    # Honor a stated list before guessing from the words describing the work.
    category = re.search(
        r'(?:^|[，,。；;：:\n])\s*(?:请)?(?:帮我)?(?:新增|新建|添加|记一条|加一条)?\s*'
        r'(学习|项目|生活)\s*(?:待办|任务|[：:])'
        r'|(?:归入|放入|归到|放到|记到|加入|放进|添加到|加到)\s*(学习|项目|生活)\s*(?:待办|任务|分类|清单)'
        r'|(?:^|[，,。；;：:\n])\s*(?:分类|类别)\s*[为是：:]\s*(学习|项目|生活)(?=$|[，,。；;：:\s])',
        title)
    if category:
        name = next(item for item in category.groups() if item)
        return {'学习': 'study', '项目': 'project', '生活': 'life'}[name]
    if re.search('复习|作业|背诵|笔记|备考|上课|整理错题|学习', title):
        return 'study'
    if re.search('部署|提交代码|项目|修复程序|代码评审', title):
        return 'project'
    return 'life'


def native_due(row):
    if row.get('native_due_state') == 'unset' and 'native_due_ms' not in row:
        return None
    value = row.get('native_due_ms')
    if row.get('native_due_state') == 'set' and type(value) is int and 0 <= value <= 253402300799999:
        return value
    return UNOBSERVED


def confirmed_due(profile, native_id):
    with database() as db:
        row = db.execute('SELECT due_ms FROM native_due_observations WHERE profile=? AND native_id=?',
                         (profile, native_id)).fetchone()
    return row[0] if row else UNOBSERVED


def remember_due(profile, native_id, due, *, initial=False):
    with database() as db:
        db.execute('''INSERT INTO native_due_observations VALUES (?,?,?) ON CONFLICT(profile,native_id) ''' +
                   ('DO NOTHING' if initial else 'DO UPDATE SET due_ms=excluded.due_ms'), (profile, native_id, due))


def first_native_create(profile, row):
    native_id = row['native_id']
    body = {'native_id': native_id, 'title': row['title'], 'status': row['native_status'],
            'domain': proposed_domain(row['title']), 'source_type': row['source_type'],
            'operation_id': 'native-create-' + native_id}
    due = native_due(row)
    if due is not UNOBSERVED and due is not None:
        body['due_ms'] = due
    with database() as db:
        db.execute('INSERT OR IGNORE INTO native_creates VALUES (?,?,?)',
                   (profile, native_id, json.dumps(body, ensure_ascii=False)))
        raw, = db.execute('SELECT body FROM native_creates WHERE profile=? AND native_id=?', (profile, native_id)).fetchone()
    return json.loads(raw)


def recover_long_title(current, row, patch, due_changed, due):
    """Recognize an already committed long rename by replaying an older CAS receipt."""
    title = patch.get('title', '')
    if len(title) <= 240:
        return False
    meta = current.get('metadata') or {}
    voice = meta.get('rayneo_voice_list')
    key = 'rayneo_voice_current_title' if voice is not None else 'rayneo_native_current_title'
    if meta.get(key) != title:
        return False
    # Manually changing the canonical title preserves metadata in 0.9.7. Check
    # both the current projection and the exact commit before trusting that text.
    short = current.get('display_title')
    if (meta.get('rayneo_native_id') != row['native_id'] or current.get('title') != short
            or not isinstance(short, str) or not 1 <= len(short) <= 32 or current['version'] < 2):
        raise gateway.DeviceError('rayneo_todo_concurrent_change', 409)
    if voice is not None:
        if (not isinstance(voice, dict) or voice.get('source') != short or voice.get('title') != short
                or meta.get('rayneo_source_type') != 'voiceAssistant' or row['source_type'] != 'voiceAssistant'):
            raise gateway.DeviceError('rayneo_todo_concurrent_change', 409)
    elif wb.task_view({'title': title})['title'] != short:
        raise gateway.DeviceError('rayneo_todo_concurrent_change', 409)
    # With an obsolete expected_version an unknown operation cannot write. The
    # importer can return success only for this exact previously committed body.
    prior = {**patch, 'expected_version': current['version'] - 1}
    candidates = [prior]
    if due_changed and current.get('due_ms', UNOBSERVED) == due:
        candidates.append({**prior, 'due_ms': due})
    for candidate in candidates:
        try:
            receipt = native_task_write('PATCH', {**candidate, 'operation_id': 'native-patch-' + digest(candidate)})
        except gateway.DeviceError as exc:
            if str(exc) == 'workbench_version_conflict':
                continue
            raise
        if isinstance(receipt, dict) and all(k in receipt and receipt[k] == current.get(k, UNOBSERVED)
                                             for k in ('id', 'version', 'title', 'display_title', 'status', 'due_ms')):
            return True
    raise gateway.DeviceError('rayneo_todo_concurrent_change', 409)


def count_due_tasks(task_id, day):
    def head():
        result = wb.workbench(wb.MEMORY, {'action':'task_changes', 'compact':True})
        value = result.get('next_cursor') if isinstance(result, dict) else None
        if type(value) is not int:
            raise gateway.DeviceError('workbench_command_list_incomplete', 503)
        return value

    before = head()
    params = {'due_on_local_date': day.isoformat(), 'status':'open', 'limit':50}
    seen, cursor = set(), {}
    deadline = time.monotonic() + 24
    while True:
        page = wb.task_list({**params, **cursor})
        rows = page.get('tasks')
        if not isinstance(rows, list) or type(page.get('complete')) is not bool:
            raise gateway.DeviceError('workbench_command_list_incomplete', 503)
        for item in rows:
            key = item.get('id') if isinstance(item, dict) else None
            if not isinstance(key, str) or not key or key in seen:
                raise gateway.DeviceError('workbench_command_list_incomplete', 503)
            seen.add(key)
        if page['complete'] and page.get('next_cursor') is None:
            if cursor and head() != before:
                raise gateway.DeviceError('workbench_command_list_changed', 503)
            return len(seen - {task_id})
        following = page.get('next_cursor')
        if (not rows or not isinstance(following, dict) or following.get('before_id') != rows[-1]['id']
                or type(following.get('before_ms')) is not int or time.monotonic() > deadline):
            raise gateway.DeviceError('workbench_command_list_incomplete', 503)
        cursor = following


def answer_native_command(event, row, link):
    created = event.get('command_created_ms')
    native_id, task_id = row['native_id'], link['task_id']
    command = event.get('command_title', TODAY_COMMAND)
    if (event['kind'] != 'created' or type(created) is not int or created != row.get('created_at_ms')
            or command not in (TODAY_COMMAND,*school.COMMANDS) or row['title'] != command
            or row['native_status'] != 'open' or task_id != 'rayneo-task-' + native_id):
        return None
    profile = event['profile_key']
    with database() as db:
        first = db.execute('SELECT body FROM native_creates WHERE profile=? AND native_id=?', (profile,native_id)).fetchone()
        saved = db.execute('SELECT reply FROM native_command_results WHERE profile=? AND native_id=?', (profile,native_id)).fetchone()
    if not first:
        return None
    initial = json.loads(first[0])
    if initial.get('title') != command or initial.get('source_type') != row['source_type']:
        return None
    # task_detail independently verifies the canonical import actor, action and native ID.
    task = wb.task_detail({'task_id': task_id})['task']
    if task.get('rayneo_source_type') != row['source_type'] or task['status'] != 'open':
        return None
    if task['version'] != 1:
        if not saved or task['title'] != saved[0] or task.get('body') != command:
            return None
    elif task.get('original_title') != command or task.get('body') not in ('', command):
        return None
    def check_current_command():
        fresh = gateway.read_records('/v1/todo-native-row', {'profile_key':profile, 'native_id':native_id})
        if any(fresh.get(k) != row.get(k) for k in ('profile_key','native_id','created_at_ms','source_type','native_status','title')):
            raise gateway.DeviceError('rayneo_command_input_changed', 409)
    if saved:
        reply = saved[0]
    else:
        if command == TODAY_COMMAND:
            when = datetime.fromtimestamp(created / 1000, BEIJING)
            count = count_due_tasks(task_id, when.date())
            reply = f'{when:%m-%d %H:%M:%S} 到期未完成 {count} 项'
        elif command == school.NEXT:
            reply = school.short_reply(school.next_class())
        else:
            check_current_command()
            mode = 'enable' if command == school.ENABLE else 'disable'
            config = school_bells.settings(mode,command_id=digest(profile,native_id),requested_ms=created)
            reply = '已开启每节下课提醒' if config['enabled'] else '已关闭下课提醒'
        with database() as db:
            db.execute('INSERT OR IGNORE INTO native_command_results VALUES (?,?,?)', (profile,native_id,reply))
            reply, = db.execute('SELECT reply FROM native_command_results WHERE profile=? AND native_id=?',
                                (profile,native_id)).fetchone()
    check_current_command()
    answer = wb.update_task({'task_id':task_id, 'expected_version':1, 'title':reply, 'body':command,
                             'request_id':'native-today-' + digest(profile,native_id)})
    result = answer['task']
    if result.get('id') != task_id or result.get('title') != reply or result.get('version') != 2:
        raise gateway.DeviceError('workbench_command_reply_unconfirmed', 502)
    return result


def import_phone(native_id, event):
    phone_cursor = cursor('phone')
    if not phone_cursor or event['profile_key'] != phone_cursor['profile_key']:
        raise gateway.DeviceError('rayneo_profile_changed', 409)
    link = todo_link(native_id=native_id)
    if not link and event['kind'] != 'created' and not baseline_active(event['profile_key']):
        return
    task_id = link['task_id'] if link else 'rayneo-task-' + native_id
    reference = '[NX1-' + hashlib.sha256(task_id.encode()).hexdigest()[:10] + ']'
    with todo_sync_guard(task_id) as acquired:
        if not acquired:
            raise gateway.DeviceError('workbench_task_sync_busy', 409)
        row = gateway.read_records('/v1/todo-native-row', {'profile_key': event['profile_key'], 'native_id': native_id})
        if row.get('profile_key') != event['profile_key']:
            raise gateway.DeviceError('rayneo_profile_changed', 409)
        if (row.get('native_id') != native_id or row.get('native_status') not in ('open', 'done')
                or row.get('source_type') not in ('manual', 'voiceAssistant') or not row.get('title')):
            raise gateway.DeviceError('rayneo_native_row_unconfirmed', 409)
        if not link and event['kind'] != 'created' and row['native_status'] != 'open':
            return  # Historical completed rows remain history; a later reopen is importable.
        link = todo_link(native_id=native_id)
        if row.get('reference') and (not link or row['reference'] != link['reference']):
            raise gateway.DeviceError('rayneo_waiting_for_binding', 409)
        native_title, native_status = row['title'], row['native_status']
        task = None
        if not link:
            first = first_native_create(event['profile_key'], row)
            task = native_task_write('POST', first)
            if task.get('id') != task_id or type(task.get('version')) is not int:
                raise gateway.DeviceError('workbench_invalid_task_response', 502)
            if 'due_ms' in first:
                if task.get('due_ms', UNOBSERVED) != first['due_ms']:
                    raise gateway.DeviceError('workbench_invalid_task_response', 502)
                remember_due(event['profile_key'], native_id, first['due_ms'], initial=True)
            remember_todo_link(task_id, native_id, reference, task['version'], first['title'], first['status'])
            link = todo_link(native_id=native_id)
            if not link:
                raise gateway.DeviceError('rayneo_todo_binding_conflict', 409)
        if link:
            if link['task_id'] != task_id or link['reference'] != reference:
                raise gateway.DeviceError('rayneo_todo_binding_conflict', 409)
            changes = {}
            for key, val in (('title', native_title), ('status', native_status)):
                if link[key] != val:
                    changes[key] = val
            due = native_due(row)
            prior_due = confirmed_due(event['profile_key'], native_id) if due is not UNOBSERVED else UNOBSERVED
            due_changed = due is not UNOBSERVED and due != prior_due and (due is not None or prior_due is not UNOBSERVED)
            answered = answer_native_command(event, row, link) if 'command_created_ms' in event else None
            if not answered and not changes and not due_changed and row.get('reference') == reference:
                return
            current = answered or (wb.active_task(task_id, allowed_statuses=('open', 'done')) if changes or due_changed or not task else task)
            projected = {'title': wb.task_view(current)['title'], 'status': current['status']}
            body = {'native_id': native_id, 'task_id': task_id, 'expected_version': current['version'], **changes}
            if recover_long_title(current, row, body, due_changed, due):
                del changes['title']
                del body['title']
            # A native title can be longer than the canonical list projection. Compare it
            # with the full title as well when recovering a committed write after a timeout.
            if any(projected[k] not in (link[k], val) and current[k] not in (link[k], val)
                   for k, val in changes.items()):
                raise gateway.DeviceError('rayneo_todo_concurrent_change', 409)
            needs_patch = any(v not in (projected[k], current[k]) for k, v in changes.items())
            if due_changed:
                if 'due_ms' not in current:
                    raise gateway.DeviceError('workbench_invalid_task_response', 502)
                if current['due_ms'] != due:
                    # An initial nonempty observation can fill an empty canonical date.
                    # Preserve an independent edit made since the two last agreed.
                    if current['due_ms'] != (None if prior_due is UNOBSERVED else prior_due):
                        raise gateway.DeviceError('rayneo_todo_concurrent_change', 409)
                    body['due_ms'] = due
                    needs_patch = True
            body['operation_id'] = 'native-patch-' + digest(body)
            task = native_task_write('PATCH', body) if needs_patch else current
        if task.get('id') != task_id or type(task.get('version')) is not int:
            raise gateway.DeviceError('workbench_invalid_task_response', 502)
        if due_changed:
            if task.get('due_ms', UNOBSERVED) != due:
                raise gateway.DeviceError('workbench_invalid_task_response', 502)
            remember_due(event['profile_key'], native_id, due)
        remember_todo_link(task_id, native_id, reference, task['version'], native_title, native_status)
        # Confirm the same stable ID on the phone. This also applies any canonical short-title projection.
        sync_out = {'task_id': task_id, 'request_id': 'native-bind-' + digest(task_id, task['version']),
                    'expected_profile': event['profile_key']}
        result = wb.sync_current_todo(sync_out, time.monotonic() + wb.RELAY_SYNC_SECONDS, background=True)
        if result.get('state') != 'synced_to_official_app' or result.get('native_id') != native_id:
            raise gateway.DeviceError(result.get('error', 'rayneo_todo_state_unconfirmed'), 409)


_LOCAL_PEER_CACHE = {'at': -60.0, 'active': False}


def relay_mode():
    mode = os.environ.get('NX1_TODO_RELAY_MODE', 'cloud').strip().lower()
    return mode if mode in ('cloud', 'local_first', 'auto_local_first') else 'cloud'


def phone_local_bridge_status():
    try:
        info = gateway.read_records('/v1/local-todo/status', timeout=4)
    except gateway.DeviceError as exc:
        return {'available': False, 'error': safe_reason(exc)}
    if not isinstance(info, dict) or info.get('mode') != 'phone_local_first':
        return {'available': False, 'error': 'local_todo_status_invalid'}
    return {'available': True, **info}


def phone_local_peer_active():
    now = time.monotonic()
    if now - _LOCAL_PEER_CACHE['at'] < 10.0:
        return _LOCAL_PEER_CACHE['active']
    info = phone_local_bridge_status()
    active = bool(
        info.get('available') is True
        and info.get('active') is True
        and info.get('paused') is False
        and (info.get('last_peer_pull_ms') is not None or info.get('last_peer_push_ms') is not None)
    )
    _LOCAL_PEER_CACHE.update(at=now, active=active)
    return active


def local_first_owns_event(source, event):
    mode = relay_mode()
    if mode == 'cloud':
        return False
    if source == 'phone' and 'command_created_ms' in event:
        return False
    if mode == 'local_first':
        return True
    return phone_local_peer_active()


def deliver(source, entity, event):
    if local_first_owns_event(source, event):
        LOG.info('yielding %s todo relay to phone_local_first hub', source)
        return
    if source == 'phone':
        return import_phone(entity, event)
    if baseline_revision(entity, event):
        return
    if event['deleted']:
        # There is no supported, verified non-destructive mirror of deletion on the glasses.
        raise gateway.DeviceError('rayneo_deletion_requires_review', 409)
    baseline = cursor('phone')
    if baseline is None:
        raise gateway.DeviceError('rayneo_initial_baseline_pending', 503)
    # A disconnected phone is a retryable queue condition. Check the cheap, read-only
    # device endpoint before reserving an operation that might otherwise remain ambiguous.
    try:
        online = gateway.read_records('/v1/status', timeout=4).get('online')
    except gateway.DeviceError as exc:
        if str(exc) == 'device_offline_or_timeout':
            raise gateway.DeviceError('device_unreachable_before_todo_write',503) from exc
        raise
    if online is not True:
        raise gateway.DeviceError('device_offline', 503)
    result = wb.task_sync_rayneo({'task_id': entity, 'request_id': 'canonical-' + digest(entity, event['version']),
                                  'expected_profile': baseline['profile_key']},background=True)
    if result.get('state') != 'synced_to_official_app' or result.get('title_mode') != 'plain':
        raise gateway.DeviceError(result.get('error', 'rayneo_todo_state_unconfirmed'), 409)


def run_one():
    with database() as db:
        job = db.execute('''SELECT source,entity,ticket,event,attempts FROM task_queue
                          WHERE due>=0 AND due<=? ORDER BY due,rowid LIMIT 1''', (time.time(),)).fetchone()
    if not job:
        return False
    source, entity, ticket, event, attempts = job
    try:
        deliver(source, entity, json.loads(event))
    except READ_FAILURES as exc:
        reason = safe_reason(exc)
        hold = reason in ('rayneo_todo_concurrent_change', 'rayneo_todo_binding_conflict',
                          'rayneo_profile_changed', 'rayneo_todo_profile_changed', 'rayneo_todo_bound_id_missing',
                          'rayneo_deletion_requires_review', 'workbench_task_not_active',
                          'workbench_completed_todo_not_managed')
        due = -1 if hold else time.time() + min(900, 10 * 2 ** min(attempts, 7))
        with database() as db:
            db.execute('''UPDATE task_queue SET attempts=attempts+1,due=?,error=?
                        WHERE source=? AND entity=? AND ticket=?''', (due, reason, source, entity, ticket))
        LOG.warning('%s task deferred (%s)', source, reason)
    else:
        with database() as db:
            db.execute('DELETE FROM task_queue WHERE source=? AND entity=? AND ticket=?', (source, entity, ticket))
    return True


def main():
    initialize()
    logging.basicConfig(level=logging.INFO)
    feeds = (('phone', phone_feed),) if relay_mode() == 'local_first' else (('canonical', canonical_feed), ('phone', phone_feed))
    for name, feed in feeds:
        Thread(target=consume, args=(name, feed), daemon=True).start()
    Thread(target=school_bells.run, name='school-bells', daemon=True).start()
    while True:
        WAKE.clear()
        if not run_one():
            WAKE.wait(10)


if __name__ == '__main__':
    main()
