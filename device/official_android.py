# SPDX-License-Identifier: Apache-2.0
"""Run fixed, user-requested operations on the official RayNeo app's virtual display."""

import base64
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shlex
from subprocess import TimeoutExpired
from threading import Lock
import time

from nx1_display import APPS, DEVICE_JAR, OFFICIAL, DeviceShell, fill_official_field, official_panel
from nx1_display import note_picker, snapshot, tap_node, tap_selector, top_activities, virtual_display
from nx1_arc import Adb


UI_LOCK = Lock()
from device_config import STATE_DIR
UI_STATE_DIR = STATE_DIR
ANDROID_SHELL = Path('/system/bin/sh')
ACTION = 'io.seagull.nx1.rayneobridge.LOCAL'
VIEWS = ('home', 'todo', 'teleprompter')


class OfficialAppError(Exception):
    def __init__(self, code, status=409):
        super().__init__(code)
        self.status = status


@contextmanager
def official_ui_exclusive():
    if not UI_LOCK.acquire(blocking=False):
        raise OfficialAppError('rayneo_ui_busy')
    fd = None
    try:
        if ANDROID_SHELL.is_file():
            import fcntl
            try:
                # Lock the existing root-owned state directory. Both the daemon and standalone jobs open this inode.
                fd = os.open(UI_STATE_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise OfficialAppError('rayneo_ui_busy') from exc
            except OSError as exc:
                raise OfficialAppError('rayneo_ui_lock_unavailable') from exc
        yield
    finally:
        if fd is not None:
            os.close(fd)
        UI_LOCK.release()


@contextmanager
def official_screen(*, before_open=None):
    with official_ui_exclusive():
        if before_open is not None:
            before_open()
        with _open_official_screen() as screen:
            yield screen


@contextmanager
def _open_official_screen():
    try:
        adb = DeviceShell()
        main = top_activities(adb).get(0)
        if main and main.split('/')[0] == OFFICIAL:
            raise OfficialAppError('rayneo_in_use_on_main_screen')
        with virtual_display(adb, Path(DEVICE_JAR), timeout=6) as display:
            start = adb.shell('am', 'start', '-W', '--display', str(display), '-n', APPS[OFFICIAL])
            if 'Status: ok' not in start:
                raise OfficialAppError('rayneo_official_app_launch_failed')
            deadline = time.monotonic() + 7
            while time.monotonic() < deadline:
                try:
                    tree = snapshot(adb, display, OFFICIAL)
                except RuntimeError:
                    tree = None
                if tree and tree['windows'] and len(tree['nodes']) > 1:
                    break
                time.sleep(0.35)
            else:
                raise OfficialAppError('rayneo_ui_not_ready')
            yield adb, tree
            if top_activities(adb).get(0) != main:
                raise OfficialAppError('rayneo_main_activity_changed')
    except (OSError, RuntimeError, TimeoutExpired) as exc:
        known = str(exc)
        code = known if re.fullmatch(r'rayneo_[a-z_]+', known) else 'rayneo_virtual_display_unavailable'
        raise OfficialAppError(code) from exc


def official_ui(view):
    if view not in VIEWS:
        raise OfficialAppError('rayneo_view_not_allowed', 400)
    with official_screen() as (adb, tree):
        if view == 'todo':
            tree = verified_todo_list(adb, tree)
        elif view == 'teleprompter':
            tree = verified_note_list(adb, tree)
        labels = [{key: node[key] for key in ('text', 'desc', 'id', 'class', 'clickable', 'editable')}
                  for node in tree['nodes'] if node['text'] or node['id'] or node['desc']]
        return {'view': view, 'package': OFFICIAL, 'display': tree['display'], 'windows': tree['windows'],
                'nodes': labels, 'truncated': tree['truncated']}


def bridge(adb, operation, *extras):
    output = adb.shell('am', 'broadcast', '-a', ACTION, '-p', OFFICIAL, '--es', 'operation', operation, *extras)
    match = re.search(r'result=0, data="([A-Za-z0-9+/=]+)"', output)
    if not match:
        raise OfficialAppError('rayneo_official_module_operation_unconfirmed')
    return json.loads(base64.b64decode(match[1]))


def validate_note(data):
    if not isinstance(data, dict) or data.keys() != {'title', 'body', 'local_id'}:
        raise OfficialAppError('rayneo_invalid_note', 400)
    title, body, local_id = (data[k] for k in ('title', 'body', 'local_id'))
    if (not all(isinstance(p, str) for p in (title, body, local_id)) or not 1 <= len(title) <= 60
            or not title.strip() or not all(ch.isalnum() or ch in ' _()（）-' for ch in title)
            or not 1 <= len(body) <= 4500 or not body.strip() or not re.fullmatch(r'[a-f0-9]{24}', local_id)):
        raise OfficialAppError('rayneo_invalid_note', 400)
    return title, base64.b64encode(body.encode('utf-8')).decode('ascii'), local_id


def stage_note(adb, title, encoded, local_id):
    staged = bridge(adb, 'stage_note', '--es', 'title', title, '--es', 'body', encoded,
                    '--es', 'request_id', local_id)
    if staged.get('state') != 'staged_for_official_import':
        raise OfficialAppError('rayneo_official_note_not_staged')


def stage_official_note(data):
    title, encoded, local_id = validate_note(data)
    with official_screen() as (adb, _):
        stage_note(adb, title, encoded, local_id)
    return {'state': 'staged_for_official_import', 'filename': title + '-' + local_id[:12] + '.txt',
            'official_import_confirmed': False, 'glasses_confirmation': 'unobserved'}


def prompt_matches(tree, title):
    return sum(title in node['desc'].splitlines() or title in node['text'].splitlines() for node in tree['nodes'])


def tap_note_control(adb, tree, label):
    choices = [n for n in tree['nodes'] if n['desc'].splitlines()[:1] == [label] and n['clickable']]
    if len(choices) != 1:
        raise OfficialAppError('rayneo_teleprompter_control_missing')
    tap_node(adb, tree, choices[0])


def is_note_preview(tree):
    nodes = tree['nodes']
    has_back = any(n['id'] == 'teleprompter_list_back' for n in nodes)
    return any(n['id'].startswith('teleprompter_completed_') or (
        (not has_back or n['y'] < 130) and any(n[k].splitlines()[:1] == ['提词预览'] for k in ('text', 'desc')))
        for n in nodes)


def normal_note_list(tree):
    nodes = tree['nodes']
    controls = {n['id'] for n in nodes if n['clickable']}
    if (not tree['windows'] or not {'teleprompter_list_back', 'teleprompter_list_enter_edit_mode'} <= controls
            or is_note_preview(tree)):
        return False
    if any(n['id'].startswith('teleprompter_edit_') or n['id'] == 'teleprompter_create_document_cancel' for n in nodes):
        return False
    fields = [n for n in nodes if n['editable']]
    if not fields:
        return True
    search = fields[0]
    # Build 554, on this fixed 540 x 1168 display, exposes one anonymous search field at (270, 170).
    return (len(fields) == 1 and search['class'] == 'android.widget.EditText' and not search['id']
            and abs(search['x'] - 270) <= 8 and abs(search['y'] - 170) <= 8)


def reopen_note_list(adb, panel):
    tap_selector(adb, panel, 'id', 'teleprompter_list_back')
    for _ in range(6):
        time.sleep(0.4)
        try:
            parent = snapshot(adb, panel['display'], OFFICIAL)
        except RuntimeError:
            continue
        nodes = parent['nodes']
        home = any(n['id'] == 'device_management_open_panel'
                   or (n['desc'] == '眼镜' and n['clickable'] and n['y'] >= 1000) for n in nodes)
        if home and not any(n['id'].startswith('teleprompter_') or n['editable'] for n in nodes):
            return official_panel(adb, parent, 'teleprompter')
    raise OfficialAppError('rayneo_teleprompter_list_unavailable')


def settle_note_view(adb, tree, allow_entry=False):
    # Flutter may briefly keep a title from the previous view. Observe passively until positively identified.
    deadline = time.monotonic() + 2.0
    error = 'rayneo_teleprompter_list_unavailable'
    for attempt in range(6):
        if normal_note_list(tree):
            return tree
        nodes = tree['nodes']
        if is_note_preview(tree):
            error = 'rayneo_teleprompter_preview_in_use'
            allow_entry = False
        elif any(n['editable'] or n['id'].startswith('teleprompter_edit_')
                 or n['id'] == 'teleprompter_create_document_cancel' for n in nodes):
            error = 'rayneo_teleprompter_editor_in_use'
            allow_entry = False
        elif any(n['id'].startswith('teleprompter_') for n in nodes):
            allow_entry = False
        elif allow_entry:
            if any(n['id'] == 'device_management_open_panel' or (n['desc'] == '眼镜' and n['clickable'] and n['y'] >= 1000)
                   or (n['desc'] == '待办' and not n['clickable']) for n in nodes):
                return tree
        remaining = deadline - time.monotonic()
        if attempt == 5 or remaining <= 0:
            break
        time.sleep(min(0.35, remaining))
        try:
            tree = snapshot(adb, tree['display'], OFFICIAL)
        except RuntimeError:
            continue
    raise OfficialAppError(error)


def verified_note_list(adb, tree, missing_title=None):
    tree = settle_note_view(adb, tree, allow_entry=True)
    try:
        if normal_note_list(tree):
            if missing_title is None or prompt_matches(tree, missing_title):
                return tree
            # A restored list can be filtered. Reopen it before deciding that a document is absent.
            panel = reopen_note_list(adb, tree)
        else:
            panel = official_panel(adb, tree, 'teleprompter')
    except RuntimeError as exc:
        raise OfficialAppError('rayneo_teleprompter_panel_unavailable') from exc
    return settle_note_view(adb, panel)


def import_official_note(data):
    title, encoded, local_id = validate_note(data)
    expected = title + '-' + local_id[:12]
    filename = expected + '.txt'
    with official_screen() as (adb, initial):
        bridge(adb, 'status')
        panel = verified_note_list(adb, initial, missing_title=expected)
        hits = prompt_matches(panel, expected)
        if hits > 1:
            raise OfficialAppError('rayneo_teleprompter_reference_conflict')
        if not hits:
            stage_note(adb, title, encoded, local_id)
            choose_and_confirm_note(adb, panel, expected, filename)
    return {'state': 'imported_to_official_app', 'title': expected, 'created': hits == 0,
            'official_import_confirmed': True, 'glasses_confirmation': 'unobserved'}


def choose_and_confirm_note(adb, tree, expected, filename):
    display = tree['display']
    tap_note_control(adb, tree, '创建文稿')
    time.sleep(0.8)
    tap_note_control(adb, snapshot(adb, display, OFFICIAL), '导入文稿')
    time.sleep(1.5)
    previous = None
    for _ in range(10):
        picker = note_picker(adb, display, filename)
        matches = [node for node in picker['choices'] if node['purpose'] == 'note']
        if len(matches) == 1 and matches[0] == previous:
            tap_node(adb, picker, matches[0])
            break
        previous = matches[0] if len(matches) == 1 else None
        time.sleep(0.45)
    else:
        # Back out of the chooser launched by this operation, leaving earlier documents alone.
        if picker['picker_windows']:
            adb.shell('input', '-d', str(display), 'keyevent', 'KEYCODE_BACK')
        raise OfficialAppError('rayneo_note_picker_file_not_observed')
    for _ in range(14):
        time.sleep(0.45)
        try:
            tree = snapshot(adb, display, OFFICIAL)
        except RuntimeError:
            # The accessibility window can be briefly absent as Android returns from the system picker.
            continue
        if normal_note_list(tree) and prompt_matches(tree, expected) == 1:
            return
        if any(n['id'] == 'teleprompter_edit_ready' for n in tree['nodes']):
            break
    else:
        raise OfficialAppError('rayneo_teleprompter_editor_not_observed')
    backs = [n for n in tree['nodes'] if n['clickable'] and n['x'] < 110 and n['y'] <= 82]
    if len(backs) != 1:
        raise OfficialAppError('rayneo_teleprompter_write_unconfirmed')
    tap_node(adb, tree, backs[0])
    for _ in range(8):
        time.sleep(0.4)
        try:
            tree = snapshot(adb, display, OFFICIAL)
        except RuntimeError:
            continue
        if normal_note_list(tree) and prompt_matches(tree, expected) == 1:
            return
    raise OfficialAppError('rayneo_teleprompter_write_unconfirmed')


def todo_title_matches(title, reference, exact):
    return title == reference if exact else title.endswith(' ' + reference)


def todo_rows(tree, reference, *, exact=False):
    return [node['desc'].splitlines()[0] for node in tree['nodes']
            if node['desc'] and todo_title_matches(node['desc'].splitlines()[0], reference, exact)]


def settings_back(tree):
    """Recognize only the retail companion's two observed read-only navigation pages."""
    nodes = tree['nodes']
    menu = {'眼镜设置', '授权管理', '后台运行设置', 'AI 功能设置'}
    labels = [n['desc'].splitlines() for n in nodes]
    options = [ls for n, ls in zip(nodes, labels) if n['clickable'] and n['y'] > 110]
    settings = all(sum(word in ls for ls in options) == 1 for word in menu)
    auth = any(n['desc'] == '授权管理' and n['class'] == 'android.view.View' and not n['clickable']
               and abs(n['x'] - 270) < 20 and 25 <= n['y'] <= 75 for n in nodes)
    if not settings and not auth:
        return None
    back = [n for n in nodes if n['class'] == 'android.widget.Button' and n['clickable'] and
            not (n['desc'] or n['text'] or n['id']) and 25 <= n['x'] <= 90 and 25 <= n['y'] <= 75]
    buttons = [n for n in nodes if n['class'] == 'android.widget.Button' and n['clickable']]
    unsafe = {'允许', '拒绝', '确定', '确认', '取消', '同意', '不同意', '继续', '去登录', '验证', '确认授权', '确认撤销'}
    if (tree.get('windows') != 1 or tree.get('truncated') or len(back) != 1 or settings == auth
            or any(n['editable'] or n['class'].endswith(('Dialog', 'EditText', 'Switch', 'CheckBox', 'RadioButton'))
                   or unsafe.intersection((n['desc'] + '\n' + n['text']).splitlines()) for n in nodes)):
        raise OfficialAppError('rayneo_todo_page_not_observed')
    if settings:
        if len(buttons) != 1 or not 10 <= len(nodes) <= 13:
            raise OfficialAppError('rayneo_todo_page_not_observed')
        return 'settings_back', back[0]
    # This build shows two management rows. Additional controls or a changed layout may be a consent dialog.
    right = [n for n in buttons if n is not back[0]]
    if (len(nodes) != 10 or len(right) != 2 or not all(400 <= n['x'] <= 480 and len(n['desc']) == 4 for n in right)
            or not 160 < right[0]['y'] < 285 or not 355 < right[1]['y'] < 515):
        raise OfficialAppError('rayneo_todo_page_not_observed')
    return 'authorization_management_back', back[0]


def official_window_focused(adb, display):
    # Package-filtered accessibility snapshots omit another app's permission dialog.
    raw = adb.shell('dumpsys', '-t', '2', 'window', 'displays')
    sections = re.split(r'(?m)^\s*Display: mDisplayId=(\d+)\b', raw)
    fragment = dict(zip(sections[1::2], sections[2::2])).get(str(display), '')
    focus = re.findall(r'(?m)^\s*mCurrentFocus=Window\{[^\s}]+ u\d+ ([^\s}]+)\}\s*$', fragment)
    return focus == [APPS[OFFICIAL]]


def verified_todo_list(adb, tree):
    display = tree['display']
    if display <= 0 or tree['package'] != OFFICIAL:
        raise OfficialAppError('rayneo_official_virtual_display_required')
    actions = set()
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        if tree['display'] != display or tree['package'] != OFFICIAL:
            raise OfficialAppError('rayneo_official_virtual_display_required')
        if tree.get('truncated') or tree.get('windows', 0) > 1:
            raise OfficialAppError('rayneo_todo_page_not_observed')
        nodes = tree['nodes']
        has_note_back = any(n['id'] == 'teleprompter_list_back' for n in nodes)
        safe_note_list = has_note_back and normal_note_list(tree)
        if any(n['editable'] for n in nodes) and not safe_note_list:
            raise OfficialAppError('rayneo_todo_editor_in_use')
        if (any(n['desc'] == '待办' and not n['clickable'] for n in nodes)
                and any(n['desc'] == '创建待办' and n['clickable'] for n in nodes)):
            return tree
        route = settings_back(tree)
        choices = (
            ('list_back', [n for n in nodes if safe_note_list and n['id'] == 'teleprompter_list_back' and n['clickable']]),
            ('todo', [n for n in nodes if n['desc'].splitlines()[:1] == ['待办'] and n['clickable']]),
            ('recall', [n for n in nodes if n['desc'] == '回忆' and n['clickable']]),
        )
        if route:
            label, button = route
            if label not in actions:
                if not official_window_focused(adb, display):
                    raise OfficialAppError('rayneo_todo_page_not_observed')
                fresh = snapshot(adb, display, OFFICIAL)
                if (fresh['display'] != display or fresh['package'] != OFFICIAL or settings_back(fresh) != route):
                    raise OfficialAppError('rayneo_todo_page_not_observed')
                tap_node(adb, fresh, button)
                actions.add(label)
            choices = ()
        for label, matches in choices:
            if matches:
                if label not in actions and len(matches) == 1:
                    tap_node(adb, tree, matches[0])
                    actions.add(label)
                break
        time.sleep(0.35)
        try:
            tree = snapshot(adb, tree['display'], OFFICIAL)
        except RuntimeError:
            continue
    raise OfficialAppError('rayneo_todo_page_not_observed')


TODO_GROUPS = {'进行中': 'open', '已完成': 'done'}
TODO_REFERENCE = re.compile(r'\[NX1-[a-f0-9]{10}\]')


def todo_heading(node):
    lines = node['desc'].splitlines()
    if node['clickable'] and len(lines) == 2 and lines[1].isascii() and lines[1].isdigit():
        return TODO_GROUPS.get(lines[0])
    return None


def todo_view(tree, reference, previous=None, *, exact=False):
    """Bind each row to a named native group, using shared rows only across adjacent viewports."""
    if tree.get('truncated') or not any(n['desc'] == '待办' and not n['clickable'] for n in tree['nodes']):
        raise OfficialAppError('rayneo_todo_state_unconfirmed')
    nodes = tree['nodes']
    headings = {i: todo_heading(n) for i, n in enumerate(nodes) if todo_heading(n)}
    toggles = {}
    for child in nodes:
        if (child['class'] == 'android.widget.ImageView' and child['clickable']
                and not any(child[k] for k in ('id', 'text', 'desc'))):
            toggles.setdefault(child['parent'], []).append(child)
    rows = []
    markers = [i for i, n in enumerate(nodes) if n['desc'].splitlines()
               and todo_title_matches(n['desc'].splitlines()[0], reference, exact)]
    if len(markers) > 1:
        raise OfficialAppError('rayneo_todo_reference_conflict')
    for i, node in enumerate(nodes):
        title = node['desc'].splitlines()[:1]
        if i in headings or not node['clickable'] or not title or len(toggles.get(i, [])) != 1:
            continue
        toggle = toggles[i][0]
        if toggle['x'] >= node['x'] or abs(toggle['y'] - node['y']) > 45:
            continue
        parent = node['parent']
        earlier = [h for h in headings if h < i and nodes[h]['parent'] == parent and nodes[h]['y'] <= node['y']]
        group = headings[earlier[-1]] if earlier else None
        rows.append((i, title[0], parent, group, toggle))
    known = {}
    match = None
    for idx, title, parent, group, toggle in rows:
        if group is None and previous:
            # A hidden heading is accepted only while overlapping unique rows preserve the group boundary.
            anchors = {previous[name] for _, name, p, g, _ in rows
                       if p == parent and g is None and name in previous}
            if len(anchors) == 1:
                group = anchors.pop()
        if group and sum(name == title for _, name, _, _, _ in rows) == 1:
            known[title] = group
        if markers == [idx]:
            match = {'title': title, 'status': group, 'row': nodes[idx], 'toggle': toggle}
    if markers and match is None:
        raise OfficialAppError('rayneo_todo_state_unconfirmed')
    # Anchor titles remain in memory for this one navigation and are never returned by the API.
    return match, known


def todo_scroll(adb, tree, forward):
    low, high = ('840', '375') if forward else ('300', '945')
    adb.shell('input', '-d', str(tree['display']), 'swipe', '250', low, '250', high, '520')
    time.sleep(0.22)
    return snapshot(adb, tree['display'], OFFICIAL)


def settled_todo_page(adb, tree):
    # Flutter temporarily strips click actions and children from the scrolling list, even though
    # its fixed title and create button remain accessible. Only consume the settled row hierarchy.
    for attempt in range(8):
        nodes = tree['nodes']
        if (not any(n['desc'] == '待办' and not n['clickable'] for n in nodes)
                or any(todo_heading(n) or (n['class'] == 'android.widget.ImageView' and n['clickable']
                    and 0 <= n['parent'] < len(nodes) and nodes[n['parent']]['clickable']
                    and nodes[n['parent']]['desc']) for n in nodes)):
            return tree
        if attempt < 7:
            time.sleep(0.3)
            tree = snapshot(adb, tree['display'], OFFICIAL)
    return tree


def locate_todo(adb, tree, reference, *, exact=False):
    tree = settled_todo_page(adb, tree)
    match, anchors = todo_view(tree, reference, exact=exact)
    if match and match['status']:
        return tree, match, anchors
    # Start at the first named group. Never infer state from an isolated icon.
    for _ in range(8):
        if any(todo_heading(n) == 'open' for n in tree['nodes']):
            break
        tree = todo_scroll(adb, tree, False)
        if todo_rows(tree, reference, exact=exact):
            tree = settled_todo_page(adb, tree)
            match, anchors = todo_view(tree, reference, exact=exact)
            if match and match['status']:
                return tree, match, anchors
    previous_signature = None
    anchors = {}
    for step in range(14):
        match, anchors = todo_view(tree, reference, anchors, exact=exact)
        if match and match['status']:
            return tree, match, anchors
        signature = tuple((n['desc'], n['y']) for n in tree['nodes'] if n['desc'])
        if signature == previous_signature or step == 13:
            break
        previous_signature = signature
        tree = settled_todo_page(adb, todo_scroll(adb, tree, True))
    raise OfficialAppError('rayneo_managed_todo_not_visible')


def todo_receipt(match, reference):
    if match['status'] not in ('open', 'done'):
        raise OfficialAppError('rayneo_todo_state_unconfirmed')
    return {'title': match['title'], 'reference': reference, 'native_status': match['status'],
            'official_app_readback': True, 'glasses_confirmation': 'unobserved'}


def official_todo_state(data):
    if (not isinstance(data, dict) or data.keys() - {'reference', 'readback'} or not isinstance(data.get('reference'), str)
            or not TODO_REFERENCE.fullmatch(data['reference']) or data.get('readback', 'ui') not in ('ui','cache')):
        raise OfficialAppError('rayneo_invalid_todo', 400)
    from plain_todo import read_if_bound
    cache_only = data.get('readback') == 'cache'
    plain = read_if_bound(data['reference'], cache_only=cache_only)
    if plain is not None:
        return plain
    if cache_only:
        raise OfficialAppError('rayneo_todo_binding_missing')
    with official_screen() as (adb, initial):
        tree = verified_todo_list(adb, initial)
        _, match, _ = locate_todo(adb, tree, data['reference'])
        return todo_receipt(match, data['reference'])


def confirm_todo_change(adb, display, reference, title, desired, deadline):
    # locate_todo only reads the official list and scrolls it. The shared deadline also bounds
    # its shell calls if Android stalls, including the nested scroll and settle loops.
    class ReadbackShell:
        def shell(self, *args):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OfficialAppError('rayneo_todo_readback_deadline')
            timeout = min(12, remaining)
            command = shlex.join(args)
            if isinstance(adb, Adb):
                return adb.run('shell', command, timeout=timeout)
            return adb.command(command, timeout=timeout)

    reader = ReadbackShell()
    for pause in (0.55, 0.75, 1.15):
        if time.monotonic() + pause >= deadline:
            break
        time.sleep(pause)
        try:
            tree = snapshot(reader, display, OFFICIAL)
            _, match, _ = locate_todo(reader, tree, reference)
        except TimeoutExpired:
            break
        except OfficialAppError as exc:
            if str(exc) not in ('rayneo_todo_state_unconfirmed', 'rayneo_managed_todo_not_visible'):
                break
            continue
        except RuntimeError:
            continue
        if match['title'] != title:
            break
        if match['status'] == desired:
            return match
    raise OfficialAppError('rayneo_todo_write_unconfirmed')


def sync_official_todo(data, *, before_ui=None):
    if isinstance(data, dict) and data.get('title_mode') == 'plain':
        from plain_todo import sync
        return sync(data, before_ui=before_ui)
    if (not isinstance(data, dict) or set(data) - {'title', 'reference', 'previously_synced', 'desired_status'}
            or not {'title', 'reference'} <= data.keys() or type(data.get('previously_synced', False)) is not bool):
        raise OfficialAppError('rayneo_invalid_todo', 400)
    title, reference = data['title'], data['reference']
    if (not isinstance(title, str) or not title.strip() or len(title) > 110 or not title.isprintable()
            or not isinstance(reference, str) or not TODO_REFERENCE.fullmatch(reference)
            or ('desired_status' in data and data['desired_status'] not in ('open', 'done'))):
        raise OfficialAppError('rayneo_invalid_todo', 400)
    desired = data.get('desired_status')
    managed = data.get('previously_synced', False)
    if desired == 'done' and not managed:
        raise OfficialAppError('rayneo_todo_requires_managed_task')
    native_title = title + ' ' + reference
    # The caller waits 29 seconds. Leave room for the final main-screen check and scrcpy shutdown.
    deadline = time.monotonic() + 23
    with official_screen() as (adb, initial):
        bridge(adb, 'status')
        tree = verified_todo_list(adb, initial)
        created = updated = False
        if managed or todo_rows(tree, reference):
            tree, match, anchors = locate_todo(adb, tree, reference)
        else:
            create_todo(adb, tree, native_title, reference)
            created = True
            tree, match, anchors = locate_todo(adb, snapshot(adb, tree['display'], OFFICIAL), reference)
        if match['title'] != native_title:
            if not managed or created:
                raise OfficialAppError('rayneo_todo_reference_conflict')
            edit_todo(adb, tree, match['row'], native_title, reference)
            tree, match, anchors = locate_todo(adb, snapshot(adb, tree['display'], OFFICIAL), reference)
            if match['title'] != native_title:
                raise OfficialAppError('rayneo_todo_write_unconfirmed')
            updated = True
        if desired and match['status'] != desired:
            if not managed:
                raise OfficialAppError('rayneo_todo_reference_conflict')
            fresh = snapshot(adb, tree['display'], OFFICIAL)
            before, _ = todo_view(fresh, reference, anchors)
            if (not before or before['status'] not in ('open', 'done')
                    or (before['title'], before['status']) != (native_title, match['status'])):
                raise OfficialAppError('rayneo_todo_state_unconfirmed')
            if not 95 <= before['toggle']['y'] <= 1125:
                raise OfficialAppError('rayneo_todo_control_not_visible')
            if time.monotonic() + 3 >= deadline:
                raise OfficialAppError('rayneo_todo_state_unconfirmed')
            tap_node(adb, fresh, before['toggle'])
            match = confirm_todo_change(adb, tree['display'], reference, native_title, desired, deadline)
            updated = True
    return {'state': 'synced_to_official_app', 'created': created, 'updated': updated, **todo_receipt(match, reference)}


def owned_todo_field(tree, display):
    fields = [n for n in tree['nodes'] if n['editable']]
    if (display <= 0 or tree['display'] != display or tree['package'] != OFFICIAL or tree.get('truncated')
            or len(fields) != 1 or sum(n['desc'] == '编辑待办' for n in tree['nodes']) != 1):
        raise OfficialAppError('rayneo_todo_editor_not_observed')
    return fields[0]


def verify_todo_field(adb, display, expected):
    # Flutter may replace the semantics node when the IME opens. Every probe below is read-only.
    for attempt in range(3):
        tree = snapshot(adb, display, OFFICIAL)
        field = owned_todo_field(tree, display)
        try:
            fill_official_field(adb, tree, field, '', guard='check_equals', expected=expected)
            return tree, field
        except RuntimeError as exc:
            if attempt == 2 or str(exc) not in ('rayneo_field_precondition_failed', 'rayneo_field_not_unique'):
                raise
            time.sleep(.2)


def replace_owned_todo_field(adb, display, expected, title, *, on_guarded_set=None):
    tree, field = verify_todo_field(adb, display, expected)
    try:
        fill_official_field(adb, tree, field, title, guard='equals', expected=expected)
    except RuntimeError as exc:
        if str(exc) != 'rayneo_field_readback_unconfirmed':
            raise
    # The control accepted exactly one SET_TEXT on the proven old value. Its immediate
    # readback may lag. A request-local recovery may verify the new value without writing again.
    if on_guarded_set is not None:
        on_guarded_set()
    try:
        confirm_todo_draft(adb, display, title)
    except OfficialAppError as exc:
        if not transient_todo_field(exc):
            raise
        time.sleep(.45)
        confirm_todo_draft(adb, display, title)


def confirm_todo_draft(adb, display, title):
    # After SET_TEXT, even a later equality check failure must stay a post-write uncertainty.
    try:
        verify_todo_field(adb, display, title)
    except (OfficialAppError, RuntimeError, OSError, TimeoutExpired) as exc:
        raise OfficialAppError('rayneo_field_readback_unconfirmed') from exc


def transient_todo_field(exc):
    # The outer snapshot still contained the unique owned editor. Its live
    # accessibility field may be temporarily replaced while the IME is moving.
    return str(exc.__cause__) in ('rayneo_field_precondition_failed', 'rayneo_field_not_unique')


def edit_todo(adb, tree, row, title, reference, *, exact=False, expected=None, on_guarded_set=None):
    display = tree['display']
    tap_node(adb, tree, row)
    for _ in range(7):
        time.sleep(0.35)
        tree = snapshot(adb, display, OFFICIAL)
        fields = [n for n in tree['nodes'] if n['editable']]
        if len(fields) == 1 and any(n['desc'] == '编辑待办' for n in tree['nodes']):
            break
    else:
        raise OfficialAppError('rayneo_todo_editor_not_observed')
    if exact:
        replace_owned_todo_field(adb, display, expected, title, on_guarded_set=on_guarded_set)
    else:
        fill_official_field(adb, tree, fields[0], title)
    dismiss_owned_todo(adb, display, title, reference, exact=exact)


def dismiss_owned_todo(adb, display, title, reference, *, exact=False):
    # Build 554 persists an edit on dismissal. Back first dismisses the keyboard if open.
    backs = 0
    uncertain_probes = 0
    can_dismiss = True
    for _ in range(9):
        time.sleep(0.45)
        tree = snapshot(adb, display, OFFICIAL)
        nodes = tree['nodes']
        exact_list = (tree['display'] == display and tree['package'] == OFFICIAL and not tree.get('truncated')
                      and not any(n['desc'] == '编辑待办' for n in nodes)
                      and any(n['desc'] == '待办' and not n['clickable'] for n in nodes)
                      and any(n['desc'] == '创建待办' and n['clickable'] for n in nodes))
        if ((not exact or exact_list) and todo_rows(tree, reference, exact=exact) == [title]
                and not any(n['editable'] for n in nodes)):
            return
        if exact and can_dismiss:
            try:
                owned_todo_field(tree, display)
            except OfficialAppError:
                # Once the sheet's identity is lost, only independent list evidence may finish this call.
                can_dismiss = False
        if can_dismiss and backs < 2 and any(n['desc'] == '编辑待办' for n in nodes):
            if exact:
                try:
                    confirm_todo_draft(adb, display, title)
                except OfficialAppError as exc:
                    uncertain_probes += 1
                    can_dismiss = uncertain_probes == 1 and transient_todo_field(exc)
                    continue
            adb.shell('input', '-d', str(display), 'keyevent', 'KEYCODE_BACK')
            backs += 1
    if uncertain_probes or not can_dismiss:
        raise OfficialAppError('rayneo_field_readback_unconfirmed')
    raise OfficialAppError('rayneo_todo_write_unconfirmed')


def create_todo(adb, tree, title, reference, *, exact=False, before_submit=None):
    def submit_controls(view):
        return [n for n in view['nodes'] if n['class'] == 'android.widget.ImageView' and n['clickable']
                and n['x'] >= 440 and n['y'] >= 1030]

    create = [n for n in tree['nodes'] if n['desc'] == '创建待办' and n['clickable']]
    if len(create) != 1:
        raise OfficialAppError('rayneo_create_todo_unavailable')
    tap_node(adb, tree, create[0])
    display = tree['display']
    for _ in range(6):
        time.sleep(0.4)
        tree = snapshot(adb, display, OFFICIAL)
        fields = [n for n in tree['nodes'] if n['editable']]
        if len(fields) == 1 and any(n['desc'] == '关闭' for n in tree['nodes']):
            break
    else:
        raise OfficialAppError('rayneo_todo_editor_not_observed')
    # The confirmed create modal belongs to this operation. Read back the exact value before submitting.
    if exact:
        for attempt in range(3):
            try:
                fill_official_field(adb, tree, fields[0], title, guard='empty')
                break
            except RuntimeError as exc:
                if attempt == 2 or str(exc) not in ('rayneo_field_precondition_failed', 'rayneo_field_not_unique'):
                    raise
                time.sleep(0.25)
                tree = snapshot(adb, display, OFFICIAL)
                fields = [n for n in tree['nodes'] if n['editable']]
                if len(fields) != 1 or not any(n['desc'] == '关闭' for n in tree['nodes']):
                    raise OfficialAppError('rayneo_todo_editor_not_observed') from exc
    else:
        fill_official_field(adb, tree, fields[0], title)
    for _ in range(6):
        time.sleep(0.4)
        tree = snapshot(adb, display, OFFICIAL)
        # Build 554 exposes the submit icon in the lower-right edge of this modal after text entry.
        submit = submit_controls(tree)
        if len(submit) == 1 and any(n['desc'] == '关闭' for n in tree['nodes']):
            break
    else:
        raise OfficialAppError('rayneo_todo_submit_not_observed')
    if before_submit is not None:
        before_submit()
        # Recording/main-screen/cache checks may take several seconds. Tap only the same still-owned modal.
        fresh = snapshot(adb, display, OFFICIAL)
        controls = submit_controls(fresh)
        if (fresh.get('truncated') or fresh['display'] != display or fresh['package'] != OFFICIAL
                or not any(n['desc'] == '关闭' for n in fresh['nodes']) or len(controls) != 1
                or (controls[0]['x'], controls[0]['y']) != (submit[0]['x'], submit[0]['y'])):
            raise OfficialAppError('rayneo_todo_submit_changed')
        tree, submit = fresh, controls
    if exact:
        for attempt in range(3):
            fields = [n for n in tree['nodes'] if n['editable']]
            if len(fields) != 1:
                raise OfficialAppError('rayneo_todo_editor_not_observed')
            try:
                fill_official_field(adb, tree, fields[0], '', guard='check_equals', expected=title)
                break
            except RuntimeError as exc:
                if attempt == 2 or str(exc) not in ('rayneo_field_precondition_failed', 'rayneo_field_not_unique'):
                    raise
                time.sleep(0.25)
                fresh = snapshot(adb, display, OFFICIAL)
                controls = submit_controls(fresh)
                if (fresh.get('truncated') or fresh['display'] != display or fresh['package'] != OFFICIAL
                        or not any(n['desc'] == '关闭' for n in fresh['nodes']) or len(controls) != 1):
                    raise OfficialAppError('rayneo_todo_submit_changed') from exc
                tree, submit = fresh, controls
    tap_node(adb, tree, submit[0])
    for _ in range(8):
        time.sleep(0.45)
        try:
            tree = snapshot(adb, display, OFFICIAL)
        except RuntimeError:
            continue
        if todo_rows(tree, reference, exact=exact) == [title] and not any(n['editable'] for n in tree['nodes']):
            return
    raise OfficialAppError('rayneo_todo_write_unconfirmed')
