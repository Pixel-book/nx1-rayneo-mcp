#!/system/bin/sh

module_dir=$1
termux_python=${NX1_TERMUX_PREFIX:-/data/data/com.termux/files/usr}/bin/python
child=
trap '[ -z "$child" ] || kill "$child" 2>/dev/null; exit 0' HUP INT TERM
while [ ! -e "$module_dir/disable" ] && [ ! -e "$module_dir/remove" ]; do
    if [ -x "$termux_python" ]; then
        PYTHONDONTWRITEBYTECODE=1 "$termux_python" "$module_dir/records.py" &
        child=$!
        wait "$child"
        child=
    fi
    sleep 20
done
