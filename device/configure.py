# SPDX-License-Identifier: Apache-2.0
"""Create local root-owned configuration; print paths only, never credentials."""
import argparse
import json
import os
from pathlib import Path
import re
import secrets


def configure(state, host, port):
    state = Path(state)
    if not state.is_absolute() or state.is_symlink() or state.resolve() != state:
        raise ValueError('state_directory_invalid')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,252}', host) or not 1 <= port <= 65535:
        raise ValueError('relay_target_invalid')
    state.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(state, 0o700)
    token = state / 'records-token'
    if token.is_symlink():
        raise ValueError('credential_path_invalid')
    if token.exists():
        if not re.fullmatch(r'[A-Za-z0-9_-]{43,96}', token.read_text('ascii').strip()):
            raise ValueError('existing_credential_invalid')
    else:
        fd = os.open(token, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='ascii') as stream:
            stream.write(secrets.token_urlsafe(32) + '\n')
    os.chmod(token, 0o600)
    target = state / 'relay-target'
    wanted = host + ' ' + str(port) + '\n'
    if target.is_symlink():
        raise ValueError('relay_target_path_invalid')
    if target.exists():
        if target.read_text('ascii') != wanted:
            raise ValueError('existing_relay_target_differs')
    else:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='ascii') as stream:
            stream.write(wanted)
    return {'state_dir': str(state), 'credential_file': str(token),
            'relay_target_file': str(target), 'credentials_printed': False,
            'ssh_key_and_verified_known_hosts_required': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir', type=Path, default=Path('/data/adb/android-device-mcp'))
    parser.add_argument('--relay-host', required=True)
    parser.add_argument('--relay-port', required=True, type=int)
    args = parser.parse_args()
    print(json.dumps(configure(args.state_dir, args.relay_host, args.relay_port)))


if __name__ == '__main__':
    main()
