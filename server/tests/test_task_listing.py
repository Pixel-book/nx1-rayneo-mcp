"""Synthetic regression for the NX1 bridge's date and cursor handling; no server access."""

import sys
from types import ModuleType
import unittest
from unittest.mock import patch

import workbench_bridge as bridge


class DeviceError(Exception):
    def __init__(self, message, status=503):
        super().__init__(message)
        self.status = status


class TaskListingTest(unittest.TestCase):
    def setUp(self):
        module = ModuleType('gateway')
        module.DeviceError = DeviceError
        self.enterContext(patch.dict(sys.modules, {'gateway': module}))
        self.start = 1796486400000  # 2026-12-06 00:00 in Asia/Shanghai
        self.rows = []
        self.calls = []
        self.max_size = 100
        self.enterContext(patch.object(bridge, 'workbench', self.upstream))

    def add(self, key, kind='note', due=None, status='open', deleted=False):
        self.rows.append({'id': str(key).zfill(5), 'last_content_updated_ms': 100, 'title': 'fixture',
                          'domain': 'study', 'kind': kind, 'due_ms': due, 'status': status,
                          'deleted': deleted, 'version': 1, 'body': 'unrelated private text'})

    def upstream(self, tool, args):
        self.assertEqual(tool, bridge.MEMORY)
        if args['action'] == 'list_tasks':
            raise DeviceError('workbench_invalid_arguments')
        self.assertEqual(args['action'], 'browse_virtual_folder')
        self.assertIs(args['compact'], True)
        self.calls.append(args)
        if args['limit'] > self.max_size:
            raise DeviceError('result_too_large', 502)
        rows = sorted(self.rows, key=lambda row: row['id'], reverse=True)
        if 'before_id' in args:
            rows = [row for row in rows if (row['last_content_updated_ms'], row['id']) <
                    (args['before_ms'], args['before_id'])]
        return rows[:args['limit']]

    def test_cross_domain_due_list_uses_one_canonical_query_and_short_titles(self):
        names = ('project', 'life', 'study')
        rows = [{'id':str(3-i), 'last_content_updated_ms':9, 'kind':'task', 'status':'open',
                 'title':'完整说明不属于列表', 'display_title':'测试条目', 'body':'私人说明',
                 'subject':'数学', 'due_ms':self.start, 'version':1, 'domain':d}
                for i,d in enumerate(names)]
        with patch.object(bridge,'workbench',return_value={'tasks':rows,'has_more':False,'next_cursor':None}) as fetch:
            page = bridge.task_list({'due_on_local_date':'2026-12-06'})
        fetch.assert_called_once_with(bridge.MEMORY, {'action':'list_tasks','status':'open','limit':10,
                                      'due_from_ms':self.start,'due_until_ms':self.start+86400000})
        self.assertTrue(page['complete'])
        self.assertEqual([t['domain'] for t in page['tasks']], list(names))
        self.assertTrue(all(t['title']=='测试条目' and t['subject']=='数学' and 'body' not in t for t in page['tasks']))

    def test_verified_rayneo_origin_is_combined_with_status_date_and_cursor(self):
        for origin in ('voiceAssistant', 'manual'):
            with self.subTest(origin=origin):
                args = {'rayneo_source_type': origin, 'domain': 'project', 'status': 'done',
                        'due_on_local_date': '2026-12-06', 'before_ms': 17, 'before_id': 'last'}
                page = {'tasks': [], 'has_more': False, 'next_cursor': None, 'rayneo_source_type': origin}
                with patch.object(bridge, 'workbench', return_value=page) as fetch:
                    result = bridge.task_list(args)
                fetch.assert_called_once_with(bridge.MEMORY, {'action':'list_tasks','limit':10,'status':'done',
                    'domain':'project','before_ms':17,'before_id':'last','due_from_ms':self.start,
                    'due_until_ms':self.start+86400000,'rayneo_source_type':origin})
                self.assertEqual((result['tasks'],result['complete'],result['rayneo_source_type']), ([],True,origin))

    def test_source_filter_never_falls_back_to_unfiltered_tasks(self):
        args = {'rayneo_source_type':'voiceAssistant'}
        page = {'tasks':[], 'has_more':False, 'next_cursor':None}
        for response in (page, {**page, 'rayneo_source_type':'manual'}, DeviceError('workbench_invalid_arguments')):
            with patch.object(bridge,'workbench',side_effect=[response]) as fetch:
                with self.assertRaisesRegex(DeviceError,'workbench_source_filter_unavailable'):
                    bridge.task_list(args)
                self.assertEqual(fetch.call_count, 1)
        for value in ('aiSuggest', 'systemPreset', '', None):
            with self.assertRaisesRegex(DeviceError, 'invalid_rayneo_task_source'):
                bridge.task_list({'rayneo_source_type':value})
        self.assertEqual(self.calls, [])

    def test_filtered_pages_require_a_valid_continuation_and_preserve_errors(self):
        row = {'kind':'task','title':'测试','domain':'life','status':'done','id':'123','last_content_updated_ms':7}
        tail = {'before_ms':7,'before_id':'123'}
        args = {'domain':'life','status':'done','limit':1,'before_ms':8,'before_id':'first'}
        with patch.object(bridge,'workbench',return_value={'tasks':[row],'has_more':True,'next_cursor':tail}) as fetch:
            self.assertEqual(bridge.task_list(args)['next_cursor'],tail)
            fetch.assert_called_once_with(bridge.MEMORY, {'action':'list_tasks',**args})
        with patch.object(bridge,'workbench',return_value={'tasks':[row],'has_more':True,'next_cursor':None}):
            with self.assertRaisesRegex(DeviceError,'cursor_order'):
                bridge.task_list(args)
        with patch.object(bridge,'workbench',side_effect=DeviceError('workbench_permission_denied')) as fetch:
            with self.assertRaisesRegex(DeviceError,'permission_denied'):
                bridge.task_list({})
            self.assertEqual(fetch.call_count,1)

    def test_old_due_tasks_at_both_date_boundaries_and_tied_cursors(self):
        for i in range(10, 230):
            self.add(i)
        for i, due in enumerate([self.start, self.start + 86399999, self.start - 1, self.start + 86400000, None]):
            self.add(i, 'task', due)
        self.add(8, 'task', self.start, status='done')
        self.add(9, 'task', self.start, deleted=True)
        args = {'domain': 'study', 'due_on_local_date': '2026-12-06', 'limit': 1}
        first = bridge.task_list(args)
        self.assertEqual(first['tasks'], [])
        self.assertFalse(first['complete'])
        collected = []
        result = first
        while not result['complete']:
            self.assertLess(len(self.calls), 8)
            result = bridge.task_list({**args, **result['next_cursor']})
            collected += [row['id'] for row in result['tasks']]
            self.assertTrue(all('body' not in row for row in result['tasks']))
        self.assertEqual(collected, ['00001', '00000'])

    def test_unfiltered_limit_follows_tasks_in_mixed_rows(self):
        for i in range(17):
            self.add(i, 'task' if i % 4 == 0 else 'note')
        args = {'domain': 'study', 'limit': 2}
        page = bridge.task_list(args)
        self.assertEqual([r['id'] for r in page['tasks']], ['00016', '00012'])
        self.assertFalse(page['complete'])
        self.assertEqual(bridge.task_list({**args, **page['next_cursor']})['tasks'][0]['id'], '00008')

    def test_done_listing_uses_canonical_status_across_filtered_pages(self):
        self.max_size = 25
        for key in range(30, 62):
            self.add(key, 'task', self.start, status='open')
        self.add(25, 'task', self.start, status='done', deleted=True)
        self.add(24, 'note', self.start, status='done')
        self.add(23, 'task', self.start, status='archived')
        self.add(22, 'task', self.start - 1, status='done')
        self.add(21, 'task', self.start, status='done')
        self.add(20, 'task', self.start + 86399999, status='done')
        args = {'domain': 'study', 'status': 'done', 'limit': 1, 'due_on_local_date': '2026-12-06'}
        page = bridge.task_list(args)
        self.assertFalse(page['complete'])
        self.assertEqual(page['tasks'], [])
        found = []
        while not page['complete']:
            page = bridge.task_list({**args, **page['next_cursor']})
            found.extend((row['id'], row['status']) for row in page['tasks'])
        self.assertEqual(found, [('00021', 'done'), ('00020', 'done')])
        self.assertTrue(all('status' not in q for q in self.calls))  # This upstream MCP action lacks that filter.
        self.assertEqual(bridge.task_list({'domain': 'study', 'limit': 3}),
                         bridge.task_list({'domain': 'study', 'limit': 3, 'status': 'open'}))

    def test_invalid_status_rejected_before_reading_task_data(self):
        for value in ('archived', 'trashed', 'all', None):
            with self.subTest(status=value), self.assertRaisesRegex(DeviceError, 'invalid_workbench_task_status'):
                bridge.task_list({'domain': 'study', 'status': value})
        self.assertEqual(self.calls, [])

    def test_oversized_response_and_cursor_validation(self):
        self.max_size = 25
        self.add(1, 'task')
        result = bridge.task_list({'domain': 'study'})
        self.assertTrue(result['complete'])
        self.assertEqual([q['limit'] for q in self.calls], [100, 50, 25])
        with self.assertRaisesRegex(DeviceError, 'invalid_workbench_cursor'):
            bridge.task_list({'domain': 'study', 'before_id': '12345'})
        with self.assertRaisesRegex(DeviceError, 'invalid_workbench_local_date'):
            bridge.task_list({'domain': 'study', 'due_on_local_date': '2026-02-30'})


if __name__ == '__main__':
    unittest.main()
