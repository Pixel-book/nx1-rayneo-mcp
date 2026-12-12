# SPDX-License-Identifier: Apache-2.0
"""Deploy and test the pinned ARC release over authorized USB ADB."""

import argparse
import contextlib
import hashlib
import itertools
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


PACKAGE = "com.danielealbano.androidremotecontrolmcp"
RAYNEO = "com.rayneo.venus.pub"
VERSION_CODE = "20012670"
APK_SHA256 = "45ae36cd8ece980281f63eacf2f788e583d165d0b09960003a85838ff1477cf2"
APK_NAME = "android-remote-control-mcp-v1.13.0-foss-release.apk"
ACCESSIBILITY = f"{PACKAGE}/{PACKAGE}.services.accessibility.McpAccessibilityService"
PORT = 8080
# From the v1.13.0 MCP tool registration constants. Audit the live list before enabling a tunnel.
TOOLS = set("""
append_file click_node close_app custom_gesture delete_file dismiss_keyboard double_tap download_from_url
file_replace find_nodes get_clipboard get_location get_node_details get_screen_state get_shared_content
list_apps list_camera_photo_resolutions list_camera_video_resolutions list_cameras list_files
list_storage_locations long_click_node long_press notification_action notification_dismiss notification_list
notification_open notification_reply notification_snooze open_app open_notifications open_quick_settings
open_uri perform_node_action pinch press_back press_home press_key press_recents read_file save_camera_photo
save_camera_video scroll scroll_node scroll_to_node send_intent set_clipboard share_file_via_web swipe
take_camera_photo tap tap_node type_append_text type_clear_text type_insert_text type_replace_text
wait_for_idle wait_for_node write_file
""".split())
PUBLIC_TOOLS = {"list_apps"}
DEFAULT_PUBLIC_URL = "https://mcp.example.invalid/android-device"


class Adb:
    def __init__(self, serial):
        self.serial = serial
        identity = self.shell("getprop", "ro.product.manufacturer"), self.shell("getprop", "ro.product.name")
        sdk = self.shell("getprop", "ro.build.version.sdk")
        abi = self.shell("getprop", "ro.product.cpu.abilist").split(",")
        if tuple(value.upper() for value in identity) != ("BLUEFOX", "BF001") or not sdk.isdecimal() or int(sdk) < 33 or "arm64-v8a" not in abi:
            raise RuntimeError("目标设备未通过 BLUEFOX BF001 / API 33+ / arm64 核对")

    def run(self, *args, timeout=12):
        result = subprocess.run(["adb", "-s", self.serial, *args], capture_output=True,
                                encoding="utf-8", errors="replace", timeout=timeout)
        if result.returncode:
            raise RuntimeError(f"ADB {args[0]} 失败 ({result.returncode}): {result.stderr.strip() or result.stdout.strip()}")
        return result.stdout.strip()

    def shell(self, *args):
        return self.run("shell", shlex.join(args))

    @contextlib.contextmanager
    def forward(self, port=PORT):
        local = self.run("forward", "tcp:0", f"tcp:{port}")
        if not local.isdecimal():
            raise RuntimeError("ADB 未返回本机转发端口")
        try:
            yield f"http://127.0.0.1:{local}"
        finally:
            with contextlib.suppress(RuntimeError, subprocess.TimeoutExpired):
                self.run("forward", "--remove", f"tcp:{local}")

    def configure(self, allowed, *, tunnel, boot, token=None, public_base=None):
        policy = json.dumps({"disabledTools": sorted(TOOLS - allowed), "disabledParams": {
            "get_screen_state": ["include_screenshot", "annotate"],
        }}, separators=(",", ":"))
        broadcast = ["am", "broadcast", "-a", f"{PACKAGE}.ADB_CONFIGURE", "-n",
                     f"{PACKAGE}/{PACKAGE}.services.mcp.AdbConfigReceiver",
                     "--es", "binding_address", "127.0.0.1", "--ei", "port", str(PORT),
                     "--ez", "bearer_token_enabled", "true", "--ez", "oauth_enabled", "true",
                     "--es", "device_slug", "", "--ez", "https_enabled", "false",
                     "--ez", "auto_start_on_boot", str(boot).lower(),
                     "--ez", "block_local_network_downloads", "true",
                     "--ez", "tunnel_enabled", str(tunnel).lower(),
                     "--es", "tunnel_provider", "android-remote-control-mcp-tunneld",
                     "--es", "tool_permissions", policy]
        if token:
            broadcast.extend(("--es", "bearer_token", token))
        if public_base:
            broadcast.extend(("--es", "public_url_override", public_base))
        result = self.shell(*broadcast)
        if "Broadcast completed" not in result:
            raise RuntimeError("ARC 配置广播未完成")

    def action(self, action):
        if action not in ("start", "stop", "enroll-tunnel"):
            raise ValueError("Unsupported ARC action")
        result = self.shell("am", "start", "-n", f"{PACKAGE}/{PACKAGE}.services.mcp.AdbServiceTrampolineActivity",
                            "--es", "action", action)
        if any(word in result for word in ("Error", "Exception", "Permission Denial")):
            raise RuntimeError(result)


class NoCredentialRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request(base, path, *, token=None, body=None, headers=None, timeout=8):
    if (not path.startswith("/") or path.startswith("//") or "\\" in base + path
            or re.search(r"[\x00-\x20\x7f]", base + path)
            or urlsplit(base).query or "#" in base + path):
        raise ValueError("Expected an HTTP base and an origin-relative path")
    url = base.rstrip("/") + path
    target = urlsplit(url)
    if (target.scheme not in ("http", "https") or not target.hostname
            or target.username is not None or "%" in target.netloc):
        raise ValueError("Invalid HTTP destination")
    loopback = target.hostname in ("127.0.0.1", "::1", "localhost")
    # Validate the literal authority too: urllib and urlsplit can disagree on malformed IPv6 hosts.
    if loopback and not re.fullmatch(r"(?:127\.0\.0\.1|\[::1\]|localhost)(?::[0-9]+)?", target.netloc, re.I):
        raise ValueError("Invalid loopback authority")
    hdr = {"Accept": "application/json, text/event-stream"}
    authorization = f"Bearer {token}" if token else None
    for key, value in (headers or {}).items():
        if not re.fullmatch(r"[A-Za-z0-9_-]+", key) or re.search(r"[\r\n\x00]", value):
            raise ValueError("Invalid HTTP header")
        if key.lower() in ("host", "proxy-authorization", "cookie"):
            raise ValueError("Unsupported routing or credential header")
        if key.lower() == "authorization":
            if authorization is not None:
                raise ValueError("Specify a single bearer credential")
            authorization = value
        else:
            hdr[key] = value
    session = any(key.lower() == "mcp-session-id" for key in hdr)
    if authorization is not None:
        bearer = re.fullmatch(r"Bearer ([A-Za-z0-9._~+/=-]+)", authorization, re.I | re.ASCII)
        if not bearer:
            raise ValueError("Invalid bearer credential")
    if (authorization is not None or session) and not loopback:
        public = urlsplit(os.environ.get("NX1_PUBLIC_URL", DEFAULT_PUBLIC_URL).rstrip("/"))
        if (public.scheme != "https" or public.username is not None or public.query or public.fragment
                or target.scheme != "https"
                or target.netloc.lower().removesuffix(":443") != public.netloc.lower().removesuffix(":443")
                or not re.fullmatch(re.escape(public.path) + r"/(?:mcp|audio/[0-9a-f]{32}\.(?:mp3|opus))", target.path)):
            raise ValueError("Credentials require the configured HTTPS MCP or audio endpoint")
        if authorization is None or not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]{43}", bearer[1]):
            raise ValueError("Public requests require an ARC OAuth access token")
    if body is not None and not isinstance(body, bytes):
        body = json.dumps(body, ensure_ascii=False).encode()
        hdr["Content-Type"] = "application/json"
    req = Request(url, data=body, headers=hdr)
    handlers = [ProxyHandler({})] if loopback else []
    if authorization is not None or session:
        handlers.append(NoCredentialRedirect())
    if authorization is not None:
        req.add_unredirected_header("Authorization", authorization)
    opener = build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout) as response:
            return response.status, response.headers, response.read(2_000_000)
    except HTTPError as response:
        with response:
            return response.code, response.headers, response.read(8192)


class Mcp:
    def __init__(self, base, token, path="/mcp", timeout=8):
        self.base, self.token, self.path = base, token, path
        self.timeout = timeout
        self.seq = itertools.count(1)
        self.headers = {}

    def send(self, method, params=None, *, notification=False):
        message = {"jsonrpc": "2.0", "method": method}
        if not notification:
            message["id"] = next(self.seq)
        if params is not None:
            message["params"] = params
        code, headers, body = request(self.base, self.path, token=self.token, body=message, headers=self.headers,
                                      timeout=self.timeout)
        if not 200 <= code < 300:
            raise RuntimeError(f"{method}: HTTP {code}")
        if headers.get("Mcp-Session-Id"):
            self.headers["Mcp-Session-Id"] = headers["Mcp-Session-Id"]
        if notification:
            return
        if headers.get_content_type() == "text/event-stream":
            events = [json.loads(line[5:]) for line in body.decode().splitlines() if line.startswith("data:")]
            reply = next(item for item in events if item.get("id") == message["id"])
        else:
            reply = json.loads(body)
        if "error" in reply:
            raise RuntimeError(f"{method}: JSON-RPC {reply['error'].get('code')}")
        return reply["result"]

    def init(self):
        result = self.send("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                          "clientInfo": {"name": "NX1 USB verification", "version": "1.0"}})
        self.headers["MCP-Protocol-Version"] = result["protocolVersion"]
        self.send("notifications/initialized", notification=True)
        return result["protocolVersion"]

    def call(self, name, arguments):
        result = self.send("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            raise RuntimeError(f"{name}: MCP tool error")
        return result


def wait_for_health(base, timeout=18):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            status, _, raw = request(base, "/health", timeout=2)
            if status == 200:
                return json.loads(raw)
        except (URLError, TimeoutError, ConnectionError):
            pass
        time.sleep(0.6)
    raise RuntimeError("ARC /health 超时")


def probe(base, token, allowed=PUBLIC_TOOLS):
    health = wait_for_health(base)
    message = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "Negative check", "version": "1"},
    }}
    denied, hdr, _ = request(base, "/mcp", body=message)
    if denied != 401:
        raise RuntimeError(f"匿名 /mcp 应返回 HTTP 401，实际 {denied}")
    metadata_status, _, data = request(base, "/.well-known/oauth-protected-resource/mcp")
    if metadata_status != 200:
        raise RuntimeError(f"OAuth MCP 资源元数据 HTTP {metadata_status}")
    client = Mcp(base, token)
    protocol = client.init()
    result = client.send("tools/list")
    names = sorted(tool["name"] for tool in result["tools"])
    if names != sorted(f"android_{name}" for name in allowed) or result.get("nextCursor"):
        raise RuntimeError(f"工具白名单不匹配: {', '.join(names)}")
    apps = client.call("android_list_apps", {"filter": "user", "name_query": "RayNeo"})
    print(json.dumps({"health": health, "anonymous_mcp": denied,
                      "oauth_challenge": bool(hdr.get("WWW-Authenticate")),
                      "oauth_resource": json.loads(data).get("resource"), "protocol": protocol,
                      "tools": names, "rayneo_match": RAYNEO in json.dumps(apps)}, ensure_ascii=False))
    return client


def token_file(path, *, create=False):
    if create and not path.exists():
        with path.open("x", encoding="ascii") as out:
            out.write(secrets.token_urlsafe(36) + "\n")
    token = path.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[\w-]{40,100}", token, flags=re.ASCII):
        raise RuntimeError("ARC 本机凭据格式不正确")
    return token


def deploy(adb, apk, token_path, public_base=None):
    with apk.open("rb") as file:
        if hashlib.file_digest(file, "sha256").hexdigest() != APK_SHA256:
            raise RuntimeError("APK SHA-256 不匹配")
    before = adb.shell("dumpsys", "package", PACKAGE)
    if "versionCode=" not in before:
        print(adb.run("install", "-r", str(apk), timeout=120))
    version = adb.shell("dumpsys", "package", PACKAGE)
    if not re.search(rf"\bversionCode={VERSION_CODE}\b", version):
        raise RuntimeError("设备 ARC 版本与锁定包不同")
    token = token_file(token_path, create=True)
    adb.action("stop")
    adb.configure(PUBLIC_TOOLS, tunnel=False, boot=True, token=token, public_base=public_base)
    current = adb.shell("settings", "get", "secure", "enabled_accessibility_services")
    services = [] if current in ("", "null") else current.split(":")
    if ACCESSIBILITY not in services:
        adb.shell("settings", "put", "secure", "enabled_accessibility_services", ":".join((*services, ACCESSIBILITY)))
    adb.shell("settings", "put", "secure", "accessibility_enabled", "1")
    adb.shell("pm", "grant", PACKAGE, "android.permission.POST_NOTIFICATIONS")
    adb.action("start")
    with adb.forward() as base:
        probe(base, token)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True)
    parser.add_argument("--token-file", type=Path, required=True, help="Private local file outside the delivery directory")
    parser.add_argument("--apk", type=Path, default=Path(__file__).with_name(APK_NAME))
    parser.add_argument("--public-base", help="HTTPS 地址，包含反代路径且省略末尾的 /mcp")
    parser.add_argument("operation", choices=("deploy", "probe", "enroll", "tunnel-on", "tunnel-off", "stop"))
    args = parser.parse_args()
    if args.public_base and not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:/[A-Za-z0-9_/-]+)?", args.public_base):
        parser.error("--public-base 必须是无凭据、参数或片段的 HTTPS 地址")
    try:
        adb = Adb(args.serial)
        if args.operation == "deploy":
            deploy(adb, args.apk, args.token_file, args.public_base)
        elif args.operation == "stop":
            adb.action("stop")
        else:
            token = token_file(args.token_file)
            if args.operation == "probe":
                with adb.forward() as base:
                    probe(base, token)
            else:
                # Before any external exposure check the current server's effective tool list over USB.
                if args.operation == "tunnel-on":
                    with adb.forward() as base:
                        probe(base, token)
                adb.action("stop")
                adb.configure(PUBLIC_TOOLS, tunnel=args.operation in ("enroll", "tunnel-on"), boot=True,
                              public_base=args.public_base)
                adb.action("enroll-tunnel" if args.operation == "enroll" else "start")
                print(f"ARC {args.operation} action submitted")
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
