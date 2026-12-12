# SPDX-License-Identifier: Apache-2.0
"""Compile the included public libmdbx C source on Android/Termux or Linux."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cc', default=os.environ.get('CC', 'clang'))
    parser.add_argument('--output', type=Path, default=ROOT / 'lifelog_lib/libmdbx.so')
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    command = [args.cc, '-O1', '-DNDEBUG=1', '-DMDBX_BUILD_SHARED_LIBRARY=1',
               '-fPIC', '-shared', '-pthread', str(ROOT / 'third_party/libmdbx/mdbx.c'),
               '-o', str(args.output)]
    subprocess.run(command, check=True)
    print(json.dumps({'output': str(args.output), 'sha256': hashlib.sha256(args.output.read_bytes()).hexdigest()}))


if __name__ == '__main__':
    main()
