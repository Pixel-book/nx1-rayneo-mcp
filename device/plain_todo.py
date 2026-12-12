# SPDX-License-Identifier: Apache-2.0
"""Bind Workbench references to stable, account-scoped RayNeo IDs outside the displayed title."""

from contextlib import ExitStack, contextmanager
from pathlib import Path
import re
import sqlite3
import time

import official_android as app


from device_config import STATE_DIR
DB_PATH = STATE_DIR / 'todo-bindings.sqlite'
ID = re.compile(r'[0-9]{1,24}')


def error(code):
    raise app.OfficialAppError('rayneo_todo_' + code)


def cache():
    from rayneo_todo_cache import TodoCacheUnavailable, read_native_todos
    try:
        result = read_native_todos()
    except TodoCacheUnavailable:
        error('cache_unavailable')
    if result.get('complete') is not True or not result.get('profile_key'):
        error('cache_incomplete')
    if result.get('expired') is not False:
        error('cache_expired')
    return result


@contextmanager
def database():
    db = None
    try:
        db = sqlite3.connect(DB_PATH, timeout=2)
        db.row_factory = sqlite3.Row
        db.execute('CREATE TABLE IF NOT EXISTS native_binding (reference TEXT PRIMARY KEY, profile TEXT NOT NULL, '
                   'native_id TEXT, last_title TEXT, last_status TEXT, UNIQUE(profile,native_id))')
        yield db
    except sqlite3.DatabaseError:
        error('binding_store_unavailable')
    finally:
        if db is not None:
            db.close()


def binding(db, ref):
    return db.execute('SELECT * FROM native_binding WHERE reference=?', (ref,)).fetchone()


def outbound_todo_state(profile_key):
    if not DB_PATH.is_file():
        return {'by_id': {}, 'pending': False}
    with database() as db:
        rows = db.execute('SELECT reference,native_id FROM native_binding WHERE profile=?', (profile_key,)).fetchall()
    return {'by_id': {r['native_id']: r['reference'] for r in rows if r['native_id'] is not None},
            'pending': any(r['native_id'] is None for r in rows)}


def reserve(db, ref, profile):
    try:
        with db:
            db.execute('INSERT INTO native_binding(reference,profile) VALUES (?,?)', (ref, profile))
    except sqlite3.IntegrityError:
        error('binding_conflict')


def bind(db, ref, profile, row):
    try:
        with db:
            db.execute('INSERT OR IGNORE INTO native_binding(reference,profile) VALUES (?,?)', (ref, profile))
            changed = db.execute('UPDATE native_binding SET native_id=?,last_title=?,last_status=? '
                                 'WHERE reference=? AND profile=? AND (native_id IS NULL OR native_id=?)',
                                 (row['native_id'], row['title'], row['native_status'], ref, profile, row['native_id']))
            if changed.rowcount != 1:
                error('binding_conflict')
    except sqlite3.IntegrityError:
        error('binding_conflict')


def lookup(data, native_id):
    rows = [r for r in data['rows'] if r['native_id'] == native_id]
    if len(rows) != 1:
        error('bound_id_missing')
    return rows[0]


def profiles_match(data, profile):
    if data['profile_key'] != profile:
        error('profile_changed')


def list_label(title):
    # SnapshotReceiver clips the description to 160 Java char units. Its UTF-8
    # serialization replaces an orphaned high surrogate at that boundary with '?'.
    clipped = title[:160].encode('utf-16-le')[:320].decode('utf-16-le', errors='surrogatepass')
    lines = clipped.encode('utf-8', errors='replace').decode('utf-8').splitlines()
    return lines[0] if lines else ''


def unique_title(data, title, owned=None):
    label = list_label(title)
    if not label.strip():
        error('list_title_unconfirmed')
    for row in data['rows']:
        if row['native_id'] != owned and list_label(row['title']) == label:
            error('duplicate_title' if row['title'] == title else 'ambiguous_list_title')


def ui_row(adb, tree, data, row, *, for_rename=False):
    unique_title(data, row['title'], row['native_id'])
    label = list_label(row['title'])
    # A partial label can open an editor. Only that editor checks the complete
    # original text again before SET_TEXT; toggles and UI receipts have no such guard.
    if label != row['title'] and not for_rename:
        error('list_title_unconfirmed')
    tree, match, _ = app.locate_todo(adb, tree, label, exact=True)
    if match['status'] != row['native_status']:
        error('state_unconfirmed')
    # Flutter includes item counts in each visible group heading. Reject an independent
    # device/cloud edit that has made the local cache disagree with those counts.
    for node in tree['nodes']:
        group = app.todo_heading(node)
        if group and int(node['desc'].splitlines()[1]) != sum(r['native_status'] == group for r in data['rows']):
            error('cache_ui_disagree')
    return tree, match


def receipt(ref, row, match):
    if row['title'] != match['title']:
        error('list_title_unconfirmed')
    mode = 'legacy' if row['title'].endswith(' ' + ref) else 'plain'
    return {**app.todo_receipt(match, ref), 'native_id': row['native_id'], 'title_mode': mode,
            'readback_source': 'official_todo_ui_and_cache', 'official_cache_readback': True}


def cache_receipt(ref, row, data):
    return {'title': row['title'], 'native_id': row['native_id'], 'native_status': row['native_status'],
            'title_mode': 'legacy' if row['title'].endswith(' ' + ref) else 'plain', 'reference': ref,
            'readback_source': 'official_todo_cache', 'official_cache_readback': True,
            'official_app_readback': False, 'cache_observed_at_ms': data['observed_at_ms'],
            'glasses_confirmation': 'unobserved'}


def read_if_bound(ref, *, cache_only=False):
    if not DB_PATH.is_file():
        return None
    with database() as db:
        saved = binding(db, ref)
    if saved is None:
        return None
    if saved['native_id'] is None:
        error('creation_unconfirmed')
    if cache_only:
        data = cache()
        profiles_match(data, saved['profile'])
        row = lookup(data, saved['native_id'])
        return cache_receipt(ref, row, data)
    with app.official_screen() as (adb, initial):
        tree = app.verified_todo_list(adb, initial)
        data = cache()
        profiles_match(data, saved['profile'])
        row = lookup(data, saved['native_id'])
        _, match = ui_row(adb, tree, data, row)
        return receipt(ref, row, match)


def pair(row):
    return row['title'], row['native_status']


def check_expected(row, expected, desired):
    if expected is not None and pair(row) != expected and pair(row) != desired:
        error('concurrent_change')


def bind_matching_native(ref, supplied_id, expected, desired, expected_profile, *, bind_only):
    data = cache()
    if expected_profile is not None:
        profiles_match(data, expected_profile)
    row = lookup(data, supplied_id)
    check_expected(row, expected, desired)
    if pair(row) != desired:
        if bind_only:
            error('bind_only_mismatch')
        return None
    profile = data['profile_key']
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        data = cache()
        profiles_match(data, profile)
        row = lookup(data, supplied_id)
        if pair(row) != desired:
            error('concurrent_change')
        saved = binding(db, ref)
        if saved is not None:
            profiles_match(data, saved['profile'])
            if saved['native_id'] is None:
                error('creation_unconfirmed')
            if saved['native_id'] != supplied_id:
                error('binding_conflict')
        # A stale caller can never claim another bound ID. Distinct native IDs with the
        # same title can be bound independently because this path performs no UI action.
        bind(db, ref, profile, row)
    return {'state': 'synced_to_official_app', 'created': False, 'updated': False,
            **cache_receipt(ref, row, data)}


def observe_after(adb, display, previous, native_id, title, desired, deadline):
    # A title without a prior stable ID is used only immediately after confirmed creation
    # in this same UI transaction. It is never used to adopt a row on a later request.
    old_ids = {r['native_id'] for r in previous['rows']}
    for delay in (0, .3, .6, 1, 1.5):
        if time.monotonic() + delay >= deadline:
            break
        time.sleep(delay)
        data = cache()
        profiles_match(data, previous['profile_key'])
        if native_id is None:
            candidates = [r for r in data['rows'] if r['title'] == title and r['native_id'] not in old_ids]
        else:
            candidates = [r for r in data['rows'] if r['native_id'] == native_id and r['title'] == title]
        if len(candidates) > 1:
            error('binding_conflict')
        if not candidates or candidates[0]['native_status'] != desired:
            continue
        row = candidates[0]
        tree = app.snapshot(adb, display, app.OFFICIAL)
        tree, match = ui_row(adb, tree, data, row)
        return data, tree, row, match
    error('write_unconfirmed')


def recover_owned_rename(db, profile, ref, original, title, before_ui, deadline):
    """One continuation under the original UI lock, after a guarded SET_TEXT on the exact old row."""
    native_id = original['native_id']
    old = pair(original)
    desired = (title, original['native_status'])

    def read_owner():
        data = cache()
        profiles_match(data, profile)
        saved = binding(db, ref)
        if saved is None or (saved['profile'], saved['native_id']) != (profile, native_id):
            error('binding_conflict')
        row = lookup(data, native_id)
        check_expected(row, old, desired)
        if pair(row) == old:
            unique_title(data, old[0], native_id)
            unique_title(data, title, native_id)
        return data, row

    def cached_result(data, row):
        bind(db, ref, profile, row)
        return {'state': 'synced_to_official_app', 'created': False, 'updated': False,
                **cache_receipt(ref, row, data)}

    data, current = read_owner()
    if pair(current) == desired:
        return cached_result(data, current)
    if time.monotonic() + 3 >= deadline:
        error('write_unconfirmed')
    if before_ui is not None:
        before_ui()
    with app._open_official_screen() as (adb, initial):
        display = initial['display']
        # Never navigate to, reopen, or write an editor in the replacement display.
        # A naturally restored sheet must contain the same single guarded NEW text.
        data, current = read_owner()
        if pair(current) == desired:
            return cached_result(data, current)
        app.owned_todo_field(initial, display)
        app.confirm_todo_draft(adb, display, title)
        if before_ui is not None:
            before_ui()
        data, current = read_owner()
        if pair(current) == desired:
            return cached_result(data, current)
        if time.monotonic() + 2 >= deadline:
            error('write_unconfirmed')
        app.dismiss_owned_todo(adb, display, title, title, exact=True)
        _, _, row, match = observe_after(adb, display, data, native_id, title, old[1], deadline)
        bind(db, ref, profile, row)
        return {'state': 'synced_to_official_app', 'created': False, 'updated': True,
                'recovered_from_owned_draft': True, **receipt(ref, row, match)}


def sync(data, *, before_ui=None):
    allowed = {'title', 'reference', 'title_mode', 'native_id', 'desired_status', 'previously_synced',
               'expected_native', 'bind_only', 'expected_profile', 'background_rename'}
    title, ref = data.get('title'), data.get('reference')
    supplied_id, expected = data.get('native_id'), data.get('expected_native')
    want_status = data.get('desired_status', 'open')
    managed = data.get('previously_synced', False)
    bind_only = data.get('bind_only', False)
    expected_profile = data.get('expected_profile')
    background = data.get('background_rename',False)
    if (data.keys() - allowed or data.get('title_mode') != 'plain' or not isinstance(title, str)
            or not title.strip() or title != title.strip() or not title.isprintable() or len(title) > 110
            or not isinstance(ref, str) or not app.TODO_REFERENCE.fullmatch(ref)
            or app.TODO_REFERENCE.search(title) or want_status not in ('open', 'done') or type(managed) != bool
            or type(background) != bool or type(bind_only) != bool or (bind_only and (supplied_id is None or expected is None))
            or (expected_profile is not None and (not isinstance(expected_profile, str)
                or not re.fullmatch(r'[a-f0-9]{64}', expected_profile)))
            or (supplied_id is not None and (not isinstance(supplied_id, str) or not ID.fullmatch(supplied_id)))
            or (expected is not None and (not isinstance(expected, dict) or expected.keys() != {'title', 'status'}
                or not isinstance(expected['title'], str) or not 1 <= len(expected['title']) <= 6000
                or expected['status'] not in ('open', 'done')))):
        raise app.OfficialAppError('rayneo_invalid_todo', 400)
    expected_pair = (expected['title'], expected['status']) if expected else None
    can_reopen = bool(managed and expected_profile and supplied_id and expected_pair
                      and expected_pair[1] == want_status and expected_pair[0] != title)
    if background and (not can_reopen or bind_only):
        raise app.OfficialAppError('rayneo_invalid_todo',400)
    desired = (title, want_status)
    if supplied_id is not None and expected_pair is not None:
        observed = bind_matching_native(ref, supplied_id, expected_pair, desired, expected_profile, bind_only=bind_only)
        if observed is not None:
            return observed
    if list_label(title) != title:
        error('target_title_not_fully_visible')
    if expected_profile is not None:
        profiles_match(cache(), expected_profile)
    if before_ui is not None:
        before_ui()
    deadline = time.monotonic() + (45 if background else 24)
    with database() as db, ExitStack() as operation:
        if can_reopen:
            # Keep the exclusive phone lock continuously, even across replacement of the virtual display.
            operation.enter_context(app.official_ui_exclusive())
        screen = operation.enter_context(ExitStack())
        adb, initial = screen.enter_context(app._open_official_screen() if can_reopen else app.official_screen())
        app.bridge(adb, 'status')
        tree = app.verified_todo_list(adb, initial)
        listing = cache()
        profile = listing['profile_key']
        if expected_profile is not None:
            profiles_match(listing, expected_profile)
        saved = binding(db, ref)
        created = updated = False
        if saved is not None:
            profiles_match(listing, saved['profile'])
            if saved['native_id'] is None:
                error('creation_unconfirmed')
            if supplied_id is not None and supplied_id != saved['native_id']:
                error('binding_conflict')
            row = lookup(listing, saved['native_id'])
            if expected_pair is None:
                expected_pair = (saved['last_title'], saved['last_status'])
        elif supplied_id is not None:
            if expected_pair is None:
                error('expected_native_required')
            row = lookup(listing, supplied_id)
        else:
            prior = [r for r in listing['rows'] if r['title'].endswith(' ' + ref)]
            if len(prior) > 1 or (prior and not managed):
                error('binding_conflict')
            row = prior[0] if prior else None
            if managed and row is None:
                error('bound_id_missing')
        if row is not None:
            check_expected(row, expected_pair, desired)
            unique_title(listing, title, row['native_id'])
            tree, match = ui_row(adb, tree, listing, row, for_rename=row['title'] != title)
            owner = db.execute('SELECT reference FROM native_binding WHERE profile=? AND native_id=?',
                               (profile, row['native_id'])).fetchone()
            if owner is not None and owner['reference'] != ref:
                error('binding_conflict')
            if saved is None:
                bind(db, ref, profile, row)
        else:
            if want_status != 'open' or expected is not None:
                error('bound_id_missing')
            unique_title(listing, title)
            display = tree['display']
            def before_submit():
                nonlocal listing
                listing = cache()
                profiles_match(listing, profile)
                unique_title(listing, title)
                if before_ui is not None:
                    before_ui()
                reserve(db, ref, profile)
            app.create_todo(adb, tree, title, title, exact=True, before_submit=before_submit)
            listing, tree, row, match = observe_after(adb, display, listing, None, title, 'open', deadline)
            bind(db, ref, profile, row)
            created = True
        if row['title'] != title:
            fresh = cache()
            profiles_match(fresh, profile)
            current = lookup(fresh, row['native_id'])
            check_expected(current, pair(row), pair(row))
            unique_title(fresh, title, row['native_id'])
            tree, match = ui_row(adb, app.snapshot(adb, tree['display'], app.OFFICIAL), fresh, current, for_rename=True)
            if before_ui is not None:
                before_ui()
            if can_reopen:
                guarded_set = False
                def mark_guarded_set():
                    nonlocal guarded_set
                    guarded_set = True
                try:
                    app.edit_todo(adb, tree, match['row'], title, title, exact=True, expected=row['title'],
                                  on_guarded_set=mark_guarded_set)
                except app.OfficialAppError as exc:
                    if not guarded_set or str(exc) not in ('rayneo_field_readback_unconfirmed', 'rayneo_todo_write_unconfirmed'):
                        raise
                    try:
                        screen.close()  # Normal teardown checks the main-screen foreground before reopening.
                        return recover_owned_rename(db, profile, ref, row, title, before_ui, deadline)
                    except app.OfficialAppError as later:
                        reason = str(later)
                        if reason in ('rayneo_todo_profile_changed', 'rayneo_todo_binding_conflict',
                                      'rayneo_todo_concurrent_change','rayneo_todo_bound_id_missing'):
                            raise
                        # SET_TEXT already ran. A startup error opening the second display is
                        # no longer proof that nothing changed on the first display.
                        code = reason[7:] if re.fullmatch(r'rayneo_[a-z_]{1,54}',reason) else 'unconfirmed'
                        raise app.OfficialAppError('rayneo_rename_recovery_' + code, later.status) from later
            else:
                app.edit_todo(adb, tree, match['row'], title, title, exact=True, expected=row['title'])
            listing, tree, row, match = observe_after(adb, tree['display'], fresh, row['native_id'],
                                                      title, row['native_status'], deadline)
            updated = True
        if row['native_status'] != want_status:
            fresh = cache()
            profiles_match(fresh, profile)
            current = lookup(fresh, row['native_id'])
            check_expected(current, pair(row), pair(row))
            tree, match = ui_row(adb, app.snapshot(adb, tree['display'], app.OFFICIAL), fresh, current)
            if not 95 <= match['toggle']['y'] <= 1125 or time.monotonic() + 3 >= deadline:
                error('control_not_visible')
            if before_ui is not None and not updated:
                before_ui()
            app.tap_node(adb, tree, match['toggle'])
            listing, tree, row, match = observe_after(adb, tree['display'], fresh, row['native_id'],
                                                      title, want_status, deadline)
            updated = True
        bind(db, ref, profile, row)
        return {'state': 'synced_to_official_app', 'created': created, 'updated': updated, **receipt(ref, row, match)}
