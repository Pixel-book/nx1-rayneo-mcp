"""Exercise the Ubuntu relay with isolated SQLite and synthetic official rows."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import todo_relay as r


PROFILE = '1' * 64
NATIVE = '126'
ID = 'rayneo-task-' + NATIVE
REF = '[NX1-' + hashlib.sha256(ID.encode()).hexdigest()[:10] + ']'


def phone_row(title='买纸', **fields):
    return {'profile_key': PROFILE, 'title': title, 'native_status': 'open', 'source_type': 'voiceAssistant',
            'native_id': NATIVE, 'reference': None, **fields}


class RelayTest(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, NX1_OPERATION_DB=str(Path(folder) / 'queue.sqlite')))
        r.initialize()
        self.baseline = {'profile_key': PROFILE, 'versions': {NATIVE: '3'*64},
                         'started_at_ms': 10000, 'observed_at_ms': 9000, 'snapshot_revision': '2'*64}

    def test_command_witness_requires_exact_new_native_creation_since_rollout(self):
        with r.database() as db:
            since, = db.execute("SELECT since_ms FROM relay_features WHERE name='today_command'").fetchone()
        r.initialize()
        r.save_page('phone', None, self.baseline, [])
        change = dict(kind='created', native_id=NATIVE, title=r.TODAY_COMMAND, source_type='voiceAssistant',
                      reference=None, native_status='open', created_at_ms=since, updated_at_ms=since)
        variants = [{}, {'source_type':'manual'}, {'source_type':'aiSuggest'}, {'source_type':'systemPreset'},
                    {'title':r.TODAY_COMMAND+'。'}, {'title':'请'+r.TODAY_COMMAND}, {'reference':REF},
                    {'created_at_ms':since-1,'updated_at_ms':since-1}, {'updated_at_ms':since+1},
                    {'kind':'updated'}, {'native_status':'done'}]
        def feed(seq, rows):
            prior = r.cursor('phone')
            page = {'state':'changed','cursor':dict(prior, snapshot_revision=str(seq)*64),'changes':rows}
            with patch.object(r.gateway,'private_fetch',return_value=({},json.dumps(page).encode())):
                r.phone_feed(prior)
        feed(3,[dict(change,**override,native_id=str(i+1)) for i,override in enumerate(variants)])
        def armed():
            with r.database() as db:
                return {idx for idx,raw in db.execute('SELECT entity,event FROM task_queue') if 'command_created_ms' in json.loads(raw)}
        self.assertEqual(armed(), {'1','2'})
        feed(4,[dict(change, kind='updated', native_id='1', title='新标题')])
        feed(5,[dict(change, kind='updated', native_id='1'),dict(change, kind='updated', native_id='2')])
        self.assertEqual(armed(), {'2'})

    def test_command_uses_complete_pages_and_refuses_changed_or_incomplete_list(self):
        day = r.datetime(2026,12,6).date()
        more = {'tasks':[{'id':ID},{'id':'a'}],'complete':False,'next_cursor':{'before_id':'a','before_ms':8}}
        last = {'tasks':[{'id':'b'}],'complete':True,'next_cursor':None}
        with patch.object(r.wb,'workbench',return_value={'next_cursor':20}), \
                patch.object(r.wb,'task_list',side_effect=[more,last]) as listing:
            self.assertEqual(r.count_due_tasks(ID, day),2)
            self.assertEqual(listing.call_args.args[0], {'status':'open','due_on_local_date':'2026-12-06','limit':50,**more['next_cursor']})
        for pages, heads in (([more,last],[20,21]), ([dict(more,next_cursor=None)],[20]), ([more,more],[20])):
            with patch.object(r.wb,'workbench',side_effect=[{'next_cursor':x} for x in heads]), \
                    patch.object(r.wb,'task_list',side_effect=pages), self.assertRaisesRegex(r.gateway.DeviceError,'workbench_command_list'):
                r.count_due_tasks(ID, day)

    def test_command_replays_same_reply_after_lost_cas_and_keeps_native_origin(self):
        r.save_page('phone',None,self.baseline,[])
        for number,origin in ((801,'voiceAssistant'),(802,'manual')):
            nid = str(number)
            tid = 'rayneo-task-' + nid
            created = 1796562300000
            event = {'kind':'created','profile_key':PROFILE,'command_created_ms':created}
            row = phone_row(r.TODAY_COMMAND,native_id=nid,created_at_ms=created,source_type=origin)
            canonical = {'id':tid,'title':r.TODAY_COMMAND,'display_title':r.TODAY_COMMAND,'status':'open','kind':'task',
                         'version':1,'body':'','metadata':{'rayneo_native_id':nid,'rayneo_source_type':origin,
                             'created_source':{'actor_id':'integration:nx1-rayneo','role':'ai','action':'rayneo_task_import',
                                               'verified_application':'RayNeo'}}}
            operations = []
            def patch_reply(args):
                operations.append(dict(args))
                if len(operations) == 1:
                    canonical.update(version=2, title=args['title'], display_title=args['title'], body=args['body'])
                    raise r.gateway.DeviceError('device_offline_or_timeout')
                self.assertEqual(operations[0], operations[1])
                return {'task':r.wb.task_view(canonical)}
            with self.subTest(origin=origin), patch.object(r.gateway,'read_records',return_value=row), \
                    patch.object(r,'native_task_write',return_value=dict(canonical)), \
                    patch.object(r.wb,'active_task',side_effect=lambda *a,**k:dict(canonical)), \
                    patch.object(r,'count_due_tasks',return_value=3) as count, \
                    patch.object(r.wb,'update_task',side_effect=patch_reply), \
                    patch.object(r.wb,'sync_current_todo',return_value={'state':'synced_to_official_app','native_id':nid}) as sync:
                with self.assertRaisesRegex(r.gateway.DeviceError,'device_offline'):
                    r.import_phone(nid,event)
                r.import_phone(nid,event)
                self.assertEqual(count.call_args.args,(tid,r.datetime.fromtimestamp(created/1000,r.BEIJING).date()))
                count.assert_called_once()
                sync.assert_called_once()
                self.assertIn('到期未完成 3 项',canonical['title'])
                self.assertEqual(canonical['body'],r.TODAY_COMMAND)
                self.assertEqual(operations[0]['expected_version'],1)
                self.assertEqual(canonical['metadata']['rayneo_source_type'],origin)

    def test_named_list_overrides_action_keywords_for_new_todos(self):
        for title, domain in (
                ('项目：复习上线检查表', 'project'), ('请帮我添加生活待办，去取学习资料', 'life'),
                ('Hey RayNeo，把买菜放进学习清单', 'study'), ('复习讲义，分类：生活', 'life'),
                ('复习项目管理笔记', 'study'), ('去买菜', 'life')):
            with self.subTest(title=title):
                self.assertEqual(r.proposed_domain(title), domain)
        first = r.first_native_create(PROFILE, phone_row('项目：复习上线检查表'))
        self.assertEqual(first['domain'], 'project')
        self.assertEqual(first['title'], '项目：复习上线检查表')
        self.assertEqual(r.first_native_create(PROFILE, phone_row('生活：买菜')), first)

    def test_feed_baseline_must_be_empty_and_profile_pinned(self):
        def call(value):
            return patch.object(r.gateway, 'private_fetch', return_value=({}, json.dumps(value).encode()))
        base = {'state': 'baseline', 'cursor': self.baseline, 'changes': []}
        with call(dict(base, changes=[{'kind':'created','native_id':NATIVE}])):
            with self.assertRaises(ValueError):
                r.phone_feed(None)
        with call(base):
            r.phone_feed(None)
        self.assertEqual(r.cursor('phone'), self.baseline)
        with call(dict(base, cursor=dict(self.baseline, profile_key='c'*64))):
            with self.assertRaises(r.gateway.DeviceError):
                r.phone_feed(self.baseline)
        with call({'state':'pending_write','cursor':self.baseline,'changes':[]}):
            self.assertGreaterEqual(r.phone_feed(self.baseline), 1)
        self.assertFalse(r.run_one())

    def test_keep_creation_after_offline_rename_and_ignore_replayed_page(self):
        one = {'kind':'created', 'profile_key':PROFILE}
        two = {'kind':'updated', 'profile_key':PROFILE}
        r.save_page('phone', None, 'before', [])
        r.save_page('phone', 'before', '1', [(NATIVE,one)])
        r.save_page('phone', 'before', '2', [('wrong',two)])
        r.save_page('phone','1','2',[(NATIVE,two)])
        with patch.object(r,'deliver') as delivery:
            self.assertTrue(r.run_one())
            delivery.assert_called_once_with('phone',NATIVE,one)
            self.assertFalse(r.run_one())

    def test_overlapping_page_cannot_drop_newer_queue_ticket(self):
        r.save_page('canonical', None, 1, [(ID,{'version':1,'deleted':False})])
        with patch.object(r,'deliver',side_effect=lambda *args:r.save_page(
                'canonical',1,2,[(ID,{'version':2,'deleted':False})])):
            self.assertTrue(r.run_one())
        with patch.object(r,'deliver') as delivery:
            self.assertTrue(r.run_one())
            delivery.assert_called_once_with('canonical',ID,{'version':2,'deleted':False})

    def test_initial_canonical_page_never_creates_historical_items(self):
        page = {'next_cursor': 34, 'changes': [{'id':ID, 'version':1,'deleted':False}], 'has_more':False}
        with patch.object(r.wb, 'workbench', return_value=page), self.assertRaises(ValueError):
            r.canonical_feed(None)
        self.assertIsNone(r.cursor('canonical'))
        self.assertFalse(r.run_one())

    def test_offline_canonical_task_retries_before_reserving_a_write(self):
        r.save_page('phone', None, self.baseline, [])
        r.save_page('canonical', None, 1, [(ID, {'version': 1, 'deleted': False})])
        with patch.object(r.gateway, 'read_records', side_effect=r.gateway.DeviceError('device_offline_or_timeout')), \
                patch.object(r.wb, 'task_sync_rayneo') as sync:
            self.assertTrue(r.run_one())
            sync.assert_not_called()
        with r.database() as db:
            self.assertEqual(db.execute('SELECT attempts,error FROM task_queue').fetchone(),
                             (1, 'device_unreachable_before_todo_write'))
            db.execute('UPDATE task_queue SET due=0')
        with patch.object(r.gateway, 'read_records', return_value={'online': True}), \
                patch.object(r.wb, 'task_sync_rayneo', return_value={
                    'state': 'synced_to_official_app', 'title_mode': 'plain'}) as sync:
            self.assertTrue(r.run_one())
            self.assertFalse(r.run_one())
            sync.assert_called_once()

    def test_recover_renamed_long_title_after_a_lost_response(self):
        r.save_page('phone', None, self.baseline, [])
        old = '归档课堂笔记。保留第一节课的例子'
        new = '归档第二节课的笔记。保留第二节课的例子'
        r.remember_todo_link(ID, NATIVE, REF, 1, old, 'open')
        task = {'id': ID, 'title': new, 'display_title': '归档第二节课的笔记', 'status': 'open', 'version': 2}
        with patch.object(r.gateway, 'read_records', return_value=phone_row(new, reference=REF)), \
                patch.object(r.wb, 'active_task', return_value=task), \
                patch.object(r.wb, 'sync_current_todo', return_value={'state': 'synced_to_official_app', 'native_id': NATIVE}), \
                patch.object(r, 'native_task_write') as write:
            r.import_phone(NATIVE, {'kind': 'updated', 'profile_key': PROFILE})
            write.assert_not_called()
            self.assertEqual(r.todo_link(native_id=NATIVE)['version'], 2)

    def test_existing_unbound_native_edit_and_deletion(self):
        r.save_page('phone',None,self.baseline,[])
        with patch.object(r.gateway,'read_records',return_value=phone_row()), patch.object(r,'native_task_write') as write:
            r.import_phone(NATIVE,{'profile_key':PROFILE,'kind':'updated'})
            write.assert_not_called()
        with patch.object(r.wb,'task_sync_rayneo') as sync:
            with self.assertRaisesRegex(r.gateway.DeviceError,'deletion_requires_review'):
                r.deliver('canonical',ID,{'deleted':True,'version':3})
            sync.assert_not_called()

    def test_recover_over_240_char_patch_and_completion_by_exact_commit(self):
        r.save_page('phone', None, self.baseline, [])
        r.remember_todo_link(ID, NATIVE, REF, 1, 'Old', 'open')
        long = 'QA new. ' + 'x' * 300
        short = 'QA new.'
        event = {'kind':'updated', 'profile_key':PROFILE}
        current = {'id':ID, 'version':1, 'status':'open', 'title':'Old', 'display_title':'Old', 'due_ms':None}
        row = phone_row(long, native_status='done', reference=REF, native_due_state='set', native_due_ms=1799000000000)
        committed, attempted = {}, []
        def write(_, body):
            operation = body['operation_id']
            attempted.append(dict(body))
            if operation in committed:
                self.assertEqual(body, attempted[0])
                return dict(committed[operation])
            if current['version'] != body['expected_version']:
                raise r.gateway.DeviceError('workbench_version_conflict', 409)
            current.update(version=2, title=short, display_title=short, status=body['status'], due_ms=body['due_ms'])
            committed[operation] = dict(current)
            current['metadata'] = {'rayneo_native_id':NATIVE, 'rayneo_source_type':'voiceAssistant',
                                   'rayneo_voice_list':{'source':short, 'title':short}, 'rayneo_voice_current_title':long}
            raise r.gateway.DeviceError('device_offline_or_timeout')
        with patch.object(r.gateway, 'read_records', return_value=row), \
                patch.object(r.wb, 'active_task', side_effect=lambda *a, **kw:dict(current)), \
                patch.object(r, 'native_task_write', side_effect=write), \
                patch.object(r.wb, 'sync_current_todo', return_value={'state':'synced_to_official_app','native_id':NATIVE}) as sync:
            with self.assertRaisesRegex(r.gateway.DeviceError, 'device_offline'):
                r.import_phone(NATIVE, event)
            r.import_phone(NATIVE, event)
            sync.assert_called_once()
        self.assertEqual(len(committed), 1)
        self.assertTrue(all(body['expected_version'] == 1 for body in attempted))
        self.assertEqual(r.todo_link(native_id=NATIVE)['version'], 2)
        self.assertEqual(r.confirmed_due(PROFILE, NATIVE), 1799000000000)

    def test_long_title_never_claims_stale_or_different_source_text(self):
        r.save_page('phone', None, self.baseline, [])
        r.remember_todo_link(ID, NATIVE, REF, 1, 'Old', 'open')
        text = 'QA new. ' + 'x' * 300
        short = 'QA new.'
        meta = {'rayneo_native_id':NATIVE, 'rayneo_source_type':'voiceAssistant',
                'rayneo_voice_list':{'source':short, 'title':short}, 'rayneo_voice_current_title':text}
        for label, title, displayed, phone, overrides, probes in (
                ('manual rename', 'Edited', 'Edited', text, {}, 0),
                ('manual restore to old title', 'Old', 'Old', text, {}, 0),
                ('manual restore to same projection', short, short, text, {}, 1),
                ('long text differs after same prefix', short, short, text + 'y', {}, 0),
                ('another native ID', short, short, text, {'rayneo_native_id':'127'}, 0)):
            current = {'id':ID, 'version':8, 'status':'open', 'title':title, 'display_title':displayed,
                       'metadata':meta | overrides, 'due_ms':None}
            with self.subTest(label=label), patch.object(r.gateway, 'read_records', return_value=phone_row(phone, reference=REF)), \
                    patch.object(r.wb, 'active_task', return_value=current), \
                    patch.object(r, 'native_task_write', side_effect=r.gateway.DeviceError('workbench_version_conflict', 409)) as write, \
                    patch.object(r.wb, 'sync_current_todo') as sync:
                with self.assertRaisesRegex(r.gateway.DeviceError, 'rayneo_todo_concurrent_change'):
                    r.import_phone(NATIVE, {'kind':'updated','profile_key':PROFILE})
                self.assertEqual(write.call_count, probes)
                for call in write.call_args_list:
                    self.assertEqual(call.args[1]['expected_version'], current['version'] - 1)
                sync.assert_not_called()

    def test_canonical_097_flat_version_conflict_and_redacted_fallback(self):
        for error, reason in (
                ('version_conflict', 'workbench_version_conflict'),
                ({'code':'version_conflict'}, 'workbench_version_conflict'),
                ('some private message', 'workbench_http_409'),
                ({'code':'some private message'}, 'workbench_http_409')):
            response = (409, {}, json.dumps({'error':error}).encode())
            with self.subTest(reason=reason), patch.object(r.gateway,'fetch',return_value=response), \
                    patch.object(r.gateway,'read_token',return_value='test-only'):
                with self.assertRaisesRegex(r.gateway.DeviceError,'^' + reason + '$'):
                    r.native_task_write('PATCH', {})

    def test_manual_long_title_recovery_rejects_receipt_from_another_revision(self):
        r.save_page('phone', None, self.baseline, [])
        r.remember_todo_link(ID, NATIVE, REF, 2, 'Old', 'open')
        text = 'QA manual. ' + 'a' * 260
        current = {'id':ID, 'title':'QA manual.', 'display_title':'QA manual.', 'version':3,
                   'status':'open', 'due_ms':None, 'metadata':{'rayneo_native_id':NATIVE,
                                                            'rayneo_native_current_title':text}}
        row = phone_row(text, reference=REF, source_type='manual')
        event = {'kind':'updated', 'profile_key':PROFILE}
        with patch.object(r.gateway, 'read_records', return_value=row), patch.object(r.wb, 'active_task', return_value=current), \
                patch.object(r.wb, 'sync_current_todo', return_value={'state':'synced_to_official_app','native_id':NATIVE}) as sync, \
                patch.object(r, 'native_task_write', side_effect=[dict(current, version=2), current]) as write:
            with self.assertRaisesRegex(r.gateway.DeviceError, 'rayneo_todo_concurrent_change'):
                r.import_phone(NATIVE, event)
            sync.assert_not_called()
            r.import_phone(NATIVE, event)
            self.assertEqual(write.call_args_list[0], write.call_args_list[1])
            self.assertEqual(write.call_args.args[1]['expected_version'], 2)
            sync.assert_called_once()

    def test_outgoing_row_prevents_duplicate_and_foreign_source_refused(self):
        r.save_page('phone',None,self.baseline,[])
        for row in (phone_row(reference=REF), phone_row(profile_key='b'*64),
                    phone_row(source_type='aiSuggest'), phone_row(source_type='systemPreset')):
            with self.subTest(row=row), patch.object(r.gateway,'read_records',return_value=row), \
                    patch.object(r,'native_task_write') as write:
                with self.assertRaises(r.gateway.DeviceError):
                    r.import_phone(NATIVE,{'profile_key':PROFILE,'kind':'created'})
                write.assert_not_called()

    def test_phone_read_before_concurrent_outgoing_must_not_restore_old_title(self):
        r.save_page('phone',None,self.baseline,[])
        r.remember_todo_link(ID,NATIVE,REF,1,'买纸','open')
        committed = False

        @contextmanager
        def guarded(_):
            nonlocal committed
            r.remember_todo_link(ID,NATIVE,REF,2,'买茶','open')
            committed = True
            yield True

        def read(*args,**kwargs):
            return phone_row('买茶' if committed else '买纸', reference=REF)
        with patch.object(r.gateway,'read_records',side_effect=read), patch.object(r,'todo_sync_guard',guarded), \
                patch.object(r.wb,'active_task',return_value={'id':ID,'title':'买茶','status':'open','version':2}), \
                patch.object(r.wb,'sync_current_todo',return_value={'state':'synced_to_official_app','native_id':NATIVE}), \
                patch.object(r,'native_task_write',return_value={'id':ID,'version':3}) as write:
            r.import_phone(NATIVE,{'profile_key':PROFILE,'kind':'updated'})
        write.assert_not_called()

    def test_remote_create_committed_then_lost_response_before_native_rename(self):
        r.save_page('phone',None,self.baseline,[])
        event = {'profile_key':PROFILE,'kind':'created'}
        observed = phone_row('买纸', native_due_state='set', native_due_ms=1799000000000)
        calls, saved = [], {}
        def write(method, body):
            calls.append((method, dict(body)))
            if method == 'POST':
                if not saved:
                    saved.update(id=ID,version=1,title=body['title'],status=body['status'],due_ms=body['due_ms'])
                    raise r.gateway.DeviceError('device_offline_or_timeout')
                self.assertEqual(body, calls[0][1], 'retry must replay the originally committed body')
                return dict(saved)
            self.assertEqual(body['expected_version'], saved['version'])
            saved.update(title=body['title'],version=2,due_ms=body['due_ms'])
            return dict(saved)
        with patch.object(r.gateway, 'read_records', side_effect=lambda *args,**kw: dict(observed)), \
                patch.object(r,'native_task_write',side_effect=write), \
                patch.object(r.wb,'active_task',side_effect=lambda *args,**kw: dict(saved)), \
                patch.object(r.wb,'sync_current_todo',return_value={'state':'synced_to_official_app','native_id':NATIVE}):
            with self.assertRaises(r.gateway.DeviceError):
                r.import_phone(NATIVE,event)
            observed['title'] = '买茶'
            observed['native_due_ms'] += 86400000
            r.import_phone(NATIVE,event)
        self.assertEqual([c[0] for c in calls], ['POST','POST','PATCH'])
        self.assertEqual((saved['title'],r.todo_link(native_id=NATIVE)['task_id']), ('买茶', ID))
        self.assertEqual((calls[0][1]['due_ms'], saved['due_ms'], r.confirmed_due(PROFILE, NATIVE)),
                         (1799000000000, 1799086400000, 1799086400000))

    def test_due_three_way_merge_and_lost_receipt(self):
        r.save_page('phone', None, self.baseline, [])
        r.remember_todo_link(ID, NATIVE, REF, 1, '买纸', 'open')
        event = {'profile_key': PROFILE, 'kind': 'updated'}
        observed = phone_row(reference=REF)
        first, second, manual = 1799000000000, 1799100000000, 1799200000000
        current = {'id': ID, 'title': '买纸', 'status': 'open', 'version': 1, 'due_ms': manual}
        receipts = []

        def write(method, body):
            self.assertEqual((method, body['expected_version']), ('PATCH', current['version']))
            current.update(due_ms=body['due_ms'], version=current['version'] + 1)
            receipts.append(body['due_ms'])
            if len(receipts) == 1:
                raise r.gateway.DeviceError('device_offline_or_timeout')
            return dict(current)

        with patch.object(r.gateway, 'read_records', side_effect=lambda *a, **kw: dict(observed)), \
                patch.object(r.wb, 'active_task', side_effect=lambda *a, **kw: dict(current)), \
                patch.object(r.wb, 'sync_current_todo', return_value={'state':'synced_to_official_app','native_id':NATIVE}), \
                patch.object(r, 'native_task_write', side_effect=write):
            for field in ({}, {'native_due_state': 'unset'}, {'native_due_state':'unknown','native_due_ms':0},
                          {'native_due_state':'set','native_due_ms':True}):
                observed.update(field)
                r.import_phone(NATIVE, event)
                self.assertEqual(current['due_ms'], manual)
                self.assertIs(r.confirmed_due(PROFILE, NATIVE), r.UNOBSERVED)
            observed.update(native_due_state='set', native_due_ms=first)
            with self.assertRaisesRegex(r.gateway.DeviceError, 'concurrent_change'):
                r.import_phone(NATIVE, event)
            current['due_ms'] = None
            with self.assertRaisesRegex(r.gateway.DeviceError, 'device_offline'):
                r.import_phone(NATIVE, event)
            self.assertIs(r.confirmed_due(PROFILE, NATIVE), r.UNOBSERVED)
            r.import_phone(NATIVE, event)
            self.assertEqual(r.confirmed_due(PROFILE, NATIVE), first)
            observed['native_due_ms'] = second
            r.import_phone(NATIVE, event)
            current.update(due_ms=manual, version=8)
            r.import_phone(NATIVE, event)
            observed.pop('native_due_ms')
            observed['native_due_state'] = 'unset'
            with self.assertRaisesRegex(r.gateway.DeviceError, 'concurrent_change'):
                r.import_phone(NATIVE, event)
            self.assertEqual(current['due_ms'], manual)
            current.update(due_ms=second, version=9)
            r.import_phone(NATIVE, event)
            r.import_phone(NATIVE, event)
        self.assertEqual(receipts, [first, second, None])
        self.assertIsNone(r.confirmed_due(PROFILE, NATIVE))

    def test_concurrent_rename_holds_but_independent_status_merge_is_allowed(self):
        event = {'profile_key':PROFILE,'kind':'updated'}
        r.save_page('phone',None,self.baseline,[])
        r.remember_todo_link(ID,NATIVE,REF,1,'买纸','open')
        wb = {'id':ID,'title':'买茶','status':'open','version':2}
        with patch.object(r.gateway,'read_records',return_value=phone_row('买菜',reference=REF)), \
                patch.object(r.wb,'active_task',return_value=wb),patch.object(r,'native_task_write') as write:
            with self.assertRaisesRegex(r.gateway.DeviceError,'concurrent_change'):
                r.import_phone(NATIVE,event)
            write.assert_not_called()
        with patch.object(r.gateway,'read_records',return_value=phone_row('买纸',native_status='done',reference=REF)), \
                patch.object(r.wb,'active_task',return_value=wb), \
                patch.object(r,'native_task_write',return_value=dict(wb,status='done',version=3)) as write, \
                patch.object(r.wb,'sync_current_todo',return_value={'state':'synced_to_official_app','native_id':NATIVE}):
            r.import_phone(NATIVE,event)
        method, body = write.call_args.args
        self.assertEqual((method,body['status'],body['expected_version']),('PATCH','done',2))
        self.assertNotIn('title',body)

    def test_local_first_mode_yields_regular_todo_relay_but_preserves_voice_commands(self):
        with patch.dict(os.environ, NX1_TODO_RELAY_MODE='local_first'):
            self.assertEqual(r.relay_mode(), 'local_first')
            with patch.object(r, 'import_phone') as imp, patch.object(r.wb, 'task_sync_rayneo') as push:
                r.deliver('canonical', ID, {'version': 2, 'deleted': False})
                r.deliver('phone', NATIVE, {'kind': 'created', 'profile_key': PROFILE})
                imp.assert_not_called()
                push.assert_not_called()
                # Server-side native voice commands still pass through.
                cmd = {'kind': 'created', 'profile_key': PROFILE, 'command_created_ms': 1796562300000}
                r.deliver('phone', NATIVE, cmd)
                imp.assert_called_once_with(NATIVE, cmd)
        with patch.object(r.gateway, 'read_records', return_value={'mode': 'phone_local_first', 'active': True, 'paused': False}):
            info = r.phone_local_bridge_status()
            self.assertTrue(info['available'])
            self.assertTrue(info['active'])
            wb_info = r.wb.local_todo_status()
            self.assertTrue(wb_info['available'])
        with patch.object(r.gateway, 'read_records', side_effect=r.gateway.DeviceError('device_offline_or_timeout')):
            self.assertFalse(r.phone_local_bridge_status()['available'])
            self.assertFalse(r.wb.local_todo_status()['available'])
        with patch.dict(os.environ, NX1_TODO_RELAY_MODE='auto_local_first'):
            r._LOCAL_PEER_CACHE['at'] = -60.0
            with patch.object(r.gateway, 'read_records', return_value={'mode': 'phone_local_first', 'active': True, 'paused': False, 'last_peer_pull_ms': None, 'last_peer_push_ms': None}):
                self.assertFalse(r.local_first_owns_event('canonical', {'version': 2, 'deleted': False}))
            r._LOCAL_PEER_CACHE['at'] = -60.0
            with patch.object(r.gateway, 'read_records', return_value={'mode': 'phone_local_first', 'active': True, 'paused': False, 'last_peer_pull_ms': 12345, 'last_peer_push_ms': None}):
                self.assertTrue(r.local_first_owns_event('canonical', {'version': 2, 'deleted': False}))
                self.assertFalse(r.local_first_owns_event('phone', {'kind': 'created', 'command_created_ms': 12345}))


if __name__=='__main__':
    unittest.main()
