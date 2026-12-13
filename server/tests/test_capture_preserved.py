import copy,json
from pathlib import Path
import tempfile,unittest
from capture_preserved import PreservedCaptureSync,digest,history
from capture_service import CaptureService,CaptureError

NOW=1797138000000

class PreservedTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)/'captures';self.now=NOW;self.identity='a'*64;self.calls=[];self.revision=1
        self.entries={};self.add_session(1);self.add_session(2)
        self.sync=PreservedCaptureSync(self.root,reader=self.reader,clock=lambda:self.now)

    def add_session(self,number):
        sid=digest(['synthetic-session',number])[:32];start=NOW-100000-number*10000
        self.entries[sid]={'session_id':sid,'session_started_ms':start,'cache_updated_ms':NOW-1000,
          'observed_as_of_ms':NOW-1000,'revision':self.revision,'segment_count':7}
        return sid

    def reader(self,path,args,**kw):
        self.assertEqual(path,'/v1/caption-preserved');self.calls.append(copy.deepcopy(args))
        result={'source':'device_caption_journal','source_identity':self.identity,'as_of_ms':self.now,
          'view':args['view'],'offset':args['offset'],'coverage':{'complete':False,'gaps':['local_collection_failed'],'history_pruned':False}}
        if args['view']=='sessions':
            rows=sorted(self.entries.values(),key=lambda row:row['session_started_ms'])
            result.update(snapshot_id=digest([self.identity,rows]),state='available' if rows else 'empty')
            key='sessions'
        else:
            row=self.entries[args['session_id']];start=row['session_started_ms']
            rows=[{'start_ms':start+i*1000,'end_ms':start+i*1000+500,'text':'synthetic '+str(i)+' revision '+str(row['revision']),
                    'is_final':True,'text_truncated':False} for i in range(7)]
            result.update(row,snapshot_id=digest([self.identity,row,rows]),state='active',historical=True,
              original_activity='ended_or_unknown',seconds=10800,window_from_ms=start,window_to_ms=row['observed_as_of_ms']+1,
              partial=True,earlier_segments_omitted=0)
            key='segments'
        off=args['offset'];selected=copy.deepcopy(rows[off:off+3]);more=off+len(selected)<len(rows)
        result.update({key:selected,'count':len(selected),'total':len(rows),'has_more':more,'next_offset':off+len(selected) if more else None})
        return result

    def test_complete_pages_import_history_without_changing_active_capture(self):
        active=self.sync.service.start('synthetic-active');before=self.sync.service.status(active['capture_id'])
        result=self.sync.collect(force=True);self.assertTrue(result['ok']);self.assertEqual(result['imported'],2)
        self.assertEqual(before,self.sync.service.status(active['capture_id']))
        items=history(self.sync.service)['items'];self.assertEqual(len(items),2)
        for item in items:
            read=self.sync.service.read(item['capture_id'],view='timeline',limit=20)
            self.assertEqual(len(read['segments']),7);self.assertTrue(read['historical'])
            self.assertEqual(read['capture']['state'],'preserved');self.assertFalse(read['capture']['active'])
            self.assertEqual(read['original_activity'],'ended_or_unknown')
        self.assertEqual(self.sync.service.status()['capture_id'],active['capture_id'])
        self.assertEqual(self.sync.service.status()['preserved_history']['total'],2)

    def test_restart_and_replay_are_idempotent_and_revision_updates_same_capture(self):
        self.assertTrue(self.sync.collect(force=True)['ok']);before=history(self.sync.service)['items']
        second=PreservedCaptureSync(self.root,reader=self.reader,clock=lambda:self.now)
        self.assertEqual(second.collect(force=True)['imported'],0)
        self.assertEqual({x['capture_id'] for x in before},{x['capture_id'] for x in history(second.service)['items']})
        entry=next(iter(self.entries.values()));entry.update(revision=2,cache_updated_ms=NOW,observed_as_of_ms=NOW)
        result=second.collect(force=True);self.assertTrue(result['ok']);self.assertEqual(result['imported'],1)
        self.assertEqual(result['changed'],7);self.assertEqual(history(second.service)['total'],2)

    def test_account_change_blocks_history_and_original_account_can_recover(self):
        self.sync.collect(force=True);identifier=history(self.sync.service)['items'][0]['capture_id']
        self.identity='b'*64;result=self.sync.collect(force=True)
        self.assertEqual(result['error'],'caption_preserved_account_changed')
        self.assertEqual(history(self.sync.service)['items'],[])
        with self.assertRaisesRegex(CaptureError,'caption_preserved_account_changed'):
            self.sync.service.read(identifier,view='timeline')
        self.identity='a'*64;self.assertTrue(self.sync.collect(force=True)['ok'])
        self.assertEqual(history(self.sync.service)['total'],2)

    def test_half_page_failure_and_snapshot_change_never_commit_partial_capture(self):
        original=self.reader
        for changed in (False,True):
            def broken(path,args,**kw):
                page=original(path,args,**kw)
                if args['view']=='session' and args['offset']:
                    if changed:page['snapshot_id']='f'*64
                    else:raise TimeoutError('private text must not appear')
                return page
            self.sync.reader=broken;result=self.sync.collect(force=True);self.assertFalse(result['ok'])
            self.assertNotIn('private',str(result));self.assertEqual(history(self.sync.service)['total'],0)
            with self.sync.service._db() as db:self.assertEqual(db.execute('SELECT count(*) FROM captures').fetchone()[0],0)

    def test_three_purged_newer_sessions_do_not_starve_fourth_or_resurrect(self):
        self.entries={};[self.add_session(i) for i in range(1,5)]
        self.assertEqual(self.sync.collect(force=True)['imported'],3)
        with self.sync.service._db() as db:db.execute('UPDATE captures SET purged_ms=?',(self.now,))
        for entry in self.entries.values():entry['revision']=2
        result=self.sync.collect(force=True)
        self.assertTrue(result['ok']);self.assertEqual(result['retention_expired_skipped'],3);self.assertEqual(result['imported'],1)
        with self.sync.service._db() as db:self.assertEqual(db.execute('SELECT count(*) FROM captures WHERE purged_ms IS NOT NULL').fetchone()[0],3)

    def test_late_worker_cannot_import_or_clear_new_lease_state(self):
        original=self.reader
        def stolen(path,args,**kw):
            result=original(path,args,**kw)
            if args['view']=='session':
                with self.sync.service._db() as db:db.execute("UPDATE preserved_sync SET lease_token='replacement',last_error='caption_new_worker',lease_until_ms=? WHERE id=1",(self.now+90000,))
            return result
        self.sync.reader=stolen;result=self.sync.collect(force=True)
        self.assertEqual(result['error'],'caption_preserved_superseded')
        with self.sync.service._db() as db:
            state=db.execute('SELECT * FROM preserved_sync').fetchone()
            self.assertEqual(state['lease_token'],'replacement');self.assertEqual(state['last_error'],'caption_new_worker')
            self.assertEqual(db.execute('SELECT count(*) FROM captures').fetchone()[0],0)

    def test_expired_lease_before_import_is_rejected(self):
        original=self.sync._import
        def late(*args):self.now+=90001;return original(*args)
        self.sync._import=late;result=self.sync.collect(force=True)
        self.assertEqual(result['error'],'caption_preserved_superseded')
        self.assertEqual(history(self.sync.service)['total'],0)

    def test_history_retention_does_not_evict_manual_captures(self):
        manual=[]
        for i in range(12):
            entry=self.sync.service.start('manual-fixture-'+str(i));manual.append(entry['capture_id'])
            self.sync.service.stop(entry['capture_id']);self.now+=1000
        self.sync.collect(force=True)
        with self.sync.service._db() as db:
            db.execute('BEGIN IMMEDIATE');self.sync.service._prune(db,self.now);db.commit()
            self.assertEqual(db.execute('SELECT count(*) FROM captures WHERE purged_ms IS NULL').fetchone()[0],14)
        self.assertTrue(all(self.sync.service.status(i)['retained'] for i in manual))

    def test_empty_catalogue_is_truthful_and_does_not_create_fake_capture(self):
        self.entries={};result=self.sync.collect(force=True)
        self.assertTrue(result['ok']);self.assertEqual(result['sessions_seen'],0)
        self.assertEqual(history(self.sync.service)['total'],0)
        self.assertEqual(self.sync.service.status()['state'],'none')

    def test_shared_profile_identity_error_also_blocks_old_text(self):
        self.sync.collect(force=True);identifier=history(self.sync.service)['items'][0]['capture_id']
        self.sync.reader=lambda *a,**kw:(_ for _ in ()).throw(RuntimeError('lifelog_profile_ambiguous'))
        result=self.sync.collect(force=True)
        self.assertEqual(result['error'],'caption_preserved_identity_unverified')
        with self.assertRaisesRegex(CaptureError,'caption_preserved_account_changed'):
            self.sync.service.read(identifier,view='context')

if __name__=='__main__':unittest.main()
