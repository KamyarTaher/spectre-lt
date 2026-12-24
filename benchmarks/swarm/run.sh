#!/usr/bin/env bash
# Run as a regular user. Privileges are required for the slice and network namespaces.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
if [[ ${1:-} != --scoped ]]; then
    exec bash "$here/scope.sh" "$@"
fi
shift
[[ ${SWARM_SLICE:-} =~ ^slt[0-9a-f]{32}\.slice$ ]]
grep -qF "0::/$SWARM_SLICE/" /proc/self/cgroup
[[ $(<"/sys/fs/cgroup/$SWARM_SLICE/memory.max") == 8589934592 ]]
[[ $(<"/sys/fs/cgroup/$SWARM_SLICE/memory.swap.max") == 0 ]]
# bytes (default) measures ranges. The others measure a decoded frame.
# With OTHERS, a list of names from benchmarks/others/tools.py, those programs are measured instead. OUT is a folder then.
profile=${1:-bytes}
seeds=$here/seeds.txt line=300mbit buffer=4000
case $profile in
    bytes) out=${OUT:-swarm.json} ;;
    thin|busy|home|real)
        command -v ffmpeg >/dev/null
        command -v ffprobe >/dev/null
        out=${OUT:-frames-$profile.json}
        if [[ $profile == real ]]; then
            [[ ${SIZES:-0.25} == 0.25 ]] || { echo 'real uses 0.25 MiB pieces' >&2; exit 2; }
            SIZES=0.25
        fi
        if [[ $profile == thin ]]; then seeds=$here/thin.txt; fi
        # The fourteen seeds behind a home line they can fill, with 100 ms of buffer in the router.
        if [[ $profile == home || $profile == real ]]; then line=40mbit; buffer=340; fi
        ;;
    *) echo 'Usage: run.sh [bytes|busy|thin|home|real]' >&2; exit 2 ;;
esac
binary=${TORRSERVER:-}
if [[ -n $binary ]]; then
    binary=$(realpath "$binary")
    test -x "$binary"
fi
[[ $EUID != 0 ]] || { echo "Run as a regular user with sudo access" >&2; exit 1; }
if [[ $STREAM_ONLY == 1 && ( -z $binary || $profile == bytes ) ]]; then
    echo 'STREAM_ONLY=1 requires thin, busy, home or real and TORRSERVER' >&2
    exit 2
fi
sudo -n true
work=$(mktemp -d "${TMPDIR:-/tmp}/slt.XXXXXXXX")
names=()
teardown() {
    for ns in "${names[@]}"; do
        sudo -n ip netns pids "$ns" | xargs -r kill -KILL 2>/dev/null || true
        sudo -n ip netns del "$ns"
    done
    wait 2>/dev/null
    names=()
}
cleanup() {
    trap - EXIT
    trap '' INT TERM HUP
    set +e
    teardown
    rm -rf -- "$work"
}
trap cleanup EXIT
trap 'exit 130' INT TERM HUP

new_ns() {
    # Finish recording ownership before handling an interrupt.
    local interrupted=0
    trap 'interrupted=1' INT TERM HUP
    sudo -n ip netns add "$1"
    names+=("$1")
    trap 'exit 130' INT TERM HUP
    if (( interrupted )); then exit 130; fi
    sudo -n ip -n "$1" link set lo up
}
inside() {
    local ns=$1
    shift
    # ip netns exec mounts a new /sys, without the cgroup files the pressure records come from.
    # shellcheck disable=SC2016
    sudo -n ip netns exec "$ns" sh -c 'mount -t cgroup2 none /sys/fs/cgroup && exec "$@"' sh \
        setpriv --reuid="$(id -u)" --regid="$(id -g)" --init-groups \
        env HOME="$work" TMPDIR="$work" SWARM_SLICE="$SWARM_SLICE" STREAM_ONLY="$STREAM_ONLY" \
        OTHERS="$OTHERS" TOOLS="$TOOLS" WARM="$WARM" SPECTRE="$work/head" \
        ionice -c 2 -n 7 python3 -B "$@"
}
node() {
    local ns=$prefix$1
    new_ns "$ns"
    sudo -n ip link add v0 netns "$ns" type veth peer name "p$1" netns "$hub"
    sudo -n ip -n "$ns" addr add "$2/24" dev v0
    sudo -n ip -n "$ns" link set v0 up
    sudo -n ip -n "$hub" link set "p$1" master br0 up
}
setup() {
    local prefix="${work##*/}-$1-" dir=$work/$1
    local hub=${prefix}hub
    mkdir "$dir"
    new_ns "$hub"
    sudo -n ip -n "$hub" link add br0 type bridge
    sudo -n ip -n "$hub" addr add 10.99.0.1/24 dev br0
    sudo -n ip -n "$hub" link set br0 up
    node client 10.99.0.2
    sudo -n ip netns exec "$hub" tc qdisc add dev pclient root netem \
        delay 4ms 2ms distribution normal loss 0.03% rate "$line" limit "$buffer"
    sudo -n ip netns exec "${prefix}client" tc qdisc add dev v0 root netem \
        delay 3ms 1ms distribution normal rate 300mbit limit 4000
    inside "$hub" "$here/peers.py" serve "$dir" "$seeds" "$profile" </dev/null &
    local expected=1
    while read -r name ip rtt rate transport; do
        ((++expected))
        node "$name" "$ip"
        sudo -n ip netns exec "$prefix$name" tc qdisc add dev v0 root netem \
            delay "$((rtt - 7))ms" rate "${rate}mbit" limit 20000
        inside "$prefix$name" "$here/peers.py" seed "$dir" "$1" "$ip" "$transport" "$profile" "$name" </dev/null &
    done < "$seeds"
    for ((i=0; i<200; i++)); do
        ready=("$dir"/*.ready)
        if (( ${#ready[@]} == expected )); then return; fi
        sleep 0.1
    done
    echo "Peers failed to start" >&2
    exit 1
}

# verified and unverified are the two read modes of the checked out commit. REFS="old:<commit>" adds
# another one to the same run, as the engines old/verified and old/unverified.
default="0.2.0 unverified sequential"
[[ $profile != bytes ]] || default="0.2.0 0.1.0 sequential unverified"
read -ra engines <<< "${ENGINES:-$default}"
versions="0.1.0:356d0c7 0.2.0:e96a016 head:HEAD ${REFS:-}"
[[ -z $OTHERS ]] || versions=head:HEAD  # The old ones do not take part there, and a fresh copy of the repository may not have them.
for version in $versions; do
    mkdir "$work/${version%:*}"
    revision=$(git -C "$here/../.." rev-parse --verify "${version#*:}^{commit}")
    printf '%s\n' "$revision" > "$work/${version%:*}/revision.txt"
    git -C "$here/../.." archive "$revision" spectre_lt | tar -x -C "$work/${version%:*}"
    # A tree with the native scheduler is measured with it.
    if [[ -f $work/${version%:*}/spectre_lt/build_native.py ]]; then
        (cd "$work/${version%:*}" && python3 -B -m spectre_lt.build_native)
    fi
done
cp "$seeds" "$work/peers.txt"
if [[ $profile != bytes ]]; then
    if [[ -n ${FRAME_MEDIA:-} ]]; then
        # All full seeds use the same existing fixture. No copy per seed or profile.
        realpath -e -- "$FRAME_MEDIA" > "$work/source"
    else
        python3 -B "$here/frames.py" "$work/sample.mkv"
    fi
fi
python3 -B "$here/peers.py" make "$work" "$profile"
read -ra sizes <<< "${SIZES:-1 4 16}"
# Keep only one swarm and one download directory resident at a time.
for index in "${!sizes[@]}"; do
    size=${sizes[index]}
    python3 -B "$here/preflight.py" 180
    setup "$size"
    if [[ -n $OTHERS ]]; then
        # shellcheck disable=SC2086
        inside "${work##*/}-$size-client" "$here/../others/rounds.py" lab "$work" "$size" "${ROUNDS:-4}" "$PART" $OTHERS &
    else
        inside "${work##*/}-$size-client" "$here/run.py" "$work" "$size" "$index" "${ROUNDS:-4}" "$binary" "${engines[@]}" &
    fi
    wait "$!"
    teardown
done
if [[ -n $OTHERS ]]; then
    for size in "${sizes[@]}"; do
        mkdir -p "$out/others-$profile-$size-$PART"
        cp "$work/others-$size.json" "$out/others-$profile-$size-$PART/others.json"
    done
else
    python3 -B "$here/run.py" report "$work" "$out"
fi
