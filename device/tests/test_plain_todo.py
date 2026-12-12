# SPDX-License-Identifier: Apache-2.0
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
"""Check plain native titles, durable ownership and conflicts using synthetic official rows."""

from contextlib import ExitStack, contextmanager, nullcontext
from io import BytesIO
import gzip
import importlib.util
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import official_android as app
import plain_todo as plain


REF = '[NX1-1234567890]'
OTHER = '[NX1-fedcba9876]'
NATIVE = '876543210123456789'
MANUAL = '876543210123456788'


def row(native_id, title, status='open'):
    return {'native_id': native_id, 'title': title, 'native_status': status}


class PlainTodoTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        folder = self.stack.enter_context(TemporaryDirectory())
        self.stack.enter_context(patch.object(plain, 'DB_PATH', Path(folder) / 'bindings.sqlite'))
        self.rows = []
        self.profile = 'd' * 64
        self.values = {'reference': REF, 'title_mode': 'plain', 'title': '整理笔记'}
        self.adb = Mock()
        self.stack.enter_context(patch.object(plain, 'cache', side_effect=lambda: {
            'complete': True, 'profile_key': self.profile, 'observed_at_ms': 1234,
            'rows': [r.copy() for r in self.rows]}))
        self.stack.enter_context(patch.object(app, 'official_screen', side_effect=lambda: nullcontext((self.adb, self.tree()))))
        self.stack.enter_context(patch.object(app, 'bridge'))
        self.stack.enter_context(patch.object(app, 'snapshot', side_effect=lambda *_args: self.tree()))
        self.create = self.stack.enter_context(patch.object(app, 'create_todo', side_effect=self.on_create))
        self.edit = self.stack.enter_context(patch.object(app, 'edit_todo', side_effect=self.on_edit))
        self.tap = self.stack.enter_context(patch.object(app, 'tap_node', side_effect=self.on_tap))

    def tree(self):
        def node(desc='', y=65, x=270, parent=-1, click=False, cls='android.view.View'):
            return dict(desc=desc, y=y, x=x, parent=parent, clickable=click, editable=False,
                        text='', id='', **{'class': cls})
        nodes = [node('待办'), node('创建待办', click=True)]
        for status, heading in (('open', '进行中'), ('done', '已完成')):
            subset = [r for r in self.rows if r['native_status'] == status]
            nodes.append(node(f'{heading}\n{len(subset)}', 100 + 32 * len(nodes), click=True))
            for r in subset:
                p = len(nodes)
                # Match Java String.subSequence and String.getBytes(UTF_8).
                description = r['title'].encode('utf-16-le')[:320].decode('utf-16-le', 'surrogatepass')
                description = description.encode('utf-8', 'replace').decode('utf-8')
                nodes += [node(description, 100 + 32*p, click=True),
                          node(y=100 + 32*p, x=60, parent=p, click=True, cls='android.widget.ImageView')]
        return dict(nodes=nodes, package=app.OFFICIAL, display=2, windows=1, truncated=False)

    def on_create(self, adb, tree, title, ref, *, exact, before_submit):
        self.assertEqual(title, ref)
        self.assertTrue(exact)
        self.assertNotIn('NX1-', title)
        before_submit()
        self.assertTrue(plain.outbound_todo_state(self.profile)['pending'])
        self.rows.append(row(NATIVE, title))

    def on_edit(self, adb, tree, old, title, ref, *, exact, expected):
        self.assertTrue(exact)
        group_rows = [r for status in ('open', 'done') for r in self.rows if r['native_status'] == status]
        controls = [n for n in tree['nodes'] if n['class'] == 'android.widget.ImageView']
        index = next(i for i, c in enumerate(controls) if tree['nodes'][c['parent']] == old)
        self.assertEqual(expected, group_rows[index]['title'])
        group_rows[index]['title'] = title

    def on_tap(self, adb, tree, control):
        title = tree['nodes'][control['parent']]['desc']
        r = next(r for r in self.rows if r['title'] == title)
        r['native_status'] = 'done' if r['native_status'] == 'open' else 'open'

    def test_create_rename_complete_and_read_back_same_native_id(self):
        a = plain.sync(self.values)
        self.assertEqual((a['title'], a['native_id'], a['created']), ('整理笔记', NATIVE, True))
        self.assertFalse(plain.sync(self.values)['created'])
        args = {**self.values, 'title':'整理生物笔记', 'desired_status':'done', 'previously_synced':True,
                'expected_native':{'title':'整理笔记','status':'open'}}
        b = plain.sync(args)
        self.assertEqual((b['native_id'], b['native_status'], b['title']), (NATIVE, 'done', '整理生物笔记'))
        self.assertEqual(app.official_todo_state({'reference': REF})['title'], '整理生物笔记')
        self.assertFalse(plain.sync(args)['updated'])
        self.assertEqual(self.create.call_count, 1)
        self.assertEqual(self.tap.call_count, 1)

    def test_migrate_existing_marked_task_preserves_id(self):
        self.rows = [row(NATIVE, '旧标题 ' + REF), row(MANUAL, '其他待办')]
        result = plain.sync({**self.values, 'previously_synced':True})
        self.assertEqual(result['native_id'], NATIVE)
        self.assertEqual(self.rows, [row(NATIVE, '整理笔记'), row(MANUAL, '其他待办')])
        self.create.assert_not_called()

    def test_never_adopt_handwritten_or_duplicate_title(self):
        self.rows = [row(MANUAL, self.values['title'])]
        with self.assertRaisesRegex(app.OfficialAppError, 'duplicate_title'):
            plain.sync(self.values)
        self.create.assert_not_called()
        self.edit.assert_not_called()
        self.rows.append(row(NATIVE, '待迁移 ' + REF))
        with self.assertRaisesRegex(app.OfficialAppError, 'duplicate_title'):
            plain.sync({**self.values, 'previously_synced':True})
        self.edit.assert_not_called()

    def test_manual_rename_reused_old_title_cannot_change_different_id(self):
        plain.sync(self.values)
        self.rows[0]['title'] = '手机手工修改'
        self.rows.append(row(MANUAL, '整理笔记'))
        with self.assertRaisesRegex(app.OfficialAppError, 'concurrent_change'):
            plain.sync({**self.values, 'title':'新的短标题', 'previously_synced':True})
        self.edit.assert_not_called()
        self.assertEqual(app.official_todo_state({'reference': REF})['title'], '手机手工修改')

    def test_explicit_native_id_needs_expected_and_can_only_belong_to_one_ref(self):
        self.rows = [row(NATIVE, '整理笔记')]
        with self.assertRaisesRegex(app.OfficialAppError, 'expected_native_required'):
            plain.sync({**self.values, 'native_id': NATIVE})
        args = {**self.values, 'native_id':NATIVE, 'expected_native':{'title':'整理笔记','status':'open'}}
        self.assertFalse(plain.sync(args)['created'])
        with self.assertRaisesRegex(app.OfficialAppError, 'binding_conflict'):
            plain.sync({**args, 'reference':OTHER})
        self.create.assert_not_called()

    def test_uncertain_submit_and_account_change_fail_closed(self):
        def interrupted(*args, **kwargs):
            kwargs['before_submit']()
            self.rows.append(row(MANUAL, '整理笔记'))
            raise app.OfficialAppError('rayneo_todo_write_unconfirmed')
        self.create.side_effect = interrupted
        with self.assertRaisesRegex(app.OfficialAppError, 'write_unconfirmed'):
            plain.sync(self.values)
        with self.assertRaisesRegex(app.OfficialAppError, 'creation_unconfirmed'):
            plain.sync(self.values)
        self.assertEqual(self.create.call_count, 1)
        self.assertEqual(plain.outbound_todo_state(self.profile), {'by_id': {}, 'pending': True})
        self.profile = 'second_profile'
        with self.assertRaisesRegex(app.OfficialAppError, 'profile_changed'):
            plain.sync(self.values)

    def test_failure_before_submit_allows_single_safe_retry(self):
        self.create.side_effect = app.OfficialAppError('rayneo_todo_editor_not_observed')
        with self.assertRaisesRegex(app.OfficialAppError, 'editor_not_observed'):
            plain.sync(self.values)
        self.assertEqual(plain.outbound_todo_state(self.profile), {'by_id':{},'pending':False})
        self.create.side_effect = self.on_create
        self.assertTrue(plain.sync(self.values)['created'])
        self.assertEqual([r['native_id'] for r in self.rows], [NATIVE])

    def interrupted_bound_rename(self, *, guarded=True, on_write=None, on_reopen=None):
        self.rows = [row(NATIVE, '原标题'), row(MANUAL, '保留其它待办')]
        with plain.database() as db:
            plain.bind(db, REF, self.profile, self.rows[0])
        screens = []
        @contextmanager
        def opening():
            self.assertTrue(app.UI_LOCK.locked())
            if screens:
                self.assertEqual(screens, ['opened', 'closed'])
                if on_reopen:
                    on_reopen()
                editor = self.tree()
                editor['display'] = 3
                editor['nodes'] = [dict(editor['nodes'][0], desc='编辑待办'),
                                   dict(editor['nodes'][0], desc='', editable=True)]
                initial = editor
            else:
                initial = self.tree()
            screens.append('opened')
            try:
                yield self.adb, initial
            finally:
                screens.append('closed')
        def interrupted(*args, on_guarded_set, **kwargs):
            self.assertEqual(kwargs['expected'], '原标题')
            if guarded:
                on_guarded_set()
            if on_write:
                on_write()
            raise app.OfficialAppError('rayneo_field_readback_unconfirmed')
        self.edit.side_effect = interrupted
        self.stack.enter_context(patch.object(app, '_open_official_screen', side_effect=opening))
        self.stack.enter_context(patch.object(app, 'snapshot', side_effect=lambda adb, display, pkg: dict(self.tree(), display=display)))
        proof = self.stack.enter_context(patch.object(app, 'confirm_todo_draft'))
        dismiss = self.stack.enter_context(patch.object(app, 'dismiss_owned_todo'))
        args = dict(self.values, native_id=NATIVE, expected_profile=self.profile, previously_synced=True,
                    expected_native={'title':'原标题','status':'open'})
        return args, screens, proof, dismiss

    def test_continuous_single_reopen_closes_exact_guarded_new_and_reads_same_id(self):
        args, screens, proof, dismiss = self.interrupted_bound_rename()
        def close(adb, display, title, ref, *, exact):
            self.assertTrue(app.UI_LOCK.locked())
            self.assertTrue(exact)
            proof.assert_called_once_with(adb, 3, title)
            self.assertEqual(display, 3)
            self.rows[0]['title'] = title
        dismiss.side_effect = close
        result = plain.sync(args)
        self.assertEqual((result['recovered_from_owned_draft'], result['native_id'], result['native_status']),
                         (True, NATIVE, 'open'))
        self.assertTrue(result['official_cache_readback'] and result['official_app_readback'])
        self.assertEqual(screens, ['opened','closed','opened','closed'])
        self.assertFalse(app.UI_LOCK.locked())
        self.edit.assert_called_once()
        self.create.assert_not_called()
        self.tap.assert_not_called()

    def test_no_reopen_without_guarded_source_edit_and_no_adoption_on_future_request(self):
        args, screens, proof, dismiss = self.interrupted_bound_rename(guarded=False)
        with self.assertRaisesRegex(app.OfficialAppError, 'field_readback_unconfirmed'):
            plain.sync(args)
        self.assertEqual(screens, ['opened','closed'])
        # Simulate a later invocation opening the same-looking editor, without the earlier local callback.
        with self.assertRaisesRegex(app.OfficialAppError, 'editor_in_use'):
            plain.sync(args)
        self.edit.assert_called_once()
        proof.assert_not_called()
        dismiss.assert_not_called()

    def test_persisted_new_read_by_id_skips_reopening_any_editor(self):
        args, screens, proof, dismiss = self.interrupted_bound_rename(on_write=lambda: self.rows[0].update(title='整理笔记'))
        result = plain.sync(args)
        self.assertEqual((result['native_id'], result['readback_source']), (NATIVE,'official_todo_cache'))
        self.assertFalse(result['official_app_readback'])
        self.assertEqual(screens, ['opened','closed'])
        proof.assert_not_called()
        dismiss.assert_not_called()

    def test_extended_budget_rejects_unbound_create_or_mixed_status_request(self):
        for extra in ({},dict(native_id=NATIVE,expected_profile=self.profile,previously_synced=True,
                              expected_native={'title':'原标题','status':'open'},desired_status='done')):
            with self.subTest(extra=extra), self.assertRaisesRegex(app.OfficialAppError,'rayneo_invalid_todo'):
                plain.sync(dict(self.values,background_rename=True,**extra))
        self.edit.assert_not_called()
        self.create.assert_not_called()

    def test_second_display_not_ready_after_set_cannot_become_a_prewrite_error(self):
        def unavailable():
            raise app.OfficialAppError('rayneo_ui_not_ready')
        args,_,proof,dismiss = self.interrupted_bound_rename(on_reopen=unavailable)
        with self.assertRaisesRegex(app.OfficialAppError,'^rayneo_rename_recovery_ui_not_ready$'):
            plain.sync(dict(args,background_rename=True))
        proof.assert_not_called()
        dismiss.assert_not_called()

    def test_reopened_unknown_draft_receives_no_key(self):
        args, _, proof, dismiss = self.interrupted_bound_rename()
        proof.side_effect = app.OfficialAppError('rayneo_field_readback_unconfirmed')
        with self.assertRaisesRegex(app.OfficialAppError, 'field_readback_unconfirmed'):
            plain.sync(args)
        dismiss.assert_not_called()
        self.assertEqual(self.rows[0]['title'], '原标题')

    def test_guarded_new_does_not_override_rival_id_or_changed_native_status(self):
        for change, reason in ((lambda rows: rows[1].update(title='整理笔记'),'duplicate_title'),
                               (lambda rows: rows[0].update(native_status='done'),'concurrent_change'),
                               (lambda rows: rows[0].update(native_id='5678'),'bound_id_missing')):
            with self.subTest(reason=reason):
                args, _, proof, dismiss = self.interrupted_bound_rename(on_reopen=lambda: change(self.rows))
                with self.assertRaisesRegex(app.OfficialAppError, reason):
                    plain.sync(args)
                proof.assert_not_called()
                dismiss.assert_not_called()

    def test_capture_after_exact_draft_proof_prevents_dismissal(self):
        args, _, proof, dismiss = self.interrupted_bound_rename()
        def recording_guard():
            if proof.called:
                raise app.OfficialAppError('rayneo_recording_in_use')
        with self.assertRaisesRegex(app.OfficialAppError, 'recording_in_use'):
            plain.sync(args, before_ui=recording_guard)
        dismiss.assert_not_called()
        self.assertFalse(app.UI_LOCK.locked())

    def test_account_and_reference_are_rechecked_after_matching_the_exact_draft(self):
        def remove_binding():
            with plain.database() as db, db:
                db.execute('DELETE FROM native_binding WHERE reference=?', (REF,))
        for change, reason in ((remove_binding, 'binding_conflict'),
                               (lambda: setattr(self, 'profile','e'*64), 'profile_changed')):
            with self.subTest(reason=reason):
                args, _, proof, dismiss = self.interrupted_bound_rename()
                proof.side_effect = lambda *args: change()
                with self.assertRaisesRegex(app.OfficialAppError, reason):
                    plain.sync(args)
                dismiss.assert_not_called()

    def test_ui_count_disagrees_with_cache(self):
        self.rows = [row(NATIVE, '整理笔记'), row(MANUAL, '其他待办')]
        tree = self.tree()
        incomplete = {'rows': self.rows[:1]}
        with self.assertRaisesRegex(app.OfficialAppError, 'cache_ui_disagree'):
            plain.ui_row(self.adb, tree, incomplete, self.rows[0])

    def test_same_title_in_different_group_denied(self):
        plain.sync(self.values)
        self.rows.append(row(MANUAL, '整理笔记', 'done'))
        with self.assertRaisesRegex(app.OfficialAppError, 'duplicate_title'):
            plain.sync({**self.values, 'desired_status':'done'})
        self.tap.assert_not_called()

    def test_shorten_multiline_and_long_titles_uses_full_editor_guard_then_same_id(self):
        for source in ('甲' * 6000, '首行\r\n' + '乙' * 5996, '🧪' * 6000,
                       '甲' * 159 + '🧪' + '尾', '甲' * 158 + '🧪' + '尾'):
            with self.subTest(first_line_len=len(source.splitlines()[0])):
                self.rows = [row(NATIVE, source)]
                args = {**self.values, 'native_id':NATIVE, 'desired_status':'done',
                        'expected_native':{'title':source, 'status':'open'}}
                self.edit.reset_mock()
                result = plain.sync(args)
                self.assertEqual((result['native_id'], result['title'], result['native_status']),
                                 (NATIVE, self.values['title'], 'done'))
                self.assertEqual(self.edit.call_args.kwargs['expected'], source)
        self.assertEqual(plain.list_label('甲' * 159 + '🧪' + '尾'), '甲' * 159 + '?')
        self.assertEqual(plain.list_label('甲' * 158 + '🧪' + '尾'), '甲' * 158 + '🧪')

    def test_ambiguous_visible_prefixes_never_open_editor_or_toggle(self):
        for source, rival in [('甲' * 160 + 'a', '甲' * 160 + 'b'), ('首行\n细节', '首行'),
                              ('甲' * 159 + '🧪', '甲' * 159 + '?'), ('\n空第一行', '其他')]:
            self.rows = [row(NATIVE, source), row(MANUAL, rival, 'done')]
            args = {**self.values, 'native_id':NATIVE, 'desired_status':'done',
                    'expected_native':{'title':source, 'status':'open'}}
            with self.assertRaisesRegex(app.OfficialAppError, 'ambiguous_list_title|list_title_unconfirmed'):
                plain.sync(args)
            self.assertEqual(self.rows[0]['title'], source)
        self.edit.assert_not_called()
        self.tap.assert_not_called()

    def test_long_title_limited_to_editor_selection_and_exact_old_value_required(self):
        source = 'a' * 5980 + '\n原文'
        self.rows = [row(NATIVE, source)]
        args = {**self.values, 'native_id': NATIVE, 'expected_native':{'title':source,'status':'open'}}
        with self.assertRaisesRegex(app.OfficialAppError, 'list_title_unconfirmed'):
            plain.ui_row(self.adb, self.tree(), {'rows':self.rows}, self.rows[0])
        self.edit.side_effect = RuntimeError('rayneo_field_precondition_failed')
        with self.assertRaisesRegex(RuntimeError, 'rayneo_field_precondition_failed'):
            plain.sync({**args, 'desired_status':'done'})
        self.assertEqual(self.edit.call_args.kwargs['expected'], source)
        self.assertEqual(self.rows, [row(NATIVE, source)])
        self.tap.assert_not_called()
        with self.assertRaisesRegex(app.OfficialAppError, 'rayneo_invalid_todo'):
            plain.sync({**args, 'expected_native':{'title':'甲' * 6001, 'status':'open'}})
        with self.assertRaisesRegex(app.OfficialAppError, 'target_title_not_fully_visible'):
            plain.sync({**args, 'title':'🧪' * 81})

    def test_recording_safe_bind_and_independent_read_do_not_open_screen(self):
        self.rows = [row(NATIVE, '整理笔记'), row(MANUAL, '整理笔记')]
        args = {**self.values, 'native_id':NATIVE, 'expected_native':{'title':'整理笔记', 'status':'open'},
                'previously_synced': True, 'expected_profile': self.profile, 'bind_only': True}
        with patch.object(app, 'official_screen', side_effect=AssertionError('opened UI')):
            a = plain.sync(args)
            self.assertEqual(plain.sync(args), a)
            b = app.official_todo_state({'reference':REF, 'readback':'cache'})
            self.assertEqual((b['readback_source'], b['native_id']), ('official_todo_cache', NATIVE))
            self.assertFalse(a['official_app_readback'] or b['official_app_readback'])
            self.assertTrue(a['official_cache_readback'] and b['official_cache_readback'])
            self.assertEqual(b['cache_observed_at_ms'], 1234)
            self.assertEqual(plain.outbound_todo_state(self.profile), {'by_id':{NATIVE:REF},'pending':False})

    def test_mismatch_and_profile_switch_before_bind_never_write_retry_works(self):
        self.rows = [row(NATIVE, '旧标题')]
        args = {**self.values, 'native_id':NATIVE, 'expected_native':{'title':'旧标题','status':'open'},
                'expected_profile':self.profile, 'bind_only':True}
        with patch.object(app, 'official_screen', side_effect=AssertionError('opened UI')):
            with self.assertRaisesRegex(app.OfficialAppError, 'bind_only_mismatch'):
                plain.sync(args)
            with self.assertRaisesRegex(app.OfficialAppError, 'profile_changed'):
                plain.sync({**args, 'expected_profile':'f'*64})
            with self.assertRaisesRegex(app.OfficialAppError, 'binding_missing'):
                app.official_todo_state({'reference':REF,'readback':'cache'})
            self.assertEqual(plain.outbound_todo_state(self.profile), {'by_id':{},'pending':False})
            self.rows[0]['title'] = '整理笔记'
            self.assertEqual(plain.sync(args)['title'], '整理笔记')

    def test_cache_changes_between_read_and_binding(self):
        args = {**self.values, 'native_id':NATIVE, 'expected_native':{'title':'整理笔记','status':'open'},
                'expected_profile':self.profile, 'bind_only':True}
        old = {'profile_key':self.profile, 'rows':[row(NATIVE,'整理笔记')]}
        new = {'profile_key':self.profile, 'rows':[row(NATIVE,'手机修改')]}
        with patch.object(plain, 'cache', side_effect=[old, new]), patch.object(app, 'official_screen') as screen:
            with self.assertRaisesRegex(app.OfficialAppError, 'concurrent_change'):
                plain.sync(args)
            screen.assert_not_called()
        self.assertEqual(plain.outbound_todo_state(self.profile), {'by_id':{},'pending':False})

    def test_busy_recording_stops_before_open_but_cache_only_still_works(self):
        busy = Mock(side_effect=app.OfficialAppError('rayneo_recording_in_use'))
        with patch.object(app, 'official_screen', side_effect=AssertionError('opened UI')):
            with self.assertRaisesRegex(app.OfficialAppError, 'recording_in_use'):
                app.sync_official_todo(self.values, before_ui=busy)
            self.rows = [row(NATIVE, '整理笔记')]
            args = {**self.values, 'native_id': NATIVE, 'expected_native':{'title':'整理笔记','status':'open'}}
            self.assertTrue(app.sync_official_todo(args, before_ui=busy)['official_cache_readback'])
            self.assertEqual(busy.call_count, 1)

    def test_recording_begins_before_first_submission_does_not_reserve(self):
        guard = Mock(side_effect=[None, app.OfficialAppError('rayneo_recording_in_use')])
        with self.assertRaisesRegex(app.OfficialAppError, 'recording_in_use'):
            plain.sync(self.values, before_ui=guard)
        self.assertEqual(self.rows, [])
        self.assertFalse(plain.outbound_todo_state(self.profile)['pending'])


class RecordingGuardTest(unittest.TestCase):
    NOW_MS = 1_800_000_000_000

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location('device_records', Path(__file__).resolve().parents[1] / 'records.py')
        cls.records = importlib.util.module_from_spec(spec)
        with patch.object(Path, 'read_text', return_value='synthetic' * 6), patch('http.server.ThreadingHTTPServer'):
            spec.loader.exec_module(cls.records)

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.folder = Path(stack.enter_context(TemporaryDirectory())).resolve()
        for flag in ('O_NOFOLLOW','O_NONBLOCK'):
            if not hasattr(os, flag):
                stack.enter_context(patch.object(os, flag, 0, create=True))

    def fixture(self, data, age_ms):
        p = self.folder / ('a' * 40 + '.json.gz')
        with gzip.open(p, 'wt', encoding='utf-8') as f:
            json.dump(data, f)
        t = (self.NOW_MS-age_ms)*1_000_000
        os.utime(p, ns=(t,t))
        return self.records.recent_open_intake(self.folder, self.NOW_MS)

    def test_todo_sync_accepts_wire_encoded_6000_scalar_expectation(self):
        handler = object.__new__(self.records.Handler)
        handler.authorized = Mock(return_value=True)
        handler.respond = Mock()
        source = {'expected_native':{'title':'🧪' * 6000, 'status':'open'}}
        payload = json.dumps(source).encode('ascii')
        self.assertGreater(len(payload), 25_000)
        with patch.object(self.records, 'sync_official_todo', return_value={}) as sync:
            handler.path = '/v1/todo-sync'
            handler.headers = {'Content-Length': str(len(payload))}
            handler.rfile = BytesIO(payload)
            handler.do_POST()
            self.assertEqual(sync.call_args.args[0], source)
            handler.respond.assert_called_once_with(200, {})
            for path, size in (('/v1/todo-sync', 80_001), ('/v1/note-import', len(payload))):
                handler.path = path
                handler.headers = {'Content-Length': str(size)}
                handler.do_POST()
                error = 'rayneo_invalid_todo' if path == '/v1/todo-sync' else 'rayneo_invalid_note'
                handler.respond.assert_called_with(400, {'error': error})
            self.assertEqual(sync.call_count, 1)

    def test_fresh_unclosed_or_unknown_blocks_and_stale_unclosed_expires(self):
        self.assertEqual(self.fixture({'sessionType':'caption','transcript':{'endedAtMs':None}},3_000),
                         'rayneo_live_captions_in_use')
        self.assertEqual(self.fixture({'sessionType':'recording','transcript':{}},2_000),'rayneo_capture_session_in_use')
        self.assertTrue(self.fixture({'unrecognized_recent_intake':True},2_000))
        self.assertFalse(self.fixture({'sessionType':'caption','transcript':{'endedAtMs':None}},120_001))
        self.assertFalse(self.fixture({'transcript':{'endedAtMs':self.NOW_MS-50}},30))
        self.assertFalse(self.fixture({'cloudEnded':True},30))
        self.assertFalse(self.fixture({'sessionType':'caption','blocked':True},30))

    def test_active_android_mic_blocks_even_when_intakes_are_old(self):
        op = subprocess.CompletedProcess([], 0, 'RECORD_AUDIO: allow; time=+15s (running)', '')
        with patch.object(self.records.subprocess, 'run', return_value=op), patch.object(self.records,'directories') as dirs:
            with self.assertRaisesRegex(app.OfficialAppError, 'recording_in_use'):
                self.records.require_recording_idle()
            dirs.assert_not_called()

    def test_appops_error_stops_but_ordinary_last_used_entry_allows(self):
        fail = subprocess.CompletedProcess([], 1, '', 'permission denied')
        ok = subprocess.CompletedProcess([], 0, 'RECORD_AUDIO: allow; time=+15m duration=+5s', '')
        with patch.object(self.records.subprocess, 'run', side_effect=[fail, ok]), \
                patch.object(self.records,'directories',return_value=(self.folder/'user_1/session_detail_cache/v1',None)):
            with self.assertRaisesRegex(app.OfficialAppError, 'recording_state_unavailable'):
                self.records.require_recording_idle()
            self.records.require_recording_idle()


if __name__ == '__main__':
    unittest.main()
