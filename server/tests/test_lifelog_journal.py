import copy
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from lifelog_journal import LifelogService, LifelogError, _hash

NOW = 1797087000000
IDENTITY = 'a'*64


def segment(number=0, updated=NOW-1000, text='synthetic transcription'):
    item = {'segment_id':_hash(['segment',number]), 'task_id':_hash(['task',number//3]),
      'round_id':str(number), 'role':'user', 'text':text, 'finished':True,
      'first_seen_ms':NOW-5000+number, 'updated_ms':updated}
    item['revision']=_hash(item)
    return item


def envelope(rows, identity=IDENTITY, as_of=NOW, **extra):
    return dict({'state':'available' if rows else 'empty','source':'official_active_lifelog_cache',
      'source_identity':identity,'as_of_ms':as_of,'snapshot_id':_hash([identity,rows]),
      'total':len(rows),'offset':0,'count':len(rows),'has_more':False,'next_offset':None,
      'segments':copy.deepcopy(rows),'coverage':{'complete_day':False,'retention_verified':False}}, **extra)


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.now=NOW;self.page=envelope([segment()]);self.calls=[]
        def reader(path,args,**kwargs):
            self.calls.append((path,args,kwargs));return copy.deepcopy(self.page)
        self.service=LifelogService(Path(self.temp.name)/'private',reader=reader,clock=lambda:self.now)

    def test_empty_cache_never_deletes_observed_text_and_repeat_is_idempotent(self):
        first=self.service.read();self.assertEqual(first['total'],1)
        self.assertEqual(self.service.refresh()['changed'],0)
        self.page=envelope([]);self.now+=60000
        later=self.service.read();self.assertEqual(later['segments'],first['segments'])
        self.assertFalse(later['stale']);self.assertFalse(later['coverage']['complete_day'])
        self.assertEqual(self.calls[-1][1]['after_updated_ms'],NOW-1000)

    def test_revision_updates_once_and_historical_replay_never_rolls_back(self):
        self.service.read();new=segment(updated=NOW+1000,text='synthetic corrected')
        self.page=envelope([new],as_of=NOW+2000);self.now+=2000
        self.assertEqual(self.service.refresh()['changed'],1)
        self.assertEqual(self.service.refresh()['changed'],0)
        self.service.ingest(envelope([segment()],as_of=NOW))
        self.assertEqual(self.service.read()['segments'][0]['text'],'synthetic corrected')

    def test_offline_cached_read_is_stale_and_no_cache_is_real_error(self):
        self.service.read();self.now+=60000
        def offline(*a,**kw):raise TimeoutError('must not leak private exception payload')
        self.service.reader=offline;result=self.service.read()
        self.assertFalse(result['device_online']);self.assertTrue(result['stale'])
        self.assertFalse(result['identity_current_verified']);self.assertEqual(result['last_success_at_ms'],NOW)
        self.assertEqual(result['error']['code'],'device_offline_or_timeout')
        self.assertEqual(result['coverage']['gaps'][0]['reason'],'device_offline')
        empty=LifelogService(Path(self.temp.name)/'empty',reader=offline)
        with self.assertRaisesRegex(LifelogError,'device_offline_or_timeout'):empty.read()

    def test_offline_gap_closes_after_reconnect(self):
        self.service.read();reader=self.service.reader
        self.service.reader=lambda *a,**k: (_ for _ in ()).throw(ConnectionError())
        self.now+=60000;self.service.read();self.now+=60000;self.service.reader=reader
        result=self.service.read();self.assertFalse(result['stale'])
        self.assertEqual(result['coverage']['gaps'][0]['end_ms'],self.now)

    def test_partial_page_failure_or_snapshot_change_commits_nothing(self):
        rows=[segment(i) for i in range(21)];first=envelope(rows)
        first.update(segments=rows[:20],count=20,has_more=True,next_offset=20)
        def reader(path,args,**kw):
            if args['offset']==0:return first
            changed=envelope(rows[20:]);changed.update(offset=20,total=21)
            return changed
        self.service.reader=reader
        with self.assertRaisesRegex(LifelogError,'lifelog_snapshot_changed'):self.service.read()
        with self.service._db() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM segments').fetchone()[0],0)

    def test_complete_multi_page_commit_and_journal_pagination_snapshot(self):
        rows=[segment(i) for i in range(101)];base=envelope(rows)
        requests=[]
        def reader(path,args,**kw):
            self.assertEqual(args['limit'],20);requests.append(args['offset'])
            off=args['offset'];more=off+20<len(rows);out=copy.deepcopy(base)
            out.update(offset=off,segments=rows[off:off+20],count=len(rows[off:off+20]),has_more=more,next_offset=off+20 if more else None)
            return out
        self.service.reader=reader;first=self.service.read(limit=2)
        self.assertEqual(first['total'],101);self.assertEqual(first['next_offset'],2)
        self.assertEqual(requests,[0,20,40,60,80,100])
        later=self.service.read(offset=2,limit=2,snapshot_id=first['snapshot_id'])
        self.assertFalse(set(x['segment_id'] for x in first['segments']) & set(x['segment_id'] for x in later['segments']))
        rows[0]=segment(0,text='changed',updated=NOW+1);base=envelope(rows,as_of=NOW+2)
        with self.assertRaisesRegex(LifelogError,'lifelog_snapshot_changed'):
            self.service.read(offset=2,limit=2,snapshot_id=first['snapshot_id'])

    def test_only_requested_payloads_cross_the_sqlite_boundary(self):
        self.service.ingest(envelope([segment(i,text='payload-sentinel '+('x'*8192)) for i in range(70)]))
        self.page=envelope([]);original=self.service._db;converted=[]
        @contextmanager
        def measured():
            with original() as db:
                def decode(raw):
                    if b'payload-sentinel' in raw:converted.append(len(raw))
                    return raw.decode('utf8')
                db.text_factory=decode
                yield db
        self.service._db=measured
        result=self.service.read(limit=2)
        self.assertEqual(result['total'],70);self.assertEqual(result['count'],2)
        self.assertEqual(len(converted),2)
        self.assertLess(sum(converted),18000)

    def test_date_is_shanghai_phone_receipt_and_after_boundary_is_inclusive(self):
        row=segment();row['first_seen_ms']=int(datetime(2026,12,11,16,0,tzinfo=timezone.utc).timestamp()*1000);row['revision']=_hash(row)
        self.page=envelope([row]);result=self.service.read(date='2026-12-12',after_updated_ms=row['updated_ms'])
        self.assertEqual(result['total'],1);self.assertEqual(result['time_basis'],'phone_received_not_audio')
        self.assertEqual(self.service.read(date='2026-12-11')['total'],0)

    def test_identity_change_blocks_old_rows_and_later_offline_does_not_reveal_them(self):
        self.service.read();self.page=envelope([],identity='b'*64)
        with self.assertRaisesRegex(LifelogError,'lifelog_source_identity_changed'):self.service.read()
        self.service.reader=lambda *a,**k: (_ for _ in ()).throw(TimeoutError())
        with self.assertRaisesRegex(LifelogError,'lifelog_source_identity_changed'):self.service.read()
        with self.service._db() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM segments').fetchone()[0],1)

    def test_backfill_six_is_local_idempotent_and_not_claimed_online(self):
        rows=[segment(i) for i in range(6)]
        self.assertEqual(self.service.ingest(envelope(rows))['changed'],6)
        self.assertEqual(self.service.ingest(envelope(rows))['changed'],0)
        with self.service._db() as db:self.assertIsNone(self.service._get(db,'last_success_at_ms'))
        self.page=envelope([]);result=self.service.read()
        self.assertEqual(result['total'],6);self.assertEqual(result['coverage']['historical_backfill_rows'],6)

    def test_upstream_mid_read_identity_failure_blocks_cached_content(self):
        self.service.read()
        def changed(*a,**kw):raise LifelogError('lifelog_account_changed',503)
        self.service.reader=changed
        with self.assertRaisesRegex(LifelogError,'lifelog_source_identity_changed'):self.service.read()
        self.service.reader=lambda *a,**kw:envelope([])
        self.assertTrue(self.service.read()['identity_current_verified'])

    def test_concurrent_collectors_do_not_duplicate_network_or_clear_other_lease(self):
        started,release=threading.Event(),threading.Event()
        def reader(*a,**k):started.set();release.wait(3);return copy.deepcopy(self.page)
        self.service.reader=reader;out=[]
        thread=threading.Thread(target=lambda:out.append(self.service.refresh()));thread.start();self.addCleanup(thread.join)
        self.assertTrue(started.wait(2))
        second=LifelogService(self.service.root,reader=lambda *a,**k:self.fail('duplicate poll'),clock=lambda:self.now)
        self.assertEqual(second.refresh()['error'],'lifelog_refresh_in_progress')
        release.set();thread.join(3);self.assertEqual(out[0]['changed'],1)

    def test_validation_before_fetch_and_unsafe_paths(self):
        for query in ({'date':'2026-02-31'},{'limit':0},{'limit':True},{'offset':1},{'after_updated_ms':-1}):
            with self.subTest(query=query),self.assertRaises(LifelogError):self.service.read(**query)
        self.assertEqual(self.calls,[])
        with self.assertRaisesRegex(LifelogError,'lifelog_scope_changed'):
            LifelogService(self.service.root,scope_id='another-device')
        if os.name!='nt':
            self.assertEqual(self.service.root.stat().st_mode & 0o777,0o700)
            self.assertEqual(self.service.path.stat().st_mode & 0o777,0o600)
            link=Path(self.temp.name)/'link';link.symlink_to(self.service.root)
            with self.assertRaisesRegex(LifelogError,'lifelog_storage_unsafe'):LifelogService(link)

    def test_invalid_or_half_ingest_is_transactionally_rejected(self):
        page=envelope([segment(),segment(1)]);page['segments'][1]['text']=object()
        with self.assertRaisesRegex(LifelogError,'lifelog_invalid_source'):self.service.ingest(page)
        page=envelope([segment()]);page.update(has_more=True,total=2,next_offset=1)
        with self.assertRaisesRegex(LifelogError,'lifelog_incomplete_ingest'):self.service.ingest(page)
        with self.service._db() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM segments').fetchone()[0],0)

    def local_page(self, *, stale=True, paused=False, end=None):
        page=envelope([segment()]);page.update(stale=stale,identity_current_verified=True)
        page['coverage'].update(local_stale=stale,local_collection_paused=paused,last_local_success_ms=NOW-2000,
            local_error={'code':'lifelog_source_unavailable','private':'never copied'} if stale else None,
            gaps=[{'start_ms':NOW-1500,'end_ms':end,'reason':'local_collection_failed','private':'never copied'}],
            gaps_omitted=2)
        return page

    def test_phone_local_stale_is_not_relabelled_fresh_by_successful_http(self):
        self.page=self.local_page(paused=True);result=self.service.read()
        self.assertTrue(result['device_online']);self.assertTrue(result['identity_current_verified'])
        self.assertTrue(result['stale']);self.assertTrue(result['coverage']['local_stale'])
        self.assertTrue(result['coverage']['local_collection_paused'])
        self.assertEqual(result['coverage']['last_local_success_ms'],NOW-2000)
        self.assertEqual(result['coverage']['local_error'],{'code':'lifelog_source_unavailable'})
        self.assertNotIn('private',json_text:=str(result['coverage']))
        self.assertEqual(result['coverage']['local_gaps_omitted'],2)
        self.assertEqual(result['coverage']['gaps'],[])
        self.assertIsNone(result['coverage']['local_gaps'][0]['end_ms'])

    def test_phone_gap_history_survives_fresh_recovery_and_server_offline(self):
        self.page=self.local_page();self.service.read()
        self.page=self.local_page(stale=False,end=NOW);self.now+=1000
        result=self.service.read();self.assertFalse(result['stale'])
        self.assertEqual(result['coverage']['local_gaps'][0]['end_ms'],NOW)
        self.service.reader=lambda *a,**k: (_ for _ in ()).throw(TimeoutError())
        result=self.service.read();self.assertTrue(result['stale']);self.assertFalse(result['identity_current_verified'])
        self.assertEqual(result['coverage']['local_gaps'][0]['end_ms'],NOW)
        self.assertEqual(result['coverage']['gaps'][0]['reason'],'device_offline')

    def test_dynamic_multi_page_coverage_conservatively_merges_without_duplicate_gap(self):
        rows=[segment(i) for i in range(21)];base=envelope(rows)
        def reader(path,args,**kw):
            out=copy.deepcopy(base);off=args['offset'];first=off==0
            out.update(offset=off,segments=rows[off:off+20],count=len(rows[off:off+20]),has_more=first,next_offset=20 if first else None)
            out['coverage']=self.local_page(stale=first,paused=first,end=None if first else NOW)['coverage']
            return out
        self.service.reader=reader;result=self.service.read()
        self.assertEqual(result['total'],21);self.assertTrue(result['stale'])
        self.assertTrue(result['coverage']['local_collection_paused'])
        self.assertEqual(len(result['coverage']['local_gaps']),1)
        self.assertEqual(result['coverage']['local_gaps'][0]['end_ms'],NOW)
        self.assertEqual(result['coverage']['local_error']['code'],'lifelog_source_unavailable')

    def test_local_metadata_validation_and_identity_fail_closed(self):
        for change in ({'local_stale':'true'},{'local_collection_paused':1},{'last_local_success_ms':True},
                       {'local_error':{'code':'private arbitrary text'}},{'gaps':[{'start_ms':1,'end_ms':0,'reason':'local_collection_failed'}]}):
            self.page=self.local_page();self.page['coverage'].update(change)
            with self.assertRaisesRegex(LifelogError,'lifelog_invalid_source'):self.service.read()
        self.page=self.local_page();self.service.read();self.page['identity_current_verified']=False
        with self.assertRaisesRegex(LifelogError,'lifelog_source_identity_changed'):self.service.read()

    def test_historical_backfill_does_not_overwrite_current_local_coverage(self):
        self.page=self.local_page();self.service.read()
        self.service.ingest(envelope([segment(1)]))
        with self.service._db() as db:
            self.assertTrue(self.service._get(db,'last_upstream_local_coverage')['local_stale'])


if __name__=='__main__':unittest.main()
