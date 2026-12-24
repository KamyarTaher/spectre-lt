"""Synthetic fixture and isolated peers. Run via run.sh."""
import json
import os
from pathlib import Path
import random
import sys
import threading
import time
from typing import TYPE_CHECKING

import libtorrent as lt

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bench_seek

if __package__ or TYPE_CHECKING:
    from . import real
else:
    import real

MIB = 1 << 20


def source(root):
    external = root / 'source'
    if external.exists():
        return Path(external.read_text().removesuffix('\n'))
    return root / 'sample.mkv'


def make(root, profile):
    src = source(root)
    if profile == 'bytes':
        rng = random.Random(42)
        with src.open('wb') as f:
            for _ in range(1600):
                f.write(rng.randbytes(MIB))
    else:
        from frames import probe

        meta = probe(src)
        meta.update(profile=profile)
        (root / 'frames.json').write_text(json.dumps(meta))
    sizes = (0.25,) if profile == 'real' else (1, 4, 16)
    for size in sizes:
        data, _ = bench_seek.make_torrent(src, 'http://10.99.0.1:7000/announce', int(size * MIB))
        (root / f'{size}.torrent').write_bytes(data)


def serve(root, seeds, profile):
    links = {s.split()[0]: s.split()[1] for s in Path(seeds).read_text().splitlines()}
    peers = [(ip, 6881) for ip in links.values()]
    partial = len(real.PARTIAL) if profile == 'real' else 0
    directory = bench_seek.LocalTracker('10.99.0.1', peers, port=7000, partial=partial)
    directory.start()
    # Share the hub's PID so the runner can sample its per-link counters
    # without adding traffic, timers or a profiling proxy to the player.
    hub = root / 'hub.json'
    hub.write_text(json.dumps(dict(pid=os.getpid(), links={
        'p' + name: ip for name, ip in links.items()
    })))
    (root / 'hub.ready').touch()
    threading.Event().wait()


def open_peer(address, transport, raw, path, partial=None):
    # Shape the link in the kernel. Leave libtorrent's send buffers alone.
    settings = {
        'listen_interfaces': address,
        # Read from the shared fixture without mapping a whole file per process.
        'mmap_file_size_cutoff': 4 * 1024 * 1024,  # 16 KiB blocks, 64 GiB
        'aio_threads': 1, 'hashing_threads': 1,
        'enable_dht': False, 'enable_lsd': False, 'enable_natpmp': False, 'enable_upnp': False,
        'enable_incoming_utp': transport == 'both', 'enable_outgoing_utp': transport == 'both',
    }
    if partial in real.CHOKE:
        settings.update(unchoke_interval=1)
    if partial in real.JOIN:
        settings.update(tick_interval=50, rate_limit_ip_overhead=False, download_rate_limit=1)
    session = lt.session(settings)
    if partial in real.CHOKE or partial in real.JOIN:  # The limits and slots are for peers of this network too.
        everyone = lt.ip_filter()
        everyone.add_rule('0.0.0.0', '255.255.255.255', 1 << session.global_peer_class_id)
        session.set_peer_class_filter(everyone)
    # Never announce the shared fixture or download into it.
    info = lt.bdecode(raw)[b'info']
    p = lt.add_torrent_params()
    p.ti = lt.torrent_info({b'info': info})
    p.save_path = str(path.parent)
    p.flags &= ~(lt.torrent_flags.auto_managed | lt.torrent_flags.paused)
    if partial:
        p.flags |= lt.torrent_flags.upload_mode | lt.torrent_flags.no_verify_files
        p.have_pieces = real.availability(partial, p.ti.num_pieces())
    else:
        p.flags |= lt.torrent_flags.seed_mode
    handle = session.add_torrent(p)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        status = handle.status()
        ready = list(status.pieces) == p.have_pieces if partial else status.is_seeding
        if ready:
            return session, handle
        time.sleep(.05)
    raise RuntimeError(f'Wrong availability at {address}')


def clean(root, name, handle):
    """Between two programs a seed drops what the last one has left behind. One that was killed does not say goodbye over uTP,
    and a seed takes one connection from an address."""
    seen = ''
    while True:
        try:
            now = (root / 'clean').read_text()
        except FileNotFoundError:
            now = ''
        if now and now != seen:
            handle.pause(0)
            while handle.status().num_peers:
                time.sleep(.02)
            handle.resume()
            seen = now
            (root / f'{name}.clean').write_text(now)
        time.sleep(.05)


def seed(root, size, ip, transport, profile, name):
    partial = name if profile == 'real' and name not in real.FULL else None
    raw = (root.parent / f'{size}.torrent').read_bytes()
    session, handle = open_peer(f'{ip}:6881', transport, raw, source(root.parent), partial)
    while session.listen_port() != 6881:
        time.sleep(.05)
    threading.Thread(target=clean, args=(root, name, handle), daemon=True).start()
    (root / f'{ip}.ready').touch()
    if partial:
        real.change_peers(root, name, session, handle, lt)
    threading.Event().wait()


if __name__ == '__main__':
    import pressure

    pressure.slice_dir()
    command, work, *args = sys.argv[1:]
    {'make': make, 'serve': serve, 'seed': seed}[command](Path(work), *args)
