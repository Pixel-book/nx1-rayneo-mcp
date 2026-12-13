# SPDX-License-Identifier: Apache-2.0
"""Exercise the phone-local real-time bidirectional todo hub with synthetic data."""

import http.client
import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

DEVICE = Path(__file__).resolve().parents[1]
if str(DEVICE) not in sys.path:
    sys.path.insert(0, str(DEVICE))

import local_todo_sync as lts
from official_android import OfficialAppError


PROFILE = 'a' * 64


def make_snapshot(rows, observed_at_ms=20000, profile=PROFILE):
    return {
        'profile_key': profile,
        'snapshot_revision': lts._digest(profile, rows),
        'observed_at_ms': observed_at_ms,
        'complete': True,
        'expired': False,
        'rows': rows,
    }


def make_row(native_id, title, status='open', source_type='voiceAssistant', created_at_ms=25000, updated_at_ms=25000,
             due_state='unset', due_ms=None):
    row = {
        'native_id': native_id,
        'title': title,
        'native_status': status,
        'source_type': source_type,
        'created_at_ms': created_at_ms,
        'updated_at_ms': updated_at_ms,
        'native_due_state': due_state,
    }
    if due_state == 'set' and due_ms is not None:
        row['native_due_ms'] = due_ms
    return row


class LocalTodoHubTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / 'todo-local'
        self.now_ms = 20_000
        self.mono_val = 100.0
        self.rows = []
        self.bindings = {'by_id': {}, 'pending': False}
        self.sync_calls = []
        self.wakes = 0

    def tearDown(self):
        self.temp.cleanup()

    def make_hub(self, *, sync_todo=None):
        def read_todos():
            return make_snapshot(list(self.rows), observed_at_ms=self.now_ms)

        def outbound_state(_profile):
            return {'by_id': dict(self.bindings['by_id']), 'pending': self.bindings['pending']}

        def default_sync(payload):
            self.sync_calls.append(dict(payload))
            native_id = payload.get('native_id') or str(900 + len(self.sync_calls))
            status = payload.get('desired_status', 'open')
            self.bindings['by_id'][native_id] = payload['reference']
            self.rows = [r for r in self.rows if r['native_id'] != native_id]
            self.rows.append(make_row(
                native_id, payload['title'], status=status, source_type='manual',
                created_at_ms=self.now_ms, updated_at_ms=self.now_ms,
            ))
            return {
                'state': 'synced_to_official_app',
                'native_id': native_id,
                'reference': payload['reference'],
                'title': payload['title'],
                'native_status': status,
                'title_mode': 'plain',
                'official_app_readback': True,
                'official_cache_readback': True,
            }

        def wake():
            self.wakes += 1
            return True

        return lts.LocalTodoHub(
            self.root,
            read_todos=read_todos,
            outbound_state=outbound_state,
            sync_todo=sync_todo or default_sync,
            wake_peer=wake,
            clock=lambda: self.now_ms,
            mono=lambda: self.mono_val,
        )

    def test_rayneo_create_and_edit_stream_locally_then_cloud_ack_prevents_echo(self):
        # Historical pre-existing row must establish baseline without flooding Yorozuya.
        self.rows = [make_row('10', '旧历史待办', created_at_ms=1000, updated_at_ms=1000)]
        hub = self.make_hub()
        first = hub.pull({'cursor': 0, 'wait_seconds': 0})
        self.assertEqual(first['state'], 'unchanged')
        self.assertEqual(first['events'], [])
        self.assertEqual(first['profile_key'], PROFILE)

        # User adds a voice todo on RayNeo glasses while offline.
        self.now_ms = 30_000
        self.rows.append(make_row(
            '101', 'Hey RayNeo，帮我添加学习待办，明天复习线性代数第三章',
            status='open', source_type='voiceAssistant',
            created_at_ms=30_000, updated_at_ms=30_000,
            due_state='set', due_ms=1796600000000,
        ))
        pulled = hub.pull({'cursor': 0, 'wait_seconds': 0})
        self.assertEqual(pulled['state'], 'changed')
        self.assertEqual(len(pulled['events']), 1)
        ev = pulled['events'][0]
        self.assertEqual(ev['task_id'], 'rayneo-task-101')
        self.assertEqual(ev['native_id'], '101')
        self.assertEqual(ev['domain'], 'study')
        self.assertEqual(ev['status'], 'open')
        self.assertEqual(ev['due_ms'], 1796600000000)
        self.assertEqual(self.wakes, 1)

        # Yorozuya writes it locally (version 1) and acknowledges, then syncs to cloud.
        ack = hub.ack({
            'cursor': pulled['cursor'],
            'links': [{
                'task_id': ev['task_id'],
                'yorozuya_version': 1,
                'cloud_synced': False,
            }],
        })
        self.assertEqual(ack['acked_events'], 1)
        self.assertEqual(ack['updated_links'], 1)
        self.assertEqual(hub.status()['cloud_pending_links'], 1)

        # Cloud sync completes -> Yorozuya echoes cloud_pull / ack back -> MUST NOT rewrite RayNeo!
        echo = hub.push({
            'task_id': ev['task_id'],
            'version': 1,
            'title': ev['title'],
            'display_title': ev['display_title'],
            'status': 'open',
            'due_ms': 1796600000000,
            'operation_id': 'cloud-echo-101',
            'origin': 'cloud_pull',
        })
        self.assertEqual(echo['state'], 'noop_already_synced')
        self.assertEqual(self.sync_calls, [])
        self.assertEqual(hub.status()['cloud_pending_links'], 0)

        # Later, user marks the todo done on RayNeo glasses -> immediate inbound update.
        self.now_ms = 40_000
        self.rows[-1] = make_row(
            '101', 'Hey RayNeo，帮我添加学习待办，明天复习线性代数第三章',
            status='done', source_type='voiceAssistant',
            created_at_ms=30_000, updated_at_ms=40_000,
            due_state='set', due_ms=1796600000000,
        )
        pulled2 = hub.pull({'cursor': pulled['cursor'], 'wait_seconds': 0})
        self.assertEqual(pulled2['state'], 'changed')
        self.assertEqual(len(pulled2['events']), 1)
        self.assertEqual(pulled2['events'][0]['status'], 'done')
        self.assertEqual(pulled2['events'][0]['kind'], 'updated')

    def test_yorozuya_local_push_applies_to_rayneo_without_echo_back(self):
        hub = self.make_hub()
        hub.observe_rayneo()

        # User creates a task locally in Yorozuya while offline.
        self.now_ms = 25_000
        res = hub.push({
            'task_id': 'yz-local-1',
            'version': 1,
            'title': '整理物理错题本',
            'status': 'open',
            'operation_id': 'op-yz-1',
            'origin': 'local_app',
        })
        self.assertEqual(res['state'], 'queued')
        # Idempotent retry with identical payload returns cached receipt.
        self.assertEqual(hub.push({
            'task_id': 'yz-local-1',
            'version': 1,
            'title': '整理物理错题本',
            'status': 'open',
            'operation_id': 'op-yz-1',
            'origin': 'local_app',
        }), res)
        # Conflicting payload on same operation_id is rejected.
        with self.assertRaises(lts.LocalTodoError) as ctx:
            hub.push({
                'task_id': 'yz-local-1',
                'version': 1,
                'title': '篡改后的标题',
                'status': 'open',
                'operation_id': 'op-yz-1',
                'origin': 'local_app',
            })
        self.assertEqual(ctx.exception.status, 409)

        # Outbound worker applies it to RayNeo official app.
        self.assertTrue(hub.process_one_outbound())
        self.assertEqual(len(self.sync_calls), 1)
        self.assertEqual(self.sync_calls[0]['title'], '整理物理错题本')
        self.assertFalse(self.sync_calls[0]['previously_synced'])

        # RayNeo Hive cache now contains the new row; observing it must NOT bounce back to Yorozuya!
        self.now_ms = 26_000
        after_write = hub.pull({'cursor': 0, 'wait_seconds': 0})
        self.assertEqual(after_write['events'], [])
        self.assertEqual(hub.status()['links_total'], 1)
        self.assertEqual(hub.status()['outbound_queued'], 0)

        # User then completes the task on RayNeo glasses -> Yorozuya receives update using ORIGINAL task_id!
        self.now_ms = 30_000
        self.rows[0] = make_row(
            self.rows[0]['native_id'], '整理物理错题本', status='done',
            source_type='manual', created_at_ms=25_000, updated_at_ms=30_000,
        )
        done_ev = hub.pull({'cursor': 0, 'wait_seconds': 0})
        self.assertEqual(len(done_ev['events']), 1)
        self.assertEqual(done_ev['events'][0]['task_id'], 'yz-local-1')
        self.assertEqual(done_ev['events'][0]['status'], 'done')

    def test_recording_in_use_retries_with_backoff_then_succeeds(self):
        attempts = []

        def flaky_sync(payload):
            attempts.append(payload['title'])
            if len(attempts) == 1:
                raise OfficialAppError('rayneo_recording_in_use', 409)
            return {
                'state': 'synced_to_official_app',
                'native_id': '501',
                'reference': payload['reference'],
                'title': payload['title'],
                'native_status': 'open',
                'title_mode': 'plain',
                'official_app_readback': True,
            }

        hub = self.make_hub(sync_todo=flaky_sync)
        hub.observe_rayneo()
        hub.push({
            'task_id': 'yz-rec-1',
            'version': 1,
            'title': '课后背单词',
            'status': 'open',
            'operation_id': 'op-rec-1',
            'origin': 'local_app',
        })
        self.assertTrue(hub.process_one_outbound())
        self.assertEqual(hub.status()['outbound_queued'], 1)
        self.assertEqual(hub.status()['outbound_needs_review'], 0)
        self.assertEqual(hub.status()['last_error'], 'rayneo_recording_in_use')

        # Not due yet before backoff expires.
        self.assertFalse(hub.process_one_outbound())
        self.mono_val += 10.0
        self.assertTrue(hub.process_one_outbound())
        self.assertEqual(hub.status()['outbound_queued'], 0)
        self.assertEqual(hub.status()['links_total'], 1)

    def test_concurrent_edit_and_deletion_are_held_for_review(self):
        hub = self.make_hub()
        hub.observe_rayneo()
        hub.push({
            'task_id': 'yz-conf-1',
            'version': 1,
            'title': '初始任务',
            'status': 'open',
            'operation_id': 'op-conf-1',
            'origin': 'local_app',
        })
        self.assertTrue(hub.process_one_outbound())
        native_id = self.rows[0]['native_id']

        # Queue a Yorozuya rename while RayNeo independently renames the same task.
        hub.push({
            'task_id': 'yz-conf-1',
            'version': 2,
            'title': '万事屋改名',
            'status': 'open',
            'operation_id': 'op-conf-2',
            'origin': 'local_app',
        })
        self.now_ms = 35_000
        self.rows[0] = make_row(native_id, '雷鸟端同时改名', status='open', source_type='manual', updated_at_ms=35_000)
        hub.observe_rayneo()
        st = hub.status()
        self.assertEqual(st['outbound_needs_review'], 1)
        self.assertEqual(st['conflict_links'], 1)

        # Deleting a bound task holds for review instead of silently destroying RayNeo data.
        deleted = hub.push({
            'task_id': 'yz-conf-1',
            'version': 3,
            'title': '万事屋改名',
            'status': 'trashed',
            'deleted': True,
            'operation_id': 'op-conf-3',
            'origin': 'local_app',
        })
        self.assertEqual(deleted['state'], 'needs_review')
        self.assertEqual(deleted['error'], 'rayneo_deletion_requires_review')

    def test_long_poll_wakes_immediately_when_rayneo_event_arrives(self):
        hub = self.make_hub()
        hub.observe_rayneo()
        # Use real monotonic clock for blocking condition wait.
        hub.mono = time.monotonic

        received = {}

        def poller():
            received['page'] = hub.pull({'cursor': 0, 'wait_seconds': 5})

        t = threading.Thread(target=poller, daemon=True)
        t.start()
        time.sleep(0.1)
        self.now_ms = 50_000
        self.rows.append(make_row('777', '立即唤醒测试', created_at_ms=50_000, updated_at_ms=50_000))
        started = time.monotonic()
        hub.observe_rayneo()
        t.join(2.0)
        elapsed = time.monotonic() - started
        self.assertFalse(t.is_alive())
        self.assertLess(elapsed, 1.0)
        self.assertEqual(len(received['page']['events']), 1)
        self.assertEqual(received['page']['events'][0]['native_id'], '777')

    def test_pause_marker_blocks_observations_and_writes(self):
        hub = self.make_hub()
        hub.observe_rayneo()
        (self.root / 'paused').write_text('', encoding='ascii')
        self.assertTrue(hub.status()['paused'])
        self.assertFalse(hub.status()['active'])
        self.assertEqual(hub.pull({'cursor': 0, 'wait_seconds': 0})['state'], 'paused')
        hub.push({
            'task_id': 'yz-p-1',
            'version': 1,
            'title': '暂停期间排队',
            'status': 'open',
            'operation_id': 'op-p-1',
            'origin': 'local_app',
        })
        self.assertFalse(hub.process_one_outbound())
        self.assertEqual(self.sync_calls, [])

    def test_real_loopback_http_endpoints_require_bearer_auth(self):
        import configure
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder).resolve()
            configure.configure(state, 'relay.example.invalid', 22)
            with patch.dict(os.environ, NX1_STATE_DIR=str(state),
                            NX1_RECORDS_TOKEN_FILE=str(state / 'records-token')):
                import device_config
                importlib.reload(device_config)
                records = importlib.import_module('records')
                hub = self.make_hub()
                hub.observe_rayneo()
                with patch.object(lts, 'get_local_todo_hub', return_value=hub):
                    server = records.ThreadingHTTPServer(('127.0.0.1', 0), records.Handler)
                    thread = threading.Thread(target=server.serve_forever, daemon=True)
                    thread.start()
                    try:
                        conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
                        # Unauthenticated requests must be rejected with 401.
                        conn.request('GET', '/v1/local-todo/status')
                        self.assertEqual(conn.getresponse().status, 401)
                        conn.request('POST', '/v1/local-todo/pull', body=b'{"cursor":0,"wait_seconds":0}',
                                     headers={'Content-Type': 'application/json'})
                        self.assertEqual(conn.getresponse().status, 401)

                        headers = {
                            'Authorization': 'Bearer ' + records.KEY,
                            'Content-Type': 'application/json',
                        }
                        conn.request('GET', '/v1/local-todo/status', headers={'Authorization': 'Bearer ' + records.KEY})
                        resp = conn.getresponse()
                        self.assertEqual(resp.status, 200)
                        body = json.loads(resp.read())
                        self.assertEqual(body['mode'], 'phone_local_first')

                        conn.request('GET', '/v1/local-todo/status?foo=1', headers={'Authorization': 'Bearer ' + records.KEY})
                        self.assertEqual(conn.getresponse().status, 400)

                        push_payload = json.dumps({
                            'task_id': 'yz-http-1',
                            'version': 1,
                            'title': '本机回环推送',
                            'status': 'open',
                            'operation_id': 'op-http-1',
                            'origin': 'local_app',
                        }).encode('utf-8')
                        conn.request('POST', '/v1/local-todo/push', body=push_payload, headers=headers)
                        resp = conn.getresponse()
                        self.assertEqual(resp.status, 200)
                        self.assertEqual(json.loads(resp.read())['state'], 'queued')

                        conn.request('POST', '/v1/local-todo/ack', body=b'{"cursor":0,"links":[]}', headers=headers)
                        resp = conn.getresponse()
                        self.assertEqual(resp.status, 200)
                        self.assertEqual(json.loads(resp.read())['state'], 'acknowledged')

                        conn.request('POST', '/v1/local-todo/reconcile', body=b'{"tasks":[]}', headers=headers)
                        resp = conn.getresponse()
                        self.assertEqual(resp.status, 200)
                        self.assertEqual(json.loads(resp.read())['state'], 'reconciled')
                        conn.close()
                    finally:
                        server.shutdown()
                        server.server_close()
                        thread.join(3)

    def test_reconcile_adopts_existing_plain_bindings_and_queues_unsynced_open_tasks(self):
        self.rows = [
            make_row('301', '已绑定待办', status='open', source_type='voiceAssistant', created_at_ms=1000, updated_at_ms=1000),
        ]
        bound_ref = lts.reference_for('rayneo-task-301')
        plain_bindings = {
            bound_ref: {
                'profile': PROFILE,
                'native_id': '301',
                'last_title': '已绑定待办',
                'last_status': 'open',
            }
        }
        hub = lts.LocalTodoHub(
            self.root,
            read_todos=lambda: make_snapshot(list(self.rows), observed_at_ms=self.now_ms),
            outbound_state=lambda _p: {'by_id': {'301': bound_ref}, 'pending': False},
            sync_todo=lambda payload: {
                'state': 'synced_to_official_app',
                'native_id': '999',
                'reference': payload['reference'],
                'title': payload['title'],
                'native_status': 'open',
                'title_mode': 'plain',
                'official_app_readback': True,
            },
            binding_lookup=lambda ref: plain_bindings.get(ref),
            clock=lambda: self.now_ms,
            mono=lambda: self.mono_val,
        )
        res = hub.reconcile({
            'tasks': [
                {'task_id': 'rayneo-task-301', 'version': 1, 'title': '已绑定待办', 'status': 'open'},
                {'task_id': 'yz-unsynced-open', 'version': 1, 'title': '未同步的新待办', 'status': 'open'},
                {'task_id': 'yz-old-done', 'version': 2, 'title': '历史已完成待办', 'status': 'done'},
            ]
        })
        self.assertEqual(res['state'], 'reconciled')
        self.assertEqual(res['adopted_links'], 1)
        self.assertEqual(res['queued_outbound'], 1)
        by_id = {r['task_id']: r['action'] for r in res['results']}
        self.assertEqual(by_id['rayneo-task-301'], 'already_synced')
        self.assertEqual(by_id['yz-unsynced-open'], 'queued')
        self.assertEqual(by_id['yz-old-done'], 'ignored_unbound_inactive')
        self.assertTrue(hub.process_one_outbound())
        self.assertEqual(hub.status()['links_total'], 2)
        self.assertEqual(hub.status()['outbound_queued'], 0)


if __name__ == '__main__':
    unittest.main()
