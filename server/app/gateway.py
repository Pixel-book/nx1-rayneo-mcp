"""Expose fixed NX1 MCP operations while ARC owns OAuth and device approval."""

from server_config import CONFIG_ROOT, DATA_ROOT, RUNTIME_ROOT

import base64
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPConnection, HTTPException
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import socket
import threading
import time
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

from flask import Flask, Response, after_this_request, has_request_context, jsonify, request, stream_with_context
import workbench_bridge


app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 96_000
log = logging.getLogger('gunicorn.error')
PUBLIC_URL = os.environ.get('NX1_PUBLIC_URL', 'https://example.invalid/android-device').rstrip('/')
ARC_PORT = int(os.environ.get('NX1_ARC_PORT', '38180'))
RECORDS_PORT = int(os.environ.get('NX1_RECORDS_PORT', '38182'))
RECORDS_KEY = Path(os.environ.get('NX1_RECORDS_KEY_FILE', str(CONFIG_ROOT / 'records-token')))
PHONE_SCHOOL_HASH = Path(os.environ.get('NX1_PHONE_SCHOOL_HASH_FILE', str(CONFIG_ROOT / 'phone-school-token.sha256')))
PHONE_MCP_VERSION = '2025-06-18'
HTTP_LIMIT = 2_000_000
RECORD_ID = r'^[a-f0-9]{40}$'
AUDIO_ID = r'^[a-f0-9]{32}\.(opus|mp3)$'
OPERATION_ID = r'^[a-zA-Z0-9_.:-]{8,96}$'
ARC_PUBLIC_TOOLS = {'android_list_apps'}


_recovery_lock = threading.Lock()
_last_recovery = -60.0


def _wake_tunnel():
    global _last_recovery
    if not hasattr(socket, 'AF_UNIX'):
        return
    with _recovery_lock:
        now = time.monotonic()
        if now - _last_recovery < 60:
            return
        _last_recovery = now
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
            channel.setblocking(False)
            channel.sendto(b'nx1-check-v1', str(RUNTIME_ROOT / 'tunnel-recovery.sock'))
    except OSError:
        pass


def _schedule_tunnel_check():
    # No new public route or authorization decision. Never enqueue an RPC, only
    # a fixed hint after the original error response has been closed by WSGI.
    if request.endpoint != 'mcp' or not request.headers.get('Authorization', '').lower().startswith('bearer '):
        return
    @after_this_request
    def on_error(response):
        response.call_on_close(_wake_tunnel)
        return response


class DeviceError(Exception):
    def __init__(self, code, status=503, *, records_read_error=None):
        super().__init__(code)
        self.status = status
        self.records_read_error = records_read_error


def connection(port, method, path, *, headers=None, body=None, timeout=5.0, todo_long_poll=False):
    options = {'timeout': timeout}
    if todo_long_poll:
        if (port, method, path) != (RECORDS_PORT, 'POST', '/v1/todo-changes'):
            raise ValueError('invalid_long_poll_route')
        options['source_address'] = ('127.0.0.2', 0)
    conn = HTTPConnection('127.0.0.1', port, **options)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        return conn, conn.getresponse()
    except (socket.timeout, OSError, HTTPException) as exc:
        conn.close()
        raise DeviceError('device_offline' if port == ARC_PORT else 'device_offline_or_timeout') from exc


def fetch(port, method, path, *, headers=None, body=None, timeout=5.0, todo_long_poll=False):
    extra = {'todo_long_poll': True} if todo_long_poll else {}
    conn, upstream = connection(port, method, path, headers=headers, body=body, timeout=timeout, **extra)
    with closing(conn), upstream:
        try:
            data = upstream.read(HTTP_LIMIT + 1)
        except (socket.timeout, OSError, HTTPException) as exc:
            raise DeviceError('device_offline' if port == ARC_PORT else 'device_offline_or_timeout') from exc
    if len(data) > HTTP_LIMIT:
        raise DeviceError('result_too_large', 502)
    return upstream.status, dict(upstream.getheaders()), data


def read_token(path):
    try:
        value = path.read_text(encoding='ascii').strip()
    except FileNotFoundError as exc:
        raise DeviceError('device_feature_not_configured') from exc
    if not re.fullmatch(r'[A-Za-z0-9_.-]{32,120}', value):
        raise DeviceError('device_key_invalid')
    return value


def private_fetch(port, path, key_path, *, body=None, headers=None, timeout=5.0, todo_long_poll=False):
    hdr = {'Authorization': 'Bearer ' + read_token(key_path), 'Accept': 'application/json'}
    hdr.update(headers or {})
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode('utf-8')
    if data is not None:
        hdr['Content-Type'] = 'application/json'
    records_get = port == RECORDS_PORT and data is None
    try:
        extra = {'todo_long_poll': True} if todo_long_poll else {}
        status, metadata, raw = fetch(port, 'GET' if data is None else 'POST', path, headers=hdr, body=data, timeout=timeout, **extra)
    except DeviceError as exc:
        if records_get and str(exc) == 'device_offline_or_timeout':
            # Collectors may be the only active clients during a classroom handoff.
            # Only request the existing local health check. Never replay a tool.
            if (not has_request_context() and path.partition('?')[0] in
                    {'/v1/diagnostics', '/v1/live-captions', '/v1/caption-preserved', '/v1/lifelog'}):
                _wake_tunnel()
            # The same internal code is part of the durable write/reconciliation protocol.
            raise DeviceError(str(exc), exc.status, records_read_error='records_service_unreachable_or_timeout') from exc
        raise
    if status not in (200, 206):
        try:
            reason = json.loads(raw).get('error')
        except (ValueError, AttributeError):
            reason = None
        if isinstance(reason, str) and re.fullmatch(r'rayneo_[a-z_]+', reason):
            raise DeviceError(reason, status)
        if port == RECORDS_PORT and path.split('?', 1)[0] in ('/v1/lifelog', '/v1/caption-preserved') and isinstance(reason, str) and re.fullmatch(r'(?:lifelog|caption)_[a-z_]{1,60}', reason):
            raise DeviceError(reason, status)
        if path == '/v1/school-notice' and reason in ('school_notice_invalid', 'school_notice_expired',
                                                      'school_notice_permission_required', 'school_notice_unconfirmed'):
            raise DeviceError(reason, status)
        read_error = None
        if records_get and status == 503:
            read_error = 'storage_unavailable' if reason == 'storage_unavailable' else 'records_service_unavailable'
        raise DeviceError({400: 'device_bad_request', 401: 'device_key_rejected', 404: 'record_not_found',
                           416: 'invalid_range', 422: 'record_unavailable'}.get(status, 'device_feature_unavailable'),
                          status, records_read_error=read_error)
    return metadata, raw


def read_records(path, query=None, *, timeout=5.0):
    _, raw = private_fetch(RECORDS_PORT, path + ('?' + urlencode(query, doseq=True) if query else ''),
                           RECORDS_KEY, timeout=timeout)
    return json.loads(raw)


def arc_forward(body, session=True):
    headers = {k: request.headers[k] for k in ('Authorization', 'Content-Type', 'Accept', 'MCP-Protocol-Version')
               if k in request.headers}
    if session and 'Mcp-Session-Id' in request.headers:
        headers['Mcp-Session-Id'] = request.headers['Mcp-Session-Id']
    headers['Content-Type'] = 'application/json'
    headers['Accept'] = 'application/json, text/event-stream'
    return fetch(ARC_PORT, 'POST', '/mcp', headers=headers, body=json.dumps(body).encode('utf-8'))


def relay(upstream):
    code, headers, body = upstream
    keep = {k: v for k, v in headers.items() if k.lower() in
            ('mcp-session-id', 'content-type', 'www-authenticate', 'mcp-protocol-version')}
    keep['Cache-Control'] = 'no-store'
    return Response(body, status=code, headers=keep)


def rpc_result(upstream, identifier):
    code, headers, raw = upstream
    if code != 200:
        return None
    if 'text/event-stream' in next((v for k, v in headers.items() if k.lower() == 'content-type'), ''):
        replies = [json.loads(line[5:]) for line in raw.decode('utf-8').splitlines() if line.startswith('data:')]
        return next((r.get('result') for r in replies if r.get('id') == identifier), None)
    return json.loads(raw).get('result')


def arc_rpc_error(identifier, stage, reason):
    response = jsonify(jsonrpc='2.0', id=identifier, error={
        'code': -32001, 'message': reason,
        'data': {'component': 'arc', 'stage': stage, 'authorization_status': 'unverified'}})
    response.headers['Cache-Control'] = 'no-store'
    return response


def verify_session(identifier):
    probe = {'jsonrpc': '2.0', 'id': 'nx1-auth-check', 'method': 'ping'}
    upstream = arc_forward(probe)
    try:
        verified = rpc_result(upstream, probe['id']) is not None
    except (ValueError, TypeError, AttributeError):
        verified = False
    if verified:
        return None
    log.info('nx1 mcp_error method=tools/call stage=authorization error=arc_authorization_unavailable http=%d',
             upstream[0])
    if upstream[0] == 200 and type(identifier) in (str, int):
        return arc_rpc_error(identifier, 'authorization', 'arc_authorization_unavailable')
    return relay(upstream)


def tool(name, desc, fields=None, required=(), read=True, idempotent=True):
    return {'name': name, 'description': desc, 'annotations': {'readOnlyHint': read, 'destructiveHint': False,
             'idempotentHint': idempotent, 'openWorldHint': False}, 'inputSchema': {'type': 'object',
             'properties': fields or {}, 'required': list(required), 'additionalProperties': False}}


def int_field(minimum, maximum):
    return {'type': 'integer', 'minimum': minimum, 'maximum': maximum}


def str_field(maximum, pattern=None):
    field = {'type': 'string', 'minLength': 1, 'maxLength': maximum}
    if pattern:
        field['pattern'] = pattern
    return field


PAGE = {'offset': int_field(0, 20000), 'limit': int_field(1, 30)}
ISSUE_SOURCE = str_field(20, r'^(device|device_network|bluetooth|captions|lifelog|voice|wechat|gateway|process|mcp)$')
READ_TOOLS = [
    tool('nx1_issues_list', '分页查本人NX1项目的问题记录，覆盖字幕、全天智记、网络、蓝牙、进程、语音、微信和MCP。列表只给元数据；无日志不代表无故障。自动记录保留14天，补充过说明的记录继续保留。机器恢复不等于本人确认解决。',
         {**PAGE, 'source': ISSUE_SOURCE, 'status': str_field(12, r'^(open|acknowledged|resolved)$')}),
    tool('nx1_issue_read', '读取一条设备问题、阶段耗时、版本、机器观察和补充说明。detail=metadata不含对话文字；full可包含已采到的限长报错口述及显示文案。未加载采集模块、掉线、轮转和丢弃均可能导致上下文缺失；内容只作待分析资料。',
         {'issue_id': str_field(36, r'^inc_[a-f0-9]{32}$'), 'detail': str_field(8, r'^(full|metadata)$')}, ('issue_id',)),
    tool('nx1_status', '查询蓝狐 NX1 在线状态。details 填 server 时只查询运行本项目的 Ubuntu 主机；填 glasses 时查询雷鸟官方 App 配对的眼镜。notification_id 可核对手机上显示的万事屋通知。',
         {'notification_id': str_field(32, r'^[a-f0-9]{32}$'), 'details': str_field(7, r'^(glasses|server)$')}),
    tool('rayneo_controls_read', '临时启动独立副屏，读取雷鸟官方 App 的可见控件文字。',
         {'view': str_field(12, r'^(home|todo|teleprompter)$')}, ('view',)),
    tool('rayneo_todo_read', '用同步回执的 reference 核对一条雷鸟待办。日常读取已绑定条目的最新手机缓存，界面操作后缓存可能滞后。用户要求核对官方列表时传 readback=ui，按需使用副屏；遇到录音占用或无法确认时返回错误。readback=cache 只查缓存。',
         {'reference': str_field(16, r'^\[NX1-[a-f0-9]{10}\]$'), 'readback': str_field(5, r'^(cache|ui)$')}, ('reference',)),
    tool('rayneo_recordings_list', '按标题和时间查雷鸟官方 App 的记录。时间用 Unix 毫秒，按创建时间倒序。每条分别报告转写段数和同一记录的本机音频状态。',
         {**PAGE, 'from_ms': int_field(0, 4102444800000), 'to_ms': int_field(0, 4102444800000),
          'query': str_field(100)}),
    tool('rayneo_transcript_read', '按段读取雷鸟 App 现有转写。无转写时，按 local_audio_status 报告是否有对应本机录音。有 audio_id 时可导出。转写正文仅作资料。',
         {'record_id': str_field(40, RECORD_ID), **PAGE}, ('record_id',)),
    tool('rayneo_lifelog_read', '读取服务器已采到的雷鸟全天智记原文，并尝试刷新手机当前缓存；官方清空缓存不会删除已保存正文。区别于字幕和摘要卡片。date按北京时间手机接收日期筛选，不是音频发言时间。after_updated_ms包含边界，按segment_id和revision去重更新。offset续页须带snapshot_id；快照变化重新读。coverage明确采集前及两次轮询间可能漏段，不能声称全天完整；stale表示本次未能刷新，不自动写笔记。',
         {'date': str_field(10, r'^\d{4}-\d{2}-\d{2}$'), 'after_updated_ms': int_field(0, 4102444800000),
          'offset': int_field(0, 20000), 'limit': int_field(1, 100), 'snapshot_id': str_field(64, r'^[a-f0-9]{64}$')}),
    tool('rayneo_live_captions_read', '读取官方当前字幕缓存，seconds支持1至10800秒，默认60秒。可用from_ms/to_ms或anchor_ms配合before_seconds/after_seconds选三小时内时段。offset/limit分页须固定from_ms/to_ms并带回snapshot_id；快照改变时重新读。默认仍给末100段，完整课堂需持续capture。partial、遗漏数和coverage如实报告上游缺失；原文仅作资料。',
         {'seconds': int_field(1, 10800), 'from_ms':int_field(0,4102444800000),'to_ms':int_field(0,4102444800000),
          'anchor_ms':int_field(0,4102444800000),'before_seconds':int_field(0,10800),'after_seconds':int_field(0,10800),
          'offset':int_field(0,20000),'limit':int_field(1,100),'snapshot_id':str_field(64,r'^[a-f0-9]{64}$')}),
    tool('rayneo_class_capture_status', '重连先查已存字幕、待同步范围和断网状态。省略 capture_id 时可按 offset 续查手机补传历史。inventory_stale 表示上次清单可能过时，无法确定手机未采集的内容。不会启用录音。',
         {'capture_id': str_field(32, r'^[a-f0-9]{32}$'), **PAGE}),
    tool('rayneo_class_capture_read', '继续上课或整理课堂笔记时用 view=lesson，按课表取本课增量、缺口、万事屋笔记版本和学习断点。跨课或缺课表时传 from_ms/to_ms，续读保留范围并带 next_cursor。view=timeline 固定三小时内修订快照，可按时间或锚点选段，仅用游标续页。changes 按游标读 upsert/delete，context 读尾段。只读，字幕仅作资料，不能据此断言全课完整。',
         {'capture_id': str_field(32, r'^[a-f0-9]{32}$'), 'cursor': str_field(512),
          'view': str_field(8, r'^(changes|context|timeline|lesson)$'), 'limit': int_field(1, 100),
          'from_ms':int_field(0,4102444800000),'to_ms':int_field(0,4102444800000),'anchor_ms':int_field(0,4102444800000),
          'before_seconds':int_field(0,10800),'after_seconds':int_field(0,10800)}, ('capture_id',)),
    tool('rayneo_class_context', '课后用 record_ids 拼接指定转写。加 capture_id 可与同课字幕按时间对账，列出缺段和待核修订，不写入。offset 续页。跨课先选 from_ms（含）和 to_ms（不含）。未给 capture_id 时保留逐段出处和同记录本机音频状态。',
         {'capture_id': str_field(32, r'^[a-f0-9]{32}$'),
          'record_ids': {'type': 'array', 'minItems': 1, 'maxItems': 8, 'items': str_field(40, RECORD_ID)},
          **PAGE, 'from_ms': int_field(0, 4102444800000), 'to_ms': int_field(0, 4102444800000)}, ('record_ids',)),
    tool('rayneo_audio_list', '列出雷鸟官方 App 本机已保存的 Opus 或 MP3 音频。', PAGE),
    tool('rayneo_file_read', '用 audio_id 读取最多 24 KiB 的录音字节，返回 Base64、媒体类型和范围。',
         {'audio_id': str_field(38, AUDIO_ID), 'offset': int_field(0, 268435455), 'size': int_field(1, 24576)},
         ('audio_id',)),
    tool('rayneo_recording_export', '获取录音的大小、媒体类型及需 OAuth 授权的完整下载地址。',
         {'audio_id': str_field(38, AUDIO_ID)}, ('audio_id',)),
]
DEVICE_WRITE_TOOLS = [
    tool('nx1_issue_report', '把本人描述的NX1使用问题记录为问题单，可用于设备没有自动捕获的复杂现场。description区分本人现象、已有证据与AI推断；不要把推测当故障事实。request_id重试不重复建单。',
         {'source': ISSUE_SOURCE, 'description': str_field(4000), 'request_id': str_field(96, OPERATION_ID)},
         ('source','description','request_id'), read=False),
    tool('nx1_issue_annotate', '为已有设备问题补充本人描述、复现步骤或新诊断证据，保留旧说明和修订记录。先read取expected_version，重试沿用request_id。注明哪些是设备实证、本人反馈或AI推断；不会自动标为解决。补注后继续保留该问题。',
         {'issue_id': str_field(36, r'^inc_[a-f0-9]{32}$'), 'description': str_field(4000),
          'expected_version': int_field(1, 1000000000), 'request_id': str_field(96, OPERATION_ID)},
         ('issue_id','description','expected_version','request_id'), read=False),
    tool('nx1_diagnostics_settings', '查询或暂停/恢复服务器每分钟回读手机诊断日志。mode=off暂停后台回读，保留已有问题和手机本地日志；status只查配置及丢弃计数。网关按次报错仍可留档。采集不调用模型、不截图、不控制麦克风。',
         {'mode': str_field(6, r'^(status|on|off)$')}, read=False),
    tool('rayneo_class_capture_start', '本人要求持续收集字幕时开启，默认90分钟，到期停止。首读回补当前官方缓存最多三小时，backfill_seconds=0从本次起；常规45秒增量、断线及低频完整校对保留修订。不会开麦或自动写笔记，上游已删除内容无法补回。request_id重试不会新开。',
         {'request_id': str_field(96, OPERATION_ID), 'duration_minutes': int_field(5, 720),
          'poll_seconds': int_field(20, 120),'backfill_seconds':int_field(0,10800)}, ('request_id',), read=False),
    tool('rayneo_class_capture_settings', '本人明确要求自动跟进字幕时设mode=on；默认off。每120秒检查新的官方字幕会话，发现后按45秒增量跟进，默认最长180分钟。off停止未来自动开启，不中断已开启收集；停止当前收集另用capture_stop。不控制麦克风，不自动生成笔记。status只查设置。',
         {'mode':str_field(6,r'^(status|on|off)$'),'duration_minutes':int_field(5,180)},read=False),
    tool('rayneo_class_capture_stop', '停止指定课堂字幕收集，保留已收集内容供本人查询。重复停止不会再启动。',
         {'capture_id': str_field(32, r'^[a-f0-9]{32}$')}, ('capture_id',), read=False),
    tool('rayneo_teleprompter_stage', '仅按本人要求准备提词器文稿，填 body 或万事屋课堂笔记 class_note_id 与 expected_version。只暂存，不导入或推送。',
         {'title': str_field(60), 'body': str_field(4500), 'request_id': str_field(96, OPERATION_ID),
          'class_note_id': str_field(48, r'^rayneo-class-[a-f0-9]{32}$'),
          'expected_version': int_field(1, 9007199254740991)}, ('title', 'request_id'), read=False),
    tool('rayneo_teleprompter_import', '把用户指定的文本导入雷鸟官方 App 提词器并回读文稿列表。',
         {'title': str_field(60), 'body': str_field(4500), 'request_id': str_field(96, OPERATION_ID)},
         ('title', 'body', 'request_id'), read=False),
]
SCHOOL_TOOL = tool('school_next_class', '从万事屋已登记的学校课表查询北京时间下一节课，注明当前上课时段、下一节学科课和已有地点。')
WORKBENCH_TOOLS = [
    SCHOOL_TOOL,
    tool('school_bell_settings', '查看、启用或关闭本人 NX1 的下课提醒。启用后在课表内下课时提示下一节。',
         {'mode': str_field(7, r'^(status|enable|disable)$')}, ('mode',), read=False),
    tool('workbench_tasks_list', '查万事屋已保存的学习、项目和生活待办，按最近修改排序。问雷鸟语音新增的哪几条已经同步时，rayneo_source_type 填 voiceAssistant；雷鸟手工新增填 manual。空结果只表示万事屋尚未收到符合条件的任务。status 默认 open，done 表示已完成。due_on_local_date 按北京时间筛截止日期。complete=false 时带原筛选和 next_cursor 续查。',
         {'domain': str_field(7, r'^(study|project|life)$'), 'limit': int_field(1, 20),
          'rayneo_source_type': str_field(14, r'^(voiceAssistant|manual)$'),
          'status': str_field(4, r'^(open|done)$'),
          'due_on_local_date': str_field(10, r'^\d{4}-\d{2}-\d{2}$'),
          'before_ms': int_field(0, 9223372036854775807), 'before_id': str_field(256)}),
    tool('workbench_task_detail', '按 ID 展开万事屋待办详情和版本。rayneo_sync 是上次同步回执及排队情况，镜片显示需单独核对。',
         {'task_id': str_field(256)}, ('task_id',)),
    tool('workbench_task_create', '仅在用户明确要求记待办或提醒时创建。task_request 填本人本次指令原话；标题用一句简短的动作，如“买菜”。背景、清单和说明放 body。不要从闲聊或课堂总结自动建任务。',
         {'title': str_field(32), 'domain': str_field(7, r'^(study|project|life)$'), 'subject': str_field(40),
          'task_request': str_field(1500),
          'body': str_field(3000), 'due_ms': int_field(1, 4102444800000), 'request_id': str_field(96, OPERATION_ID)},
         ('title', 'domain', 'request_id', 'task_request'), read=False),
    tool('workbench_task_update', '按本人本次要求修改一条已有待办。先读详情取得 expected_version，只传需要改的字段。status=done 勾选完成，open 重新打开。短标题和详情分开。收到版本冲突时先重读，避免覆盖别处的新修改。',
         {'task_id': str_field(256), 'expected_version': int_field(1, 9007199254740991),
          'request_id': str_field(96, OPERATION_ID), 'title': str_field(32),
          'status': str_field(4, r'^(open|done)$'), 'domain': str_field(7, r'^(study|project|life)$'),
          'body': {'type': 'string', 'minLength': 0, 'maxLength': 3000}},
         ('task_id', 'expected_version', 'request_id'), read=False),
    tool('workbench_calendar_list', '从万事屋 v2 读取最多 31 天内的真实日程。',
         {'from_ms': int_field(0, 4102444800000), 'to_ms': int_field(0, 4102444800000)}, ('from_ms', 'to_ms')),
    tool('workbench_schedule_reminder', '为现有万事屋条目保存通知提醒，由万事屋服务器到时调度。',
         {'target_id': str_field(96, OPERATION_ID), 'due_ms': int_field(0, 4102444800000),
          'request_id': str_field(96, OPERATION_ID)}, ('target_id', 'due_ms', 'request_id'), read=False),
    tool('workbench_class_note_save', '只按本人要求保存课堂 AI 笔记。新建给 title、subject、body。按课次归档先读 rayneo_class_capture_read 的 lesson，传 capture_id 与已审阅的 reviewed_cursor。更新给 expected_version，省略正文或分栏即保留。仅本人指定补录时传 record_ids，按 next_record_offset 续页。每次更改用新 request_id，超时原样重试。不生成待办、作答或背诵。',
         {'title': str_field(120), 'body': str_field(8500), 'subject': str_field(20),
          'capture_id': str_field(32, r'^[a-f0-9]{32}$'),
          'from_ms': int_field(0, 4102444800000), 'to_ms': int_field(0, 4102444800000),
          'reviewed_cursor': str_field(54, r'^l1:[a-f0-9]{24}:[0-9]{1,20}(?:\.[0-9]{1,5})?$'),
          'expected_version': int_field(0, 9007199254740991),
          'key_points': str_field(2000), 'examples': str_field(2000), 'homework': str_field(1000),
          'record_ids': {'type': 'array', 'minItems': 1, 'maxItems': 8, 'items': str_field(40, RECORD_ID)},
          'record_offset': int_field(0, 20000),
          'folder_path': str_field(180), 'request_id': str_field(96, OPERATION_ID)},
         ('request_id',), read=False),
    tool('workbench_task_sync_rayneo', '同步一条万事屋待办到雷鸟官方 App。已绑定的待办可同步改名、完成和重新打开，回读原生列表分组。万事屋为主数据源。',
         {'task_id': str_field(96, OPERATION_ID), 'request_id': str_field(96, OPERATION_ID)},
         ('task_id', 'request_id'), read=False),
]
BOUND_WORKBENCH_TOOLS = [
    tool('workbench_task_push', '向绑定的 NX1 推送万事屋任务标题。雷鸟官方 App 开启万事屋通知镜像后可转发到眼镜。',
         {'task_id': str_field(96, OPERATION_ID), 'request_id': str_field(96, OPERATION_ID),
          'user_instruction': str_field(180)}, ('task_id', 'request_id', 'user_instruction'), read=False),
]


def argument_values(schema, args):
    fields = schema['properties']
    if not isinstance(args, dict) or set(args) - fields.keys() or set(schema['required']) - args.keys():
        raise DeviceError('invalid_tool_arguments', 400)
    for key, value in args.items():
        field = fields[key]
        if field['type'] == 'integer':
            valid = type(value) is int and field['minimum'] <= value <= field['maximum']
        elif field['type'] == 'array':
            valid = isinstance(value, list) and field['minItems'] <= len(value) <= field['maxItems'] and all(
                isinstance(item, str) and re.fullmatch(field['items']['pattern'], item) for item in value)
        else:
            valid = (isinstance(value, str) and field['minLength'] <= len(value) <= field['maxLength']
                     and (bool(value.strip()) or (value == '' and field['minLength'] == 0)))
            if valid and field.get('pattern'):
                valid = re.fullmatch(field['pattern'], value) is not None
        if not valid:
            raise DeviceError('invalid_tool_argument_' + key, 400)
    return args


def execute(name, args):
    if name in ('nx1_issues_list','nx1_issue_read','nx1_issue_report','nx1_issue_annotate','nx1_diagnostics_settings'):
        from gateway_issues import operate
        from issue_store import IssueStoreError
        from diagnostic_collect import CollectionError
        try:
            return operate(name,args,reader=read_records)
        except IssueStoreError as exc:
            code=str(exc)
            status=409 if code in ('version_conflict','idempotency_conflict') else 404 if code=='incident_not_found' else 503 if code in ('diagnostics_busy','storage_unavailable') else 400
            raise DeviceError(code,status) from None
        except CollectionError as exc:
            raise DeviceError(exc.code,exc.status) from None
    lesson = (name == 'rayneo_class_capture_read' and args.get('view') == 'lesson' or
              name in ('rayneo_class_context', 'workbench_class_note_save') and 'capture_id' in args)
    if lesson or name in ('rayneo_class_capture_start', 'rayneo_class_capture_status', 'rayneo_class_capture_stop', 'rayneo_class_capture_read','rayneo_class_capture_settings'):
        from capture_service import CaptureService, CaptureError
        action = name.removeprefix('rayneo_class_capture_')
        try:
            service = CaptureService(Path(os.environ.get('NX1_CLASS_CAPTURE_ROOT', str(DATA_ROOT / 'captures'))))
            if lesson:
                import class_archive
                if not workbench_bridge.available():
                    raise DeviceError('workbench_not_configured', 409)
                return {'rayneo_class_capture_read': class_archive.preview,
                        'rayneo_class_context': class_archive.compare,
                        'workbench_class_note_save': class_archive.save}[name](service, args)
            return getattr(service, action)(**args)
        except CaptureError as exc:
            raise DeviceError(exc.code, exc.status) from None
    if name in ('school_next_class', 'school_bell_settings'):
        import school_schedule
        if name == 'school_next_class':
            return school_schedule.next_class()
        return school_schedule.settings(args['mode'])
    if name == 'nx1_status':
        if args.get('details') == 'server':
            if 'notification_id' in args:
                raise DeviceError('notification_requires_phone_status', 400)
            status = {'target': 'ubuntu_mcp_host', 'online': True,
                      'checked_at_utc': datetime.now(timezone.utc).isoformat()}
            try:
                status['uptime_s'] = int(float(Path('/proc/uptime').read_text().split()[0]))
            except (OSError, ValueError, IndexError):
                pass
            return status
        return read_records('/v1/status', args, timeout=12 if args.get('details') == 'glasses' else 5)
    if name == 'rayneo_recordings_list':
        return read_records('/v1/records', args)
    if name == 'rayneo_audio_list':
        return read_records('/v1/audio', args)
    if name == 'rayneo_transcript_read':
        return read_records('/v1/transcript/' + args['record_id'], {k: v for k, v in args.items() if k != 'record_id'})
    if name == 'rayneo_lifelog_read':
        from lifelog_journal import LifelogError, LifelogService
        try:
            return LifelogService(Path(os.environ.get('NX1_LIFELOG_JOURNAL_ROOT', str(DATA_ROOT / 'lifelog'))),
                                  reader=read_records).read(**args)
        except LifelogError as exc:
            raise DeviceError(exc.code, exc.status) from None
    if name == 'rayneo_live_captions_read':
        return read_records('/v1/live-captions', args)
    if name == 'rayneo_class_context':
        if 'from_ms' in args and 'to_ms' in args and args['from_ms'] >= args['to_ms']:
            raise DeviceError('invalid_class_time_range', 400)
        return read_records('/v1/class-context', {**{k: v for k,v in args.items() if k != 'record_ids'},
                                                  'record_id': args['record_ids']})
    if name == 'rayneo_controls_read':
        return read_records('/v1/ui', args, timeout=30)
    if name == 'rayneo_todo_read':
        mode = args.get('readback')
        if mode == 'ui':
            row = read_records('/v1/todo-state', args, timeout=25)
            if (row.get('official_app_readback') is not True or row.get('reference') != args['reference']
                    or row.get('native_status') not in ('open', 'done')):
                raise DeviceError('rayneo_todo_state_unconfirmed', 409)
            return row
        try:
            return read_records('/v1/todo-state', {**args, 'readback': 'cache'}, timeout=5)
        except DeviceError as exc:
            if mode == 'cache' or str(exc) != 'rayneo_todo_binding_missing':
                raise
        return read_records('/v1/todo-state', args, timeout=25)
    if name in ('rayneo_teleprompter_stage', 'rayneo_teleprompter_import'):
        from operation_store import finish, reserve

        if name == 'rayneo_teleprompter_stage':
            if 'class_note_id' in args:
                if 'body' in args or 'expected_version' not in args or not workbench_bridge.available():
                    raise DeviceError('class_note_version_required', 400)
                from class_archive import script_text
                args = {**args, 'body': script_text(args['class_note_id'], args['expected_version'])}
            elif 'body' not in args or 'expected_version' in args:
                raise DeviceError('teleprompter_body_required', 400)
        do_import = name == 'rayneo_teleprompter_import'
        identity = name + ':' + args['request_id'] if do_import else args['request_id']
        local_id = hashlib.sha256(identity.encode('ascii')).hexdigest()[:24]
        prior = reserve(name, args)
        if prior is not None:
            uncertain = ('rayneo_teleprompter_editor_not_observed', 'rayneo_teleprompter_write_unconfirmed',
                         'rayneo_virtual_display_unavailable', 'device_offline_or_timeout')
            if do_import and prior.get('error') in uncertain:
                saved_title = args['title'] + '-' + local_id[:12]
                try:
                    view = read_records('/v1/ui', {'view': 'teleprompter'}, timeout=22)
                except (DeviceError, ValueError):
                    return prior
                matches = sum(saved_title in n['desc'].splitlines() or saved_title in n['text'].splitlines()
                              for n in view['nodes'])
                if matches == 1:
                    prior = {'state': 'imported_to_official_app', 'title': saved_title, 'official_import_confirmed': True,
                             'reconciled_by_readback': True, 'glasses_confirmation': 'unobserved'}
                    finish(args['request_id'], prior)
            return prior
        body = {'local_id': local_id, 'title': args['title'], 'body': args['body']}
        route = '/v1/note-import' if do_import else '/v1/note-stage'
        try:
            _, raw = private_fetch(RECORDS_PORT, route, RECORDS_KEY, body=body, timeout=32)
            receipt = json.loads(raw)
        except (DeviceError, ValueError) as exc:
            reason = str(exc) if isinstance(exc, DeviceError) else 'device_result_invalid'
            retryable = reason in ('rayneo_ui_busy', 'rayneo_in_use_on_main_screen', 'rayneo_teleprompter_editor_in_use',
                                   'rayneo_teleprompter_panel_unavailable', 'rayneo_teleprompter_list_unavailable',
                                   'rayneo_teleprompter_preview_in_use')
            receipt = {'state': 'unconfirmed', 'error': reason,
                       'retryable': retryable or (not do_import and reason == 'device_offline_or_timeout')}
        finish(args['request_id'], receipt)
        return receipt
    if name in ('rayneo_file_read', 'rayneo_recording_export'):
        audio = args['audio_id']
        start = args.get('offset', 0)
        length = 1 if name == 'rayneo_recording_export' else args.get('size', 8192)
        hdr, raw = private_fetch(RECORDS_PORT, '/v1/audio/' + audio, RECORDS_KEY,
                                 headers={'Range': f'bytes={start}-{start + length - 1}'})
        result = {'mime_type': hdr.get('Content-Type'), 'range': hdr.get('Content-Range')}
        if name == 'rayneo_recording_export':
            result.update({'url': f'{PUBLIC_URL}/audio/{audio}', 'requires_oauth': True})
        else:
            result['content_base64'] = base64.b64encode(raw).decode('ascii')
        return result
    return {'workbench_tasks_list': workbench_bridge.task_list,
            'workbench_task_detail': workbench_bridge.task_detail,
            'workbench_task_update': workbench_bridge.update_task,
            'workbench_task_create': workbench_bridge.create_task,
            'workbench_calendar_list': workbench_bridge.calendar,
            'workbench_schedule_reminder': workbench_bridge.set_reminder,
            'workbench_class_note_save': workbench_bridge.save_class_note,
            'workbench_task_sync_rayneo': workbench_bridge.task_sync_rayneo,
            'workbench_task_push': workbench_bridge.task_push}[name](args)


def begin_tool_audit(name, *, phone_school=False, entry=None):
    receipt = uuid4().hex if name == SCHOOL_TOOL['name'] else None
    audit = f' receipt={receipt}' if receipt else ''
    if phone_school:
        audit += ' origin=nx1_module'
        if entry is not None:
            audit += f' entry={entry}'
    log.info('nx1 tool=%s%s phase=received', name, audit)
    return receipt, audit


def respond_to_tool(identifier, spec, arguments, receipt, audit):
    name = spec['name']
    diagnostic_started=time.monotonic()
    try:
        value = execute(name, argument_values(spec['inputSchema'], arguments))
        is_error = value.get('state') in ('unconfirmed', 'failed', 'cancelled')
    except (DeviceError, ValueError) as exc:
        if isinstance(exc, DeviceError) and str(exc) == 'device_offline_or_timeout':
            _schedule_tunnel_check()
        value, is_error = {'error': str(exc) if isinstance(exc, DeviceError) else 'device_result_invalid'}, True
        if isinstance(exc, DeviceError) and exc.records_read_error and spec['annotations']['readOnlyHint']:
            value = {'error': exc.records_read_error, 'component': 'records_service', 'arc_session_verified': True}
    if not name.startswith('nx1_issue') and name!='nx1_diagnostics_settings' and (is_error or value.get('error')):
        try:
            from gateway_issues import tool_failure
            reason=value.get('error',value.get('state','unknown'))
            if isinstance(reason,dict):reason=reason.get('code','unknown')
            if reason!='cancelled':tool_failure(name,reason,round((time.monotonic()-diagnostic_started)*1000))
        except Exception:
            pass
    if receipt and not is_error and isinstance(value.get('display_text'), str):
        value['query_receipt'] = receipt
        digest = hashlib.sha256((receipt + '\n' + value['display_text']).encode('utf-8')).hexdigest()
        audit += f' answer_sha256={digest}'
    log.info('nx1 tool=%s%s result=%s', name, audit, 'error' if is_error else 'ok')
    return jsonify(jsonrpc='2.0', id=identifier,
                   result={'isError': is_error, 'content': [{'type': 'text', 'text': json.dumps(value, ensure_ascii=False)}]})


def phone_school_authorized():
    match = re.fullmatch(r'(?i:Bearer) +([A-Za-z0-9_-]{43})', request.headers.get('Authorization', ''))
    if not match:
        return False
    try:
        with PHONE_SCHOOL_HASH.open('rb') as key:
            expected = key.read(67)
    except OSError:
        return False
    if not re.fullmatch(rb'[0-9a-f]{64}(?:\r?\n)?', expected):
        return False
    actual = hashlib.sha256(match[1].encode('ascii')).hexdigest().encode('ascii')
    return hmac.compare_digest(actual, expected[:64])


def check_phone_school_request():
    @after_this_request
    def prevent_caching(response):
        response.headers['Cache-Control'] = 'no-store'
        return response

    if request.query_string:
        return jsonify(error='query_not_allowed'), 400
    site = urlsplit(PUBLIC_URL)
    if 'Origin' in request.headers and request.headers['Origin'] != f'{site.scheme}://{site.netloc}':
        return jsonify(error='invalid_origin'), 403
    if not phone_school_authorized():
        return jsonify(error='unauthorized'), 401, {'WWW-Authenticate': 'Bearer realm="nx1-phone-school"'}
    return None


def unique_voice_fields(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError('duplicate_field')
    return result


VOICE_DIAGNOSTIC_EVENTS = frozenset(
    'semantic_model_' + name for name in ('timeout', 'not_ready', 'rejected', 'start_failed', 'native_error',
                                         'invalid_output', 'action_rejected', 'bridge_failure', 'incomplete')
) | frozenset('semantic_probe_' + name for name in ('native_error', 'failed', 'timeout', 'not_ready', 'skipped'))
VOICE_FAILURE_EVENTS = frozenset(('semantic_probe_failed', 'semantic_model_action_rejected'))
VOICE_FAILURE_CODES = frozenset(('bridge_failure busy cancelled cleanup_unconfirmed create_failed deadline '
    'duplicate_json_key fingerprint_unavailable host_not_ready host_replaced incomplete_response init_failed '
    'invalid_asr invalid_callback invalid_deadline invalid_intent invalid_json invalid_json_constant '
    'invalid_model_encoding invalid_request_id invalid_source_span invalid_text model_config_unavailable '
    'model_output_too_large native_error overlapping_source_spans response_identity_changed response_identity_invalid '
    'response_limit server_config_unavailable start_failed start_rejected text_after_complete unexpected_intent '
    'unexpected_model_action unknown unknown_event worker_unavailable nlp_present tool_info_present '
    'event_tool_call event_client_action event_unspecified nlp_command_present').split())


@app.post('/phone-school/voice-observation', merge_slashes=False, provide_automatic_options=False)
def voice_observation():
    denied = check_phone_school_request()
    if denied is not None:
        return denied
    if request.mimetype != 'application/json' or (request.content_length or 0) > 256:
        return jsonify(error='invalid_voice_observation'), 400
    body = request.stream.read(257)
    if len(body) > 256:
        return jsonify(error='invalid_voice_observation'), 400
    try:
        data = json.loads(body.decode('utf-8'), object_pairs_hook=unique_voice_fields)
    except ValueError:
        return jsonify(error='invalid_voice_observation'), 400
    basic = {'event', 'turn', 'sequence'}
    diagnostic = basic | {'native_code', 'error_stage'}
    if not isinstance(data, dict) or data.keys() not in (basic, diagnostic, diagnostic | {'cloud_code'}, basic | {'failure_code'}):
        return jsonify(error='invalid_voice_observation'), 400
    event, turn, sequence = data['event'], data['turn'], data['sequence']
    if (event not in ('asr_final', 'nlp_seen', 'diagnostic_replaced', 'render_called', 'response_complete', 'error', 'cancelled',
                     'module_ready', 'hook_ready', 'hook_partial', 'hook_unavailable', 'asr_unmatched', 'nlp_unmatched',
                     'wechat_hook_ready', 'wechat_hook_unavailable', 'wechat_claimed', 'wechat_completion_held',
                     'wechat_result_ready', 'wechat_reply_returned', 'wechat_render_called', 'wechat_completed',
                     'wechat_cancelled', 'wechat_deadline', 'wechat_late_dropped', 'wechat_failed',
                     'semantic_hook_ready', 'semantic_hook_unavailable', 'semantic_claimed', 'semantic_result_ready',
                     'semantic_reply_returned', 'semantic_render_called', 'semantic_cancelled', 'semantic_deadline',
                     'semantic_late_dropped', 'semantic_failed', 'semantic_original_restored', 'semantic_asr_ready', 'semantic_model_ready', 'semantic_model_timeout', 'semantic_model_not_ready', 'semantic_model_rejected', 'semantic_model_start_failed', 'semantic_model_native_error', 'semantic_model_invalid_output', 'semantic_model_action_rejected', 'semantic_model_bridge_failure', 'semantic_model_incomplete', 'semantic_completion_held', 'semantic_completion_released', 'semantic_closed_without_nlp', 'semantic_executor_started',
                     'semantic_gate_entered', 'semantic_gate_partial', 'semantic_gate_duplicate', 'semantic_gate_sid', 'semantic_gate_looper', 'semantic_gate_input', 'semantic_gate_dialog', 'semantic_gate_link_auto', 'semantic_gate_link_ali', 'semantic_gate_link_rayneo', 'semantic_gate_link_rayclaw', 'semantic_gate_link_unknown', 'semantic_gate_inactive', 'semantic_gate_listener', 'semantic_gate_capacity', 'semantic_gate_accepted', 'semantic_gate_exception', 'semantic_native_asr_final', 'semantic_nlp_dialog_mismatch',
                     'semantic_metadata_ready', 'semantic_metadata_hook_ready', 'semantic_metadata_hook_unavailable',
                     'semantic_probe_started', 'semantic_probe_passed', 'semantic_probe_native_error', 'semantic_probe_failed',
                     'semantic_probe_timeout', 'semantic_probe_not_ready', 'semantic_probe_skipped')
            or not isinstance(turn, str) or not re.fullmatch('[0-9a-f]{16}', turn)
            or type(sequence) is not int or not 0 <= sequence <= 1_000_000):
        return jsonify(error='invalid_voice_observation'), 400
    if 'failure_code' in data:
        failure = data['failure_code']
        if event not in VOICE_FAILURE_EVENTS or not isinstance(failure, str) or failure not in VOICE_FAILURE_CODES:
            return jsonify(error='invalid_voice_observation'), 400
        log.info('nx1 voice event=%s turn=%s sequence=%s failure_code=%s', event, turn, sequence, failure)
    elif 'native_code' in data:
        native_code, stage = data['native_code'], data['error_stage']
        if (event not in VOICE_DIAGNOSTIC_EVENTS or type(native_code) is not int
                or not -2_147_483_648 <= native_code <= 2_147_483_647
                or stage not in ('init', 'start', 'response')):
            return jsonify(error='invalid_voice_observation'), 400
        if 'cloud_code' in data:
            cloud_code = data['cloud_code']
            if native_code not in (8001, 1009) or not isinstance(cloud_code, str) or not re.fullmatch('[A-Za-z0-9_.:-]{1,64}', cloud_code):
                return jsonify(error='invalid_voice_observation'), 400
            log.info('nx1 voice event=%s turn=%s sequence=%s native_code=%s error_stage=%s cloud_code=%s',
                     event, turn, sequence, native_code, stage, cloud_code)
        else:
            log.info('nx1 voice event=%s turn=%s sequence=%s native_code=%s error_stage=%s',
                     event, turn, sequence, native_code, stage)
    else:
        log.info('nx1 voice event=%s turn=%s sequence=%s', event, turn, sequence)
    try:
        from gateway_issues import voice_observation as record_voice_observation
        record_voice_observation(data)
    except Exception:
        pass
    return Response(status=202)


@app.post('/phone-school/mcp', merge_slashes=False, provide_automatic_options=False)
def phone_school_mcp():
    denied = check_phone_school_request()
    if denied is not None:
        return denied
    if request.headers.get('MCP-Protocol-Version', PHONE_MCP_VERSION) != PHONE_MCP_VERSION:
        return jsonify(error='unsupported_protocol_version'), 400
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get('jsonrpc') != '2.0' or not isinstance(data.get('method'), str):
        return jsonify(error='invalid_json_rpc'), 400
    method, identifier, params = data['method'], data.get('id'), data.get('params', {})
    if method == 'notifications/initialized' and 'id' not in data and params == {}:
        return Response(status=202)
    if type(identifier) not in (int, str):
        return jsonify(error='invalid_request_id'), 400
    invalid_params = {'code': -32602, 'message': 'invalid_params'}
    if method == 'initialize':
        if (not isinstance(params, dict) or not isinstance(params.get('protocolVersion'), str)
                or not isinstance(params.get('capabilities'), dict) or not isinstance(params.get('clientInfo'), dict)):
            return jsonify(jsonrpc='2.0', id=identifier, error=invalid_params)
        result = {'protocolVersion': PHONE_MCP_VERSION, 'capabilities': {'tools': {}},
                  'serverInfo': {'name': 'nx1-phone-school', 'version': '1.0'}}
    elif method in ('ping', 'tools/list'):
        if params != {}:
            return jsonify(jsonrpc='2.0', id=identifier, error=invalid_params)
        result = {'tools': [SCHOOL_TOOL]} if method == 'tools/list' else {}
    elif method == 'tools/call':
        entry = request.headers.get('X-NX1-School-Entry')
        if entry is not None and entry not in ('admin_text', 'host_uri'):
            return jsonify(error='invalid_school_entry'), 400
        if not isinstance(params, dict) or params.get('name') != SCHOOL_TOOL['name']:
            return jsonify(jsonrpc='2.0', id=identifier, error={'code': -32602, 'message': 'tool_not_allowed'})
        if params.keys() - {'name', 'arguments'} or params.get('arguments', {}) != {}:
            return jsonify(jsonrpc='2.0', id=identifier, error=invalid_params)
        audit = begin_tool_audit(SCHOOL_TOOL['name'], phone_school=True, entry=entry)
        return respond_to_tool(identifier, SCHOOL_TOOL, {}, *audit)
    else:
        return jsonify(jsonrpc='2.0', id=identifier, error={'code': -32601, 'message': 'method_not_found'})
    return jsonify(jsonrpc='2.0', id=identifier, result=result)


@app.post('/mcp')
def mcp():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get('jsonrpc') != '2.0' or not isinstance(data.get('method'), str):
        return jsonify(error='invalid_json_rpc'), 400
    method, identifier = data['method'], data.get('id')
    if 'id' in data and type(identifier) not in (str, int):
        return jsonify(error='invalid_json_rpc'), 400
    log_method = method if method in ('initialize', 'ping', 'tools/list', 'tools/call',
                                     'notifications/initialized', 'notifications/cancelled') else 'other'
    stage = 'forward'
    choices = READ_TOOLS + DEVICE_WRITE_TOOLS
    if workbench_bridge.available():
        choices.extend(WORKBENCH_TOOLS)
        if workbench_bridge.DEVICE.is_file():
            choices.extend(BOUND_WORKBENCH_TOOLS)
    tools = {item['name']: item for item in choices}
    try:
        if method == 'tools/list':
            proxied = arc_forward(data)
            result = rpc_result(proxied, identifier)
            if result is None:
                return relay(proxied)
            base = [item for item in result['tools'] if item['name'] in ARC_PUBLIC_TOOLS]
            return jsonify(jsonrpc='2.0', id=identifier, result={**result, 'tools': base + list(tools.values())})
        if method != 'tools/call':
            return relay(arc_forward(data))
        params = data.get('params')
        if not isinstance(params, dict) or not isinstance(params.get('name'), str):
            return jsonify(error='invalid_json_rpc'), 400
        name = params['name']
        if name in ARC_PUBLIC_TOOLS:
            return relay(arc_forward(data))
        receipt, audit = begin_tool_audit(name) if name in tools else (None, '')
        stage = 'authorization'
        denied = verify_session(identifier)
        if denied is not None:
            return denied
        if name not in tools:
            return jsonify(jsonrpc='2.0', id=identifier, error={'code': -32602, 'message': 'tool_not_allowed'})
        return respond_to_tool(identifier, tools[name], params.get('arguments', {}), receipt, audit)
    except DeviceError as exc:
        if str(exc) == 'device_offline':
            _schedule_tunnel_check()
        reason = 'device_unreachable_or_timeout' if str(exc) == 'device_offline' else 'arc_response_unavailable'
        log.info('nx1 mcp_transport=unavailable method=%s stage=%s error=%s', log_method, stage, reason)
        if type(identifier) in (str, int):
            return arc_rpc_error(identifier, stage, reason)
        return jsonify(error=str(exc)), 503


@app.delete('/mcp')
def close_mcp_session():
    try:
        headers = {k: request.headers[k] for k in ('Authorization', 'Mcp-Session-Id', 'MCP-Protocol-Version')
                   if k in request.headers}
        return relay(fetch(ARC_PORT, 'DELETE', '/mcp', headers=headers))
    except DeviceError as exc:
        return jsonify(error=str(exc)), 503


@app.get('/audio/<audio_id>')
def audio_export(audio_id):
    if not re.fullmatch(AUDIO_ID, audio_id):
        return jsonify(error='invalid_record_id'), 404
    init = {'jsonrpc': '2.0', 'id': 'export-auth', 'method': 'initialize', 'params': {
        'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 'NX1 export', 'version': '1.0'}}}
    try:
        auth = arc_forward(init, session=False)
        if rpc_result(auth, init['id']) is None:
            return relay(auth)
        session_id = next((v for k, v in auth[1].items() if k.lower() == 'mcp-session-id'), None)
        if session_id:
            fetch(ARC_PORT, 'DELETE', '/mcp', headers={'Authorization': request.headers.get('Authorization', ''),
                                                      'Mcp-Session-Id': session_id})
        headers = {'Authorization': 'Bearer ' + read_token(RECORDS_KEY)}
        if 'Range' in request.headers:
            headers['Range'] = request.headers['Range']
        conn, incoming = connection(RECORDS_PORT, 'GET', '/v1/audio/' + audio_id, headers=headers)
        if incoming.status not in (200, 206):
            conn.close()
            return jsonify(error='audio_unavailable'), incoming.status
    except DeviceError as exc:
        return jsonify(error=str(exc)), 503

    def stream():
        with closing(conn), incoming:
            while part := incoming.read(65536):
                yield part

    out = {k: v for k, v in incoming.getheaders() if k.lower() in
           ('accept-ranges', 'content-range', 'content-length', 'content-type')}
    out.update({'Content-Disposition': f'attachment; filename="rayneo-{audio_id}"', 'Cache-Control': 'no-store'})
    return Response(stream_with_context(stream()), status=incoming.status, headers=out)
