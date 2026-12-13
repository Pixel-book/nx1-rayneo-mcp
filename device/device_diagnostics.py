# SPDX-License-Identifier: Apache-2.0
"""Bounded, authenticated metadata reader for fixed official-app log locations.

No raw lines, messages, names, addresses, SSIDs, credentials or arbitrary paths
are returned. Signed cursors freeze the time window and per-file read heads.
"""
from datetime import datetime,timedelta,timezone
import base64,hashlib,hmac,json,os,re,stat,subprocess,time,zlib
from pathlib import Path

from device_config import APP_FLUTTER, APP_DATA
ROOT=APP_FLUTTER/'appLog'
VOICE_ROOT=APP_DATA/'files/nx1-issues-v1'
NETWORK_ROOT=Path('/data/user/0/io.seagull.nx1.display/files/study-link').absolute()
ZONE=timezone(timedelta(hours=8))
DAY_MS=86400000
MAX_BYTES=2*1024*1024
MAX_LINE=65536
STAMP=re.compile(r'(?<!\d)(20\d\d-\d\d-\d\d)[ T](\d\d:\d\d:\d\d)(?:[.,](\d{1,6}))?')
NAME=re.compile(r'(20\d\d-\d\d-\d\d)/(?:\1-([0-2]\d)\.log|native_android_(20\d\d)_([01]\d)_([0-3]\d)\.log)')
VOICE_NAME=re.compile(r'voice/(\d{13})-(voice-([a-f0-9]{16})-([a-z_]{1,64}))\.json')
NETWORK_CODES=frozenset('link_default_lost link_system_blocked link_recheck_failed link_mcp_unreachable link_dns_failed link_timeout link_tls_failed link_both_failed link_recheck_declined link_path_recovered'.split())
NETWORK_PHASE=r'guard_(?:none|pending|(?:cell|wifi|other)_(?:vpn|direct)_(?:valid|unknown))_(?:offline|policy|dns|connect|route|timeout|tls|other|protocol|https)_p[01]_t[0-6]_m[01]_i[01]'
NETWORK_NAME=re.compile(r'network/(\d{13})-('+'|'.join(sorted(NETWORK_CODES))+r')-('+NETWORK_PHASE+r')\.evt')
VOICE_FAILURES=frozenset('semantic_failed semantic_deadline semantic_model_timeout semantic_model_not_ready semantic_model_rejected semantic_model_start_failed semantic_model_native_error semantic_model_invalid_output semantic_model_action_rejected semantic_model_bridge_failure semantic_model_incomplete query_timeout query_incomplete read_unavailable unconfirmed authorization_required account_unavailable context_stale session_expired transport_error'.split())
PAYLOAD=re.compile(r'onAsrResult|onNlpResult|onAlwaysOnResponse|\bpreview\b|\b(?:text|content|prompt|answer)\s*[:=]',re.I)

class DiagnosticsError(RuntimeError):
    def __init__(self,code,status=503):super().__init__(code);self.status=status

def timestamp(line):
    m=STAMP.search(line[:100])
    if not m:return None
    try:return int(datetime.fromisoformat(m[1]+'T'+m[2]+'.'+(m[3] or '0')).replace(tzinfo=ZONE).timestamp()*1000)
    except ValueError:return None

def parse_event(line,filename,offset):
    if not any(token in line for token in ('offline_buffering_timeout','conversation_cleanup','always_on_socket_','always_on_session_end','workflow_stopped','[Caption]','event=bluetooth_lifecycle','onConnectionStateChange','UnknownHostException','SocketTimeoutException','ConnectException','NoRouteToHostException','SSLHandshakeException')):return None
    at=timestamp(line)
    if at is None or PAYLOAD.search(line):return None
    source=code=phase=None;count=1
    # These labels are constants, never copies of user or vendor free-text values.
    if re.search(r'\breason=offline_buffering_timeout\b',line):source,code,phase='lifelog','offline_buffering_timeout','buffering'
    elif 'LifeLogConversationStore event=conversation_cleanup outcome=committed' in line:
        source,code,phase='lifelog','conversation_cleanup','cache'
        m=re.search(r'\bcount=(\d{1,6})\b',line);count=int(m[1]) if m else 1
    elif re.search(r'\bevent=always_on_socket_disconnect\b',line):source,code,phase='lifelog','always_on_socket_disconnect','transport'
    elif re.search(r'\bevent=always_on_session_end\b',line):source,code,phase='lifelog','always_on_session_end','session'
    elif re.search(r'\bevent=always_on_socket_connect(?:ed)?\b',line):source,code,phase='lifelog','always_on_socket_connected','transport'
    elif re.search(r'\breason=workflow_stopped\b',line) and re.search(r'(?i)lifelog|always.?on|RNLocation',line):source,code,phase='lifelog','workflow_stopped','session'
    elif '[Caption] [CaptionService]' in line and '{' not in line:
        if re.search(r'\.[A-Za-z]*disconnected\s*$',line):source,code,phase='captions','caption_link_disconnected','transport'
        elif re.search(r'\.connected\s*$',line):source,code,phase='captions','caption_link_connected','transport'
        elif re.search(r'\b(?:SocketTimeoutException|TimeoutException)\b',line):source,code,phase='captions','caption_timeout','transport'
        elif re.search(r'\bonError\s*[:=(]',line):source,code,phase='captions','caption_error','processing'
    elif re.search(r'\bevent=bluetooth_lifecycle\b',line):
        state=re.search(r'\bconnection=(disconnected|connected|connecting)\b',line)
        if state:source,code,phase='bluetooth','bluetooth_link_'+state[1],'state'
    elif 'onConnectionStateChange' in line:
        if re.search(r'\bnewState\s*[:=]\s*0\b',line):source,code,phase='bluetooth','bluetooth_disconnected','transport'
        elif re.search(r'\bstatus\s*[:=]\s*(?:133|8|19|22)\b',line):source,code,phase='bluetooth','bluetooth_connection_failed','transport'
        elif re.search(r'\bnewState\s*[:=]\s*2\b',line):source,code,phase='bluetooth','bluetooth_connected','transport'
    elif re.search(r'UnknownHostException|SocketTimeoutException|ConnectException|NoRouteToHostException|SSLHandshakeException',line):
        for token,fixed in [('UnknownHostException','dns_failed'),('SocketTimeoutException','network_timeout'),('ConnectException','connect_failed'),('NoRouteToHostException','no_route'),('SSLHandshakeException','tls_failed')]:
            if token in line:source,code,phase='device_network',fixed,'transport';break
    if code is None:return None
    core={'timestamp_ms':at,'source':source,'code':code,'phase':phase,'count':count}
    core['event_id']=hashlib.sha256(json.dumps([filename,offset,core],sort_keys=True,separators=(',',':')).encode()).hexdigest()
    return core

def encode_cursor(state,key):
    raw=zlib.compress(json.dumps(state,separators=(',',':')).encode(),9)
    token=base64.urlsafe_b64encode(raw).decode().rstrip('=')
    result='d1.'+token+'.'+hmac.new(key.encode(),token.encode(),hashlib.sha256).hexdigest()
    if len(result)>32768:raise DiagnosticsError('diagnostics_inventory_limit')
    return result

def decode_cursor(cursor,key,now_ms):
    try:
        if not isinstance(cursor,str) or len(cursor)>32768:raise ValueError()
        prefix,token,signature=cursor.split('.')
        if prefix!='d1' or not hmac.compare_digest(signature,hmac.new(key.encode(),token.encode(),hashlib.sha256).hexdigest()):raise ValueError()
        decoder=zlib.decompressobj();raw=decoder.decompress(base64.urlsafe_b64decode(token+'='*(-len(token)%4)),160001)
        if len(raw)>160000 or decoder.unconsumed_tail or decoder.unused_data or not decoder.eof:raise ValueError()
        data=json.loads(raw)
        if set(data)!={'v','from','to','files','index','position','skip','gapped'} or data['v']!=1:raise ValueError()
        if (type(data['from']) is not int or type(data['to']) is not int or not 0<=data['from']<=data['to']<=now_ms+1000
                or data['to']-data['from']>7*DAY_MS or not isinstance(data['files'],list) or len(data['files'])>800
                or type(data['index']) is not int or not 0<=data['index']<=len(data['files'])
                or type(data['position']) is not int or data['position']<0 or type(data['skip']) is not bool or type(data['gapped']) is not bool):raise ValueError()
        for f in data['files']:
            if (not isinstance(f,list) or len(f)!=5 or not isinstance(f[0],str) or not (NAME.fullmatch(f[0]) or VOICE_NAME.fullmatch(f[0]) or NETWORK_NAME.fullmatch(f[0]))
                    or any(type(n) is not int or n<0 for n in f[1:]) or f[2]>f[1]):raise ValueError()
        if now_ms>data['to']+3600000:raise DiagnosticsError('diagnostics_cursor_expired',409)
        return data
    except DiagnosticsError:raise
    except Exception:raise DiagnosticsError('diagnostics_invalid_cursor',400) from None

def inventory(root,lower,upper,voice_root=VOICE_ROOT,network_root=NETWORK_ROOT):
    files=[];gaps=[];start=datetime.fromtimestamp(lower/1000,ZONE).date();end=datetime.fromtimestamp(upper/1000,ZONE).date()
    day=start
    while day<=end:
        directory=root/day.isoformat()
        if directory.resolve()!=directory:raise DiagnosticsError('diagnostics_log_directory_unavailable')
        found=0
        if directory.is_dir():
            for path in sorted(directory.iterdir()):
                name=path.relative_to(root).as_posix();match=NAME.fullmatch(name)
                if not match:continue
                info=path.lstat()
                if not stat.S_ISREG(info.st_mode):continue
                if match[2] is not None:
                    hour=int(match[2])
                    if hour>23:continue
                    lo=int(datetime.combine(day,datetime.min.time(),ZONE).timestamp()*1000)+hour*3600000
                    if lo>upper or lo+3600000<=lower:continue
                else:
                    if ''.join(match.group(i) for i in (3,4,5))!=day.strftime('%Y%m%d'):continue
                # Normal short polling uses bounded tails. A missing earlier interval is reported.
                tail=max(0,info.st_size-1024*1024) if upper-lower<=3600000 else 0
                files.append([name,info.st_size,tail,info.st_ino,info.st_mtime_ns]);found+=1
        if not found:gaps.append({'code':'official_logs_missing_for_day','source':'device','from_ms':max(lower,int(datetime.combine(day,datetime.min.time(),ZONE).timestamp()*1000)),'to_ms':min(upper,int(datetime.combine(day+timedelta(days=1),datetime.min.time(),ZONE).timestamp()*1000))})
        day+=timedelta(days=1)
    if len(files)>250:raise DiagnosticsError('diagnostics_inventory_limit')
    if voice_root.resolve()!=voice_root:raise DiagnosticsError('diagnostics_voice_directory_unavailable')
    if voice_root.is_dir():
        selected=[]
        for path in sorted(voice_root.iterdir()):
            name='voice/'+path.name;match=VOICE_NAME.fullmatch(name)
            if not match or not lower<=int(match[1])<=upper:continue
            info=path.lstat()
            if not stat.S_ISREG(info.st_mode):continue
            selected.append([name,info.st_size,0,info.st_ino,info.st_mtime_ns])
        if len(selected)>512:
            gaps.append({'code':'module_log_file_limit','source':'voice','from_ms':lower,'to_ms':upper});selected=selected[-512:]
        files.extend(selected)
    if network_root.resolve()!=network_root:raise DiagnosticsError('diagnostics_network_directory_unavailable')
    if network_root.is_dir():
        selected=[]
        for path in sorted(network_root.iterdir()):
            name='network/'+path.name;match=NETWORK_NAME.fullmatch(name)
            if not match or not lower<=int(match[1])<=upper:continue
            try:info=path.lstat()
            except FileNotFoundError:
                gaps.append({'code':'network_event_missing_during_scan','source':'device_network','from_ms':lower,'to_ms':upper});continue
            if not stat.S_ISREG(info.st_mode) or info.st_size!=0:
                gaps.append({'code':'network_event_invalid','source':'device_network','from_ms':lower,'to_ms':upper});continue
            selected.append([name,0,0,info.st_ino,info.st_mtime_ns])
        capacity=min(128,max(0,800-len(files)))
        clipped=len(selected)>capacity
        selected=selected[-capacity:] if capacity else []
        while selected:
            try:
                encode_cursor({'v':1,'from':lower,'to':upper,'files':files+selected,'index':0,'position':0,'skip':False,'gapped':True},'size-only')
                break
            except DiagnosticsError:
                selected.pop(0);clipped=True
        if clipped:gaps.append({'code':'network_event_file_limit','source':'device_network','from_ms':lower,'to_ms':upper})
        files.extend(selected)
    return files,gaps


def network_event(filename):
    match=NETWORK_NAME.fullmatch(filename)
    if not match:raise ValueError('invalid_network_event')
    return {'event_id':hashlib.sha256(('nx1-study-link-v1:'+filename).encode()).hexdigest(),
            'timestamp_ms':int(match[1]),'source':'device_network','code':match[2],'phase':match[3],'count':1}

def voice_event(blob,filename):
    match=VOICE_NAME.fullmatch(filename)
    if not match or len(blob)>8192:raise ValueError('invalid_module_log')
    d=json.loads(blob)
    fields={'event_id','turn_id','source','error_code','phase','module','versions','occurred_at_ms','metadata','user_utterance','assistant_display','elapsed_ms','stages'}
    if (not isinstance(d,dict) or set(d)!=fields or d['event_id']!=match[2] or d['turn_id']!=match[3]
            or d['error_code']!=match[4] or d['phase']!=match[4] or d['error_code'] not in VOICE_FAILURES
            or type(d['occurred_at_ms']) is not int or d['occurred_at_ms']!=int(match[1])
            or d['source']!='voice' or d['module']!='nx1-lsp' or d['metadata']!={'time_basis':'device_wall'}):raise ValueError('invalid_module_log')
    if (not isinstance(d['versions'],dict) or set(d['versions'])!={'module'} or not isinstance(d['versions']['module'],str)
            or not re.fullmatch(r'0\.\d{1,3}\.\d{1,3}',d['versions']['module'])
            or type(d['elapsed_ms']) is not int or not 0<=d['elapsed_ms']<=86400000
            or not isinstance(d['stages'],list) or len(d['stages'])>5):raise ValueError('invalid_module_log')
    for s in d['stages']:
        if (not isinstance(s,dict) or set(s)!={'name','elapsed_ms'} or s['name'] not in ('context_ms','classifier_ms','executor_ms','render_ms','total_ms')
                or type(s['elapsed_ms']) is not int or not 0<=s['elapsed_ms']<=86400000):raise ValueError('invalid_module_log')
    for field,maximum in [('user_utterance',1200),('assistant_display',160)]:
        value=d[field]
        if not isinstance(value,str) or len(value)>maximum:raise ValueError('invalid_module_log')
        # Defense in depth for our own failure-only files. Vendor log text never enters here.
        if re.search(r'(?i)验证码|密码|密钥|口令|authorization|password|refresh_token|access_token|api.?key|cookie|secret',value):value='[sensitive text omitted]'
        value=re.sub(r'(?i)Bearer\s+[^\s,;]+|(?:sk|pk)-(?:proj-)?[A-Za-z0-9_-]{12,}|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}|https?://[^\s<>"\']+|[A-Za-z0-9_+/=-]{40,}','[redacted]',value)
        d[field]=''.join(c for c in value if c in '\n\t' or ord(c)>=32)
    detail={k:d[k] for k in ('turn_id','module','versions','elapsed_ms','stages','user_utterance','assistant_display')}
    return {'event_id':hashlib.sha256(('nx1-own-voice-v1:'+d['event_id']).encode()).hexdigest(),
            'timestamp_ms':d['occurred_at_ms'],'source':'voice','code':d['error_code'],'phase':d['phase'],'count':1,'diagnostic':detail}

def network_state(raw):
    out={'active_transport':'unknown','vpn':None,'validated':None}
    active=re.search(r'(?m)^Active default network: (\d+)\s*$',raw)
    agents=[]
    for line in raw.splitlines():
        if not re.match(r'^\s*NetworkAgentInfo',line):continue
        match=re.search(r'NetworkAgentInfo\{network\{(\d+)\}',line)
        trans=re.search(r'Transports: ([A-Z_]+(?:[&|][A-Z_]+)*)',line);caps=re.search(r'Capabilities: ([A-Z_]+(?:[&|][A-Z_]+)*)',line)
        if not match or not trans or not caps:continue
        tokens=set(re.split('[&|]',trans[1]));cap=set(re.split('[&|]',caps[1]))
        connected=bool(re.search(r'\bCONNECTED\b',line)) and not re.search(r'\bDISCONNECTED\b|\bDISCONNECTING\b',line)
        agents.append((match[1],tokens,cap,connected))
    # Device-wide agent presence only; this does not identify a particular UID's route.
    if agents:out['vpn']=any('VPN' in tokens and 'INTERNET' in caps and connected for _,tokens,caps,connected in agents)
    if not active:return out
    hits=[a for a in agents if a[0]==active[1]]
    if len(hits)!=1:return out
    _,tokens,cap,_=hits[0];physical=tokens-{'VPN'}
    out['active_transport']='wifi' if physical=={'WIFI'} else 'cellular' if physical=={'CELLULAR'} else 'other'
    out['validated']='VALIDATED' in cap
    return out

def light_state():
    out={'observed_at_ms':time.time_ns()//1000000,'battery_pct':None,'temp_c':None,'official_process_alive':None,'extension_process_alive':None,
         'active_transport':'unknown','vpn':None,'validated':None}
    for name,field,scale,lo,hi in [('capacity','battery_pct',1,0,100),('temp','temp_c',10,-30,100)]:
        try:
            value=int((Path('/sys/class/power_supply/battery')/name).read_text().strip())/scale
            if lo<=value<=hi:out[field]=int(value) if scale==1 else value
        except (OSError,ValueError):pass
    for package,field in [('com.rayneo.venus.pub','official_process_alive'),('io.seagull.nx1.display','extension_process_alive')]:
        try:
            p=subprocess.run(['/system/bin/pidof',package],capture_output=True,text=True,timeout=.5)
            if p.returncode in (0,1):out[field]=bool(re.fullmatch(r'\d+(?: \d+)*\s*',p.stdout))
        except (OSError,subprocess.TimeoutExpired):pass
    try:
        p=subprocess.run(['/system/bin/dumpsys','-t','1','connectivity'],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=1.5)
        if p.returncode==0 and len(p.stdout)<=1000000:out.update(network_state(p.stdout.decode('utf8','replace')))
    except (OSError,subprocess.TimeoutExpired):pass
    try:out['device_uptime_s']=round(float(Path('/proc/uptime').read_text().split()[0]),1)
    except (OSError,ValueError):pass
    return out

def read_diagnostics(*,key,after_ms=None,cursor=None,limit=100,root=ROOT,voice_root=VOICE_ROOT,network_root=NETWORK_ROOT,now_ms=None,include_state=True):
    now_ms=time.time_ns()//1000000 if now_ms is None else now_ms
    if type(limit) is not int or not 1<=limit<=200:raise DiagnosticsError('diagnostics_invalid_limit',400)
    if root.resolve()!=root:raise DiagnosticsError('diagnostics_log_directory_unavailable')
    gaps=[]
    if cursor is not None:
        state=decode_cursor(cursor,key,now_ms)
        if after_ms is not None and after_ms!=state['from']:raise DiagnosticsError('diagnostics_cursor_window_mismatch',400)
    else:
        lower=now_ms-900000 if after_ms is None else after_ms
        if type(lower) is not int or not max(0,now_ms-7*DAY_MS)<=lower<=now_ms:raise DiagnosticsError('diagnostics_window_out_of_range',400)
        files,gaps=inventory(root,lower,now_ms,voice_root,network_root)
        state={'v':1,'from':lower,'to':now_ms,'files':files,'index':0,'position':0,'skip':False,'gapped':bool(gaps)}
    events=[];examined=0;read_bytes=0
    while state['index']<len(state['files']) and len(events)<limit and read_bytes<MAX_BYTES:
        name,head,start,inode,mtime=state['files'][state['index']];is_voice=VOICE_NAME.fullmatch(name) is not None
        is_network=NETWORK_NAME.fullmatch(name) is not None
        path=network_root/name[8:] if is_network else voice_root/name[6:] if is_voice else root/name
        pos=max(state['position'],start);first=state['position']==0;examined+=1
        def gap(code):
            state['gapped']=True;gaps.append({'code':code,'source':'device_network' if is_network else 'voice' if is_voice else 'device','from_ms':state['from'],'to_ms':state['to']})
        try:
            if path.resolve()!=path:
                gap('log_path_changed');state['index']+=1;state['position']=0;state['skip']=False;continue
            fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
            with os.fdopen(fd,'rb') as f:
                info=os.fstat(f.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_ino!=inode or info.st_size<head:
                    gap('official_log_rotated_or_truncated');state['index']+=1;state['position']=0;state['skip']=False;continue
                if is_network:
                    if head!=0 or start!=0 or info.st_size!=0 or info.st_mtime_ns!=mtime:gap('network_event_invalid_or_changed')
                    else:events.append(network_event(name))
                    state['index']+=1;state['position']=0;state['skip']=False;continue
                if is_voice:
                    if head>MAX_BYTES-read_bytes:break
                    if head>8192 or info.st_size!=head or info.st_mtime_ns!=mtime:gap('module_log_invalid_or_changed')
                    else:
                        blob=f.read(8193);read_bytes+=len(blob)
                        try:events.append(voice_event(blob,name))
                        except (ValueError,TypeError,KeyError,UnicodeError):gap('module_log_invalid_or_changed')
                    state['index']+=1;state['position']=0;state['skip']=False;continue
                if first and start>0:state['skip']=True
                f.seek(pos)
                first_time=None
                while pos<head and len(events)<limit and read_bytes<MAX_BYTES:
                    at=pos;chunk=f.readline(min(MAX_LINE+1,head-pos,MAX_BYTES-read_bytes));pos+=len(chunk);read_bytes+=len(chunk)
                    if not chunk:break
                    ended=chunk.endswith(b'\n')
                    if state['skip']:
                        state['skip']=not ended;continue
                    if not ended:
                        if pos<head and len(chunk)<=MAX_LINE and read_bytes>=MAX_BYTES:
                            pos=at;break  # Budget boundary, not a missing/oversized log line.
                        gap('official_log_partial_or_oversized_line');state['skip']=True;continue
                    line=chunk.decode('utf8','replace');stamp=timestamp(line) if first_time is None else None
                    if first_time is None and stamp is not None:first_time=stamp
                    event=parse_event(line,name,at)
                    if event is not None and state['from']<=event['timestamp_ms']<=state['to']:events.append(event)
                if first and start>0 and (first_time is None or first_time>state['from']):gap('official_log_tail_window_clipped')
                state['position']=pos
                if pos>=head:state['index']+=1;state['position']=0;state['skip']=False
        except (FileNotFoundError,PermissionError):
            gap('official_log_missing_or_unreadable');state['index']+=1;state['position']=0;state['skip']=False
    more=state['index']<len(state['files'])
    # Duplicate gap observations describe coverage, not independent error occurrences.
    gaps=list({json.dumps(g,sort_keys=True):g for g in gaps}.values())
    return {'as_of_ms':now_ms,'time_basis':'official_log_timestamp','timezone':'Asia/Shanghai','events':events,
            'has_more':more,'next_cursor':encode_cursor(state,key) if more else None,
            'scan':{'window_from_ms':state['from'],'window_to_ms':state['to'],'files_examined':examined,'bytes_read':read_bytes,
                    'module_voice_files':sum(1 for f in state['files'] if VOICE_NAME.fullmatch(f[0])),
                    'module_network_files':sum(1 for f in state['files'] if NETWORK_NAME.fullmatch(f[0])),
                    'budget_exhausted':more and read_bytes>=MAX_BYTES,'complete_within_available_files':not more and not state['gapped'],
                    'coverage_scope':'allowlisted_events_in_available_official_and_own_logs_only'},
            'gaps':gaps,'state':light_state() if include_state else None}
