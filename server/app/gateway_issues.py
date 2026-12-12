"""Bounded side-channel diagnostics plus explicitly authenticated issue operations."""

from server_config import DATA_ROOT
import os, queue, re, threading, time
from pathlib import Path
from uuid import uuid4
from issue_store import IncidentStore, IssueStoreError

_queue=queue.Queue(maxsize=32)
_start_lock=threading.Lock()
_worker=None
_written=0
_dropped=0

def store():
    root=Path(os.environ.get('NX1_DIAGNOSTIC_ROOT',str(DATA_ROOT / 'diagnostics')))
    return IncidentStore(Path(os.environ.get('NX1_ISSUES_DB',str(root/'incidents.sqlite3'))))

def _label(value):
    return value if isinstance(value,str) and re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,95}',value) and '://' not in value else 'unknown'

def _run():
    global _written,_dropped
    while True:
        value=_queue.get()
        try:
            result=store().safe_record(value)
            if result.get('ok'):_written+=1
            else:_dropped+=1
        except Exception:_dropped+=1
        finally:_queue.task_done()

def enqueue(value):
    """Never perform disk, network, waits, or exception logging on the caller thread."""
    global _worker,_dropped
    try:
        with _start_lock:
            if _worker is None or not _worker.is_alive():
                _worker=threading.Thread(target=_run,name='NX1-IssueWriter',daemon=True);_worker.start()
        _queue.put_nowait(value)
        return True
    except Exception:
        _dropped+=1
        return False

def tool_failure(name,code,elapsed_ms):
    source='lifelog' if 'lifelog' in name else 'captions' if 'caption' in name or 'class_capture' in name else 'mcp'
    return enqueue({'source':source,'event_id':'gateway-'+uuid4().hex,'error_code':_label(code),
        'phase':'tool_execution','module':_label(name),'elapsed_ms':max(0,min(86400000,int(elapsed_ms))),
        'versions':{'gateway':'2026.12.12-diagnostics'},'metadata':{'time_basis':'server_wall'},
        'occurred_at_ms':int(time.time()*1000)})

def voice_observation(data):
    phase=data['event']
    if not any(word in phase for word in ('failed','failure','deadline','timeout','unavailable','not_ready','rejected','invalid_output','incomplete','native_error','exception')):
        return False
    event={'source':'voice','event_id':'beacon-'+data['turn']+'-'+str(data['sequence'])+'-'+phase,
        'turn_id':data['turn'],'error_code':data.get('failure_code',phase),'phase':phase,'module':'nx1-lsp-observer',
        'metadata':{'time_basis':'server_wall'}}
    return enqueue(event)

def operate(name,args,reader=None):
    if name=='nx1_diagnostics_settings':
        from diagnostic_collect import DiagnosticCollector
        root=Path(os.environ.get('NX1_DIAGNOSTIC_ROOT',str(DATA_ROOT / 'diagnostics')))
        service=DiagnosticCollector(root,reader=reader,store=store())
        mode=args.get('mode','status')
        result=service.status() if mode=='status' else service.configure(enabled=mode=='on')
        return {**result,'automatic_issue_retention_days':14,'annotated_issues_retained':True,
                'gateway_writer':{'queued':_queue.qsize(),'written':_written,'dropped':_dropped}}
    service=store()
    if name=='nx1_issues_list':return service.list(**args)
    if name=='nx1_issue_read':
        result=service.read(args['issue_id'],include_text=args.get('detail','full')=='full')
        try:
            from diagnostic_collect import DiagnosticCollector
            root=Path(os.environ.get('NX1_DIAGNOSTIC_ROOT',str(DATA_ROOT / 'diagnostics')))
            result['device_context']=DiagnosticCollector(root,store=service).context(result['occurred_at_ms'])
        except Exception:
            result['device_context']={'count':0,'samples':[],'error':'diagnostics_context_unavailable'}
        return result
    if name=='nx1_issue_annotate':
        return service.annotate(args['issue_id'],args['description'],args['expected_version'],args['request_id'])
    if name=='nx1_issue_report':
        result=service.record({'source':args['source'],'request_id':args['request_id'],
            'error_code':'user_reported','phase':'manual_report','module':'chatgpt'})
        return service.annotate(result['id'],args['description'],result['version'],'report:'+args['request_id'])
    raise IssueStoreError('invalid_operation')
