# SPDX-License-Identifier: Apache-2.0
"""Passive BLUEFOX Android 15 Bluetooth observation. Return counts and states only."""

import re
import subprocess
import time
from threading import Lock


OFFICIAL = "com.rayneo.venus.pub"
MAC = r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}"
PKG = re.escape(OFFICIAL)
READ_LOCK = Lock()


def current_associations(info):
    if not re.search(r"(?m)^Companion Device Associations:", info):
        return None
    entries = []
    for line in info.splitlines():
        if not line.lstrip().startswith("Association{") or f"mPackageName='{OFFICIAL}'" not in line:
            continue
        if not re.search(r"\bmUserId=0[,}]", line):
            continue
        if "mRevoked=true" in line or "mPending=true" in line:
            continue
        if not ("mRevoked=false" in line and "mPending=false" in line):
            return None
        identifier = re.search(r"\bmId=(\d+)[,}]", line)
        address = re.search(r"\bmDeviceMacAddress=(" + MAC + r")[,}]", line)
        if not identifier or not address:
            return None
        entries.append((identifier[1], address[1].upper()))
    return entries


def companion_links(info):
    match = re.search(r"(?ms)^  Connected Bluetooth Devices:([^\n]*)\n(.*?)^  Nearby BLE Devices:", info)
    if not match:
        return None
    entries = set()
    for line in (match[1] + "\n" + match[2]).splitlines():
        if not line.strip() or line.strip() in ("<empty>", "<none>"):
            continue
        row = re.fullmatch(r"\s*id=(\d+), addr=(" + MAC + r"), pkg=u(\d+)/([\w.]+)\s*", line)
        if not row:
            return None
        if row[3] == "0" and row[4] == OFFICIAL:
            entries.add((row[1], row[2].upper()))
    return entries


def gatt_client(info):
    section = re.search(r"(?ms)^GATT Client Map\s*\n(.*?)^GATT Server Map\s*$", info)
    if not section or not re.search(r"(?m)^  Entries: \d+[ \t]*$", section[1]):
        return None
    if section[1].strip() == "Entries: 0":
        return []
    rows = list(re.finditer(r"(?m)^  " + PKG + r" \(([^)]+)\)[ \t]*$", section[1]))
    if len(rows) != 1 or rows[0][1] != "Registered":
        return None
    # Scan reports can contain addresses. Only the counted records following Connections are current.
    tail = section[1][rows[0].end():]
    block = re.split(r"(?m)^  [\w.:]+ \([^()\n]+\)[ \t]*$", tail, maxsplit=1)[0]
    counts = list(re.finditer(r"(?m)^  Connections: (\d+)[ \t]*$", block))
    if len(counts) != 1:
        return None
    records = []
    for line in block[counts[0].end():].lstrip("\n").splitlines():
        if not line.startswith("    "):
            break
        entry = re.search(r" : (" + MAC + r") \([^)]+\)[ \t]*$", line)
        if not entry:
            return None
        records.append(entry[1].upper())
    return records if len(records) == int(counts[0][1]) else None


def bonded_addresses(info):
    section = re.search(r"(?m)^  Bonded devices:[ \t]*\n((?:    [^\n]+\n)*)", info)
    if not section:
        return None
    addresses = set()
    for line in section[1].splitlines():
        hit = re.fullmatch(r"    (" + MAC + r") \[[^\]]+\].*", line)
        if not hit:
            return None
        addresses.add(hit[1].upper())
    return addresses


def parse_glasses_status(bluetooth, companion):
    bluetooth, companion = bluetooth.replace("\r", ""), companion.replace("\r", "")
    assoc = current_associations(companion)
    links, clients, paired = companion_links(companion), gatt_client(bluetooth), bonded_addresses(bluetooth)
    data = {"connection": "unknown", "active_associations": len(assoc) if assoc is not None else None,
            "bonded": None, "companion_connected": None, "gatt_connected": None,
            "official_gatt_connections": len(clients) if clients is not None else None,
            "identity_source": None}
    if assoc is None or len(assoc) != 1:
        return data
    identity = assoc[0]
    data.update(identity_source="unique_official_companion_association",
                bonded=identity[1] in paired if paired is not None else None,
                companion_connected=identity in links if links is not None else None,
                gatt_connected=identity[1] in clients if clients is not None else None)
    if data["bonded"] is True and data["companion_connected"] is True and data["gatt_connected"] is True:
        data["connection"] = "connected"
    elif data["companion_connected"] is False and data["gatt_connected"] is False:
        data["connection"] = "no_current_link_observed"
    return data


def read_glasses_status():
    def read(service):
        try:
            result = subprocess.run(["/system/bin/dumpsys", "-t", "2", service], stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, timeout=3, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return ""
        if result.returncode or len(result.stdout) > 2_000_000:
            return ""
        return result.stdout.decode("utf-8", "replace")

    if not READ_LOCK.acquire(blocking=False):
        return {"connection": "unknown", "reason": "check_in_progress", "glasses_confirmation": "unobserved"}
    try:
        result = parse_glasses_status(read("bluetooth_manager"), read("companiondevice"))
        result.update(observed_at_ms=time.time_ns() // 1_000_000, glasses_confirmation="unobserved")
        return result
    finally:
        READ_LOCK.release()
