"""Only synthetic caption, timetable, and AI-note fixtures. Actual SQLite and MCP dispatch."""
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from capture_service import CaptureService, _fetch_window
import gateway
import gateway_issues
import workbench_bridge as wb

T = 1_800_000_000_000
M = 60_000
RECORD = 'a'*40


def lesson(key, subject, begin, finish):
    return dict(id=key, title='synthetic ' + subject, domain='study', subject=subject,
                all_day=False, enabled=True, category_tags=['#课表'],
                occurrence_start_ms=T+begin*M, occurrence_end_ms=T+finish*M)


def segment(at, text):
    return {'start_ms': T + at*M, 'end_ms': T + at*M + 1500, 'text': text,
            'is_final': True, 'text_truncated': False}


class ClassArchive(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.now = T + 40*M
        self.service = CaptureService(self.root / 'captures', clock=lambda:self.now)
        self.capture = self.seed('synthetic-01', [segment(i, f'lesson {i}') for i in (1, 2, 4)])
        self.calendar = [lesson('period-1', '数学', 0, 45)]
        self.notes, self.writes = {}, []
        self.enterContext(patch.dict(os.environ, {'NX1_CLASS_CAPTURE_ROOT': str(self.service.root),
                'NX1_OPERATION_DB': str(self.root / 'operations.sqlite')}))
        self.enterContext(patch.object(wb, 'workbench', self.upstream))
        self.enterContext(patch.object(wb, 'available', return_value=True))
        self.enterContext(patch.object(gateway_issues, 'tool_failure'))
        self.enterContext(patch.object(gateway, '_schedule_tunnel_check'))
        self.arc = self.enterContext(patch.object(gateway, 'arc_forward',
                return_value=(200, {}, b'{"jsonrpc":"2.0","id":"nx1-auth-check","result":{}}')))
        self.client = gateway.app.test_client()
        self.mode = 'normal'

    def seed(self, request, rows):
        cid = self.service.start(request)['capture_id']
        snap = dict(state='active', as_of_ms=self.now, session_started_ms=T,
                    cache_updated_ms=self.now, revision=1, seconds=10800, segments=rows)
        self.service.tick(lambda:snap)
        self.service.stop(cid)
        return cid

    def upstream(self, tool, data, **kwargs):
        self.assertEqual(tool, wb.MEMORY)
        if data['action'] == 'list_calendar_events':
            return list(self.calendar)
        if data['action'] == 'read_item':
            if data['item_id'] not in self.notes:
                raise gateway.DeviceError('workbench_not_found', 409)
            return deepcopy(self.notes[data['item_id']])
        if data['action'] == 'learning_resume':
            self.assertEqual(data['compact'], 'next')
            return {'state':'paused', 'session_id':'synthetic-session', 'subject':data['subject'],
                    'next_step':'继续测试题', 'last_answer': {'body':'do not return'}}
        self.assertEqual(data['action'], 'save_ai_note')
        note = deepcopy(data['item'])
        self.writes.append(data)
        if self.mode == 'no_receipt':
            return {}
        if self.mode == 'prewrite':
            raise gateway.DeviceError('device_offline_or_timeout')
        note.setdefault('id', 'synthetic-legacy')
        self.assertEqual(data.get('expected_version'),self.notes.get(note['id'],{}).get('version',data.get('expected_version')))
        note.update(kind='note', version=data.get('expected_version',0)+1, status='open')
        note['topic_tags']=['#'+t.lstrip('#') for t in note.get('topic_tags',[])]
        self.notes[note['id']] = note
        if self.mode == 'lost_receipt':
            raise gateway.DeviceError('device_offline_or_timeout')
        return deepcopy(note)

    def call(self, name, args, error=False):
        response=self.client.post('/mcp', json={'jsonrpc':'2.0','id':'test','method':'tools/call',
           'params': {'name':name,'arguments':args}}, headers={'Authorization':'Bearer synthetic-only'})
        self.assertEqual(response.status_code, 200)
        result=response.json['result']
        value=json.loads(result['content'][0]['text'])
        self.assertEqual(result['isError'],error,value)
        return value

    def preview(self, error=False, **kwargs):
        return self.call('rayneo_class_capture_read', {'capture_id':self.capture,'view':'lesson',**kwargs},error)

    def save(self, error=False, **kwargs):
        return self.call('workbench_class_note_save', {'capture_id':self.capture,'title':'Synthetic class',
            'body':'Only supplied text', 'subject':'数学','request_id':'synthetic-note-01',**kwargs}, error)

    def test_reconnect_after_page_uses_saved_cursor_without_creating_practice(self):
        first=self.preview(limit=1)
        self.assertEqual(first['changes'][0]['text'],'lesson 1')
        self.assertTrue(first['has_more'])
        self.assertEqual(first['learning']['next_step'], '继续测试题')
        self.assertNotIn('last_answer',first['learning'])
        self.assertFalse(first['coverage']['complete'])
        self.assertEqual(first['coverage']['interval_count'],1)
        receipt=self.save(reviewed_cursor=first['next_cursor'],key_points='synthetic concept',
                          examples='synthetic example',homework='explicit homework')
        self.assertTrue(receipt['note']['id'].startswith('rayneo-class-'))
        self.assertEqual(receipt['reviewed_cursor'],first['next_cursor'])
        next_page=self.preview()
        self.assertEqual(next_page['expected_version'],1)
        self.assertEqual([row['text'] for row in next_page['changes']],['lesson 2','lesson 4'])
        receipt2=self.save(request_id='synthetic-note-02',expected_version=1,
                           reviewed_cursor=next_page['next_cursor'],body='updated lesson')
        self.assertEqual(receipt2['note']['id'],receipt['note']['id'])
        self.assertEqual(receipt2['note']['version'],2)
        combined=self.notes[receipt2['note']['id']]['body']
        for supplied in ('synthetic concept', 'synthetic example', 'explicit homework'):
            self.assertEqual(combined.count(supplied),1)
        self.assertEqual(combined.count('### 字幕覆盖'),1)
        self.assertFalse(self.preview()['changes'])
        self.assertEqual(self.save(reviewed_cursor=first['next_cursor'],key_points='synthetic concept',
                         examples='synthetic example',homework='explicit homework'),receipt)
        self.assertEqual(self.save(reviewed_cursor=first['next_cursor'],request_id='older-review-cursor',
                         expected_version=2,error=True)['error'],'class_cursor_would_regress')
        self.assertEqual(len(self.notes),1)
        self.assertEqual({w['action'] for w in self.writes},{'save_ai_note'})

    def test_same_occurrence_two_captures_never_duplicate_or_overwrite(self):
        first = self.save()
        other = self.seed('synthetic-02', [segment(1,'new observation')])
        self.assertEqual(self.preview(capture_id=other)['note_id'],first['note']['id'])
        conflict=self.save(capture_id=other,body='conflicting text',request_id='other-request-01',error=True)
        self.assertEqual(conflict['error'],'class_note_version_conflict')
        self.assertEqual(len(self.writes),1)
        updated=self.save(capture_id=other,body='reconciled text',expected_version=1,request_id='other-request-02')
        self.assertEqual(updated['note']['version'],2)
        self.assertEqual(len(self.notes),1)

    def test_mixed_periods_require_selection_and_cross_period_cursor_is_rejected(self):
        self.calendar = [lesson('first','数学',0,3),lesson('next','历史',3,8)]
        self.assertEqual(self.preview()['reason'],'multiple_periods')
        self.assertEqual(self.save(error=True)['error'],'class_selection_required')
        one=self.preview(from_ms=T, to_ms=T+3*M)
        two=self.preview(from_ms=T+3*M, to_ms=T+8*M)
        self.assertNotEqual(one['note_id'],two['note_id'])
        self.assertEqual([e['text'] for e in one['changes']],['lesson 1','lesson 2'])
        self.assertEqual([e['text'] for e in two['changes']],['lesson 4'])
        self.assertEqual(self.preview(from_ms=T+3*M,to_ms=T+8*M,cursor=one['next_cursor'],error=True)['error'],
                         'class_cursor_scope_changed')
        self.assertEqual(self.save(from_ms=T+3*M,to_ms=T+8*M,error=True)['error'],'class_subject_mismatch')
        self.assertFalse(self.writes)

    def test_explicit_unregistered_window_is_required(self):
        self.calendar = []
        self.assertEqual(self.preview()['reason'],'no_matching_timetable')
        self.assertEqual(self.save(error=True)['error'],'class_selection_required')
        self.assertEqual(self.preview(from_ms=T,error=True)['error'],'class_requires_from_and_to_within_three_hours')
        self.assertEqual(self.save(from_ms=T,to_ms=T+8*M)['state'],'saved')

    def test_boundary_sentence_and_tagged_break_are_not_assigned_to_a_lesson(self):
        self.calendar = [lesson('first','数学',0,3), lesson('break','历史',1,2)]
        self.calendar[1]['title']='课间休息'
        overlap = dict(segment(2,'do not leak next period'),end_ms=T+4*M)
        cid = self.seed('synthetic-02',[segment(1,'visible'),overlap])
        preview=self.preview(capture_id=cid)
        self.assertEqual(preview['coverage']['cross_boundary_excluded'],1)
        self.assertEqual(preview['period']['calendar_id'],'first')
        self.assertNotIn('do not leak',str(preview))
        self.assertEqual(preview['changes'][-1]['reason'],'crosses_class_boundary')
        self.assertEqual(self.preview(capture_id=cid,from_ms=T+2*M,to_ms=T+3*M,error=True)['error'],
                         'class_boundary_review_required')

    def test_retention_pruned_event_history_replays_current_segments_then_deltas(self):
        with self.service._journal(self.capture) as journal, journal.db:
            journal._drop_events(int(journal._meta('head')))
        first=self.preview(limit=1)
        self.assertTrue(first['coverage']['replaying_current_snapshot'])
        self.assertEqual(first['changes'][0]['text'],'lesson 1')
        self.save(reviewed_cursor=first['next_cursor'])
        follow=self.preview()
        self.assertEqual([r['text'] for r in follow['changes']],['lesson 2','lesson 4'])
        self.assertFalse(follow['has_more'])
        self.call('workbench_class_note_save',{'capture_id':self.capture,'expected_version':1,
                    'request_id':'synthetic-follow','reviewed_cursor':follow['next_cursor']})
        self.assertFalse(self.preview()['changes'])
        with self.service._journal(self.capture) as journal:
            journal.apply(self.capture,dict(state='active',as_of_ms=self.now+M,session_started_ms=T,
                           cache_updated_ms=self.now+M,revision=2,seconds=10800,
                           segments=[segment(1,'lesson 1'),segment(2,'fixed'),segment(4,'lesson 4')]))
        self.assertEqual([r['text'] for r in self.preview()['changes']],['fixed'])
        self.assertEqual(self.preview(cursor=first['next_cursor'],error=True)['error'],'class_cursor_expired')

    def test_external_confirmation_timeout_and_replay(self):
        self.mode='lost_receipt'
        receipt=self.save()
        self.assertEqual(receipt['state'],'saved')
        self.assertEqual(self.save(), receipt)
        self.assertEqual(self.save(body='mismatch',error=True)['error'],'operation_id_conflict')
        self.assertEqual(len(self.writes),1)

    def test_restart_after_reserve_before_write_recovers_by_same_operation_and_cas(self):
        from operation_store import reserve
        name='workbench_class_note_save'
        args=dict(request_id='interrupted-write',capture_id=self.capture,title='Synthetic',body='sample')
        self.assertIsNone(reserve(name,args))
        receipt=self.call(name,args)
        self.assertEqual(receipt['note']['version'],1)
        self.assertEqual(self.writes[0]['operation_id'],args['request_id'])
        self.assertEqual(self.notes[receipt['note']['id']]['subject'],'数学')
        with patch.object(wb,'workbench',side_effect=AssertionError('unneeded network read')):
            with ThreadPoolExecutor(max_workers=4) as pool:
                results=list(pool.map(lambda _:gateway.execute(name,args),range(8)))
            self.assertEqual([receipt]*8,results)

    def test_rejected_folder_and_cursor_acknowledgement_are_business_failures(self):
        def reject(tool,data,**kw):
            if data['action']=='save_ai_note':
                raise gateway.DeviceError('workbench_unknown_folder',409)
            return self.upstream(tool,data,**kw)
        with patch.object(wb,'workbench',side_effect=reject):
            failed=self.save(folder_path='Missing',error=True)
            self.assertEqual((failed['state'],failed['retryable']),('failed',False))
        def lost_cursor(tool,data,**kw):
            if data['action']=='save_ai_note':
                data['item'].pop('topic_tags',None)
            return self.upstream(tool,data,**kw)
        with patch.object(wb,'workbench',side_effect=lost_cursor):
            unconfirmed=self.save(request_id='cursor-test',reviewed_cursor=self.preview()['next_cursor'],error=True)
            self.assertEqual(unconfirmed['error'],'workbench_invalid_note_receipt')

    def test_prewrite_retry_missing_receipt_and_stale_cas(self):
        self.mode='prewrite'
        self.assertTrue(self.save(error=True)['retryable'])
        self.mode='no_receipt'
        self.assertEqual(self.save(error=True)['error'],'workbench_invalid_note_receipt')
        self.mode='normal'
        self.assertEqual(self.save()['note']['version'],1)
        self.assertEqual(self.save(request_id='synthetic-note-02',body='replacement',error=True)['current_version'],1)
        self.assertEqual(len(self.notes),1)

    def test_original_method_and_missing_id_are_distinct(self):
        args=dict(request_id='legacy-note-01',subject='数学',title='legacy',body='sample')
        self.assertEqual(self.call('workbench_class_note_save',args)['note']['id'],'synthetic-legacy')
        missing=self.call('workbench_class_note_save',{'request_id':'legacy-note-02'},error=True)
        self.assertEqual(missing['error'],'class_requires_title_subject_and_body')
        error=self.call('workbench_class_note_save',dict(args,expected_version=0),error=True)
        self.assertEqual(error['error'],'class_capture_id_required')
        self.mode='no_receipt'
        self.assertEqual(self.call('workbench_class_note_save',args,error=True)['error'],'workbench_invalid_note_receipt')

    def test_transcript_de_duplicates_marks_conflicts_and_appends_missing_once(self):
        def transcript(route, query):
            self.assertEqual(route,'/v1/class-context')
            self.assertEqual(query['record_id'],[RECORD])
            self.assertEqual((query['from_ms'],query['to_ms']),(T,T+45*M))
            clips=[segment(1,'lesson 1'),segment(2,'revised'),segment(3,'missing'),segment(3,'missing'),
                   segment(45,'unrelated')]
            return {'total':len(clips),'offset':0,'next_offset':None,
                    'time_window':{'from_ms':T,'to_ms':T+45*M,'untimed_segments_excluded':2},
                    'segments':[dict(c,record_id=RECORD) for c in clips]}
        with patch.object(gateway,'read_records',side_effect=transcript):
            compared=self.call('rayneo_class_context',{'record_ids':[RECORD],'capture_id':self.capture})
            self.assertEqual([c['text'] for c in compared['supplements']],['missing'])
            self.assertEqual([c['text'] for c in compared['possible_revisions']],['revised'])
            self.assertEqual(compared['duplicates'],2)
            self.assertEqual(compared['outside_window'],1)
            self.assertEqual(compared['untimed_excluded'],2)
            self.assertFalse(compared['snapshot_verified'])
            self.assertFalse(self.notes)
            first=self.save(record_ids=[RECORD])
            self.save(record_ids=[RECORD],expected_version=1,body='second pass',request_id='synthetic-note-02')
            body=self.notes[first['note']['id']]['body']
            self.assertEqual(body.count('missing'),1)
            self.assertNotIn('unrelated',body)
            self.assertNotIn('revised',body)

    def test_transcript_pagination_and_identical_imports_are_noops(self):
        clips=[segment(10+i,'clip '+str(i)) for i in range(31)]
        items=[dict(c,record_id=RECORD) for c in clips]
        def transcript(route,query):
            at,limit=query['offset'],query['limit']
            return {'total':len(items),'offset':at,'next_offset':at+limit if at+limit<len(items) else None,
                    'time_window':{'from_ms':T,'to_ms':T+45*M},'segments':items[at:at+limit]}
        with patch.object(gateway,'read_records',side_effect=transcript):
            first=self.save(record_ids=[RECORD])
            self.assertEqual(first['next_record_offset'],30)
            self.assertEqual(first['imported_segments'],30)
            args={'capture_id':self.capture,'request_id':'next-records-01','record_ids':[RECORD],
                  'record_offset':30,'expected_version':1}
            second=self.call('workbench_class_note_save',args)
            self.assertEqual(second['imported_segments'],1)
            self.assertIsNone(second['next_record_offset'])
            repeated=self.call('workbench_class_note_save',dict(args,expected_version=2,request_id='repeat-01'))
            self.assertEqual(repeated['imported_segments'],0)
            self.assertEqual(repeated['duplicates'],1)
            self.assertTrue(repeated['unchanged'])
            self.assertEqual(repeated['note']['version'],2)
            self.assertEqual(len(self.writes),2)
            self.assertEqual(self.notes[first['note']['id']]['body'].count('clip '),31)
        with patch.object(gateway,'read_records',side_effect=AssertionError('phone offline')):
            self.assertEqual(self.call('workbench_class_note_save',args),second)

    def test_conflicting_supplements_and_broken_paging_are_not_imported(self):
        clips=[dict(segment(3,v),record_id=RECORD) for v in ('option one','option two')]
        page={'total':2,'offset':0,'next_offset':None,'time_window':{'from_ms':T,'to_ms':T+45*M},'segments':clips}
        with patch.object(gateway,'read_records',return_value=page):
            receipt=self.save(record_ids=[RECORD])
            self.assertEqual((receipt['imported_segments'],receipt['possible_revisions']),(0,2))
            self.assertNotIn('option ',self.notes[receipt['note']['id']]['body'])
        for invalid in [None,dict(page,next_offset=1),dict(page,time_window={}),dict(page,total=10)]:
            with patch.object(gateway,'read_records',return_value=invalid):
                failed=self.call('rayneo_class_context',dict(record_ids=[RECORD],capture_id=self.capture),error=True)
                self.assertEqual(failed['error'],'class_transcript_page_changed')

    def test_teleprompter_only_stages_selected_note_version(self):
        note=self.save()['note']
        args={'class_note_id':note['id'],'expected_version':1,'title':'synthetic','request_id':'synthetic-stage'}
        with patch.object(gateway,'private_fetch',return_value=({},b'{"state":"staged"}')) as call:
            self.assertEqual(self.call('rayneo_teleprompter_stage',args)['state'],'staged')
            self.assertEqual(call.call_args.args[1],'/v1/note-stage')
            self.assertEqual(call.call_args.kwargs['body']['body'],'Only supplied text')
            for bad in [dict(args,expected_version=2),dict(args,body='manual')]:
                self.call('rayneo_teleprompter_stage',bad,error=True)
            self.assertEqual(call.call_count,1)

    def test_live_backfill_rejects_partial_page_and_cross_session_contamination(self):
        query={'limit':10000,'seconds':10800,'offset':0}
        first={'state':'active','session_started_ms':T,'snapshot_id':'fixed','matched':2,
               'segments':[segment(1,'first')],'next_offset':1}
        for bad in [{'session_started_ms':T+M},{'matched':3},{'segments':[]}]:
            second=dict(first,segments=[segment(2,'second')],next_offset=None)
            second.update(bad)
            with patch.object(gateway,'read_records',side_effect=[dict(first),second]):
                with self.assertRaisesRegex(ValueError,'backfill_changed'):
                    _fetch_window(**query)
        with patch.object(gateway,'read_records',return_value=dict(first,next_offset=None)):
            with self.assertRaisesRegex(ValueError,'backfill_changed'):
                _fetch_window(**query)
