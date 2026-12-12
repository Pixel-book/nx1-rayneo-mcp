#!/system/bin/sh

umask 077
module_dir=${0%/*}
if [ -r "$module_dir/device.env" ]; then
    set -a
    . "$module_dir/device.env"
    set +a
fi
state=${NX1_STATE_DIR:-/data/adb/android-device-mcp}
export NX1_STATE_DIR="$state"
termux_prefix=${NX1_TERMUX_PREFIX:-/data/data/com.termux/files/usr}
ssh="$termux_prefix/bin/ssh"
token_file=${NX1_RECORDS_TOKEN_FILE:-$state/records-token}
relay_user=${NX1_RELAY_USER:-nx1-mcp-tunnel}
relay_arc_port=${NX1_RELAY_ARC_PORT:-38180}
relay_records_port=${NX1_RELAY_RECORDS_PORT:-38182}
arc_port=${NX1_ARC_PORT:-8080}
records_port=${NX1_RECORDS_PORT:-8830}
case "$relay_user" in ''|*[!a-zA-Z0-9_-]*) exit 1 ;; esac
for port in "$relay_arc_port" "$relay_records_port" "$arc_port" "$records_port"; do
    case "$port" in ''|*[!0-9]*) exit 1 ;; esac
    [ "$port" -ge 1 ] && [ "$port" -le 65535 ] || exit 1
done
pidfile="$state/service.pid"
mkdir -p "$state"
if [ -r "$pidfile" ]; then
    read -r previous < "$pidfile"
    case "$previous" in
        ''|*[!0-9]*) ;;
        *) if kill -0 "$previous" 2>/dev/null && grep -qF "$module_dir/service.sh" "/proc/$previous/cmdline"; then exit 0; fi ;;
    esac
fi
printf '%s\n' "$$" > "$pidfile"
child=
records_child=
cleanup() {
    [ -z "$child" ] || kill "$child" 2>/dev/null
    [ -z "$records_child" ] || kill "$records_child" 2>/dev/null
    rm -f "$pidfile"
}
trap 'cleanup; exit 0' INT TERM HUP

if [ -r "$module_dir/records.py" ] && [ -r "$token_file" ]; then
    sh "$module_dir/records-service.sh" "$module_dir" >> "$state/records.log" 2>&1 &
    records_child=$!
fi

delay=3
while [ ! -e "$module_dir/disable" ] && [ ! -e "$module_dir/remove" ]; do
    if [ ! -x "$ssh" ] || [ ! -r "$state/id_ed25519" ] || [ ! -r "$state/known_hosts" ]; then
        sleep 15
        continue
    fi
    relay_host=
    relay_port=
    if [ -r "$state/relay-target" ]; then
        read -r relay_host relay_port < "$state/relay-target"
    fi
    case "$relay_host" in ''|*[!a-zA-Z0-9.-]*) sleep 30; continue ;; esac
    case "$relay_port" in ''|*[!0-9]*) sleep 30; continue ;; esac
    if [ "$relay_port" -lt 1 ] || [ "$relay_port" -gt 65535 ]; then
        sleep 30
        continue
    fi
    started=$(date +%s)
    "$ssh" -F /dev/null -N -T -p "$relay_port" -l "$relay_user" -i "$state/id_ed25519" \
        -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes \
        -o UserKnownHostsFile="$state/known_hosts" -o GlobalKnownHostsFile=/dev/null \
        -o HostKeyAlgorithms=ssh-ed25519 -o UpdateHostKeys=no -o ForwardAgent=no \
        -o ExitOnForwardFailure=yes -o ConnectTimeout=10 -o ServerAliveInterval=25 -o ServerAliveCountMax=2 \
        -R "127.0.0.1:$relay_arc_port:127.0.0.1:$arc_port" -R "127.0.0.1:$relay_records_port:127.0.0.1:$records_port" "$relay_host" \
        2> "$state/last-ssh-error.log" &
    child=$!
    wait "$child"
    child=
    [ $(( $(date +%s) - started )) -lt 90 ] || delay=3
    sleep "$delay"
    delay=$(( delay * 2 ))
    [ "$delay" -lt 30 ] || delay=30
done
cleanup
