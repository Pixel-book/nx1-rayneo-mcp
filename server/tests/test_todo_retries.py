"""Exercise a caller replay across revisions against a private temporary receipt database."""
from pathlib import Path
from tempfile import TemporaryDirectory
import hashlib
import unittest
from unittest.mock import patch

import gateway
import workbench_bridge as wb
from gateway import DeviceError
from operation_store import bind_todo_request, database, finish, remember_todo_link, reserve, todo_sync_status


class TodoReplayTest(unittest.TestCase):
    def test_phone_reminder_uses_one_line_and_keeps_details_out(self):
        with TemporaryDirectory() as folder, patch.dict('os.environ', {'NX1_OPERATION_DB': str(Path(folder) / 'db')}):
            row = {'title': '整理数学笔记。\n只在详情中显示的内容', 'display_title': '整理数学笔记'}
            self.assertEqual(wb.task_view({'title': row['title']})['title'], '整理数学笔记。')
            self.assertEqual(len(wb.task_view({'title': '测' * 96})['title']), 32)
            with patch.object(wb, 'active_task', return_value=row), patch.object(wb, 'source_id', return_value='test-device'), \
                    patch.object(wb, 'workbench', return_value={'notification_id': 'test-receipt'}) as send:
                wb.task_push({'task_id': 'fixture', 'request_id': 'test-reminder-title', 'user_instruction': '提醒我'})
                self.assertEqual(send.call_args.args[1]['title'], '整理数学笔记')

    def test_receipt_must_prove_current_revision_and_pending_conflicts_take_precedence(self):
        import todo_relay
        with TemporaryDirectory() as folder, patch.dict('os.environ', {'NX1_OPERATION_DB': str(Path(folder) / 'db')}):
            task, native = 'fixture-shared-task', '123'
            stable = hashlib.sha256(task.encode()).hexdigest()
            reference = '[NX1-' + stable[:10] + ']'
            key = f'rayneo-todo:{stable}:plain:v4'
            self.assertEqual(todo_sync_status(task, 4)['state'], 'no_confirmation_for_version')
            remember_todo_link(task, native, reference, 4, '买菜', 'done')
            self.assertEqual(todo_sync_status(task, 4)['state'], 'no_confirmation_for_version')
            reserve('workbench_task_sync_rayneo', {'request_id': key})
            self.assertEqual(todo_sync_status(task, 4)['state'], 'submission_in_progress_or_interrupted')
            finish(key, {'state': 'synced_to_official_app', 'workbench_version': 4, 'workbench_task_id': task,
                         'native_id': native, 'reference': reference, 'native_status': 'done',
                         'official_cache_readback': True, 'readback_source': 'official_todo_cache'})
            current = todo_sync_status(task, 4)
            self.assertEqual((current['state'], current['native_status']), ('official_app_confirmed_at_sync', 'done'))
            self.assertEqual(todo_sync_status(task, 5)['state'], 'no_confirmation_for_version')
            todo_relay.initialize()
            todo_relay.save_page('phone', None, 'cursor', [(native, {'kind': 'updated'})])
            self.assertEqual(todo_sync_status(task, 4)['state'], 'queued')
            with database() as db:
                db.execute("UPDATE task_queue SET due=-1,error='rayneo_todo_concurrent_change'")
            self.assertEqual(todo_sync_status(task, 4)['state'], 'needs_review')
            self.assertNotIn('pending', todo_sync_status('unrelated', 4))

    def test_update_passes_only_requested_fields_and_original_version(self):
        schema = next(t for t in gateway.WORKBENCH_TOOLS if t['name']=='workbench_task_update')['inputSchema']
        args = {'task_id':'fixture-task', 'request_id':'unit-update-fixture', 'expected_version':4}
        with patch.object(wb, 'workbench', return_value={'id':'fixture-task','version':5,'status':'done'}) as update:
            with self.assertRaisesRegex(DeviceError, 'update_empty'):
                wb.update_task(args)
            self.assertEqual(wb.update_task(gateway.argument_values(schema, dict(args, body='',status='done')))['task']['version'],5)
            update.assert_called_once_with(wb.MEMORY, {'action':'patch_task','item_id':'fixture-task','task_patch':{'status':'done','body':''},
                                                      'expected_version':4,'operation_id':'unit-update-fixture'})
            for invalid in (dict(args, body='  '),dict(args, status='archived'),dict(args, metadata='x'),dict(args, expected_version=True)):
                with self.assertRaises(DeviceError):
                    gateway.argument_values(schema,invalid)

    def test_manual_delivery_acknowledges_only_matching_queued_version(self):
        import todo_relay
        with TemporaryDirectory() as folder, patch.dict('os.environ', {'NX1_OPERATION_DB': str(Path(folder) / 'db')}):
            todo_relay.initialize()
            task, native, reference = 'fixture', '123', '[NX1-1aaaaabbbb]'
            key = 'rayneo-todo:' + hashlib.sha256(task.encode()).hexdigest() + ':plain:v4'
            remember_todo_link(task, native, reference, 4, '买菜', 'done')
            reserve('workbench_task_sync_rayneo', {'request_id': key})
            receipt = {'state': 'synced_to_official_app', 'workbench_task_id': task, 'workbench_version': 4,
                       'native_id': native, 'reference': reference, 'official_cache_readback': True}
            todo_relay.save_page('canonical', None, 1, [(task, {'version': 4, 'deleted': False})])
            todo_relay.save_page('phone', None, 'phone-cursor', [(native, {'kind': 'updated'})])
            finish(key, dict(receipt, native_id='456'))
            with database() as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM task_queue').fetchone()[0], 2)
            finish(key, receipt)
            with database() as db:
                self.assertEqual(db.execute('SELECT source FROM task_queue').fetchall(), [('phone',)])
            todo_relay.save_page('canonical', 1, 2, [(task, {'version': 5, 'deleted': False})])
            finish(key, receipt)
            with database() as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM task_queue').fetchone()[0], 2)

    def test_task_and_revision_binding(self):
        with TemporaryDirectory() as folder, patch.dict('os.environ', {'NX1_OPERATION_DB': str(Path(folder) / 'db')}):
            args = {'request_id': 'canonical-v1', 'version': 1, 'task_id': 'first-task'}
            self.assertIsNone(bind_todo_request('caller-id', 'first-task', 'canonical-v1'))
            self.assertIsNone(reserve('workbench_task_sync_rayneo', args))
            with self.assertRaisesRegex(DeviceError, 'workbench_task_changed'):
                bind_todo_request('caller-id', 'first-task', 'canonical-v2')
            receipt = {'state': 'synced_to_official_app', 'workbench_version': 1}
            finish('canonical-v1', receipt)
            self.assertEqual(bind_todo_request('caller-id', 'first-task', 'canonical-v2'), receipt)
            with self.assertRaisesRegex(DeviceError, 'operation_id_conflict'):
                bind_todo_request('caller-id', 'second-task', 'other-operation')
            self.assertIsNone(bind_todo_request('next-caller-id', 'first-task', 'canonical-v2'))

    def test_unbound_create_retries_after_prewrite_field_precondition_failure(self):
        with TemporaryDirectory() as folder, patch.dict('os.environ', {'NX1_OPERATION_DB': str(Path(folder) / 'db')}):
            task = {'id': 'unbound-new-task', 'kind': 'task', 'version': 1, 'title': '新建未绑定待办',
                    'display_title': '新建未绑定待办', 'status': 'open', 'deleted': False}
            ref = '[NX1-' + hashlib.sha256(task['id'].encode()).hexdigest()[:10] + ']'
            ok_row = {'state': 'synced_to_official_app', 'created': True, 'updated': False,
                      'native_id': '888', 'reference': ref, 'title': '新建未绑定待办',
                      'native_status': 'open', 'title_mode': 'plain', 'official_app_readback': True}
            calls = []

            def flaky_fetch(_port, _path, _key, **kwargs):
                calls.append(kwargs.get('body'))
                if len(calls) == 1:
                    raise DeviceError('rayneo_field_precondition_failed', 409)
                import json
                return {}, json.dumps(ok_row).encode('utf-8')

            with patch.object(wb, 'active_task', return_value=task), \
                    patch.object(gateway, 'private_fetch', side_effect=flaky_fetch):
                first = wb.task_sync_rayneo({'task_id': task['id'], 'request_id': 'req-precond-1'})
                self.assertEqual(first['state'], 'unconfirmed')
                self.assertEqual(first['error'], 'rayneo_field_precondition_failed')
                self.assertTrue(first['retryable'])
                second = wb.task_sync_rayneo({'task_id': task['id'], 'request_id': 'req-precond-2'})
                self.assertEqual(second['state'], 'synced_to_official_app')
                self.assertEqual(second['native_id'], '888')
                self.assertEqual(len(calls), 2)


if __name__ == '__main__':
    unittest.main()
