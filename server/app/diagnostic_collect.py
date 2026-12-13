"""Bounded, resumable metadata-only collector for the authenticated NX1 endpoint."""

from server_config import DATA_ROOT
from contextlib import contextmanager
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid

SOURCES = {'device_network','bluetooth','captions','lifelog','voice','wechat','gateway','process','device','mcp'}
CODE = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,95}\Z')
WEEK = 7*86400000
DIAGNOSTIC_FIELDS = {'turn_id','module','versions','elapsed_ms','stages','user_utterance','assistant_display'}
GROUPS = {
  'caption_link': ('captions', {'caption_link_disconnected','caption_timeout','caption_error'}, {'caption_link_connected'}),
  'bluetooth': ('bluetooth', {'bluetooth_link_disconnected','bluetooth_disconnected','bluetooth_connection_failed'},
                {'bluetooth_connected','bluetooth_link_connected'}),
  'always_on_socket': ('lifelog', {'always_on_socket_disconnect'}, {'always_on_socket_connected'}),
  'network_path': ('device_network', {'link_default_lost','link_both_failed','link_recheck_failed',
      'link_recheck_declined','link_mcp_unreachable','link_system_blocked','link_dns_failed',
      'link_tls_failed','link_timeout'}, {'link_path_recovered'})}


class CollectionError(Exception):
    def __init__(self, code, status=503):
        super().__init__(code)
        self.code, self.status = code, status


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def integer(value, low=0, high=4102444800000):
    if type(value) is not int or not low<=value<=high:
        raise CollectionError('diagnostics_invalid_response',502)
    return value


def label(value, empty=False):
    if empty and value=='':return value
    if not isinstance(value,str) or not CODE.fullmatch(value) or '://' in value:
        raise CollectionError('diagnostics_invalid_response',502)
    return value


def validate(page):
    try:
        assert isinstance(page,dict) and page['time_basis']=='official_log_timestamp'
        integer(page['as_of_ms']);scan=page['scan']
        assert isinstance(scan,dict)
        start,end=integer(scan['window_from_ms']),integer(scan['window_to_ms'])
        assert start<=end
        for key in ('files_examined','bytes_read'):integer(scan[key],0,100000000)
        assert type(scan['budget_exhausted']) is bool and type(scan['complete_within_available_files']) is bool
        assert type(page['has_more']) is bool
        cursor=page.get('next_cursor')
        assert (isinstance(cursor,str) and 1<=len(cursor)<=32768) if page['has_more'] else cursor is None
        events=page['events'];assert isinstance(events,list) and len(events)<=200
        checked=[];seen=set()
        for event in events:
            required={'event_id','timestamp_ms','source','code','phase','count'}
            assert isinstance(event,dict) and required<=set(event) and not set(event)-required-{'diagnostic'}
            eid=event['event_id'];assert isinstance(eid,str) and 1<=len(eid)<=512 and eid not in seen
            seen.add(eid);assert event['source'] in SOURCES
            integer(event['timestamp_ms'],start,end)
            label(event['code']);label(event['phase'],empty=True);integer(event['count'],0,10000000)
            if 'diagnostic' in event:
                diagnostic=event['diagnostic']
                assert isinstance(diagnostic,dict) and not set(diagnostic)-DIAGNOSTIC_FIELDS
                # This optional object is supplied only by the phone's owned-module
                # log parser, never extracted from arbitrary official log text.
                assert event['source']=='voice' and diagnostic.get('module')=='nx1-lsp'
                versions=diagnostic.get('versions')
                assert isinstance(versions,dict) and isinstance(versions.get('module'),str)
                assert re.fullmatch(r'0\.\d+\.\d+',versions['module'])
                if 'module' in diagnostic:label(diagnostic['module'])
                if 'elapsed_ms' in diagnostic:integer(diagnostic['elapsed_ms'],0,86400000)
                for field in ('turn_id','user_utterance','assistant_display'):
                    if field in diagnostic:
                        assert isinstance(diagnostic[field],str) and len(diagnostic[field])<=(512 if field=='turn_id' else 65536)
            checked.append(dict(event))
        gaps=page['gaps'];assert isinstance(gaps,list) and len(gaps)<=200
        for gap in gaps:
            assert isinstance(gap,dict) and set(gap)=={'code','source','from_ms','to_ms'}
            label(gap['code']);assert gap['source'] in SOURCES
            assert integer(gap['from_ms'])<=integer(gap['to_ms'])
        return checked
    except (AssertionError,KeyError,TypeError):
        raise CollectionError('diagnostics_invalid_response',502) from None


class DiagnosticCollector:
    def __init__(self, root, reader=None, store=None, *, clock=None, budget_seconds=20, page_limit=100, max_pages=8):
        self.root=Path(root).absolute();self.clock=clock or (lambda:time.time_ns()//1000000)
        self.reader=reader;self.budget_seconds=budget_seconds;self.page_limit=page_limit;self.max_pages=max_pages
        if not 1<=page_limit<=200 or not 1<=max_pages<=100:raise ValueError('invalid_limits')
        if self.root.is_symlink() or self.root.resolve()!=self.root:raise CollectionError('diagnostics_storage_unsafe')
        self.root.mkdir(mode=0o700,parents=True,exist_ok=True);os.chmod(self.root,0o700)
        self.path=self.root/'collector.sqlite3'
        if self.path.is_symlink() or self.path.exists() and not self.path.is_file():raise CollectionError('diagnostics_storage_unsafe')
        try:fd=os.open(self.path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600);os.close(fd)
        except FileExistsError:pass
        os.chmod(self.path,0o600)
        with self.db() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY,value TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS lease(id INTEGER PRIMARY KEY CHECK(id=1),token TEXT,until_ms INTEGER NOT NULL);
              CREATE TABLE IF NOT EXISTS related_issues(event_key TEXT PRIMARY KEY,group_name TEXT NOT NULL,
                incident_id TEXT NOT NULL,occurred_at_ms INTEGER NOT NULL,occurrences INTEGER NOT NULL);
              CREATE INDEX IF NOT EXISTS related_group_time ON related_issues(group_name,occurred_at_ms);
              CREATE TABLE IF NOT EXISTS recovery_seen(event_key TEXT PRIMARY KEY,occurred_at_ms INTEGER NOT NULL);
              CREATE TABLE IF NOT EXISTS health_snapshots(at_ms INTEGER PRIMARY KEY,payload TEXT NOT NULL);
              INSERT OR IGNORE INTO lease VALUES(1,NULL,0);''')
            if self.get(db,'enabled') is None:self.set(db,'enabled',True)
        if store is None:
            from issue_store import IncidentStore
            store=IncidentStore(self.root/'incidents.sqlite3')
        self.store=store

    @contextmanager
    def db(self):
        for path in (self.path,Path(str(self.path)+'-journal'),Path(str(self.path)+'-wal'),Path(str(self.path)+'-shm')):
            if path.is_symlink():raise CollectionError('diagnostics_storage_unsafe')
        conn=None
        try:
            conn=sqlite3.connect(self.path,timeout=2);conn.row_factory=sqlite3.Row
            conn.execute('PRAGMA journal_mode=DELETE');conn.execute('PRAGMA synchronous=FULL')
            with conn:yield conn
        except sqlite3.Error:raise CollectionError('diagnostics_storage_unavailable') from None
        finally:
            if conn is not None:conn.close()

    @staticmethod
    def get(db,key,default=None):
        row=db.execute('SELECT value FROM state WHERE key=?',(key,)).fetchone()
        return json.loads(row[0]) if row else default

    @staticmethod
    def set(db,key,value):
        db.execute('INSERT INTO state VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                   (key,json.dumps(value,sort_keys=True,separators=(',',':'))))

    def configure(self, *, enabled):
        if type(enabled) is not bool:raise CollectionError('diagnostics_invalid_configuration',400)
        with self.db() as db:self.set(db,'enabled',enabled)
        return self.status()

    def status(self):
        with self.db() as db:
            return {'enabled':self.get(db,'enabled',True),'watermark_ms':self.get(db,'watermark_ms'),
              'resume_pending':bool(self.get(db,'cursor')),'last_attempt_at_ms':self.get(db,'last_attempt_at_ms'),
              'last_success_at_ms':self.get(db,'last_success_at_ms'),'last_complete_at_ms':self.get(db,'last_complete_at_ms'),
              'last_error':self.get(db,'last_error'),'outage_active':bool(self.get(db,'outage')),
              'last_prune_at_ms':self.get(db,'last_prune_at_ms'),'last_prune_error':self.get(db,'last_prune_error'),
              'last_scan':self.get(db,'last_scan'),'last_state':self.get(db,'last_state'),
              'last_recoveries':self.get(db,'last_recoveries',[]),'unmatched_recovery_count':self.get(db,'unmatched_recovery_count',0),
              'last_unclassified':self.get(db,'last_unclassified',[]),'unclassified_event_count':self.get(db,'unclassified_event_count',0),
              'collecting':db.execute('SELECT until_ms FROM lease WHERE id=1').fetchone()[0]>self.clock()}

    def sanitize_state(self, light):
        if not isinstance(light,dict):return None
        state={}
        for key in ('process_alive','official_process_alive','extension_process_alive','validated','vpn'):
            if type(light.get(key)) is bool:state[key]=light[key]
        if light.get('active_transport') in ('wifi','cellular','ethernet','none','unknown','other'):
            state['active_transport']=light['active_transport']
        for key,lo,hi in [('battery_pct',0,100),('temp_c',-50,150),('device_uptime_s',0,315360000)]:
            value=light.get(key)
            if type(value) in (int,float) and lo<=value<=hi:state[key]=value
        if not state:return None
        now=self.clock();observed=light.get('observed_at_ms')
        device_time=type(observed) is int and 0<=observed<=now+300000
        state.update(observed_at_ms=observed if device_time else now,collected_at_ms=now,
          time_basis='device_observed_wall' if device_time else 'server_collection_wall')
        return state

    def save_state(self, db, light):
        sample=self.sanitize_state(light)
        if sample is not None:
            at=sample['observed_at_ms']
            db.execute('INSERT OR IGNORE INTO health_snapshots VALUES(?,?)',(at,json.dumps(sample,sort_keys=True,separators=(',',':'))))
            # The same observation timestamp is immutable even across page retries.
            saved=json.loads(db.execute('SELECT payload FROM health_snapshots WHERE at_ms=?',(at,)).fetchone()[0])
            previous=self.get(db,'last_state',{})
            if at>=previous.get('observed_at_ms',0):self.set(db,'last_state',saved)
        db.execute('DELETE FROM health_snapshots WHERE at_ms<?',(self.clock()-14*86400000,))

    def context(self, at_ms, window_ms=300000, limit=3):
        if (type(at_ms) is not int or not 0<=at_ms<=4102444800000 or type(window_ms) is not int
            or not 0<=window_ms<=3600000 or type(limit) is not int or not 1<=limit<=20):
            raise CollectionError('diagnostics_invalid_context',400)
        low=max(0,at_ms-window_ms,self.clock()-14*86400000)
        with self.db() as db:
            rows=db.execute('''SELECT at_ms,payload FROM health_snapshots WHERE at_ms BETWEEN ? AND ?
              ORDER BY ABS(at_ms-?),at_ms DESC LIMIT ?''',(low,at_ms+window_ms,at_ms,limit)).fetchall()
        samples=[dict(json.loads(row['payload']),offset_ms=row['at_ms']-at_ms) for row in rows]
        return {'at_ms':at_ms,'window_ms':window_ms,'count':len(samples),'samples':samples,
                'meaning':'nearby_observations_not_state_at_incident_time'}

    @staticmethod
    def event_group(item):
        for group,(source,failures,recoveries) in GROUPS.items():
            if item['source']==source:
                if item['code'] in failures:return group,'failure'
                if item['code'] in recoveries:return group,'recovery'
        if item['code'].endswith(('_connected','_recovered','_success','_connecting')):return None,'unclassified'
        return None,'failure'

    def record_events(self, db, items):
        # Record failures first so a recovery can refer to a fault elsewhere in
        # this page even when separate log files are not globally time sorted.
        for item in items:
            group,kind=self.event_group(item)
            if kind!='failure':continue
            diagnostic=item.get('diagnostic',{})
            receipt=self.store.record({**diagnostic,'source':item['source'],'event_id':'phone-diagnostics:'+item['event_id'],
              'error_code':item['code'],'phase':item['phase'],
              'module':'nx1-network' if group=='network_path' else diagnostic.get('module','official_log'),
              'occurred_at_ms':item['timestamp_ms'],
              'metadata':{'occurrences':item['count'],'time_basis':'device_wall'}})
            if group:
                db.execute('INSERT OR IGNORE INTO related_issues VALUES(?,?,?,?,?)',
                  (digest([item['source'],item['event_id']]),group,receipt['id'],item['timestamp_ms'],item['count']))
        for item in sorted(items,key=lambda x:(x['timestamp_ms'],x['event_id'])):
            group,kind=self.event_group(item)
            if kind=='failure':continue
            event_key=digest([item['source'],item['event_id']])
            if db.execute('SELECT 1 FROM recovery_seen WHERE event_key=?',(event_key,)).fetchone():continue
            metadata={'event_id':event_key,'source':item['source'],'code':item['code'],'timestamp_ms':item['timestamp_ms']}
            key='last_unclassified' if kind=='unclassified' else 'last_recoveries'
            if kind=='recovery':
                prior=db.execute('''SELECT * FROM related_issues WHERE group_name=? AND occurred_at_ms BETWEEN ? AND ?
                  ORDER BY occurred_at_ms DESC,event_key DESC LIMIT 1''',
                  (group,item['timestamp_ms']-1800000,item['timestamp_ms'])).fetchone()
                metadata.update(group=group,matched_incident_id=prior['incident_id'] if prior else None)
                if prior:
                    self.store.observe(prior['incident_id'],{'observed_at_ms':item['timestamp_ms'],'outcome':'recovered',
                      'occurrences':prior['occurrences']},'phone-diagnostic-recovery:'+event_key)
                else:self.set(db,'unmatched_recovery_count',self.get(db,'unmatched_recovery_count',0)+1)
            else:self.set(db,'unclassified_event_count',self.get(db,'unclassified_event_count',0)+1)
            self.set(db,key,(self.get(db,key,[])+[metadata])[-20:])
            db.execute('INSERT INTO recovery_seen VALUES(?,?)',(event_key,item['timestamp_ms']))
        # Phone lookback is at most seven days. Keep an extra day for the boundary.
        cutoff=self.clock()-8*86400000
        db.execute('DELETE FROM related_issues WHERE occurred_at_ms<?',(cutoff,))
        db.execute('DELETE FROM recovery_seen WHERE occurred_at_ms<?',(cutoff,))

    def record_gap(self, code, source, start, end):
        event={'source':source,'event_id':'diagnostic-gap:'+digest([code,source,start,end]),
          'error_code':code,'phase':'coverage','module':'diagnostic_collector','occurred_at_ms':end,
          'metadata':{'gap_reason':code,'gap_from_ms':start,'gap_to_ms':end,'time_basis':'device_wall'}}
        return self.store.record(event)

    def outage(self, code):
        now=self.clock()
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE');episode=self.get(db,'outage')
            if episode is None:
                episode={'event_id':'diagnostics-outage:'+uuid.uuid4().hex,'started':now,'code':code,'occurrences':0}
                self.set(db,'outage',episode)
        event={'source':'device_network' if code=='device_offline_or_timeout' else 'gateway',
          'event_id':episode['event_id'],'error_code':episode['code'],'phase':'diagnostics_read',
          'module':'diagnostic_collector','occurred_at_ms':episode['started'],'metadata':{'time_basis':'server_wall'}}
        # The first code/source stay immutable for the entire outage episode.
        event['source']='device_network' if episode['code']=='device_offline_or_timeout' else 'gateway'
        receipt=self.store.record(event);count=episode['occurrences']+1
        self.store.observe(receipt['id'],{'observed_at_ms':now,'outcome':'persistent' if episode['occurrences'] else 'detected',
                           'occurrences':count},'diagnostic-observation:'+digest([episode['event_id'],now,count]))
        with self.db() as db:
            episode.pop('recovery_at',None)
            episode.update(incident_id=receipt['id'],occurrences=count);self.set(db,'outage',episode)

    def recovered(self):
        with self.db() as db:
            episode=self.get(db,'outage')
            if episode and 'incident_id' in episode and 'recovery_at' not in episode:
                episode['recovery_at']=self.clock();self.set(db,'outage',episode)
        if not episode or 'incident_id' not in episode:return
        now=episode['recovery_at']
        self.store.observe(episode['incident_id'],{'observed_at_ms':now,'outcome':'recovered','occurrences':episode['occurrences']},
                           'diagnostic-recovery:'+digest([episode['event_id'],now,episode['occurrences']]))
        with self.db() as db:self.set(db,'outage',None)

    def maybe_prune(self):
        now=self.clock()
        try:
            with self.db() as db:
                db.execute('BEGIN IMMEDIATE')
                last=self.get(db,'last_prune_attempt_at_ms')
                if last is not None and now-last<3600000:return
                self.set(db,'last_prune_attempt_at_ms',now)
            self.store.prune()
            with self.db() as db:
                self.set(db,'last_prune_at_ms',now);self.set(db,'last_prune_error',None)
        except Exception:
            # Maintenance cannot stop an otherwise available diagnostic read.
            try:
                with self.db() as db:self.set(db,'last_prune_error','diagnostics_prune_failed')
            except Exception:pass

    def collect(self):
        self.maybe_prune()
        now=self.clock();token=uuid.uuid4().hex
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            if not self.get(db,'enabled',True):return {'ok':True,'state':'disabled','pages':0,'events':0}
            lease=db.execute('SELECT * FROM lease WHERE id=1').fetchone()
            if lease['token'] and lease['until_ms']>now:return {'ok':False,'state':'busy','error':'diagnostics_collection_busy'}
            db.execute('UPDATE lease SET token=?,until_ms=? WHERE id=1',(token,now+90000))
            self.set(db,'last_attempt_at_ms',now)
            cursor=self.get(db,'cursor');window=self.get(db,'window')
            watermark=self.get(db,'watermark_ms',now-15*60000)
        started=time.monotonic();pages=events=0;phase='read'
        try:
            reader=self.reader
            if reader is None:
                from gateway import read_records
                reader=read_records
            after=max(0,watermark-60000)
            minimum=max(0,now-WEEK+60000)
            if not cursor and after<minimum:
                phase='record';self.record_gap('diagnostics_retention_window_missing','gateway',after,minimum)
                after=minimum
            for _ in range(self.max_pages):
                with self.db() as db:
                    if not self.get(db,'enabled',True):return {'ok':True,'state':'disabled','pages':pages,'events':events}
                remaining=self.budget_seconds-(time.monotonic()-started)
                if remaining<=0:break
                query={'limit':self.page_limit}
                if cursor:query['cursor']=cursor
                else:query['after_ms']=after
                phase='read';page=reader('/v1/diagnostics',query,timeout=min(10,remaining));items=validate(page)
                scan=page['scan'];current=[scan['window_from_ms'],scan['window_to_ms']]
                if window is not None and current!=window:raise CollectionError('diagnostics_cursor_window_changed',409)
                if page['has_more'] and page['next_cursor']==cursor and not scan['budget_exhausted']:
                    raise CollectionError('diagnostics_cursor_no_progress',502)
                phase='record'
                next_cursor=page.get('next_cursor')
                # A budget-limited scan must have a resume cursor; never advance it as complete.
                if scan['budget_exhausted'] and not next_cursor:
                    raise CollectionError('diagnostics_missing_resume_cursor',502)
                with self.db() as db:
                    db.execute('BEGIN IMMEDIATE')
                    if db.execute('SELECT token FROM lease WHERE id=1').fetchone()[0]!=token:
                        raise CollectionError('diagnostics_collection_superseded',409)
                    self.record_events(db,items)
                    for gap in page['gaps']:self.record_gap(gap['code'],gap['source'],gap['from_ms'],gap['to_ms'])
                    self.set(db,'cursor',next_cursor);self.set(db,'window',current if next_cursor else None)
                    self.set(db,'last_success_at_ms',self.clock());self.set(db,'last_error',None)
                    self.set(db,'last_scan',{key:scan[key] for key in ('window_from_ms','window_to_ms','files_examined',
                      'bytes_read','budget_exhausted','complete_within_available_files')})
                    self.save_state(db,page.get('state'))
                    if not next_cursor:
                        self.set(db,'watermark_ms',max(watermark,scan['window_to_ms']))
                        self.set(db,'last_complete_at_ms',self.clock())
                pages+=1;events+=len(items);self.recovered()
                same=next_cursor==cursor;cursor=next_cursor;window=current if cursor else None
                if not cursor:return {'ok':True,'state':'complete','pages':pages,'events':events,'watermark_ms':scan['window_to_ms']}
                if same:break
            return {'ok':True,'state':'pending','pages':pages,'events':events}
        except Exception as exc:
            raw=getattr(exc,'code',str(exc));status=getattr(exc,'status',503)
            if isinstance(raw,str) and re.fullmatch(r'diagnostics_[a-z_]{1,64}',raw):code=raw
            elif phase!='read':code='diagnostics_store_unavailable'
            elif status in (401,403) or raw=='device_key_rejected':code='diagnostics_authorization_rejected'
            elif status==404:code='diagnostics_endpoint_unavailable'
            elif isinstance(exc,(TimeoutError,ConnectionError,OSError)) or raw=='device_offline_or_timeout':code='device_offline_or_timeout'
            else:code='diagnostics_read_failed'
            if code in ('diagnostics_cursor_expired','diagnostics_invalid_cursor','diagnostics_cursor_window_changed'):
                try:
                    self.record_gap(code,'gateway',window[0] if window else max(0,watermark-60000),self.clock())
                    with self.db() as db:self.set(db,'cursor',None);self.set(db,'window',None)
                except Exception:code='diagnostics_store_unavailable'
            else:
                try:self.outage(code)
                except Exception:pass
            with self.db() as db:self.set(db,'last_error',code)
            return {'ok':False,'state':'error','error':code,'pages':pages,'events':events}
        finally:
            with self.db() as db:db.execute('UPDATE lease SET token=NULL,until_ms=0 WHERE id=1 AND token=?',(token,))


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=['collect','status','enable','disable'],nargs='?',default='collect')
    parser.add_argument('--root',default=os.environ.get('NX1_DIAGNOSTIC_ROOT',str(DATA_ROOT / 'diagnostics')))
    args=parser.parse_args()
    try:
        service=DiagnosticCollector(args.root)
        result=service.collect() if args.action=='collect' else service.status() if args.action=='status' else service.configure(enabled=args.action=='enable')
        print(json.dumps(result,sort_keys=True));return 0 if result.get('ok',True) else 1
    except Exception as exc:
        code=exc.code if isinstance(exc,CollectionError) else 'diagnostics_collection_failed'
        print(json.dumps({'ok':False,'error':code}));return 1


if __name__=='__main__':raise SystemExit(main())
