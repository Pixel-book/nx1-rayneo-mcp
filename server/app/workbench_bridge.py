"""Use the existing Yorozuya v2 MCP and its device notification scheduler."""

from server_config import CONFIG_ROOT

from datetime import date, datetime, time as midnight, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import time
from zoneinfo import ZoneInfo


KEY = Path(os.environ.get('NX1_WORKBENCH_KEY_FILE', str(CONFIG_ROOT / 'yorozuya-token')))
DEVICE = Path(os.environ.get('NX1_WORKBENCH_DEVICE_FILE', str(CONFIG_ROOT / 'yorozuya-device')))
API = int(os.environ.get('NX1_WORKBENCH_PORT', '18806'))
MEMORY = 'workbench_memory_and_tasks'
NOTIFY = 'workbench_recall_and_devices'
CONTEXT = {'application': 'NX1 Android Device MCP', 'device': 'BLUEFOX NX1', 'surface': 'agent'}
TODO_UNCERTAIN = {'submission_in_progress_or_interrupted', 'rayneo_todo_write_unconfirmed',
                  'rayneo_virtual_display_unavailable', 'device_offline_or_timeout', 'rayneo_todo_state_unconfirmed',
                  'rayneo_field_readback_unconfirmed', 'rayneo_main_activity_changed', 'device_result_invalid'}
RELAY_SYNC_SECONDS = 70


def available():
    return KEY.is_file()


def local_todo_status():
    """Read privacy-safe phone-local bidirectional todo hub status without exposing task text."""
    from gateway import DeviceError, read_records

    try:
        info = read_records('/v1/local-todo/status', timeout=4)
    except DeviceError as exc:
        return {'available': False, 'error': str(exc)}
    if not isinstance(info, dict) or info.get('mode') != 'phone_local_first':
        return {'available': False, 'error': 'local_todo_status_invalid'}
    return {'available': True, **info}


def workbench(tool, args, *, timeout=5.0):
    from gateway import DeviceError, fetch, read_token, rpc_result

    body = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
        'name': tool, 'arguments': {**args, 'client_context': CONTEXT}}}
    upstream = fetch(API, 'POST', '/mcp', body=json.dumps(body, ensure_ascii=False).encode(), headers={
        'Authorization': 'Bearer ' + read_token(KEY), 'Content-Type': 'application/json',
        'Accept': 'application/json, text/event-stream'}, timeout=timeout)
    if upstream[0] != 200:
        raise DeviceError('workbench_http_' + str(upstream[0]), upstream[0])
    result = rpc_result(upstream, 1)
    if not result:
        raise DeviceError('workbench_unexpected_response', 502)
    raw = result.get('structuredContent')
    if raw is None:
        content = next((v.get('text') for v in result.get('content', []) if v.get('type') == 'text'), '')
        raw = json.loads(content)
    if isinstance(raw, dict) and (raw.get('error') is not None or result.get('isError')):
        error = raw.get('error') or {}
        code = error.get('code') if isinstance(error, dict) else None
        raise DeviceError('workbench_' + (code if isinstance(code, str) else 'operation_failed'), 409)
    return raw['data'] if isinstance(raw, dict) and 'data' in raw else raw


def source_id():
    from gateway import DeviceError

    if not DEVICE.is_file():
        raise DeviceError('nx1_workbench_device_not_bound', 409)
    device = DEVICE.read_text(encoding='ascii').strip()
    if not re.fullmatch(r'[A-Za-z0-9_.:-]{8,96}', device):
        raise DeviceError('nx1_workbench_device_not_bound', 409)
    return device


def task_view(row):
    view = {k: row.get(k) for k in ('id', 'kind', 'domain', 'subject', 'status', 'due_ms', 'version')}
    title = row.get('display_title')
    if not title and isinstance(row.get('title'), str):
        # Older canonical responses only contain the full title. Mirror its display rule.
        first = re.split(r"[\r\n]+|(?<=[。！？!?；;])\s*|(?<=\.)\s+", row['title'].strip(), maxsplit=1)[0]
        line = " ".join(first.split())
        title = line if len(line) <= 32 else line[:31] + '…'
    view['title'] = title
    return view


def task_detail(args):
    from operation_store import todo_sync_status

    row = active_task(args['task_id'], allowed_statuses=('open', 'done'))
    task = {**task_view(row), 'original_title': row.get('title'), 'body': row.get('body', '')}
    metadata = row.get('metadata') or {}
    native_id = metadata.get('rayneo_native_id')
    created = metadata.get('created_source')
    if (isinstance(native_id, str) and re.fullmatch('[1-9][0-9]{0,19}', native_id)
            and row['id'] == 'rayneo-task-' + native_id and isinstance(created, dict)
            and created.get('role') == 'ai' and created.get('actor_id') == 'integration:nx1-rayneo'
            and created.get('action') == 'rayneo_task_import' and created.get('verified_application') == 'RayNeo'
            and metadata.get('rayneo_source_type') in ('manual', 'voiceAssistant')):
        task['rayneo_source_type'] = metadata['rayneo_source_type']
    for source, field in (('rayneo_voice_original_title', 'first_spoken_text'),
                          ('rayneo_voice_current_title', 'latest_spoken_text')):
        value = metadata.get(source)
        if (task.get('rayneo_source_type') == 'voiceAssistant' and isinstance(value, str) and value
                and value not in (task['original_title'], task['body'], task.get('first_spoken_text'))):
            task[field] = value
    return {'source': '万事屋 v2', 'task': task,
            'rayneo_sync': todo_sync_status(row['id'], row['version'])}


def task_list(args):
    from gateway import DeviceError

    limit = args.get('limit', 10)
    status = args.get('status', 'open')
    if status not in ('open', 'done'):
        raise DeviceError('invalid_workbench_task_status', 400)
    origin = args.get('rayneo_source_type')
    if 'rayneo_source_type' in args and origin not in ('voiceAssistant', 'manual'):
        raise DeviceError('invalid_rayneo_task_source', 400)
    on_date = args.get('due_on_local_date')
    if on_date:
        try:
            day = date.fromisoformat(on_date)
            zone = ZoneInfo('Asia/Shanghai')
            start = int(datetime.combine(day, midnight.min, zone).timestamp() * 1000)
            end = int(datetime.combine(day + timedelta(days=1), midnight.min, zone).timestamp() * 1000)
        except (ValueError, OverflowError) as exc:
            raise DeviceError('invalid_workbench_local_date', 400) from exc
    before = args.get('before_ms'), args.get('before_id')
    if (before[0] is None) != (before[1] is None):
        raise DeviceError('invalid_workbench_cursor', 400)
    query = {'domain': args['domain']} if 'domain' in args else {}
    if before[0] is not None:
        query.update(before_ms=before[0], before_id=before[1])
    filters = {'due_from_ms': start, 'due_until_ms': end} if on_date else {}
    if origin is not None:
        filters['rayneo_source_type'] = origin
    task_page = None
    try:
        task_page = workbench(MEMORY, {**query, **filters, 'action': 'list_tasks', 'status': status, 'limit': limit})
    except DeviceError as exc:
        if str(exc) != 'workbench_invalid_arguments':
            raise
        if origin is not None:
            raise DeviceError('workbench_source_filter_unavailable', 503) from exc
        # Servers through 0.9.6 reject list_tasks. Continue with their original mixed-record cursor.
        page_size = 100
        while True:
            try:
                page = workbench(MEMORY, {**query, 'action': 'browse_virtual_folder', 'view': 'recent',
                                          'compact': True, 'limit': page_size})
                break
            except DeviceError as old_error:
                if str(old_error) != 'result_too_large' or page_size == 1:
                    raise
                page_size = max(1, page_size // 2)
    else:
        if not isinstance(task_page, dict) or type(task_page.get('has_more')) is not bool:
            raise DeviceError('workbench_invalid_page', 502)
        if origin is not None and task_page.get('rayneo_source_type') != origin:
            raise DeviceError('workbench_source_filter_unavailable', 503)
        page_size = limit
        page = task_page.get('tasks')
    if not isinstance(page, list) or len(page) > page_size:
        raise DeviceError('workbench_invalid_page', 502)
    tasks = []
    read = 0
    for row in page:
        if not isinstance(row, dict):
            raise DeviceError('workbench_invalid_page', 502)
        key = row.get('last_content_updated_ms'), row.get('id')
        if type(key[0]) is not int or not isinstance(key[1], str) or not key[1] or (before[0] is not None and key >= before):
            raise DeviceError('workbench_invalid_cursor_order', 502)
        before = key
        read += 1
        due = row.get('due_ms')
        if row.get('kind') != 'task' or row.get('deleted') or row.get('status') != status:
            continue
        if on_date and (type(due) is not int or not start <= due < end):
            continue
        tasks.append(task_view(row))
        if len(tasks) == limit:
            break
    complete = read == len(page) and len(page) < page_size
    if task_page is not None:
        complete = not task_page['has_more']
        if len(tasks) != len(page) or (not complete and not tasks):
            raise DeviceError('workbench_invalid_page', 502)
    cursor = None if complete else {'before_ms': before[0], 'before_id': before[1]}
    if task_page is not None and cursor != task_page.get('next_cursor'):
        raise DeviceError('workbench_invalid_cursor_order', 502)
    result = {'source': '万事屋 v2', 'timezone': 'Asia/Shanghai', 'tasks': tasks,
              'complete': complete, 'next_cursor': cursor}
    if origin is not None:
        result['rayneo_source_type'] = origin
    return result


def create_task(args):
    item_id = 'nx1-task-' + hashlib.sha256(args['request_id'].encode('ascii')).hexdigest()[:32]
    item = {'id': item_id, 'title': args['title'], 'domain': args['domain'], 'space': 'ai_summary'}
    for field in ('due_ms', 'body', 'subject'):
        if field in args:
            item[field] = args[field]
    data = workbench(MEMORY, {'action': 'upsert_task', 'item': item,
                              'task_request': args['task_request'],
                              'operation_id': args['request_id'], 'expected_version': 0})
    return {'source': '万事屋 v2', 'task': task_view(data)}


def update_task(args):
    from gateway import DeviceError

    changes = {key: args[key] for key in ('title', 'status', 'domain', 'body') if key in args}
    if not changes:
        raise DeviceError('workbench_task_update_empty', 400)
    data = workbench(MEMORY, {'action': 'patch_task', 'item_id': args['task_id'], 'task_patch': changes,
                              'expected_version': args['expected_version'], 'operation_id': args['request_id']})
    if not isinstance(data, dict) or data.get('id') != args['task_id'] or type(data.get('version')) is not int:
        raise DeviceError('workbench_invalid_task_response', 502)
    return {'source': '万事屋 v2', 'task': task_view(data)}


def calendar(args):
    from gateway import DeviceError

    if not 0 < args['to_ms'] - args['from_ms'] <= 31 * 86400000:
        raise DeviceError('calendar_window_must_be_at_most_31_days', 400)
    data = workbench(MEMORY, {'action': 'list_calendar_events', **args})
    allowed = ('id', 'title', 'domain', 'start_ms', 'end_ms', 'timezone', 'reminders_enabled', 'occurrence_start_ms')
    return {'source': '万事屋 v2', 'events': [{k: row.get(k) for k in allowed} for row in data]}


def active_task(task_id, *, allowed_statuses=('open',)):
    from gateway import DeviceError

    task = workbench(MEMORY, {'action': 'read_item', 'item_id': task_id})
    if (not isinstance(task, dict) or task.get('id') != task_id or task.get('kind') != 'task'
            or task.get('deleted') or task.get('status') not in allowed_statuses):
        raise DeviceError('workbench_task_not_active', 409)
    return task


def native_todo_matches(row, title, reference, status):
    return (isinstance(row, dict) and (row.get('official_app_readback') is True or
            (row.get('official_cache_readback') is True and row.get('readback_source') == 'official_todo_cache'))
            and row.get('reference') == reference and row.get('native_status') == status
            and row.get('title_mode') == 'plain' and row.get('title') == title
            and isinstance(row.get('native_id'), str) and bool(re.fullmatch(r'[0-9]{1,24}', row['native_id'])))


def read_todo_confirmation(title, reference, status, *, timeout):
    from gateway import read_records

    row = read_records('/v1/todo-state', {'reference': reference, 'readback': 'cache'}, timeout=timeout)
    if native_todo_matches(row, title, reference, status):
        return {k: row[k] for k in ('native_status', 'title', 'native_id', 'title_mode', 'official_app_readback',
                                    'official_cache_readback', 'readback_source', 'cache_observed_at_ms') if k in row}
    return None


def canonical_todo_unchanged(task, deadline):
    from gateway import DeviceError

    remaining = deadline - time.monotonic() - 1
    if remaining < .5:
        return False
    try:
        current = workbench(MEMORY, {'action': 'read_item', 'item_id': task['id']}, timeout=min(3.0, remaining))
    except (DeviceError, ValueError):
        return False
    return (isinstance(current, dict) and current.get('id') == task['id'] and current.get('kind') == 'task'
            and not current.get('deleted') and type(current.get('version')) is int and current['version'] == task['version']
            and current.get('status') == task['status'] and current.get('title') == task['title']
            and task_view(current)['title'] == task_view(task)['title'] and time.monotonic() < deadline)


def bound_rename_observation(task, payload, deadline):
    from gateway import DeviceError, read_records

    remaining = deadline - time.monotonic() - 4
    if remaining < 5:
        return None
    key = {'profile_key': payload['expected_profile'], 'native_id': payload['native_id']}
    try:
        row = read_records('/v1/todo-native-row', key, timeout=min(5.0, remaining))
    except (DeviceError, ValueError):
        return None
    # This endpoint only projects eligible rows from a fresh, complete official snapshot.
    if (not isinstance(row, dict) or any(row.get(k) != v for k, v in key.items())
            or row.get('reference') != payload['reference'] or row.get('native_status') != task['status']
            or row.get('source_type') not in ('manual', 'voiceAssistant')
            or type(row.get('observed_at_ms')) is not int or row['observed_at_ms'] <= 0
            or row.get('title') not in (payload['expected_native']['title'], payload['title'])
            or not canonical_todo_unchanged(task, deadline)):
        return None
    return {'native_id': row['native_id'], 'reference': row['reference'], 'native_status': row['native_status'],
            'title': row['title'], 'title_mode': 'plain', 'official_cache_readback': True,
            'official_app_readback': False, 'readback_source': 'official_todo_cache',
            'cache_observed_at_ms': row['observed_at_ms']}


def confirmed_todo_readback(task, payload, observed):
    return {**observed, 'state': 'synced_to_official_app', 'reference': payload['reference'],
            'workbench_task_id': task['id'], 'workbench_version': task['version'], 'workbench_status': task['status'],
            'reconciled_by_readback': True, 'glasses_confirmation': 'unobserved'}


def reconcile_todo(task, payload, result, deadline):
    from gateway import DeviceError

    if result.get('state') != 'unconfirmed':
        return result
    expected = payload.get('expected_native')
    same_status = expected and expected['status'] == task['status']
    bound_rename = same_status and expected['title'] != payload['title']
    legacy_editor = result.get('error') == 'rayneo_todo_editor_not_observed'
    exact_binding = same_status and payload.get('expected_profile') and payload.get('native_id')
    if not uncertain_todo_result(result.get('error')) and not (legacy_editor and exact_binding):
        return result
    if exact_binding and (bound_rename or legacy_editor):
        # A transport timeout can leave a running phone edit. Reconcile it by exact account,
        # stable ID and canonical revision, without re-entering any editor.
        observed = bound_rename_observation(task, payload, deadline)
        if observed and observed['title'] == payload['title']:
            return confirmed_todo_readback(task, payload, observed)
        return result
    if bound_rename and result.get('error') == 'rayneo_field_readback_unconfirmed':
        return result
    # Leave three seconds for the local canonical re-read and one for the durable receipt/response.
    timeout = min(22.0, deadline - time.monotonic() - 4)
    if timeout < 5:
        return result
    try:
        observed = read_todo_confirmation(payload['title'], payload['reference'], task['status'],
                                          timeout=timeout)
    except (DeviceError, ValueError):
        return result
    if (observed is None or ('native_id' in payload and observed['native_id'] != payload['native_id'])
            or not canonical_todo_unchanged(task, deadline)):
        return result
    return confirmed_todo_readback(task, payload, observed)


def uncertain_todo_result(reason):
    return isinstance(reason,str) and (reason in TODO_UNCERTAIN or reason.startswith('rayneo_rename_recovery_'))


def task_sync_rayneo(args, *, background=False):
    from operation_store import todo_sync_guard

    deadline = time.monotonic() + (RELAY_SYNC_SECONDS if background else 34)
    with todo_sync_guard(args['task_id']) as acquired:
        if not acquired:
            return {'state': 'unconfirmed', 'error': 'workbench_task_sync_busy', 'retryable': True}
        return sync_current_todo(args, deadline, background=background)


def sync_current_todo(args, deadline, *, background=False):
    from gateway import DeviceError, RECORDS_KEY, RECORDS_PORT, private_fetch
    from operation_store import (BOUND_RENAME_ERRORS, bind_todo_request, bound_phone_profile, finish, previous_todo_sync, remember_todo_link,
                                 reserve, reserve_bound_rename_retry, todo_link)

    task = active_task(args['task_id'], allowed_statuses=('open', 'done'))
    # Use the durable canonical task ID as well as the MCP request ID to prevent a retry with a new request ID.
    stable = hashlib.sha256(task['id'].encode('utf-8')).hexdigest()
    reference = '[NX1-' + stable[:10] + ']'
    version = task['version']
    if type(version) is not int or version < 1:
        raise DeviceError('workbench_task_version_invalid', 502)
    base_id = 'rayneo-todo:' + stable
    link = todo_link(task_id=task['id'])
    managed = link is not None or previous_todo_sync(base_id)
    status = task['status']
    if status == 'done' and not managed:
        raise DeviceError('workbench_completed_todo_not_managed', 409)
    identity = base_id + ':plain:v' + str(version)
    historical = bind_todo_request(args['request_id'], task['id'], identity)
    if historical is not None:
        return historical
    target = {'task_id': task['id'], 'request_id': identity, 'version': version}
    validate = {'title': task_view(task)['title'], 'reference': reference,
                'previously_synced': managed, 'title_mode': 'plain'}
    profile = args.get('expected_profile') or bound_phone_profile()
    if profile:
        validate['expected_profile'] = profile
    if link:
        validate.update(native_id=link['native_id'], expected_native={'title': link['title'], 'status': link['status']})
    if managed:
        validate['desired_status'] = status
    prewrite = ('rayneo_ui_not_ready', 'rayneo_recording_in_use', 'rayneo_live_captions_in_use',
                'rayneo_capture_session_in_use', 'rayneo_recording_state_unavailable',
                'rayneo_todo_editor_in_use', 'rayneo_todo_cache_expired', 'rayneo_todo_cache_unavailable',
                'rayneo_field_precondition_failed', 'rayneo_field_not_unique',
                'rayneo_field_tree_incomplete', 'rayneo_set_text_rejected')
    # Recheck an interrupted edit only when the phone can prove its stable row and prior value.
    # A readback that already matches returns immediately; an unknown draft or conflict stops the edit.
    bound_edit_errors = ('rayneo_field_change_not_confirmed',)
    recoverable = prewrite + (bound_edit_errors if link and profile else ())
    prior = reserve('workbench_task_sync_rayneo', target, retry_prewrite_errors=recoverable)
    recovering = False
    if (prior and prior.get('state') == 'unconfirmed' and prior.get('error') in BOUND_RENAME_ERRORS
            and link and link['status'] == status and link['title'] != validate['title']):
        if not profile or link['reference'] != reference or not 0 < link['version'] <= version:
            return prior
        observed = bound_rename_observation(task, validate, deadline)
        if observed is None:
            return prior
        if observed['title'] == validate['title']:
            result = confirmed_todo_readback(task, validate, observed)
            remember_todo_link(task['id'], observed['native_id'], reference, version, validate['title'], status)
            finish(identity, result)
            return result
        if deadline - time.monotonic() < 8 or not reserve_bound_rename_retry(identity,reason=prior['error']):
            return prior
        recovering = True
        prior = None
    if prior is not None:
        result = reconcile_todo(task, validate, prior, deadline)
        if native_todo_matches(result, validate['title'], reference, status):
            remember_todo_link(task['id'], result['native_id'], reference, version, validate['title'], status)
        if result is not prior:
            finish(identity, result)
        return result
    bound_rename = bool(link and profile and link['reference'] == reference and 0 < link['version'] <= version
                        and link['status'] == status and link['title'] != validate['title'])
    extended = background and bound_rename
    if extended:
        validate['background_rename'] = True
    # The relay may wait for the owned second display and still needs time to reconcile
    # a lost HTTP reply. Interactive MCP calls and all other mutations keep their short budget.
    write_timeout = min(55.0 if extended else 29.0, deadline - time.monotonic() - (10 if extended else 1))
    if write_timeout < 1:
        result = {'state': 'unconfirmed', 'error': 'workbench_sync_budget_exhausted', 'reference': reference,
                  'retryable': True}
        finish(identity, result)
        return result
    try:
        _, raw = private_fetch(RECORDS_PORT, '/v1/todo-sync', RECORDS_KEY, body=validate, timeout=write_timeout)
        row = json.loads(raw)
        if not isinstance(row, dict) or row.get('state') != 'synced_to_official_app' or row.get('reference') != reference:
            raise DeviceError('rayneo_todo_write_unconfirmed', 409)
        if managed and row.get('created') is True:
            raise DeviceError('rayneo_unexpected_managed_todo_creation', 409)
        if (not native_todo_matches(row, validate['title'], reference, status)
                or (managed and row.get('created') is not False)
                or (link and row.get('native_id') != link['native_id'])):
            raise DeviceError('rayneo_todo_state_unconfirmed', 409)
        result = {**row, 'workbench_task_id': task['id'], 'workbench_version': version, 'workbench_status': status}
        if recovering and not canonical_todo_unchanged(task, deadline):
            raise DeviceError('rayneo_todo_source_revision_unconfirmed', 409)
    except (DeviceError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, DeviceError) else 'device_result_invalid'
        if isinstance(exc, DeviceError) and exc.status == 400 and reason == 'rayneo_invalid_todo':
            # The old phone rejects desired_status before entering any UI.
            reason = 'rayneo_todo_state_protocol_unavailable'
        result = {'state': 'unconfirmed', 'error': reason, 'reference': reference, 'retryable': reason in (
            'rayneo_ui_busy', 'rayneo_in_use_on_main_screen', 'rayneo_official_app_launch_failed',
            'rayneo_ui_not_ready', 'rayneo_todo_card_not_found', 'rayneo_create_todo_unavailable',
            'rayneo_managed_todo_not_visible', 'rayneo_todo_state_protocol_unavailable', *recoverable)}
        if uncertain_todo_result(reason) or (reason == 'rayneo_todo_editor_not_observed' and bound_rename):
            result['state_proof_required'] = True
            result = reconcile_todo(task, validate, result, deadline)
    if native_todo_matches(result, validate['title'], reference, status):
        remember_todo_link(task['id'], result['native_id'], reference, version, validate['title'], status)
    finish(target['request_id'], result)
    return result


def task_push(args):
    from gateway import DeviceError
    from operation_store import finish, reserve

    device = source_id()
    task = active_task(args['task_id'])
    prior = reserve('workbench_task_push', args)
    if prior is not None:
        return prior
    try:
        receipt = workbench(NOTIFY, {'action': 'send_device_message', 'title': task_view(task)['title'],
                                      'device_id': device, 'operation_id': args['request_id'],
                                      'user_instruction': args['user_instruction']})
        if not receipt.get('notification_id'):
            raise DeviceError('workbench_notification_not_queued', 409)
        result = {'state': 'queued', 'phone': 'NX1', 'notification_id': receipt['notification_id'],
                  'notification_state': receipt.get('notification_state'), 'glasses_confirmation': 'unobserved'}
    except DeviceError as err:
        result = {'state': 'unconfirmed', 'error': str(err)}
    finish(args['request_id'], result)
    return result


def set_reminder(args):
    from gateway import DeviceError
    from operation_store import finish, reserve

    prior = reserve('workbench_schedule_reminder', args)
    if prior is not None:
        return prior
    if args['due_ms'] <= int(time.time() * 1000):
        result = {'state': 'failed', 'error': 'reminder_time_is_in_the_past'}
        finish(args['request_id'], result)
        return result
    try:
        reminder = workbench(
            NOTIFY, {'action': 'set_reminder', 'target_id': args['target_id'], 'due_ms': args['due_ms'],
                     'reminder_mode': 'notification', 'operation_id': args['request_id']})
        result = {'state': 'scheduled', 'source': '万事屋 v2', 'reminder': {
            k: reminder.get(k) for k in ('id', 'target_id', 'due_ms', 'state', 'mode') if k in reminder}}
    except DeviceError as err:
        result = {'state': 'unconfirmed', 'error': str(err)}
    finish(args['request_id'], result)
    return result


def save_class_note(args):
    from gateway import DeviceError
    if set(args) - {'title', 'body', 'subject', 'folder_path', 'request_id'}:
        raise DeviceError('class_capture_id_required', 400)
    if not {'title', 'body', 'subject'} <= args.keys():
        raise DeviceError('class_requires_title_subject_and_body', 400)
    note = {'title': args['title'], 'body': args['body'], 'subject': args['subject'],
            'space': 'ai_summary', 'domain': 'study'}
    if args.get('folder_path'):
        note['metadata'] = {'folder_paths': [args['folder_path']]}
    params = {'action': 'save_ai_note', 'item': note, 'operation_id': args['request_id']}
    saved = workbench(MEMORY, params)
    if (not isinstance(saved, dict) or saved.get('kind') != 'note'
            or not saved.get('id') or type(saved.get('version')) is not int):
        raise DeviceError('workbench_invalid_note_receipt', 502)
    return {'source': '万事屋 v2', 'note': {k: saved[k] for k in ('id', 'kind', 'version', 'title') if k in saved}}
