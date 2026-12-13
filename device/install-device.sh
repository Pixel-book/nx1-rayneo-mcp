#!/system/bin/sh
# SPDX-License-Identifier: Apache-2.0
# Run locally on the owner-controlled Android device as root. Fresh install only.
set -eu
source_dir=$(cd "$(dirname "$0")" && pwd)
target=${1:-/data/adb/modules/android_device_mcp}
[ "$(id -u)" = 0 ] || { echo 'root_required' >&2; exit 1; }
case "$target" in /data/adb/modules/*) ;; *) echo 'invalid_module_path' >&2; exit 1 ;; esac
module_name=${target#/data/adb/modules/}
case "$module_name" in ''|*[!a-zA-Z0-9_-]*) echo 'invalid_module_path' >&2; exit 1 ;; esac
[ ! -e "$target" ] || { echo 'existing_install_not_overwritten' >&2; exit 1; }
[ -f "$source_dir/device.env" ] || { echo 'copy_and_edit_device.env.example_first' >&2; exit 1; }
[ -f "$source_dir/lifelog_lib/libmdbx.so" ] || { echo 'build_mdbx.py_required' >&2; exit 1; }
for file in records.py offline_readers.py offline_lifelog.py offline_lifelog_store.py offline_captions.py offline_caption_store.py local_todo_sync.py device_config.py official_android.py plain_todo.py nx1_display.py nx1_arc.py device_diagnostics.py glasses_status.py lifelog_mdbx.py rayneo_lifelog.py rayneo_todo_cache.py rayneo_todo_feed.py service.sh records-service.sh module.prop; do
    [ -f "$source_dir/$file" ] && [ ! -L "$source_dir/$file" ] || exit 1
done
umask 077
mkdir "$target"
for file in records.py offline_readers.py offline_lifelog.py offline_lifelog_store.py offline_captions.py offline_caption_store.py local_todo_sync.py device_config.py official_android.py plain_todo.py nx1_display.py nx1_arc.py device_diagnostics.py glasses_status.py lifelog_mdbx.py rayneo_lifelog.py rayneo_todo_cache.py rayneo_todo_feed.py service.sh records-service.sh module.prop device.env; do
    cp "$source_dir/$file" "$target/$file"
done
mkdir "$target/lifelog_lib"
cp "$source_dir/lifelog_lib/libmdbx.so" "$target/lifelog_lib/libmdbx.so"
chmod 700 "$target/service.sh" "$target/records-service.sh"
echo "installed_without_starting: $target"
