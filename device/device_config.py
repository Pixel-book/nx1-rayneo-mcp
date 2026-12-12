# SPDX-License-Identifier: Apache-2.0
"""Operator-supplied local configuration, never accepted from HTTP requests."""
import os
from pathlib import Path, PurePosixPath


def directory(name, default):
    raw = os.environ.get(name, default)
    value = Path(raw)
    if not value.is_absolute() and not PurePosixPath(raw).is_absolute():
        raise ValueError(name + '_must_be_absolute')
    return value


STATE_DIR = directory('NX1_STATE_DIR', '/data/adb/android-device-mcp')
APP_DATA = directory('NX1_RAYNEO_APP_DATA', '/data/user/0/com.rayneo.venus.pub')
APP_FLUTTER = APP_DATA / 'app_flutter'
TOKEN_FILE = directory('NX1_RECORDS_TOKEN_FILE', (STATE_DIR / 'records-token').as_posix())
SCRCPY_SERVER = directory('NX1_SCRCPY_SERVER', (STATE_DIR / 'scrcpy-server-v5.0.1.jar').as_posix())
RECORDS_PORT = int(os.environ.get('NX1_RECORDS_PORT', '8830'))
if not 1 <= RECORDS_PORT <= 65535:
    raise ValueError('NX1_RECORDS_PORT_invalid')
