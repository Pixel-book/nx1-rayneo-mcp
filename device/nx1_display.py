# SPDX-License-Identifier: Apache-2.0
"""An on-demand scrcpy virtual display and package-scoped Android UI snapshot over USB."""

import argparse
import base64
import contextlib
import hashlib
import json
from pathlib import Path
import queue
import re
import secrets
import shlex
import socket
import subprocess
import threading
import time

from nx1_arc import Adb


COMPANION = "io.seagull.nx1.display"
SERVICE = f"{COMPANION}/.UiService"
RECEIVER = f"{COMPANION}/.SnapshotReceiver"
JAR_SHA256 = "c7eb9150422554eefd765dde4ec8d9d7c483f6734c8475236d55a6634c9d5582"
from device_config import SCRCPY_SERVER
DEVICE_JAR = str(SCRCPY_SERVER)
APPS = {
    "com.rayneo.venus.pub": "com.rayneo.venus.pub/com.rayneo.venus.MainActivity",
}


class DeviceShell:
    """Runs the same fixed UI automation on NX1, without an ADB network listener."""

    def shell(self, *args):
        return self.command(shlex.join(args))

    @staticmethod
    def command(script, timeout=12):
        result = subprocess.run(["/system/bin/sh", "-c", script], capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=timeout)
        if result.returncode:
            raise RuntimeError("设备本机命令失败")
        return result.stdout.strip()


def enable(adb, apk):
    if not adb.shell("pm", "path", COMPANION).startswith("package:"):
        print(adb.run("install", "-r", str(apk), timeout=45))
    # Store the full name so Android and both CLI/UI representations match.
    full = f"{COMPANION}/{COMPANION}.UiService"
    current = adb.shell("settings", "get", "secure", "enabled_accessibility_services")
    services = [] if current in ("", "null") else current.split(":")
    if full not in services and SERVICE not in services:
        adb.shell("settings", "put", "secure", "enabled_accessibility_services", ":".join((*services, full)))
    adb.shell("settings", "put", "secure", "accessibility_enabled", "1")


def top_activities(adb):
    output = adb.shell("dumpsys", "activity", "activities")
    displays = re.split(r"^\s*Display #(\d+)\s+\(activities.*?\):", output, flags=re.MULTILINE)
    activities = {}
    for index in range(1, len(displays), 2):
        match = re.search(r"topResumedActivity=ActivityRecord\{[^}]*?\bu\d+\s+([^\s]+)", displays[index + 1])
        if match:
            activities[int(displays[index])] = match.group(1)
    return activities


def wait_until_connected(endpoint, process, wait_seconds=8):
    deadline = time.monotonic() + wait_seconds
    while process.poll() is None and time.monotonic() < deadline:
        connection = None
        try:
            if isinstance(endpoint, int):
                connection = socket.create_connection(("127.0.0.1", endpoint), timeout=0.5)
            else:
                connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                connection.settimeout(0.5)
                connection.connect(endpoint)
            if connection.recv(1) == b"\x00":
                return connection
        except OSError:
            pass
        if connection is not None:
            connection.close()
        time.sleep(0.12)
    raise RuntimeError("scrcpy 设备端未接受 USB 转发")


@contextlib.contextmanager
def virtual_display(adb, jar, timeout=12):
    with jar.open("rb") as file:
        if hashlib.file_digest(file, "sha256").hexdigest() != JAR_SHA256:
            raise RuntimeError("scrcpy server SHA-256 不匹配")
    try:
        installed_hash = adb.shell("sha256sum", DEVICE_JAR).split()[0]
    except (RuntimeError, IndexError):
        installed_hash = None
    native = isinstance(adb, DeviceShell)
    if installed_hash != JAR_SHA256 and native:
        raise RuntimeError("设备端 scrcpy server SHA-256 不匹配")
    if installed_hash != JAR_SHA256:
        adb.run("push", str(jar), DEVICE_JAR, timeout=24)
        if adb.shell("sha256sum", DEVICE_JAR).split()[0] != JAR_SHA256:
            raise RuntimeError("设备端 scrcpy server SHA-256 不匹配")
    scid = f"{secrets.randbits(31):08x}"
    port = None if native else adb.run("forward", "tcp:0", f"localabstract:scrcpy_{scid}")
    cmd = (f"CLASSPATH={shlex.quote(DEVICE_JAR)} exec app_process / com.genymobile.scrcpy.Server 5.0.1 "
           f"scid={scid} log_level=info audio=false control=false tunnel_forward=true send_dummy_byte=true "
           "new_display=540x1168/269 display_ime_policy=local vd_system_decorations=false vd_destroy_content=true "
           "video_bit_rate=250000 max_fps=1 cleanup=false power_off_on_close=false power_on=false stay_awake=false")
    process = None
    connection = None
    output = queue.Queue()
    observed = []
    try:
        launcher = ["/system/bin/sh", "-c", cmd] if native else ["adb", "-s", adb.serial, "shell", cmd]
        process = subprocess.Popen(launcher, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")

        def read_log():
            for line in process.stdout:
                output.put(line.strip())

        threading.Thread(target=read_log, daemon=True).start()
        connection = wait_until_connected(f"\0scrcpy_{scid}" if native else int(port), process)
        limit = time.monotonic() + timeout
        while time.monotonic() < limit:
            try:
                line = output.get(timeout=0.3)
            except queue.Empty:
                if process.poll() is not None:
                    break
                continue
            observed.append(line)
            match = re.search(r"New display: .*\(id=(\d+)\)", line)
            if match and int(match.group(1)) > 0:
                yield int(match.group(1))
                return
        raise RuntimeError("scrcpy 副屏启动失败: " + " / ".join(observed[-5:]))
    finally:
        if connection is not None:
            connection.close()
        if process is not None:
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                # Match only this session's randomly generated scrcpy ID on the phone.
                scoped = rf"ps -A -o PID,ARGS | awk '/com[.]genymobile[.]scrcpy[.]Server 5[.]0[.]1 scid={scid} / {{print $1}}'"
                with contextlib.suppress(RuntimeError, subprocess.TimeoutExpired):
                    listing = adb.command(scoped, timeout=3) if native else adb.run("shell", scoped, timeout=3)
                    for pid in listing.splitlines():
                        if pid.isdecimal():
                            adb.shell("kill", pid)
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=5)
            process.stdout.close()
        if port is not None:
            with contextlib.suppress(RuntimeError, subprocess.TimeoutExpired):
                adb.run("forward", "--remove", f"tcp:{port}")


def snapshot(adb, display, package):
    result = adb.shell("am", "broadcast", "-a", f"{COMPANION}.SNAPSHOT", "-n", RECEIVER,
                       "--ei", "display", str(display), "--es", "package", package)
    match = re.search(r'result=(\d+), data="([^"]*)"', result)
    if not match or match.group(1) != "0":
        raise RuntimeError("副屏控件读取失败: " + (match.group(2) if match else result.splitlines()[-1]))
    data = json.loads(base64.b64decode(match.group(2), validate=True))
    if data["display"] != display or data["package"] != package:
        raise RuntimeError("副屏快照身份不匹配")
    return data


def fill_official_field(adb, tree, node, value, *, guard=None, expected=None):
    if tree['package'] != OFFICIAL or tree['display'] <= 0 or not node['editable']:
        raise RuntimeError('rayneo_field_not_available')
    encoded = base64.b64encode(value.encode('utf-8')).decode('ascii')
    extras = []
    if guard is not None:
        if guard not in ('empty', 'equals', 'check_equals') or (expected is not None) != (guard in ('equals', 'check_equals')):
            raise ValueError('invalid field guard')
        extras += ['--es', 'guard', guard]
        if expected is not None:
            extras += ['--es', 'expected', base64.b64encode(expected.encode('utf-8')).decode('ascii')]
    if guard != 'check_equals':
        extras += ['--es', 'value', encoded]
    result = adb.shell('am', 'broadcast', '-a', f'{COMPANION}.FILL', '-n', RECEIVER,
                       '--ei', 'display', str(tree['display']), '--es', 'package', OFFICIAL,
                       '--ei', 'x', str(node['x']), '--ei', 'y', str(node['y']), *extras)
    # Ordered broadcasts may append a Bundle summary after the result data.
    last_line = result.rstrip().rsplit('\n', 1)[-1].strip().partition(', extras: ')[0]
    if guard:
        failure = re.fullmatch(r'(?:Broadcast completed:\s*)?result=1, data="(field_precondition_failed|'
                               r'field_not_unique|field_tree_incomplete|set_text_rejected|field_readback_unconfirmed)"',
                               last_line)
        if failure:
            raise RuntimeError('rayneo_' + failure[1])
    match = re.fullmatch(r'(?:Broadcast completed:\s*)?result=0, data="([A-Za-z0-9+/=]+)"', last_line)
    try:
        receipt = json.loads(base64.b64decode(match[1], validate=True)) if match else {}
    except (ValueError, UnicodeError):
        receipt = {}
    if not isinstance(receipt, dict):
        receipt = {}
    ok = receipt.get('matched') is True if guard == 'check_equals' else (
        receipt.get('changed') is True and (not guard or receipt.get('readback') is True))
    if not ok or (guard and receipt.get('display') != tree['display']):
        raise RuntimeError('rayneo_field_change_not_confirmed')


def note_picker(adb, display, filename):
    result = adb.shell('am', 'broadcast', '-a', f'{COMPANION}.NOTE_PICKER', '-n', RECEIVER,
                       '--ei', 'display', str(display), '--es', 'filename', filename)
    match = re.search(r'result=0, data="([A-Za-z0-9+/=]+)"', result)
    if not match:
        raise RuntimeError('rayneo_note_picker_unavailable')
    data = json.loads(base64.b64decode(match[1]))
    if data['display'] != display or 'picker_windows' not in data:
        raise RuntimeError('rayneo_note_picker_unavailable')
    return data


VIEWS = {"recall": ("desc", "回忆"), "recording": ("id", "feature_card_click_recording")}
OFFICIAL = "com.rayneo.venus.pub"


def tap_node(adb, tree, node):
    if tree["display"] <= 0:
        raise RuntimeError("副屏未创建")
    if not (0 <= node["x"] < 540 and 0 <= node["y"] < 1168):
        raise RuntimeError("控件落在副屏范围之外")
    adb.shell("input", "-d", str(tree["display"]), "tap", str(node["x"]), str(node["y"]))


def tap_selector(adb, tree, field, value):
    matches = [node for node in tree["nodes"] if node[field] == value and node["clickable"]]
    if len(matches) != 1:
        raise RuntimeError("副屏目标控件未唯一匹配")
    tap_node(adb, tree, matches[0])


def tap_label(adb, tree, label):
    nodes = tree["nodes"]
    buttons = set()
    for index, node in enumerate(nodes):
        if label not in (node["text"], node["desc"]):
            continue
        while index >= 0:
            node = nodes[index]
            if node["clickable"]:
                buttons.add(index)
                break
            parent = node["parent"]
            if not 0 <= parent < index:
                break
            index = parent
    if len(buttons) != 1:
        raise RuntimeError("副屏按钮标签未唯一匹配")
    tap_node(adb, tree, nodes[buttons.pop()])


def official_panel(adb, tree, panel):
    if tree["package"] != OFFICIAL:
        raise RuntimeError("该操作需要雷鸟官方 App")
    if any(node['desc'] == '待办' and not node['clickable'] for node in tree['nodes']):
        back = [n for n in tree['nodes'] if n['class'] == 'android.widget.Button' and n['clickable']
                and n['x'] < 112 and n['y'] <= 95]
        if len(back) != 1:
            raise RuntimeError('rayneo_todo_back_not_available')
        tap_node(adb, tree, back[0])
        for _ in range(5):
            time.sleep(0.4)
            tree = snapshot(adb, tree['display'], OFFICIAL)
            if any(n['desc'] == '眼镜' and n['clickable'] for n in tree['nodes']):
                break
    control = "feature_card_click_teleprompter" if panel == "teleprompter" else None
    if control and any(n['id'] == 'teleprompter_create_document_cancel' and n['clickable'] for n in tree['nodes']):
        tap_selector(adb, tree, 'id', 'teleprompter_create_document_cancel')
        for _ in range(6):
            time.sleep(0.4)
            tree = snapshot(adb, tree['display'], OFFICIAL)
            if any(n['id'] == 'teleprompter_list_back' or n['desc'] == '眼镜' for n in tree['nodes']):
                break
    if control and any(n["id"] == "teleprompter_list_back" for n in tree["nodes"]):
        return tree
    def match(snapshot):
        return [n for n in snapshot["nodes"] if n["clickable"] and
                (n["id"] == control if control else n["desc"].startswith("通知设置\n"))]

    if not any(node["id"] == "device_management_open_panel" for node in tree["nodes"]):
        tabs = [n for n in tree["nodes"] if n["desc"] == "眼镜" and n["clickable"] and n["y"] >= 1000]
        if len(tabs) != 1:
            raise RuntimeError("未找到雷鸟官方眼镜页")
        tap_node(adb, tree, tabs[0])
        time.sleep(0.7)
        tree = snapshot(adb, tree["display"], OFFICIAL)
    for _ in range(3):
        if match(tree):
            break
        adb.shell("input", "-d", str(tree["display"]), "swipe", "264", "970", "264", "440", "350")
        time.sleep(0.55)
        tree = snapshot(adb, tree["display"], OFFICIAL)
    matches = match(tree)
    if len(matches) != 1:
        raise RuntimeError("未唯一找到官方 App 功能入口")
    tap_node(adb, tree, matches[0])
    time.sleep(0.85)
    return snapshot(adb, tree["display"], OFFICIAL)


def official_todos(adb, tree):
    if tree['display'] <= 0 or tree['package'] != OFFICIAL:
        raise RuntimeError('rayneo_official_virtual_display_required')
    if any(node['desc'] == '待办' and not node['clickable'] for node in tree['nodes']):
        return tree
    if any(n['id'] == 'teleprompter_list_back' and n['clickable'] for n in tree['nodes']):
        tap_selector(adb, tree, 'id', 'teleprompter_list_back')
        time.sleep(0.8)
        tree = snapshot(adb, tree['display'], OFFICIAL)
    if any(node['desc'] == '回忆' and node['clickable'] for node in tree['nodes']):
        tap_selector(adb, tree, 'desc', '回忆')
    for _ in range(7):
        cards = [node for node in tree['nodes'] if node['desc'].splitlines()[:1] == ['待办'] and node['clickable']]
        if len(cards) == 1:
            break
        time.sleep(0.4)
        tree = snapshot(adb, tree['display'], OFFICIAL)
    if len(cards) != 1:
        raise RuntimeError('rayneo_todo_card_not_found')
    tap_node(adb, tree, cards[0])
    for _ in range(8):
        time.sleep(0.4)
        tree = snapshot(adb, tree['display'], OFFICIAL)
        if any(node['desc'] == '待办' and not node['clickable'] for node in tree['nodes']):
            return tree
    raise RuntimeError('rayneo_todo_page_not_observed')


def inspect(adb, jar, package, private_output=None, view=None, record_title=None, tap_labels=(), settle=0,
            back=0, tap_ids=(), scroll=0, panel=None):
    initial = top_activities(adb).get(0)
    if initial and initial.split("/")[0] == package:
        raise RuntimeError("目标 App 正在主屏前台，请先切换到主屏其他应用")
    with virtual_display(adb, jar) as display:
        started = adb.shell("am", "start", "-W", "--display", str(display), "-n", APPS[package])
        if "Status: ok" not in started:
            raise RuntimeError(f"无法启动副屏 App: {started}")
        for _ in range(5):
            tree = snapshot(adb, display, package)
            if tree["nodes"]:
                break
            time.sleep(0.5)
        for _ in range(back):
            adb.shell("input", "-d", str(display), "keyevent", "KEYCODE_BACK")
            time.sleep(0.6)
            tree = snapshot(adb, display, package)
        if view:
            tap_selector(adb, tree, *VIEWS[view])
            time.sleep(1.0)
            tree = snapshot(adb, display, package)
        if panel:
            tree = official_panel(adb, tree, panel)
        if record_title:
            entries = [node for node in tree["nodes"]
                       if node["id"] == "session_item_title" and node["desc"] == record_title]
            if len(entries) != 1 or entries[0]["parent"] < 0:
                raise RuntimeError("当前列表未唯一匹配录音标题")
            button_index = entries[0]["parent"]
            button = tree["nodes"][button_index]
            group_index = button["parent"]
            if not button["clickable"] or not 0 <= group_index < button_index \
                    or tree["nodes"][group_index]["id"] != "session_item":
                raise RuntimeError("录音控件结构已变化")
            tap_node(adb, tree, button)
            time.sleep(1.4)
            tree = snapshot(adb, display, package)
        for label in tap_labels:
            tap_label(adb, tree, label)
            time.sleep(0.8)
            tree = snapshot(adb, display, package)
        for control in tap_ids:
            tap_selector(adb, tree, "id", control)
            time.sleep(0.8)
            tree = snapshot(adb, display, package)
        for _ in range(scroll):
            adb.shell("input", "-d", str(display), "swipe", "264", "970", "264", "440", "350")
            time.sleep(0.55)
            tree = snapshot(adb, display, package)
        if settle:
            time.sleep(settle)
            tree = snapshot(adb, display, package)
        current = top_activities(adb)
        if not tree["nodes"] or current.get(display, "").split("/")[0] != package:
            raise RuntimeError("副屏未观察到目标 App 的前台 Activity 与控件")
        if private_output is not None:
            private_output.write_text(json.dumps(tree, ensure_ascii=False, indent=2), encoding="utf-8")
    after = top_activities(adb)
    display_ids = adb.shell("cmd", "display", "get-displays", "-i").split()
    if str(display) in display_ids:
        raise RuntimeError("副屏会话结束后未释放显示设备")
    report = {"display": display, "package": package, "windows": tree["windows"], "nodes": len(tree["nodes"]),
              "main_observed": initial is not None,
              "main_before": initial, "main_during": current.get(0), "main_after": after.get(0), "released": True}
    print(json.dumps(report, ensure_ascii=False))
    if initial != current.get(0) or initial != after.get(0):
        raise RuntimeError("主屏 Activity 一致性未通过")
    return tree


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True)
    parser.add_argument("--jar", type=Path, required=True)
    parser.add_argument("--apk", type=Path, required=True)
    parser.add_argument("--package", choices=APPS, default="com.rayneo.venus.pub")
    parser.add_argument("--private-output", type=Path)
    parser.add_argument("--view", choices=VIEWS)
    parser.add_argument("--record-title", help="在回忆列表中精确匹配只读记录")
    parser.add_argument("--tap-label", action="append", default=[], help="精确点击此副屏内的可见控件标签")
    parser.add_argument("--settle", type=int, choices=range(0, 16), default=0)
    parser.add_argument("--back", type=int, choices=(0, 1, 2), default=0)
    parser.add_argument("--tap-id", action="append", default=[])
    parser.add_argument("--scroll", type=int, choices=(0, 1, 2, 3), default=0)
    parser.add_argument("--panel", choices=("teleprompter", "notifications"))
    args = parser.parse_args()
    if args.record_title and (args.view not in (None, "recall") or args.package != "com.rayneo.venus.pub"):
        parser.error("--record-title 需要雷鸟官方 App 的回忆页")
    try:
        adb = Adb(args.serial)
        enable(adb, args.apk)
        inspect(adb, args.jar, args.package, args.private_output,
                "recall" if args.record_title else args.view, args.record_title, args.tap_label, args.settle,
                args.back, args.tap_id, args.scroll, args.panel)
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
