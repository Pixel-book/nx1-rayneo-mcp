"""Recover account-bound phone caption history without starting or replacing a live capture."""

from server_config import DATA_ROOT
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import time
import uuid
from capture_service import CaptureService, CaptureError

HEX64=re.compile('[a-f0-9]{64}\\Z');HEX32=re.compile('[a-f0-9]{32}\\Z')
SOURCE='device_caption_journal'

def integer(value,maximum=4102444800000):
    if type(value)is not int or not 0<=value<=maximum:raise CaptureError('caption_preserved_invalid_source',502)
    return value

def digest(value):return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()

def metadata(row):
    if not isinstance(row,dict) or not isinstance(row.get('session_id'),str) or not HEX32.fullmatch(row['session_id']):
        raise CaptureError('caption_preserved_invalid_source',502)
    out={'session_id':row['session_id']}
    for key in ('session_started_ms','cache_updated_ms','observed_as_of_ms','segment_count'):out[key]=integer(row[key])
    revision=row['revision']
    out['revision']=None if revision is None else integer(revision)
    if out['session_started_ms']>out['observed_as_of_ms'] or out['segment_count']>10000:
        raise CaptureError('caption_preserved_invalid_source',502)
    return out

def history(service,limit=20):
    with service._db() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='preserved_sync'").fetchone():
            return {'items':[],'total':0,'has_more':False,'configured':False}
        state=db.execute('SELECT * FROM preserved_sync WHERE id=1').fetchone()
        if state['identity_blocked']:
            return {'items':[],'total':0,'has_more':False,'configured':True,'error':'caption_preserved_account_changed'}
        count=db.execute('SELECT count(*) FROM preserved_sessions p JOIN captures c USING(capture_id) WHERE c.purged_ms IS NULL').fetchone()[0]
        rows=db.execute('''SELECT p.*,c.state,c.partial,c.purged_ms FROM preserved_sessions p JOIN captures c USING(capture_id)
          WHERE c.purged_ms IS NULL ORDER BY p.session_started_ms DESC,p.session_id LIMIT ?''',(limit,)).fetchall()
        return {'items':[{'capture_id':r['capture_id'],'session_id':r['session_id'],'session_started_ms':r['session_started_ms'],
                  'observed_as_of_ms':r['observed_as_of_ms'],'imported_at_ms':r['imported_at_ms'],'segment_count':r['segment_count'],
                  'historical':True,'active':False,'original_activity':'ended_or_unknown','partial':True} for r in rows],
                'total':count,'has_more':count>len(rows),'configured':True,'last_success_ms':state['last_success_ms'],
                'error':state['last_error'],'source_identity_checked_at_ms':state['last_success_ms']}

class PreservedCaptureSync:
    def __init__(self,root,reader=None,clock=None,budget_seconds=25):
        self.service=CaptureService(root,clock=clock);self.clock=self.service._now;self.reader=reader
        self.budget_seconds=budget_seconds
        with self.service._db() as db:
            db.executescript('''CREATE TABLE IF NOT EXISTS preserved_sync(
              id INTEGER PRIMARY KEY CHECK(id=1),source_identity TEXT,identity_blocked INTEGER NOT NULL DEFAULT 0,
              next_check_ms INTEGER NOT NULL DEFAULT 0,lease_token TEXT,lease_until_ms INTEGER NOT NULL DEFAULT 0,
              last_success_ms INTEGER,last_error TEXT);
              INSERT OR IGNORE INTO preserved_sync(id) VALUES(1);
              CREATE TABLE IF NOT EXISTS preserved_sessions(
              source_identity TEXT NOT NULL,session_id TEXT NOT NULL,capture_id TEXT UNIQUE NOT NULL,
              metadata_hash TEXT NOT NULL,session_started_ms INTEGER NOT NULL,observed_as_of_ms INTEGER NOT NULL,
              imported_at_ms INTEGER NOT NULL,segment_count INTEGER NOT NULL,
              PRIMARY KEY(source_identity,session_id));''')

    def _guard(self,db):
        row=db.execute('SELECT * FROM preserved_sync WHERE id=1').fetchone()
        if row['lease_token']!=self.token or row['lease_until_ms']<=self.clock():
            raise CaptureError('caption_preserved_superseded',409)
        return row

    def _identity(self,identity):
        if not isinstance(identity,str) or not HEX64.fullmatch(identity):raise CaptureError('caption_preserved_invalid_source',502)
        with self.service._db() as db:
            db.execute('BEGIN IMMEDIATE');old=self._guard(db)['source_identity']
            changed=old is not None and old!=identity
            if changed:db.execute('UPDATE preserved_sync SET identity_blocked=1 WHERE id=1')
            elif old is None:db.execute('UPDATE preserved_sync SET source_identity=? WHERE id=1',(identity,))
            db.commit()
        if changed:raise CaptureError('caption_preserved_account_changed',409)

    def _read(self,query,started):
        remaining=self.budget_seconds-(time.monotonic()-started)
        if remaining<=0:raise CaptureError('caption_preserved_timeout',504)
        if self.reader is None:
            from gateway import read_records
            reader=read_records
        else:reader=self.reader
        page=reader('/v1/caption-preserved',query,timeout=min(8,remaining))
        if not isinstance(page,dict) or page.get('source')!=SOURCE:raise CaptureError('caption_preserved_invalid_source',502)
        self._identity(page.get('source_identity'))
        if not isinstance(page.get('snapshot_id'),str) or not HEX64.fullmatch(page['snapshot_id']):raise CaptureError('caption_preserved_invalid_source',502)
        if type(page.get('has_more'))is not bool or page.get('view')!=query['view']:raise CaptureError('caption_preserved_invalid_source',502)
        integer(page.get('total'),10000);integer(page.get('count'),10000);integer(page.get('offset'),10000)
        if page['offset']!=query['offset']:raise CaptureError('caption_preserved_invalid_source',502)
        if page.get('coverage',{}).get('complete')is not False:raise CaptureError('caption_preserved_invalid_source',502)
        if query.get('snapshot_id') and page['snapshot_id']!=query['snapshot_id']:raise CaptureError('caption_preserved_snapshot_changed',409)
        return page

    @staticmethod
    def _next(page,rows,offset):
        if page['count']!=len(rows):raise CaptureError('caption_preserved_invalid_source',502)
        if page['has_more']:
            if not rows or page.get('next_offset')!=offset+len(rows):raise CaptureError('caption_preserved_invalid_source',502)
            return page['next_offset']
        if page.get('next_offset')is not None:raise CaptureError('caption_preserved_invalid_source',502)
        return None

    def _catalogue(self,started):
        first=None;rows=[];offset=0
        for _ in range(6):
            query={'view':'sessions','offset':offset,'limit':100}
            if first:query['snapshot_id']=first['snapshot_id']
            page=self._read(query,started)
            if first is None:first=page
            if page['source_identity']!=first['source_identity'] or page['total']!=first['total']:
                raise CaptureError('caption_preserved_snapshot_changed',409)
            items=page.get('sessions')
            if not isinstance(items,list) or len(items)>100:raise CaptureError('caption_preserved_invalid_source',502)
            rows.extend(metadata(row) for row in items)
            offset=self._next(page,items,offset)
            if offset is None:
                if len(rows)!=first['total'] or len({r['session_id'] for r in rows})!=len(rows):raise CaptureError('caption_preserved_invalid_source',502)
                return first['source_identity'],rows
        raise CaptureError('caption_preserved_catalogue_limit',503)

    def _snapshot(self,identity,entry,started):
        first=None;rows=[];offset=0;gaps=set()
        for _ in range(100):
            query={'view':'session','session_id':entry['session_id'],'offset':offset,'limit':10000}
            if first:query['snapshot_id']=first['snapshot_id']
            page=self._read(query,started)
            if page['source_identity']!=identity or page.get('session_id')!=entry['session_id'] or page.get('historical')is not True or page.get('original_activity')!='ended_or_unknown' or page.get('state')!='active':
                raise CaptureError('caption_preserved_invalid_source',502)
            found=metadata(page)
            if found['session_started_ms']!=entry['session_started_ms']:raise CaptureError('caption_preserved_snapshot_changed',409)
            if first is None:first=page
            elif metadata(first)!=found or page['total']!=first['total']:raise CaptureError('caption_preserved_snapshot_changed',409)
            items=page.get('segments')
            if not isinstance(items,list) or len(rows)+len(items)>10000:raise CaptureError('caption_preserved_invalid_source',502)
            rows.extend(items)
            reasons=page['coverage'].get('gaps',[])
            if not isinstance(reasons,list) or len(reasons)>100 or any(not isinstance(r,str) or not re.fullmatch('[a-z][a-z0-9_]{0,63}',r) for r in reasons):
                raise CaptureError('caption_preserved_invalid_source',502)
            gaps.update(reasons)
            offset=self._next(page,items,offset)
            if offset is None:
                if len(rows)!=first['total']:raise CaptureError('caption_preserved_invalid_source',502)
                result=dict(first,segments=rows,as_of_ms=first['observed_as_of_ms'],partial=True)
                return result,found,sorted(gaps)
        raise CaptureError('caption_preserved_page_limit',503)

    def _import(self,identity,snapshot,entry,gaps):
        capture_id=digest(['device-caption-preserved-v1',identity,entry['session_id']])[:32]
        now=self.clock();fingerprint=digest(entry)
        with self.service._db() as db:
            db.execute('BEGIN IMMEDIATE')
            control=self._guard(db)
            if control['identity_blocked'] or control['source_identity']!=identity:raise CaptureError('caption_preserved_account_changed',409)
            previous=db.execute('SELECT * FROM captures WHERE capture_id=?',(capture_id,)).fetchone()
            if previous and previous['purged_ms']is not None:
                db.commit();return {'capture_id':capture_id,'expired':True,'changed':0}
            with self.service._journal(capture_id) as journal:
                applied=journal.apply(capture_id,snapshot)
                if not applied['accepted']:raise CaptureError('caption_preserved_'+applied['reason'],409)
                for gap in gaps:journal.note_gap(capture_id,gap,as_of_ms=snapshot['as_of_ms'])
                stats=journal.stats()
            self._guard(db)
            if previous is None:
                db.execute('''INSERT INTO captures(capture_id,request_id,duration_minutes,poll_seconds,created_ms,deadline_ms,
                  state,activity,ended_ms,last_success_ms,journal_events,journal_bytes,partial,backfill_seconds)
                  VALUES(?,?,180,60,?,?,'preserved','device_preserved_history',?,?,?,?,1,10800)''',
                  (capture_id,'preserved-'+capture_id,entry['session_started_ms'],entry['observed_as_of_ms'],
                   entry['observed_as_of_ms'],now,stats['events'],stats['database_bytes']))
            else:
                if previous['activity']!='device_preserved_history':raise CaptureError('caption_preserved_identity_conflict',409)
                db.execute('''UPDATE captures SET deadline_ms=?,ended_ms=?,last_success_ms=?,journal_events=?,journal_bytes=?,partial=1 WHERE capture_id=?''',
                           (entry['observed_as_of_ms'],entry['observed_as_of_ms'],now,stats['events'],stats['database_bytes'],capture_id))
            db.execute('''INSERT INTO preserved_sessions VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(source_identity,session_id)
              DO UPDATE SET metadata_hash=excluded.metadata_hash,observed_as_of_ms=excluded.observed_as_of_ms,
              imported_at_ms=excluded.imported_at_ms,segment_count=excluded.segment_count''',
              (identity,entry['session_id'],capture_id,fingerprint,entry['session_started_ms'],entry['observed_as_of_ms'],now,entry['segment_count']))
            db.commit()
        return {'capture_id':capture_id,'changed':applied['changed'],'historical':True,'active':False}

    def collect(self,force=False):
        now=self.clock();token=uuid.uuid4().hex
        with self.service._db() as db:
            db.execute('BEGIN IMMEDIATE');state=db.execute('SELECT * FROM preserved_sync WHERE id=1').fetchone()
            if state['lease_until_ms']>now or not force and state['next_check_ms']>now:
                db.commit();return {'ok':True,'state':'not_due','imported':0}
            db.execute('UPDATE preserved_sync SET lease_token=?,lease_until_ms=?,next_check_ms=? WHERE id=1',(token,now+90000,now+60000));db.commit()
        self.token=token
        results=[];started=time.monotonic();expired=0
        try:
            identity,entries=self._catalogue(started)
            with self.service._db() as db:
                db.execute('BEGIN IMMEDIATE');self._guard(db)
                db.execute('UPDATE preserved_sync SET identity_blocked=0 WHERE id=1');db.commit()
            for entry in sorted(entries,key=lambda row:row['session_started_ms'],reverse=True):
                with self.service._db() as db:
                    prior=db.execute('''SELECT p.metadata_hash,c.purged_ms FROM preserved_sessions p
                      JOIN captures c USING(capture_id) WHERE source_identity=? AND session_id=?''',(identity,entry['session_id'])).fetchone()
                if prior and prior['purged_ms']is not None:expired+=1;continue
                if prior and prior['metadata_hash']==digest(entry):continue
                if len(results)>=3:break
                snapshot,found,gaps=self._snapshot(identity,entry,started)
                results.append(self._import(identity,snapshot,found,gaps))
            with self.service._db() as db:
                db.execute('BEGIN IMMEDIATE');self._guard(db)
                db.execute('UPDATE preserved_sync SET last_success_ms=?,last_error=NULL,identity_blocked=0 WHERE id=1',(self.clock(),));db.commit()
            return {'ok':True,'state':'complete' if len(results)<3 else 'bounded_batch','sessions_seen':len(entries),'imported':len(results),
                    'changed':sum(row['changed'] for row in results),'retention_expired_skipped':expired,'historical':True,'live_capture_changed':False}
        except Exception as exc:
            raw=getattr(exc,'code',str(exc))
            code=('caption_preserved_identity_unverified' if raw in ('lifelog_profile_ambiguous','lifelog_account_changed',
                   'lifelog_account_mismatch','lifelog_source_identity_changed') else
                  raw if isinstance(raw,str) and re.fullmatch('caption_[a-z_]{1,80}',raw) else 'caption_preserved_source_unavailable')
            with self.service._db() as db:
                db.execute('BEGIN IMMEDIATE')
                current=db.execute('SELECT lease_token,lease_until_ms FROM preserved_sync WHERE id=1').fetchone()
                if current['lease_token']==token and current['lease_until_ms']>self.clock():
                    db.execute('UPDATE preserved_sync SET last_error=? WHERE id=1',(code,))
                    if 'account' in code or 'identity' in code:db.execute('UPDATE preserved_sync SET identity_blocked=1 WHERE id=1')
                db.commit()
            return {'ok':False,'error':code,'imported':len(results),'live_capture_changed':False}
        finally:
            with self.service._db() as db:db.execute('UPDATE preserved_sync SET lease_token=NULL,lease_until_ms=0 WHERE id=1 AND lease_token=?',(token,))

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',default=os.environ.get('NX1_CLASS_CAPTURE_ROOT',str(DATA_ROOT / 'captures')))
    args=parser.parse_args();result=PreservedCaptureSync(args.root).collect()
    print(json.dumps(result));return 0 if result['ok'] else 1

if __name__=='__main__':raise SystemExit(main())
