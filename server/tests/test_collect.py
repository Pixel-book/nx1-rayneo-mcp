import copy
import importlib.util
import json
from pathlib import Path
import tempfile
import threading
import unittest
from diagnostic_collect import DiagnosticCollector, CollectionError, WEEK
from issue_store import IncidentStore

NOW=1797089000000


def event(number=1,source='bluetooth'):
    return {'event_id':'synthetic-'+str(number),'timestamp_ms':NOW-5000+number,'source':source,
      'code':'connection_timeout','phase':'connect','count':1}


def page(events=None,cursor=None,**options):
    data={'as_of_ms':NOW,'time_basis':'official_log_timestamp','events':events or [],
      'has_more':cursor is not None,'next_cursor':cursor,'gaps':[],
      'scan':{'window_from_ms':NOW-900000,'window_to_ms':NOW,'files_examined':1,'bytes_read':1000,
        'budget_exhausted':False,'complete_within_available_files':cursor is None},
      'state':{'active_transport':'cellular','validated':True,'battery_pct':70,'raw':'private ignored'}}
    data.update(options);return data


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.now=NOW;self.root=Path(self.tmp.name)/'private';self.calls=[];self.response=page([event()])
        self.store=IncidentStore(self.root/'incidents.sqlite3',clock=lambda:self.now/1000)
        def reader(path,args,**kw):self.calls.append((path,args,kw));return copy.deepcopy(self.response)
        self.collector=DiagnosticCollector(self.root,reader,self.store,clock=lambda:self.now)

    def test_same_log_event_overlap_is_idempotent_and_no_raw_state_stored(self):
        self.response['scan']['private_extra']='must not persist'
        self.assertTrue(self.collector.collect()['ok']);self.now+=60000
        self.assertTrue(self.collector.collect()['ok'])
        self.assertEqual(self.calls[-1][1]['after_ms'],NOW-60000)
        result=self.store.list();self.assertEqual(result['total'],1)
        self.assertEqual(result['items'][0]['metadata']['occurrences'],1)
        self.assertEqual(result['items'][0]['metadata']['time_basis'],'device_wall')
        self.assertNotIn('raw',self.collector.status()['last_state'])
        self.assertNotIn('private_extra',self.collector.status()['last_scan'])

    def test_recovery_receipt_retry_never_conflicts_or_marks_user_status_resolved(self):
        self.collector.reader=lambda *a,**kw:(_ for _ in ()).throw(TimeoutError())
        self.collector.collect();observe=self.store.observe;failed=[False]
        def ambiguous(incident,observation,request):
            result=observe(incident,observation,request)
            if observation['outcome']=='recovered' and not failed[0]:
                failed[0]=True;raise OSError('write succeeded but acknowledgment failed')
            return result
        self.store.observe=ambiguous;self.collector.reader=lambda *a,**kw:page()
        self.now+=60000;self.assertFalse(self.collector.collect()['ok'])
        self.now+=60000;self.assertTrue(self.collector.collect()['ok'])
        issues=self.store.list()['items'];self.assertEqual(len(issues),1)
        self.assertEqual(issues[0]['machine_outcome'],'recovered');self.assertEqual(issues[0]['status'],'open')

    def test_page_limit_resumes_from_frozen_cursor_and_advances_only_on_completion(self):
        self.collector.max_pages=1;self.response=page([event()],cursor='opaque-resume')
        self.assertEqual(self.collector.collect()['state'],'pending')
        self.assertIsNone(self.collector.status()['watermark_ms']);self.assertTrue(self.collector.status()['resume_pending'])
        self.response=page([event(2)]);self.now+=60000
        self.assertEqual(self.collector.collect()['state'],'complete')
        self.assertEqual(self.calls[-1][1],{'cursor':'opaque-resume','limit':100})
        self.assertEqual(self.collector.status()['watermark_ms'],NOW)
        self.assertEqual(self.store.list()['total'],2)

    def test_partial_read_failure_keeps_checkpoint_and_recovery_updates_one_outage(self):
        calls=[]
        def reader(path,args,**kw):
            calls.append(args)
            if 'cursor' not in args:return page([event()],cursor='resume-here')
            raise TimeoutError('private network message never retained')
        self.collector.reader=reader;self.assertFalse(self.collector.collect()['ok'])
        self.assertTrue(self.collector.status()['resume_pending']);self.assertIsNone(self.collector.status()['watermark_ms'])
        self.now+=60000;self.collector.collect();self.now+=60000;self.collector.collect()
        issues=self.store.list()['items'];outages=[r for r in issues if r['source']=='device_network']
        self.assertEqual(len(outages),1);self.assertEqual(outages[0]['machine_occurrences'],3)
        self.collector.reader=lambda *a,**kw:page([event(2)])
        self.now+=60000;self.assertTrue(self.collector.collect()['ok'])
        recovered=self.store.read(outages[0]['id'])
        self.assertEqual(recovered['machine_outcome'],'recovered');self.assertEqual(recovered['status'],'open')
        self.assertFalse(self.collector.status()['outage_active'])

    def test_404_is_a_real_endpoint_issue_not_success_or_auth_loss(self):
        def missing(*a,**kw):raise CollectionError('not_found',404)
        self.collector.reader=missing;out=self.collector.collect()
        self.assertEqual(out['error'],'diagnostics_endpoint_unavailable')
        self.assertEqual(self.store.list()['items'][0]['error_code'],'diagnostics_endpoint_unavailable')
        self.assertIsNone(self.collector.status()['last_success_at_ms'])

    def test_auth_rejection_is_not_misreported_as_network_offline(self):
        def denied(*a,**kw):raise CollectionError('device_key_rejected',401)
        self.collector.reader=denied
        self.assertEqual(self.collector.collect()['error'],'diagnostics_authorization_rejected')
        self.assertEqual(self.store.list()['items'][0]['source'],'gateway')

    def test_cursor_expiry_records_gap_then_restarts_old_watermark(self):
        with self.collector.db() as db:
            self.collector.set(db,'watermark_ms',NOW-300000)
            self.collector.set(db,'cursor','expired');self.collector.set(db,'window',[NOW-360000,NOW])
        def expired(*a,**kw):raise CollectionError('diagnostics_cursor_expired',409)
        self.collector.reader=expired;out=self.collector.collect()
        self.assertEqual(out['error'],'diagnostics_cursor_expired')
        self.assertFalse(self.collector.status()['resume_pending'])
        self.assertEqual(self.collector.status()['watermark_ms'],NOW-300000)
        row=self.store.list()['items'][0];self.assertEqual(row['metadata']['gap_from_ms'],NOW-360000)

    def test_rotation_gaps_survive_even_when_available_files_finished(self):
        self.response=page(gaps=[{'code':'log_rotated','source':'process','from_ms':NOW-900000,'to_ms':NOW-800000}])
        self.response['scan']['complete_within_available_files']=False
        self.assertTrue(self.collector.collect()['ok'])
        self.assertEqual(self.store.list()['items'][0]['error_code'],'log_rotated')
        self.assertFalse(self.collector.status()['last_scan']['complete_within_available_files'])

    def test_long_disconnection_clamps_seven_days_with_explicit_missing_gap(self):
        with self.collector.db() as db:self.collector.set(db,'watermark_ms',NOW-WEEK-86400000)
        self.response=page();self.collector.collect()
        self.assertGreaterEqual(self.calls[0][1]['after_ms'],NOW-WEEK)
        gaps=self.store.list()['items'];self.assertEqual(gaps[0]['error_code'],'diagnostics_retention_window_missing')

    def test_invalid_or_changed_cursor_response_does_not_advance(self):
        self.response=page([dict(event(),raw='forbidden content')])
        self.assertEqual(self.collector.collect()['error'],'diagnostics_invalid_response')
        self.assertIsNone(self.collector.status()['watermark_ms'])
        self.assertNotIn('forbidden content',json.dumps(self.store.list()))
        with self.collector.db() as db:
            self.collector.set(db,'cursor','resume');self.collector.set(db,'window',[NOW-900000,NOW-1])
        self.response=page([event()]);self.assertEqual(self.collector.collect()['error'],'diagnostics_cursor_window_changed')
        self.assertIsNone(self.collector.status()['watermark_ms'])

    def test_disable_and_concurrent_lease_prevent_background_reads(self):
        self.collector.configure(enabled=False);self.assertEqual(self.collector.collect()['state'],'disabled');self.assertEqual(self.calls,[])
        self.collector.configure(enabled=True);started,release=threading.Event(),threading.Event()
        def reader(*a,**k):started.set();release.wait(3);return page()
        self.collector.reader=reader;results=[]
        t=threading.Thread(target=lambda:results.append(self.collector.collect()));t.start();self.addCleanup(t.join)
        self.assertTrue(started.wait(2));self.assertEqual(self.collector.collect()['state'],'busy')
        release.set();t.join(3);self.assertTrue(results[0]['ok'])

    def test_store_failure_keeps_page_for_idempotent_replay(self):
        self.response=page([event(),event(2)]);record=self.store.record;failed=[False]
        def fail_once(row):
            if row['event_id'].endswith('synthetic-2') and not failed[0]:failed[0]=True;raise OSError('private disk detail')
            return record(row)
        self.store.record=fail_once;self.assertEqual(self.collector.collect()['error'],'diagnostics_store_unavailable')
        self.assertIsNone(self.collector.status()['watermark_ms'])
        self.store.record=record;self.assertTrue(self.collector.collect()['ok'])
        self.assertEqual(len([x for x in self.store.list()['items'] if x['source']=='bluetooth']),2)

    def test_empty_success_creates_no_problem_and_budget_no_progress_is_pending(self):
        self.response=page();self.assertTrue(self.collector.collect()['ok']);self.assertEqual(self.store.list()['total'],0)
        self.response=page(cursor='budget');self.response['scan']['budget_exhausted']=True
        self.assertEqual(self.collector.collect()['state'],'pending');self.assertTrue(self.collector.status()['resume_pending'])

    def test_owned_module_diagnostic_is_stored_but_never_can_replace_outer_identity(self):
        diag={'turn_id':'synthetic-turn','module':'nx1-lsp','versions':{'module':'0.3.4'},'elapsed_ms':450,
          'stages':[{'phase':'provider','elapsed_ms':300,'error_code':'timeout'}],
          'user_utterance':'synthetic failure request','assistant_display':'synthetic timeout reply'}
        self.response=page([dict(event(source='voice'),diagnostic=diag)])
        self.assertTrue(self.collector.collect()['ok'])
        summary=self.store.list()['items'][0];self.assertNotIn('user_utterance',summary)
        actual=self.store.read(summary['id']);self.assertEqual(actual['user_utterance'],diag['user_utterance'])
        self.assertEqual(actual['assistant_display'],diag['assistant_display'])
        self.assertEqual(actual['source'],'voice');self.assertEqual(actual['error_code'],'connection_timeout')
        for key in ('source','event_id','error_code','occurred_at_ms','metadata','raw_log'):
            self.response=page([dict(event(2,source='voice'),diagnostic=dict(diag,**{key:'forbidden'}))])
            self.assertEqual(self.collector.collect()['error'],'diagnostics_invalid_response')
        self.response=page([dict(event(3,source='bluetooth'),diagnostic=diag)])
        self.assertEqual(self.collector.collect()['error'],'diagnostics_invalid_response')

    def test_actual_phone_parsers_feed_collector_and_store_with_synthetic_data(self):
        path=Path(__file__).resolve().parents[2]/'device/device_diagnostics.py'
        spec=importlib.util.spec_from_file_location('phone_diagnostic_contract',path)
        phone=importlib.util.module_from_spec(spec);spec.loader.exec_module(phone)
        turn='0011223344556677';eid='voice-'+turn+'-query_timeout'
        owned={'event_id':eid,'turn_id':turn,'source':'voice','error_code':'query_timeout','phase':'query_timeout',
          'module':'nx1-lsp','versions':{'module':'0.3.4'},'occurred_at_ms':NOW,'metadata':{'time_basis':'device_wall'},
          'user_utterance':'synthetic owned-module question','assistant_display':'synthetic failed answer',
          'elapsed_ms':800,'stages':[{'name':'total_ms','elapsed_ms':800}]}
        parsed=phone.voice_event(json.dumps(owned).encode(),'voice/'+str(NOW)+'-'+eid+'.json')
        from datetime import datetime
        stamp=datetime.fromtimestamp((NOW-1000)/1000,phone.ZONE).strftime('%Y-%m-%d %H:%M:%S')
        official=phone.parse_event(stamp+' LifeLogConversationStore event=conversation_cleanup outcome=committed count=6','synthetic.log',0)
        self.assertNotIn('diagnostic',official)
        self.response=page([official,parsed]);self.assertTrue(self.collector.collect()['ok'])
        rows=self.store.list()['items'];self.assertEqual(len(rows),2)
        item=next(r for r in rows if r['source']=='voice')
        self.assertEqual(self.store.read(item['id'])['user_utterance'],owned['user_utterance'])
        self.assertEqual(next(r for r in rows if r['source']=='lifelog')['metadata']['occurrences'],6)

    def test_explicit_recovery_groups_update_prior_fault_without_new_open_issue(self):
        pairs=[('captions','caption_timeout','caption_link_connected'),
          ('bluetooth','bluetooth_connection_failed','bluetooth_connected'),
          ('lifelog','always_on_socket_disconnect','always_on_socket_connected')]
        items=[]
        for index,(source,failure,recovery) in enumerate(pairs):
            bad=dict(event(index*2+1,source),code=failure,timestamp_ms=NOW-2000)
            good=dict(event(index*2+2,source),code=recovery,timestamp_ms=NOW-1000)
            items.extend([good,bad])
        self.response=page(items);self.assertTrue(self.collector.collect()['ok'])
        rows=self.store.list()['items'];self.assertEqual(len(rows),3)
        self.assertTrue(all(r['machine_outcome']=='recovered' and r['status']=='open' for r in rows))
        self.assertEqual(len(self.collector.status()['last_recoveries']),3)
        self.assertEqual(self.collector.status()['unmatched_recovery_count'],0)
        self.collector.collect()
        self.assertTrue(all(self.store.read(r['id'])['observation_count']==1 for r in rows))

    def test_unmatched_recoveries_are_bounded_deduped_metadata_not_faults(self):
        items=[dict(event(i),code='bluetooth_connected',timestamp_ms=NOW-2000+i) for i in range(31)]
        self.response=page(items);self.collector.collect();self.collector.collect()
        status=self.collector.status();self.assertEqual(status['unmatched_recovery_count'],31)
        self.assertEqual(len(status['last_recoveries']),20);self.assertEqual(self.store.list()['total'],0)
        self.response=page([dict(event(100),code='other_component_success')])
        self.collector.collect();self.collector.collect()
        self.assertEqual(self.collector.status()['unclassified_event_count'],1)
        self.assertEqual(self.store.list()['total'],0)

    def test_network_guard_fixed_failures_are_metadata_only_network_module(self):
        codes=['link_default_lost','link_both_failed','link_recheck_failed','link_recheck_declined',
          'link_mcp_unreachable','link_system_blocked','link_dns_failed','link_tls_failed','link_timeout']
        self.response=page([dict(event(i,'device_network'),code=code,phase='guard_probe')
          for i,code in enumerate(codes)])
        self.assertTrue(self.collector.collect()['ok'])
        rows=self.store.list()['items'];self.assertEqual(len(rows),len(codes))
        self.assertEqual({r['error_code'] for r in rows},set(codes))
        for row in rows:
            self.assertEqual(row['module'],'nx1-network');self.assertEqual(row['status'],'open')
            stored=self.store.read(row['id'])
            self.assertFalse(stored.get('user_utterance'));self.assertFalse(stored.get('assistant_display'))
        self.assertTrue(self.collector.collect()['ok']);self.assertEqual(self.store.list()['total'],9)

    def test_network_recovery_matches_latest_fault_and_never_resolves_or_duplicates(self):
        old=dict(event(1,'device_network'),code='link_default_lost',phase='guard_probe',timestamp_ms=NOW-5000)
        recent=dict(event(2,'device_network'),code='link_tls_failed',phase='guard_probe',timestamp_ms=NOW-3000)
        recovery=dict(event(3,'device_network'),code='link_path_recovered',phase='guard_probe',timestamp_ms=NOW-1000)
        self.response=page([recovery,old,recent]);self.assertTrue(self.collector.collect()['ok'])
        rows=self.store.list()['items'];self.assertEqual(len(rows),2)
        newest=next(r for r in rows if r['error_code']=='link_tls_failed')
        self.assertEqual(newest['machine_outcome'],'recovered');self.assertEqual(newest['status'],'open')
        self.assertNotEqual(next(r for r in rows if r['error_code']=='link_default_lost')['machine_outcome'],'recovered')
        self.assertTrue(self.collector.collect()['ok'])
        self.assertEqual(self.store.read(newest['id'])['observation_count'],1)
        self.assertEqual(self.collector.status()['last_recoveries'][0]['group'],'network_path')

    def test_network_recovery_requires_correct_source_recent_group_and_no_diagnostic(self):
        old=dict(event(1,'device_network'),code='link_timeout',phase='guard_probe',timestamp_ms=NOW-1900000)
        other=dict(event(2,'bluetooth'),code='link_timeout',phase='connect',timestamp_ms=NOW-2000)
        recovery=dict(event(3,'device_network'),code='link_path_recovered',phase='guard_probe',timestamp_ms=NOW-1000)
        self.response=page([old,other,recovery]);self.response['scan']['window_from_ms']=NOW-2000000
        self.assertTrue(self.collector.collect()['ok']);self.assertEqual(self.store.list()['total'],2)
        self.assertTrue(all(r['machine_outcome']!='recovered' for r in self.store.list()['items']))
        self.assertEqual(next(r for r in self.store.list()['items'] if r['source']=='bluetooth')['module'],'official_log')
        self.assertEqual(self.collector.status()['unmatched_recovery_count'],1)
        self.assertTrue(self.collector.collect()['ok']);self.assertEqual(self.collector.status()['unmatched_recovery_count'],1)
        self.response=page([dict(recovery,diagnostic={'module':'nx1-network','user_utterance':'synthetic'})])
        self.assertFalse(self.collector.collect()['ok'])
        self.assertEqual(self.collector.status()['last_error'],'diagnostics_invalid_response')

    def test_recovery_never_matches_other_group_future_or_older_than_thirty_minutes(self):
        old=dict(event(1),code='bluetooth_disconnected',timestamp_ms=NOW-1900000)
        future=dict(event(2),code='bluetooth_disconnected',timestamp_ms=NOW-500)
        other=dict(event(3,'captions'),code='caption_timeout',timestamp_ms=NOW-3000)
        recovered=dict(event(4),code='bluetooth_connected',timestamp_ms=NOW-1000)
        self.response=page([old,future,other,recovered]);self.response['scan']['window_from_ms']=NOW-3600000
        self.collector.collect();self.assertEqual(self.collector.status()['unmatched_recovery_count'],1)
        self.assertTrue(all(r['machine_outcome']!='recovered' for r in self.store.list()['items']))

    def test_recovery_state_and_checkpoint_roll_back_together_after_store_failure(self):
        fault=dict(event(1),code='bluetooth_disconnected',timestamp_ms=NOW-3000)
        recovery=dict(event(2),code='bluetooth_connected',timestamp_ms=NOW-2000)
        unmatched=dict(event(3,'captions'),code='caption_link_connected',timestamp_ms=NOW-1000)
        self.response=page([fault,recovery,unmatched],gaps=[{'code':'log_rotated','source':'device','from_ms':NOW-5000,'to_ms':NOW}])
        record=self.store.record;failed=[False]
        def fail(row):
            if row['error_code']=='log_rotated' and not failed[0]:failed[0]=True;raise OSError('synthetic gap-store failure')
            return record(row)
        self.store.record=fail;self.assertFalse(self.collector.collect()['ok'])
        self.assertEqual(self.collector.status()['unmatched_recovery_count'],0)
        self.assertIsNone(self.collector.status()['watermark_ms'])
        self.store.record=record;self.assertTrue(self.collector.collect()['ok'])
        self.assertEqual(self.collector.status()['unmatched_recovery_count'],1)
        fault=next(r for r in self.store.list()['items'] if r['source']=='bluetooth')
        self.assertEqual(self.store.read(fault['id'])['observation_count'],1)

    def test_health_snapshots_keep_only_explicit_telemetry_and_observation_time(self):
        self.response['state']={'observed_at_ms':NOW-1000,'battery_pct':64,'temp_c':39.5,
          'official_process_alive':True,'extension_process_alive':False,'device_uptime_s':100.5,
          'active_transport':'cellular','vpn':True,'validated':False,
          'ssid':'private network','address':'private address','raw':'private log','token':'private token'}
        self.collector.collect();samples=self.collector.context(NOW-5000)['samples']
        self.assertEqual(len(samples),1);sample=samples[0]
        self.assertEqual(sample['observed_at_ms'],NOW-1000);self.assertEqual(sample['offset_ms'],4000)
        self.assertEqual(sample['time_basis'],'device_observed_wall');self.assertEqual(sample['collected_at_ms'],NOW)
        self.assertEqual(sample['temp_c'],39.5);self.assertTrue(sample['official_process_alive'])
        for key in ('ssid','address','raw','token'):self.assertNotIn(key,sample)
        self.assertNotIn('battery_pct',self.store.list()['items'][0]['metadata'])

    def test_health_context_matches_nearest_both_sides_without_current_state_substitution(self):
        for offset in (-4000,2000,8000):
            self.response['state']['observed_at_ms']=NOW+offset;self.collector.collect()
        self.assertEqual([x['offset_ms'] for x in self.collector.context(NOW,window_ms=5000)['samples']],[2000,-4000])
        self.assertEqual(self.collector.context(NOW-60000,window_ms=1000)['samples'],[])
        self.assertEqual(self.collector.context(NOW,limit=1)['count'],1)

    def test_health_fourteen_day_retention_timestamp_dedupe_and_failed_reads(self):
        self.response['state']['observed_at_ms']=NOW;self.collector.collect()
        issue=self.store.list()['items'][0];original=self.store.read(issue['id'])
        self.response['state']['battery_pct']=1;self.collector.collect()
        self.assertEqual(self.collector.context(NOW)['samples'][0]['battery_pct'],70)
        self.assertEqual(self.store.read(issue['id']),original)
        self.collector.reader=lambda *a,**k:(_ for _ in ()).throw(TimeoutError())
        self.now+=60000;self.collector.collect()
        with self.collector.db() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM health_snapshots').fetchone()[0],1)
        self.now=NOW+15*86400000;self.collector.reader=lambda *a,**k:page(state={'observed_at_ms':self.now,'battery_pct':50})
        self.collector.collect();self.assertEqual(self.collector.context(NOW)['samples'],[])
        with self.collector.db() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM health_snapshots').fetchone()[0],1)

    def test_health_missing_device_time_is_labeled_server_collection_time(self):
        self.collector.collect();sample=self.collector.context(NOW)['samples'][0]
        self.assertEqual(sample['time_basis'],'server_collection_wall');self.assertEqual(sample['observed_at_ms'],NOW)
        for args in ((-1,), (NOW,-1), (NOW,300000,0)):
            with self.assertRaises(CollectionError):self.collector.context(*args)

    def test_prune_runs_at_most_hourly_and_disabled_collection_still_keeps_protected_rows(self):
        disposable=self.store.record({'source':'device','event_id':'old-disposable','error_code':'synthetic_error','occurred_at_ms':NOW})
        kept=self.store.record({'source':'device','event_id':'old-kept','error_code':'synthetic_error','occurred_at_ms':NOW})
        self.store.annotate(kept['id'],'synthetic user description',1,'synthetic-annotation',keep=True)
        prune=self.store.prune;attempts=[]
        def counted():attempts.append(self.now);return prune()
        self.store.prune=counted;self.collector.configure(enabled=False)
        self.collector.collect();self.now+=60000;self.collector.collect()
        self.assertEqual(len(attempts),1);self.assertEqual(self.calls,[])
        self.now=NOW+15*86400000;self.collector.collect()
        self.assertEqual(len(attempts),2);self.assertEqual(self.calls,[])
        self.assertEqual([r['id'] for r in self.store.list()['items']],[kept['id']])
        self.assertEqual(self.collector.status()['last_prune_at_ms'],self.now)
        self.assertIsNone(self.collector.status()['last_prune_error'])

    def test_prune_failure_is_fixed_code_throttled_and_does_not_block_collection(self):
        prune=self.store.prune;attempts=[]
        def failing():attempts.append(self.now);raise OSError('private disk text')
        self.store.prune=failing;self.assertTrue(self.collector.collect()['ok'])
        self.assertEqual(self.collector.status()['last_prune_error'],'diagnostics_prune_failed')
        self.now+=60000;self.assertTrue(self.collector.collect()['ok']);self.assertEqual(len(attempts),1)
        self.store.prune=prune;self.now+=3600000;self.collector.collect()
        self.assertIsNone(self.collector.status()['last_prune_error'])
        self.assertEqual(self.collector.status()['last_prune_at_ms'],self.now)


if __name__=='__main__':unittest.main()
