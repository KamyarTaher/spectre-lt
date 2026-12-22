"""Synthetic fixture and isolated peers. Run via run.sh."""
from pathlib import Path
import random
import sys
import threading
import time

import libtorrent as lt

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bench_seek

HERE = Path(__file__).resolve().parent
MIB = 1 << 20


def make(root):
    src = root / 'sample.mkv'
    rng = random.Random(42)
    with src.open('wb') as f:
        for _ in range(1600):
            f.write(rng.randbytes(MIB))
    for size in (1, 4, 16):
        data, _ = bench_seek.make_torrent(src, 'http://10.99.0.1:7000/announce', size * MIB)
        (root / f'{size}.torrent').write_bytes(data)


def serve(root):
    peers = [(line.split()[1], 6881) for line in (HERE / 'seeds.txt').read_text().splitlines()]
    directory = bench_seek.LocalTracker('10.99.0.1', peers)
    directory.port = 7000
    directory.start()
    (root / 'hub.ready').touch()
    threading.Event().wait()


def seed(root, size, ip, transport):
    # Shape the link in the kernel. Leave libtorrent's send buffers alone.
    session = lt.session({
        'listen_interfaces': f'{ip}:6881',
        'enable_dht': False, 'enable_lsd': False, 'enable_natpmp': False, 'enable_upnp': False,
        'enable_incoming_utp': transport == 'both', 'enable_outgoing_utp': transport == 'both',
    })
    # Seeds need no peer list and should never connect to each other.
    info = lt.bdecode((root.parent / f'{size}.torrent').read_bytes())[b'info']
    p = lt.add_torrent_params()
    p.ti = lt.torrent_info({b'info': info})
    p.save_path = str(root.parent)
    p.flags = (p.flags | lt.torrent_flags.seed_mode) & ~(lt.torrent_flags.auto_managed | lt.torrent_flags.paused)
    handle = session.add_torrent(p)
    while not handle.status().is_seeding or session.listen_port() != 6881:
        time.sleep(0.05)
    (root / f'{ip}.ready').touch()
    threading.Event().wait()


if __name__ == '__main__':
    command, work, *args = sys.argv[1:]
    {'make': make, 'serve': serve, 'seed': seed}[command](Path(work), *args)
