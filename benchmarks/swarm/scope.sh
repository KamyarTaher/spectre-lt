#!/usr/bin/env bash
# Start an ephemeral top-level slice. Nothing is written to systemd's unit directories.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
[[ $EUID != 0 ]] || { echo 'Run as a regular user with sudo access' >&2; exit 1; }
name=slt$(tr -d - < /proc/sys/kernel/random/uuid)
slice=$name.slice
stop_slice() {
    trap - EXIT
    trap '' HUP TERM INT
    sudo -n systemctl stop "$slice"
}
trap 'exit 130' HUP TERM INT
# A high relative weight only matters when the host is busy. Bound the entire
# experiment to six CPUs' worth of time and give other workloads I/O priority.
sudo -n busctl call org.freedesktop.systemd1 /org/freedesktop/systemd1 \
    org.freedesktop.systemd1.Manager StartTransientUnit 'ssa(sv)a(sa(sv))' \
    "$slice" fail 6 CPUWeight t 10000 CPUQuotaPerSecUSec t 6000000 \
    CPUQuotaPeriodUSec t 10000 IOWeight t 10 MemoryMax t 8589934592 MemorySwapMax t 0 0 >/dev/null
trap stop_slice EXIT
sudo -n systemd-run --scope --quiet --collect --unit="$name.scope" --slice="$slice" \
    setpriv --reuid="$(id -u)" --regid="$(id -g)" --init-groups --reset-env \
    env SWARM_SLICE="$slice" TMPDIR="${TMPDIR:-/tmp}" OUT="${OUT:-}" ROUNDS="${ROUNDS:-4}" \
    FRAME_MEDIA="${FRAME_MEDIA:-}" TORRSERVER="${TORRSERVER:-}" STREAM_ONLY="${STREAM_ONLY:-0}" \
    ionice -c 2 -n 7 bash "$here/run.sh" --scoped "$@"
