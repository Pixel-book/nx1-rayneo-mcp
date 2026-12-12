"""Render reviewable systemd templates. Does not install/start services or contact devices."""
import argparse
from pathlib import Path, PurePosixPath
import re

ROOT = Path(__file__).resolve().parent

def posix_path(value):
    if not re.fullmatch(r'/[A-Za-z0-9_./-]+', value) or '..' in PurePosixPath(value).parts:
        raise ValueError('absolute_plain_path_required')
    return str(PurePosixPath(value))

def render(destination, *, app_root, config_root, data_root, runtime_root, user):
    if not re.fullmatch('[a-z_][a-z0-9_-]{0,30}', user):
        raise ValueError('invalid_service_user')
    values = dict(APP_ROOT=posix_path(app_root), CONFIG_ROOT=posix_path(config_root),
                  DATA_ROOT=posix_path(data_root), RUNTIME_ROOT=posix_path(runtime_root), USER=user)
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    results = []
    for source in sorted((ROOT / 'systemd').glob('*.in')):
        text = source.read_text('utf8')
        for key, value in values.items():
            text = text.replace('@'+key+'@', value)
        if re.search('@[A-Z_]+@', text):
            raise ValueError('unresolved_template')
        target = destination / source.stem
        target.write_text(text, encoding='utf8', newline='\n')
        results.append(target.name)
    return results

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT/'generated')
    parser.add_argument('--app-root', default='/opt/android-device-mcp')
    parser.add_argument('--config-root', default='/etc/android-device-mcp')
    parser.add_argument('--data-root', default='/var/lib/android-device-mcp')
    parser.add_argument('--runtime-root', default='/run/android-device-mcp')
    parser.add_argument('--user', default='android-device-mcp')
    args = vars(parser.parse_args());destination = args.pop('output')
    print('\n'.join(render(destination, **args)))
