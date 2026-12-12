"""Run isolated synthetic tests, without importing a host's deployment configuration."""
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT / 'app'), str(ROOT / 'tests'), str(ROOT.parent / 'device')]

if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='android-mcp-public-tests-') as directory:
        for key, name in [('NX1_CONFIG_ROOT','config'), ('NX1_DATA_ROOT','data'), ('NX1_RUNTIME_ROOT','run')]:
            path = Path(directory) / name
            path.mkdir(mode=0o700)
            os.environ[key] = str(path)
        os.environ['NX1_PUBLIC_URL'] = 'https://example.invalid/android-device'
        suite = unittest.defaultTestLoader.discover(str(ROOT / 'tests'))
        result = unittest.TextTestRunner(verbosity=1).run(suite)
        raise SystemExit(not result.wasSuccessful())
