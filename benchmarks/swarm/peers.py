"""Synthetic fixture and isolated peers. Run via run.sh."""
import json
import os
from pathlib import Path
import random
import sys
import threading
import time

import libtorrent as lt

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bench_seek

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
    for size in (1, 4, 16):
        data, _ = bench_seek.make_torrent(src, 'http://10.99.0.1:7000/announce', size * MIB)
        (root / f'{size}.torrent').write_bytes(data)


def serve(root, seeds):
    peers = [(line.split()[1], 6881) for line in Path(seeds).read_text().splitlines()]
    directory = bench_seek.LocalTracker('10.99.0.1', peers, port=7000)
    directory.start()
    # Share the hub's PID so the runner can sample its per-link counters
    # without adding traffic, timers or a profiling proxy to the player.
    hub = root / 'hub.json'
    hub.write_text(json.dumps(dict(pid=os.getpid(), links={
        'p' + line.split()[0]: line.split()[1] for line in Path(seeds).read_text().splitlines()
    })))
    (root / 'hub.ready').touch()
    threading.Event().wait()


def seed(root, size, ip, transport):
    # Shape the link in the kernel. Leave libtorrent's send buffers alone.
    session = lt.session({
        'listen_interfaces': f'{ip}:6881',
        # Read from the shared fixture without mapping a whole file per process.
        'mmap_file_size_cutoff': 4 * 1024 * 1024,  # 16 KiB blocks, 64 GiB
        'aio_threads': 1, 'hashing_threads': 1,
        'enable_dht': False, 'enable_lsd': False, 'enable_natpmp': False, 'enable_upnp': False,
        'enable_incoming_utp': transport == 'both', 'enable_outgoing_utp': transport == 'both',
    })
    # Seeds need no peer list and should never connect to each other.
    info = lt.bdecode((root.parent / f'{size}.torrent').read_bytes())[b'info']
    p = lt.add_torrent_params()
    p.ti = lt.torrent_info({b'info': info})
    p.save_path = str(source(root.parent).parent)
    p.flags = (p.flags | lt.torrent_flags.seed_mode) & ~(lt.torrent_flags.auto_managed | lt.torrent_flags.paused)
    handle = session.add_torrent(p)
    while not handle.status().is_seeding or session.listen_port() != 6881:
        time.sleep(0.05)
    (root / f'{ip}.ready').touch()
    threading.Event().wait()


if __name__ == '__main__':
    import pressure

    pressure.slice_dir()
    command, work, *args = sys.argv[1:]
    {'make': make, 'serve': serve, 'seed': seed}[command](Path(work), *args)
