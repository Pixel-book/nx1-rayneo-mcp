# SPDX-License-Identifier: Apache-2.0
"""Offline retention of the existing caption reader's observations; no live semantics changed."""
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import select
import sqlite3
import struct
import threading
import time
from offline_caption_store import LiveJournal
from offline_lifelog import worker

SOURCE='phone-caption-v1'


class CaptionError(RuntimeError):
    def __init__(self,code,status=503):super().__init__(code);self.status=status


def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()


class CaptionJournal:
    def __init__(self,reader,root,identity,clock=None,filename_pattern=r".+"):
        self.root=Path(root).absolute();self.reader=reader;self.identity=identity
        self.filename_pattern=filename_pattern
        self.clock=clock or (lambda:time.time_ns()//1000000)
        if self.root.resolve()!=self.root:raise CaptionError('caption_storage_unsafe')
        self.root.mkdir(mode=0o700,parents=True,exist_ok=True);os.chmod(self.root,0o700)
        path=self.root/'captions.sqlite3'
        for suffix in ('','-wal','-shm','-journal'):
            p=Path(str(path)+suffix)
            if p.is_symlink() or p.exists() and not p.is_file():raise CaptionError('caption_storage_unsafe')
        try:fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600);os.close(fd)
        except FileExistsError:pass
        os.chmod(path,0o600)
        self.journal=LiveJournal(path,max_bytes=64*1024*1024,max_events=200000,max_sessions=128,clock=self.clock)
        self.lock=threading.RLock();self.fingerprint=None;self.last_error=None

    def _current(self):
        try:
            path,identity=self.identity()
            if not isinstance(identity,str) or not re.fullmatch('[a-f0-9]{64}',identity):
                raise ValueError('identity')
        except Exception:
            raise CaptionError('caption_identity_unverified') from None
        with self.lock,self.journal.db:
            old=self.journal.db.execute("SELECT value FROM meta WHERE key='device_identity'").fetchone()
            if old is not None and old[0]!=identity:raise CaptionError('caption_account_changed',409)
        return path,identity

    def paused(self):
        p=self.root/'paused'
        if p.is_symlink():raise CaptionError('caption_storage_unsafe')
        return p.exists()

    def observe(self):
        with self.lock:
            path,identity=self._current()
            if self.paused():return {'paused':True}
            folder=path.parent
            if folder.resolve()!=folder:raise CaptionError('caption_storage_unsafe')
            entries=[]
            if folder.exists():
                for p in folder.iterdir():
                    if re.fullmatch(self.filename_pattern,p.name):
                        st=p.lstat();entries.append((p.name,st.st_ino,st.st_size,st.st_mtime_ns))
                        if len(entries)>2000:raise CaptionError('caption_inventory_limit')
            fingerprint=(identity,tuple(sorted(entries)))
            if fingerprint==self.fingerprint:return {'unchanged':True}
            snap=self.reader()
            if self._current()[1]!=identity:raise CaptionError('caption_account_changed',409)
            with self.journal.db:
                self.journal.db.execute("INSERT OR IGNORE INTO meta VALUES('device_identity',?)",(identity,))
            result=self.journal.apply(SOURCE,snap)
            if not result['accepted']:raise CaptionError('caption_snapshot_rejected')
            self.fingerprint=fingerprint;self.last_error=None
            return result

    def failure(self,exc):
        with self.lock:
            self.fingerprint=None;self.last_error='caption_local_collection_failed'
            self.journal.note_gap(SOURCE,'local_collection_failed',as_of_ms=self.clock())

    def status(self):
        with self.lock:
            return {'implementation':1,'worker_alive':bool(_thread and _thread.is_alive()),
                'paused':self.paused(),'sessions':self.journal.db.execute('SELECT COUNT(*) FROM sessions').fetchone()[0],
                'segments':self.journal.db.execute('SELECT COUNT(*) FROM segments').fetchone()[0],
                'last_error':self.last_error,'history_pruned':bool(int(self.journal._meta('pruned'))),
                'microphone_control':False,'network_required_for_preservation':False}

    def read(self,*,view='sessions',session_id=None,offset=0,limit=100,snapshot_id=None,from_ms=None,to_ms=None):
        if (view not in ('sessions','session') or type(offset)is not int or not 0<=offset<=20000 or type(limit)is not int
                or not 1<=limit<=(100 if view=='sessions' else 10000)
                or snapshot_id is not None and not re.fullmatch('[a-f0-9]{64}',snapshot_id)):
            raise CaptionError('caption_archive_invalid_query',400)
        if offset and snapshot_id is None:raise CaptionError('caption_archive_snapshot_required',400)
        if view=='sessions' and any(x is not None for x in (session_id,from_ms,to_ms)):raise CaptionError('caption_archive_invalid_query',400)
        if view=='session' and (not isinstance(session_id,str) or not re.fullmatch('[a-f0-9]{32}',session_id)):
            raise CaptionError('caption_archive_invalid_session',400)
        with self.lock:
            _,identity=self._current()
            # Reading the archive does not trigger an expensive source scan or fake live activity.
            rows=[dict(r) for r in self.journal.db.execute('SELECT id session_id,started session_started_ms,cache_updated cache_updated_ms,revision,as_of observed_as_of_ms FROM sessions ORDER BY started,id')]
            for r in rows:r['segment_count']=self.journal.db.execute('SELECT COUNT(*) FROM segments WHERE session=?',(r['session_id'],)).fetchone()[0]
            coverage={'complete':False,'scope':'locally_observed_caption_cache_only','gaps':self.journal._gaps(SOURCE),
                      'history_pruned':bool(int(self.journal._meta('pruned'))),'paused':self.paused(),
                      'missing':['before_local_collection','possible_between_observation_cleanup']}
            result={'source':'device_caption_journal','source_identity':identity,'as_of_ms':self.clock(),
                    'view':view,'coverage':coverage,'offset':offset}
            if view=='sessions':
                current=digest([identity,rows]);selected=rows[offset:offset+limit]
                result.update(state='available' if rows else 'empty',sessions=selected)
            else:
                found=next((x for x in rows if x['session_id']==session_id),None)
                if found is None:raise CaptionError('caption_archive_session_not_found',404)
                upper=found['observed_as_of_ms']+1 if to_ms is None else to_ms
                lower=max(found['session_started_ms'],upper-10800000) if from_ms is None else from_ms
                if any(type(x)is not int or not 0<=x<=4102444800000 for x in (lower,upper)) or not 0<upper-lower<=10800001:
                    raise CaptionError('caption_archive_invalid_window',400)
                rows=[{'start_ms':r['start_ms'],'end_ms':r['end_ms'],'text':r['text'],
                       'is_final':bool(r['is_final']),'text_truncated':bool(r['truncated'])} for r in self.journal.db.execute(
                        'SELECT * FROM segments WHERE session=? AND start_ms<? AND coalesce(end_ms,start_ms)>=? ORDER BY start_ms,occurrence',(session_id,upper,lower))]
                current=digest([identity,found,lower,upper,rows]);selected=[];size=0
                for r in rows[offset:offset+limit]:
                    width=len(json.dumps(r,ensure_ascii=False).encode())
                    if size+width>1300000:break
                    selected.append(r);size+=width
                result.update(found,state='active',historical=True,original_activity='ended_or_unknown',
                    seconds=10800,window_from_ms=lower,window_to_ms=upper,segments=selected,partial=True,
                    earlier_segments_omitted=0,session_prefix_unavailable=lower>found['session_started_ms'])
            if snapshot_id is not None and snapshot_id!=current:raise CaptionError('caption_archive_snapshot_changed',409)
            more=offset+len(selected)<len(rows)
            result.update(snapshot_id=current,total=len(rows),count=len(selected),has_more=more,
                          next_offset=offset+len(selected) if more else None)
            return result


class CaptionWatch:
    EVENT=struct.Struct('iIII')
    def __init__(self,path,filename_pattern=r".+"):
        self.filename_pattern=filename_pattern.encode()
        libc=ctypes.CDLL(None,use_errno=True)
        self.fd=libc.inotify_init1(os.O_NONBLOCK|os.O_CLOEXEC)
        if self.fd<0:raise OSError('watch_unavailable')
        if libc.inotify_add_watch(self.fd,os.fsencode(path.parent),0x2|0x8|0x80|0x100|0x200|0x400|0x800)<0:
            os.close(self.fd);raise OSError('watch_unavailable')
    def close(self):os.close(self.fd)
    def wait(self,seconds):
        end=time.monotonic()+seconds
        while time.monotonic()<end:
            if not select.select([self.fd],[],[],max(0,end-time.monotonic()))[0]:return False
            data=os.read(self.fd,65536);at=0
            while at+self.EVENT.size<=len(data):
                _,mask,_,size=self.EVENT.unpack_from(data,at);at+=self.EVENT.size
                name=data[at:at+size].rstrip(b'\0');at+=size
                if mask&(0x4000|0x8000|0x400|0x800):raise OSError('watch_reset')
                if re.fullmatch(self.filename_pattern,name):return True
        return False


_journal=None
_thread=None
_lock=threading.Lock()


def start_caption_preserver(reader,root,identity,filename_pattern=r".+"):
    global _thread
    def run():
        global _journal
        while True:
            try:
                if _journal is None:_journal=CaptionJournal(reader,root,identity,filename_pattern=filename_pattern)
                worker(_journal,threading.Event(),lambda path: CaptionWatch(path,filename_pattern))
            except Exception:time.sleep(60)
    with _lock:
        if _thread and _thread.is_alive():return
        _thread=threading.Thread(target=run,name='caption-offline',daemon=True);_thread.start()


def read_preserved_captions(**options):
    if _journal is None:raise CaptionError('caption_archive_not_ready')
    return _journal.read(**options)


def caption_preserver_status():
    return _journal.status() if _journal is not None else {'implementation':1,'error':'caption_archive_not_ready'}
