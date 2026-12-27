#!/bin/sh
set -e

# Support homelab NAS bind mounts & hardware accelerators cleanly:
# - When started as root (default Docker), ensure writable config/output/cache dirs are owned by
#   PUID:PGID (default 10001:10001) and drop root privileges before exec'ing the service.
# - Preserves non-root supplementary hardware groups (e.g. render/video via Docker group_add,
#   plus any /dev/accel/* or /dev/dri/renderD* device group) so Intel NPU/iGPU acceleration works
#   cleanly as non-root PUID:PGID.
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
    CACHE_BASE="${CACHE_DIR:-/data/media/manga/cache}"
    OV_CACHE="${KOMAPRESS_OV_CACHE_DIR:-${CACHE_BASE}/.ov_cache}"
    for d in "${CONFIG_DIR:-/config}" "$OUT_DIR" "$CACHE_BASE" "$OV_CACHE" "${MANUAL_DIR:-/data/media/manga/manual}"; do
        mkdir -p "$d" 2>/dev/null || true
        chown "$PUID:$PGID" "$d" 2>/dev/null || true
    done
    # Ensure existing SQLite DB/WAL & secret files in CONFIG_DIR are readable/writable by PUID:PGID
    chown -R "$PUID:$PGID" "${CONFIG_DIR:-/config}" 2>/dev/null || true

    exec python3 -c '
import glob, os, sys
gid = int(sys.argv[1])
uid = int(sys.argv[2])
cmd = sys.argv[3:]
keep_gids = {g for g in os.getgroups() if g != 0}
for dev in glob.glob("/dev/accel/accel*") + glob.glob("/dev/dri/renderD*"):
    try:
        st = os.stat(dev)
        if st.st_gid != 0:
            keep_gids.add(st.st_gid)
    except OSError:
        pass
keep_gids.discard(gid)
os.setgroups(sorted(keep_gids))
os.setgid(gid)
os.setuid(uid)
os.execvp(cmd[0], cmd)
' "$PGID" "$PUID" "$@"
fi

exec "$@"
