"""Verify canonical-to-native task transitions using synthetic source/phone data and real SQLite reservations."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import gateway
from operation_store import reserve, finish, remember_todo_link
import workbench_bridge as wb


class TodoStateSyncTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = stack.enter_context(TemporaryDirectory())
        stack.enter_context(patch.dict('os.environ', {'NX1_OPERATION_DB': str(Path(directory) / 'fixture.db')}))
        self.task = {'id': 'test-canonical-task', 'title': 'fixture', 'kind': 'task', 'version': 1,
                     'status': 'open', 'deleted': False}
        digest = hashlib.sha256(self.task['id'].encode()).hexdigest()
        self.reference = '[NX1-' + digest[:10] + ']'
        self.base_id = 'rayneo-todo:' + digest
        self.source = stack.enter_context(patch.object(wb, 'workbench', side_effect=lambda *_, **kw: self.task.copy()))
        self.post = stack.enter_context(patch.object(gateway, 'private_fetch', side_effect=self.phone_write))
        self.get = stack.enter_context(patch.object(gateway, 'read_records', side_effect=self.phone_read))
        self.native = {}

    def test_expanded_task_keeps_spoken_source_after_user_edits_body(self):
        self.task.update(id='rayneo-task-123', title='提交代码评审', body='我的说明',
                         metadata={'rayneo_voice_original_title':'最初的口述', 'rayneo_voice_current_title':'修改后的口述',
                                   'created_source': {'role':'ai', 'actor_id':'integration:nx1-rayneo',
                                                      'action':'rayneo_task_import','verified_application':'RayNeo'},
                                   'rayneo_source_type':'voiceAssistant', 'rayneo_native_id':'123'})
        result = wb.task_detail({'task_id':self.task['id']})['task']
        self.assertEqual(result['rayneo_source_type'],'voiceAssistant')
        self.assertEqual((result['body'],result['first_spoken_text'],result['latest_spoken_text']),
                         ('我的说明','最初的口述','修改后的口述'))
        self.task.update(body='最初的口述')
        self.assertNotIn('first_spoken_text', wb.task_detail({'task_id':self.task['id']})['task'])
        self.task['metadata']['created_source'] = {'reported': self.task['metadata']['created_source']}
        ordinary = wb.task_detail({'task_id':self.task['id']})['task']
        self.assertNotIn('rayneo_source_type', ordinary)
        self.assertNotIn('latest_spoken_text', ordinary)

    def phone_write(self, port, path, key, *, body, timeout):
        self.assertEqual(path, '/v1/todo-sync')
        created = not bool(self.native)
        self.assertEqual(body['title_mode'], 'plain')
        self.native = {'reference': self.reference, 'native_status': body.get('desired_status', 'open'),
                       'title': body['title'], 'title_mode': 'plain', 'native_id': '123456789123456789',
                       'official_app_readback': True}
        return {}, json.dumps({**self.native, 'state': 'synced_to_official_app', 'created': created}).encode()

    def phone_read(self, path, query, *, timeout):
        self.assertEqual((path, query), ('/v1/todo-state', {'reference': self.reference, 'readback': 'cache'}))
        return self.native.copy()

    def sync(self, caller):
        return wb.task_sync_rayneo({'task_id': self.task['id'], 'request_id': caller})

    def test_requested_ui_read_requires_a_current_official_row(self):
        args = {'reference': self.reference, 'readback': 'ui'}
        row = {'reference': self.reference, 'native_status': 'open', 'official_app_readback': True}
        self.get.side_effect = [row, dict(row, official_app_readback=False), dict(row, reference='other'),
                                gateway.DeviceError('rayneo_live_captions_in_use', 409)]
        self.assertEqual(gateway.execute('rayneo_todo_read', args), row)
        for reason in ('state_unconfirmed', 'state_unconfirmed', 'live_captions_in_use'):
            with self.assertRaisesRegex(gateway.DeviceError, reason):
                gateway.execute('rayneo_todo_read', args)
        self.assertEqual(self.get.call_count, 4)
        for call in self.get.call_args_list:
            self.assertEqual(call.args[1], args)

    def test_explicit_cache_never_opens_the_phone_ui(self):
        self.get.side_effect = gateway.DeviceError('rayneo_todo_binding_missing', 409)
        with self.assertRaisesRegex(gateway.DeviceError, 'binding_missing'):
            gateway.execute('rayneo_todo_read', {'reference': self.reference, 'readback': 'cache'})
        self.assertEqual(self.get.call_count, 1)

    def test_public_read_uses_cache_and_only_legacy_binding_falls_back_to_ui(self):
        args = {'reference': self.reference}
        self.get.side_effect = [dict(native_id='123')]
        self.assertEqual(gateway.execute('rayneo_todo_read', args)['native_id'], '123')
        self.assertEqual(self.get.call_args.args[1]['readback'], 'cache')
        self.get.side_effect = [gateway.DeviceError('rayneo_todo_binding_missing', 409), dict(native_id='123')]
        self.assertEqual(gateway.execute('rayneo_todo_read', args)['native_id'], '123')
        self.assertNotIn('readback', self.get.call_args.args[1])
        self.get.side_effect = [gateway.DeviceError('rayneo_todo_cache_expired', 409)]
        with self.assertRaisesRegex(gateway.DeviceError, 'cache_expired'):
            gateway.execute('rayneo_todo_read', args)

    def legacy_receipt(self, version, receipt):
        identity = self.base_id if version == 1 else f'{self.base_id}:v{version}'
        target = {'task_id': self.task['id'], 'request_id': identity, 'version': version}
        self.assertIsNone(reserve('workbench_task_sync_rayneo', target))
        finish(identity, receipt)

    def test_done_reopen_and_replayed_old_request(self):
        first = self.sync('create-open')
        self.assertTrue(first['created'])
        self.assertNotIn('desired_status', self.post.call_args.kwargs['body'])
        self.task.update(version=2, status='done')
        done = self.sync('mark-done')
        self.assertFalse(done['created'])
        self.assertEqual(done['native_status'], 'done')
        self.assertTrue(self.post.call_args.kwargs['body']['previously_synced'])
        self.assertEqual(self.post.call_args.kwargs['body']['desired_status'], 'done')
        self.assertEqual(self.sync('create-open'), first)
        self.assertEqual(self.sync('second-request-for-same-revision'), done)
        self.task.update(version=3, status='open')
        reopened = self.sync('reopen')
        self.assertFalse(reopened['created'])
        self.assertEqual(self.post.call_args.kwargs['body']['desired_status'], 'open')
        self.assertEqual(self.sync('mark-done'), done)
        self.assertEqual(self.post.call_count, 3)

    def test_never_creates_done_or_syncs_other_states(self):
        for status in ('done', 'archived', 'trashed', 'pending'):
            self.task.update(status=status)
            with self.subTest(status=status), self.assertRaises(gateway.DeviceError):
                self.sync('unmanaged-' + status)
        self.task.update(status='open', deleted=True)
        with self.assertRaises(gateway.DeviceError):
            self.sync('deleted')
        self.post.assert_not_called()
        self.get.assert_not_called()

    def test_legacy_managed_receipts_work_and_title_only_phone_response_is_insufficient(self):
        old = {'state': 'synced_to_official_app', 'reference': self.reference, 'official_app_readback': True}
        self.legacy_receipt(1, old)
        self.native = {**old, 'title': 'fixture ' + self.reference}
        migrated = self.sync('current-v1')
        self.assertEqual(migrated['title'], 'fixture')
        self.assertEqual(migrated['title_mode'], 'plain')
        self.assertFalse(migrated['created'])
        self.task.update(version=2, status='done')
        self.post.side_effect = lambda *a, **kw: ({}, json.dumps({**old, 'created': False}).encode())
        pending = self.sync('close')
        self.assertEqual(pending['error'], 'rayneo_todo_state_unconfirmed')
        self.native = {**old, 'title': 'fixture ' + self.reference, 'native_status': 'open'}
        self.assertEqual(self.sync('close'), pending)
        self.get.side_effect = gateway.DeviceError('record_not_found', 404)
        self.assertEqual(self.sync('close'), pending)
        self.assertTrue(all(c.args[0] == '/v1/todo-state' for c in self.get.call_args_list))
        self.get.side_effect = self.phone_read
        self.native.update(native_status='done', title='wrong title ' + self.reference)
        self.assertEqual(self.sync('close'), pending)
        self.native.update(title='fixture', title_mode='plain', native_id='123456789123456789')
        checked = self.sync('close')
        self.assertTrue(checked['reconciled_by_readback'])
        self.assertEqual(checked['native_status'], 'done')
        self.assertEqual(self.post.call_count, 2)

    def test_legacy_startup_error_reclaimed_once_for_racing_retries(self):
        self.sync('initial')
        self.task.update(version=2, status='done')
        self.legacy_receipt(2, {'state': 'unconfirmed', 'error': 'rayneo_ui_not_ready', 'retryable': False})
        called = Event()
        release = Event()

        def delayed_write(*args, **kwargs):
            called.set()
            self.assertTrue(release.wait(5))
            return self.phone_write(*args, **kwargs)

        self.post.side_effect = delayed_write
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.sync, 'retry-same')
            try:
                self.assertTrue(called.wait(5))
                during = self.sync('retry-same')
                self.assertEqual(during, {'state': 'unconfirmed', 'error': 'workbench_task_sync_busy', 'retryable': True})
                self.get.assert_not_called()
            finally:
                release.set()
            confirmed = first.result(timeout=5)
        self.assertEqual(confirmed['native_status'], 'done')
        self.assertEqual(self.sync('retry-same'), confirmed)
        self.assertEqual(self.post.call_count, 2)  # Initial open and exactly one done write.

    def test_legacy_unconfirmed_editor_receipt_requires_a_bound_row_and_account_to_retry(self):
        self.sync('initial')
        self.task.update(version=2, title='更新测试待办')
        identity = self.base_id + ':plain:v2'
        target = {'task_id': self.task['id'], 'request_id': identity, 'version': 2}
        self.assertIsNone(reserve('workbench_task_sync_rayneo', target))
        old = {'state': 'unconfirmed', 'error': 'rayneo_field_change_not_confirmed', 'retryable': False}
        finish(identity, old)
        self.assertEqual(self.sync('no-account-established'), old)
        result = wb.task_sync_rayneo({'task_id': self.task['id'], 'request_id': 'bound-update',
                                      'expected_profile': '1' * 64})
        self.assertEqual(result['native_id'], '123456789123456789')
        self.assertEqual(result['workbench_version'], 2)
        self.assertEqual(self.post.call_args.kwargs['body']['expected_native'], {'title': 'fixture', 'status': 'open'})
        self.assertEqual(self.post.call_count, 2)

    def prepare_uncertain_rename(self, reason='rayneo_field_readback_unconfirmed', *, retryable=False):
        self.sync('create')
        self.task.update(version=2, title='result')
        identity = self.base_id + ':plain:v2'
        target = {'task_id': self.task['id'], 'request_id': identity, 'version': 2}
        self.assertIsNone(reserve('workbench_task_sync_rayneo', target))
        prior = {'state': 'unconfirmed', 'error': reason, 'retryable': retryable}
        finish(identity, prior)
        return prior

    def retry_rename(self):
        return wb.task_sync_rayneo({'task_id': self.task['id'], 'request_id': 'retry',
                                    'expected_profile': '1' * 64})

    def exact_row(self):
        return dict(self.native, profile_key='1' * 64, observed_at_ms=1234, source_type='manual')

    def test_exact_old_bound_rename_recovers_once_even_for_same_revision_import(self):
        self.prepare_uncertain_rename()
        remember_todo_link(self.task['id'], self.native['native_id'], self.reference, 2, 'fixture', 'open')
        self.get.side_effect = [self.exact_row()]
        result = self.retry_rename()
        self.assertEqual(self.get.call_args.args, ('/v1/todo-native-row',
                         {'profile_key':'1' * 64, 'native_id':self.native['native_id']}))
        self.assertEqual(result['native_id'], self.native['native_id'])
        self.assertEqual(result['workbench_version'], 2)
        self.assertFalse(result['created'])
        self.assertEqual(self.post.call_args.kwargs['body']['expected_native'], {'title':'fixture', 'status':'open'})
        self.assertEqual(self.retry_rename(), result)
        self.assertEqual(self.post.call_count, 2)

    def test_second_ambiguous_rename_is_only_read_until_same_id_has_target(self):
        self.prepare_uncertain_rename()
        self.get.side_effect = lambda *args, **kwargs: self.exact_row()
        self.post.side_effect = gateway.DeviceError('rayneo_field_readback_unconfirmed', 409)
        self.assertEqual(self.retry_rename()['state'], 'unconfirmed')
        self.assertEqual(self.retry_rename()['state'], 'unconfirmed')
        self.native.update(title='result')
        result = self.retry_rename()
        self.assertEqual(result['state'], 'synced_to_official_app')
        self.assertTrue(result['official_cache_readback'])
        self.assertFalse(result['official_app_readback'])
        self.assertEqual(result['cache_observed_at_ms'], 1234)
        self.assertEqual(self.post.call_count, 2)

    def test_incomplete_or_conflicting_rename_proofs_never_write_or_acknowledge(self):
        old = self.prepare_uncertain_rename()
        for difference in ({'native_id':'999','title':'result'}, {'reference':'foreign'}, {'reference':None},
                           {'profile_key':'0'*64}, {'native_status':'done'}, {'title':'another'},
                           {'source_type':'suggestion'}, {'observed_at_ms':None}):
            with self.subTest(difference=difference):
                self.get.side_effect = [dict(self.exact_row(), **difference)]
                self.assertEqual(self.retry_rename(), old)
        self.assertEqual(self.post.call_count, 1)

    def test_legacy_retryable_flag_and_future_link_cannot_bypass_identity_proof(self):
        old = dict(self.prepare_uncertain_rename(), retryable=True)
        finish(self.base_id + ':plain:v2', old)
        self.get.side_effect = [dict(self.exact_row(), native_id='999')]
        self.assertEqual(self.retry_rename(), old)
        self.get.reset_mock()
        remember_todo_link(self.task['id'], self.native['native_id'], self.reference, 3, 'fixture', 'open')
        self.assertEqual(self.retry_rename(), old)
        self.get.assert_not_called()
        self.assertEqual(self.post.call_count, 1)

    def test_bound_rename_will_not_overtake_a_new_canonical_version(self):
        old = self.prepare_uncertain_rename()
        def advance(*args, **kwargs):
            self.task.update(version=3, title='independently changed')
            return self.exact_row()
        self.get.side_effect = advance
        self.assertEqual(self.retry_rename(), old)
        self.assertEqual(self.post.call_count, 1)

    def test_source_advanced_during_verified_rename_is_not_signed_for_old_version(self):
        self.prepare_uncertain_rename()
        self.get.side_effect = [self.exact_row()]
        def changed(*args, **kwargs):
            result = self.phone_write(*args, **kwargs)
            self.task.update(version=3, title='independently changed')
            return result
        self.post.side_effect = changed
        result = self.retry_rename()
        self.assertEqual(result['state'], 'unconfirmed')
        self.assertNotIn('workbench_version', result)
        self.assertEqual(self.post.call_count, 2)

    def test_unconfirmed_status_change_and_creation_do_not_gain_a_write_retry(self):
        self.post.side_effect = gateway.DeviceError('rayneo_field_readback_unconfirmed', 409)
        self.assertEqual(self.sync('uncertain-create')['state'], 'unconfirmed')
        self.assertEqual(self.retry_rename()['state'], 'unconfirmed')
        self.assertEqual(self.post.call_count, 1)
        self.task.update(version=2, status='done')
        remember_todo_link(self.task['id'], '123456789123456789', self.reference, 1, 'fixture', 'open')
        self.assertEqual(self.sync('change-status')['state'], 'unconfirmed')
        self.assertEqual(wb.task_sync_rayneo({'task_id':self.task['id'], 'request_id':'change-status',
                                             'expected_profile':'1' * 64})['state'], 'unconfirmed')
        self.assertEqual(self.post.call_count, 2)
        self.assertTrue(all(c.args[0] == '/v1/todo-state' for c in self.get.call_args_list))

    def test_background_timeout_keeps_budget_for_exact_readback_and_never_replays_unknown_old(self):
        self.sync('initial')
        self.task.update(version=2, title='new')
        now = [100.]
        args = {'task_id':self.task['id'],'request_id':'background','expected_profile':'1'*64}
        def timeout(*unused, body, **kw):
            self.assertTrue(body['background_rename'])
            self.assertEqual(kw['timeout'],55)
            now[0] += kw['timeout']
            raise gateway.DeviceError('device_offline_or_timeout')
        self.post.side_effect = timeout
        self.get.side_effect = lambda *a,**kw:self.exact_row()
        with patch.object(wb.time,'monotonic',side_effect=lambda:now[0]):
            first = wb.task_sync_rayneo(args,background=True)
            self.assertTrue(first['state_proof_required'])
            self.assertEqual(wb.task_sync_rayneo(args,background=True),first)
            self.native.update(title='new')  # Delayed phone commit. Read-only reconciliation.
            result = wb.task_sync_rayneo(args,background=True)
        self.assertTrue(result['reconciled_by_readback'])
        self.assertEqual(result['workbench_version'],2)
        self.assertEqual(self.post.call_count,2)
        self.assertTrue(all(c.args[0]=='/v1/todo-native-row' for c in self.get.call_args_list))

    def test_failure_to_reopen_after_guarded_write_is_never_reserved_as_prewrite(self):
        self.sync('initial')
        self.task.update(version=2, title='new')
        args = {'task_id':self.task['id'],'request_id':'postwrite','expected_profile':'1'*64}
        self.post.side_effect = gateway.DeviceError('rayneo_rename_recovery_ui_not_ready',409)
        self.get.side_effect = lambda *a,**kw:self.exact_row()
        first = wb.task_sync_rayneo(args,background=True)
        self.assertTrue(first['state_proof_required'])
        self.assertFalse(first['retryable'])
        self.assertEqual(wb.task_sync_rayneo(args,background=True),first)
        self.assertEqual(self.post.call_count,2)

    def test_background_budget_does_not_expand_creates_or_status_toggles(self):
        args={'task_id':self.task['id'],'request_id':'open','expected_profile':'1'*64}
        wb.task_sync_rayneo(args,background=True)
        self.task.update(version=2,status='done')
        wb.task_sync_rayneo(dict(args,request_id='finish'),background=True)
        for call in self.post.call_args_list:
            self.assertLessEqual(call.kwargs['timeout'],29)
            self.assertNotIn('background_rename',call.kwargs['body'])

    def test_editor_not_observed_receipt_reconciles_target_after_phone_link_advanced(self):
        self.prepare_uncertain_rename('rayneo_todo_editor_not_observed')
        self.native.update(title='result')
        remember_todo_link(self.task['id'], self.native['native_id'], self.reference, 2, 'result', 'open')
        self.get.side_effect = [self.exact_row()]
        result = self.retry_rename()
        self.assertEqual(result['workbench_version'],2)
        self.assertEqual(result['native_id'],self.native['native_id'])
        self.assertTrue(result['official_cache_readback'] and result['reconciled_by_readback'])
        self.assertFalse(result['official_app_readback'])
        self.assertEqual(self.post.call_count,1)  # Initial setup only.
        self.get.assert_called_once()

    def test_editor_not_observed_and_field_readback_share_one_scoped_recovery(self):
        self.prepare_uncertain_rename('rayneo_todo_editor_not_observed')
        self.get.side_effect = lambda *a,**kw:self.exact_row()
        self.post.side_effect = gateway.DeviceError('rayneo_field_readback_unconfirmed',409)
        failed = self.retry_rename()
        self.assertEqual(failed['error'],'rayneo_field_readback_unconfirmed')
        self.assertEqual(self.retry_rename(),failed)
        self.assertEqual(self.post.call_count,2)
        self.native.update(title='result')
        self.assertTrue(self.retry_rename()['reconciled_by_readback'])
        self.assertEqual(self.post.call_count,2)

    def test_legacy_editor_error_does_not_authorize_wrong_id_profile_or_create(self):
        old = self.prepare_uncertain_rename('rayneo_todo_editor_not_observed',retryable=True)
        self.assertEqual(self.sync('no-profile'),old)
        self.get.assert_not_called()
        for diff in ({'native_id':'888','title':'result'},{'profile_key':'f'*64},{'native_status':'done'}):
            self.get.side_effect = [dict(self.exact_row(),**diff)]
            self.assertEqual(self.retry_rename(),old)
        self.assertEqual(self.post.call_count,1)
        self.task.update(version=3,status='done')
        self.post.side_effect = gateway.DeviceError('rayneo_todo_editor_not_observed',409)
        args={'task_id':self.task['id'],'request_id':'status-only','expected_profile':'1'*64}
        self.get.reset_mock()
        failed=wb.task_sync_rayneo(args)
        self.assertEqual(failed['error'],'rayneo_todo_editor_not_observed')
        self.assertEqual(wb.task_sync_rayneo(args),failed)
        self.get.assert_not_called()
        self.task.update(id='unbound',version=1,status='open')
        args.update(task_id='unbound',request_id='unbound-create')
        failed=wb.task_sync_rayneo(args)
        self.assertEqual(wb.task_sync_rayneo(args),failed)
        self.get.assert_not_called()
        self.assertEqual(self.post.call_count,3)

    def test_newer_revision_cannot_be_overtaken_by_an_inflight_older_write(self):
        self.sync('initial')
        self.task.update(version=2, status='done')
        called, release = Event(), Event()
        def delayed_write(*args, **kwargs):
            called.set()
            self.assertTrue(release.wait(5))
            return self.phone_write(*args, **kwargs)

        self.post.side_effect = delayed_write
        with ThreadPoolExecutor(max_workers=1) as pool:
            closing = pool.submit(self.sync, 'close')
            try:
                self.assertTrue(called.wait(5))
                self.task.update(version=3, status='open')
                self.assertTrue(self.sync('reopen')['retryable'])
                self.assertEqual(self.source.call_count, 2)  # Busy call never reads or binds a stale version.
                self.get.assert_not_called()
            finally:
                release.set()
            self.assertEqual(closing.result(timeout=5)['workbench_version'], 2)
        self.post.side_effect = self.phone_write
        self.assertEqual(self.sync('reopen')['workbench_version'], 3)
        self.assertEqual(self.sync('close')['workbench_version'], 2)
        self.assertEqual(self.native['native_status'], 'open')
        self.assertEqual(self.post.call_count, 3)

    def test_old_phone_rejecting_new_schema_can_be_retried_after_upgrade(self):
        self.sync('initial')
        self.task.update(version=2, status='done')
        self.post.side_effect = gateway.DeviceError('rayneo_invalid_todo', 400)
        old_phone = self.sync('close')
        self.assertTrue(old_phone['retryable'])
        self.assertEqual(old_phone['error'], 'rayneo_todo_state_protocol_unavailable')
        self.post.side_effect = self.phone_write
        self.assertEqual(self.sync('close')['native_status'], 'done')

    def test_uncertain_timeout_or_duplicate_creation_is_not_reissued(self):
        self.sync('initial')
        self.task.update(version=2, status='done')
        self.post.side_effect = gateway.DeviceError('device_offline_or_timeout')
        pending = self.sync('close')
        self.assertFalse(pending['retryable'])
        self.assertEqual(self.sync('close'), pending)
        self.task.update(version=3, status='open')
        self.native = {}
        self.post.side_effect = self.phone_write
        bad = self.sync('reopen-missing')
        self.assertEqual(bad['error'], 'rayneo_unexpected_managed_todo_creation')
        self.assertEqual(self.sync('reopen-missing'), bad)
        self.assertEqual(self.post.call_count, 3)

    def test_ambiguous_write_proven_in_same_request_and_receipt_replayed(self):
        self.sync('initial')
        self.task.update(version=2, status='done')
        now = [100.0]
        def applied_but_unconfirmed(*args, **kwargs):
            self.phone_write(*args, **kwargs)
            now[0] += 15
            raise gateway.DeviceError('rayneo_todo_write_unconfirmed', 409)
        self.post.side_effect = applied_but_unconfirmed
        with patch.object(wb.time, 'monotonic', side_effect=lambda: now[0]):
            result = self.sync('complete')
        self.assertTrue(result['official_app_readback'])
        self.assertTrue(result['reconciled_by_readback'])
        self.assertEqual(result['native_status'], 'done')
        self.assertEqual(result['workbench_version'], 2)
        self.assertEqual(self.get.call_args.kwargs['timeout'], 15)
        self.assertEqual(self.source.call_args.kwargs['timeout'], 3)
        self.assertEqual(self.sync('complete'), result)
        self.assertEqual(self.sync('another-request-same-revision'), result)
        self.assertEqual(self.post.call_count, 2)
        self.get.assert_called_once()

    def test_new_uncertain_write_cannot_fall_back_to_title_only(self):
        self.post.side_effect = gateway.DeviceError('rayneo_todo_write_unconfirmed', 409)
        self.get.side_effect = gateway.DeviceError('record_not_found', 404)
        first = self.sync('first-open')
        self.assertEqual(first['state'], 'unconfirmed')
        self.assertEqual(self.sync('first-open'), first)
        self.assertEqual([call.args[0] for call in self.get.call_args_list], ['/v1/todo-state'] * 2)
        self.post.assert_called_once()

    def test_source_revision_change_during_read_prevents_confirmation(self):
        self.sync('initial')
        self.task.update(version=2, status='done')
        def applied_but_unconfirmed(*args, **kwargs):
            self.phone_write(*args, **kwargs)
            raise gateway.DeviceError('rayneo_todo_write_unconfirmed', 409)
        self.post.side_effect = applied_but_unconfirmed
        def changed_during_read(*args, **kwargs):
            self.task.update(version=3, status='open')
            return self.phone_read(*args, **kwargs)
        self.get.side_effect = changed_during_read
        first = self.sync('complete')
        self.assertEqual(first['state'], 'unconfirmed')
        self.assertNotIn('official_app_readback', first)
        self.assertEqual(self.sync('complete'), first)
        self.get.assert_called_once()
        self.assertEqual(self.post.call_count, 2)

    def test_insufficient_remaining_time_and_prewrite_busy_skip_phone_read(self):
        now = [100.0]
        def slow_uncertain(*args, **kwargs):
            self.assertLessEqual(kwargs['timeout'], 29)
            now[0] += 29
            raise gateway.DeviceError('device_offline_or_timeout')
        self.post.side_effect = slow_uncertain
        with patch.object(wb.time, 'monotonic', side_effect=lambda: now[0]):
            self.assertEqual(self.sync('first')['error'], 'device_offline_or_timeout')
        self.get.assert_not_called()
        self.task.update(version=2)
        self.post.side_effect = gateway.DeviceError('rayneo_ui_busy', 409)
        self.assertTrue(self.sync('busy-open')['retryable'])
        self.get.assert_not_called()


if __name__ == '__main__':
    unittest.main(verbosity=2)
