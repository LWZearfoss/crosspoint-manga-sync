#!/bin/sh
set -e

# Support homelab NAS bind mounts cleanly:
# - When started as root (default Docker), ensure writable config/output/cache dirs are owned by
#   PUID:PGID (default 10001:10001) and drop root privileges before exec'ing the service.
# - When started already non-root (e.g. `docker run --user 1000:1000`), exec directly.
if [ "$(id -u)" = "0" ]; then
    PUID="${PUID:-10001}"
    PGID="${PGID:-10001}"
    case "$PUID" in
        ''|*[!0-9]*) echo "Invalid PUID: $PUID" >&2; exit 1 ;;
    esac
    case "$PGID" in
        ''|*[!0-9]*) echo "Invalid PGID: $PGID" >&2; exit 1 ;;
    esac

    OUT_DIR="${OUTPUT_DIR:-${XTCH_DIR:-/data/media/manga/xtc}}"
    for d in "${CONFIG_DIR:-/config}" "$OUT_DIR" "${CACHE_DIR:-/data/media/manga/cache}" "${MANUAL_DIR:-/data/media/manga/manual}"; do
        mkdir -p "$d" 2>/dev/null || true
        chown "$PUID:$PGID" "$d" 2>/dev/null || true
    done
    # Ensure existing SQLite DB/WAL & secret files in CONFIG_DIR are readable/writable by PUID:PGID
    chown -R "$PUID:$PGID" "${CONFIG_DIR:-/config}" 2>/dev/null || true

    exec python3 -c '
import os, sys
gid = int(sys.argv[1])
uid = int(sys.argv[2])
cmd = sys.argv[3:]
os.setgroups([])
os.setgid(gid)
os.setuid(uid)
os.execvp(cmd[0], cmd)
' "$PGID" "$PUID" "$@"
fi

exec "$@"
