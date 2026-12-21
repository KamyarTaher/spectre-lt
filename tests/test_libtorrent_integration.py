"""End-to-end integration tests with a real libtorrent 2.0 loopback swarm.

Skipped cleanly when python3-libtorrent is not installed in the local Python environment.
Run inside the provided Ubuntu Dockerfile to execute against real libtorrent 2.0.
"""
import base64
import hashlib
from pathlib import Path
import tempfile
import threading
import time
import unittest

try:
    import libtorrent as lt
except ImportError:
    lt = None

from spectre_lt.config import Config
from spectre_lt.daemon import LtDaemon
from spectre_lt.ledger import RpcClient
from spectre_lt.stream import LtPieceFile


def _make_real_torrent(file_path, piece_size=64 * 1024):
    fs = lt.file_storage()
    lt.add_files(fs, str(file_path))
    ct = lt.create_torrent(fs, piece_size=piece_size)
    ct.set_creator('spectre-lt-test')
    lt.set_piece_hashes(ct, str(file_path.parent))
    return lt.bencode(ct.generate())


@unittest.skipUnless(lt is not None, 'python3-libtorrent is not installed')
class LibtorrentIntegrationTests(unittest.TestCase):
    def test_loopback_stream_seek_and_fastresume_restart(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            seed_dir = root / 'seed'
            seed_dir.mkdir()
            # 1 MiB synthetic Blender Open Movie test blob (16 pieces of 64 KiB).
            payload = bytes(((i * 131 + 17) % 256) for i in range(1024 * 1024))
            src_file = seed_dir / 'BigBuckBunny_loopback.mkv'
            src_file.write_bytes(payload)
            raw_torrent = _make_real_torrent(src_file, piece_size=64 * 1024)

            # Start a loopback-only seeder session.
            seed_sess = lt.session({
                'listen_interfaces': '127.0.0.1:0',
                'enable_dht': False,
                'enable_lsd': False,
                'enable_upnp': False,
                'enable_natpmp': False,
            })
            seed_params = lt.add_torrent_params()
            seed_params.ti = lt.torrent_info(raw_torrent)
            seed_params.save_path = str(seed_dir)
            seed_params.flags |= lt.torrent_flags.seed_mode
            seed_sess.add_torrent(seed_params)
            seed_port = seed_sess.listen_port()

            cfg = Config(
                state_dir=root / 'state',
                data_dir=root / 'downloads',
                stream_tmp_dir=root / 'stream-tmp',
                sock_path=root / 'ctl.sock',
                port=0,
                listen_interfaces='127.0.0.1:0',
                network_mode='ethernet',
                enable_dht=False,
                enable_lsd=False,
            )
            daemon = LtDaemon(config=cfg)
            daemon.start()
            srv_thread = threading.Thread(target=daemon.serve_forever, daemon=True)
            srv_thread.start()
            client = RpcClient(cfg.sock_path)

            try:
                self.assertTrue(client.healthy(timeout=2.0))
                res = client.call(
                    'claim',
                    torrent_b64=base64.b64encode(raw_torrent).decode('ascii'),
                    file_index=0,
                    intent='play',
                )
                self.assertTrue(res['ok'])
                infohash = res['hash']

                # Connect directly to our loopback seeder.
                mt = daemon.engine._lookup_mt(infohash)
                mt.handle.connect_peer(('127.0.0.1', seed_port))

                with LtPieceFile(infohash, file_index=0, meta=res, rpc_client=client) as pf:
                    # Read head, seek to middle, read tail, then read full stream and verify SHA-256.
                    head = pf.read(0, 4096)
                    self.assertEqual(head, payload[:4096])

                    mid_off = 512 * 1024 + 123
                    pf.seek_hint(mid_off)
                    mid = pf.read(mid_off, 8192)
                    self.assertEqual(mid, payload[mid_off: mid_off + 8192])

                    tail = pf.read(len(payload) - 4096, 4096)
                    self.assertEqual(tail, payload[-4096:])

                    full = pf.read(0, len(payload))
                    self.assertEqual(hashlib.sha256(full).digest(), hashlib.sha256(payload).digest())
            finally:
                daemon.stop()
                srv_thread.join(timeout=5.0)
                del seed_sess

            # Confirm atomic fastresume file was written on shutdown.
            resume_file = cfg.resume_dir / f'{infohash}.fastresume'
            self.assertTrue(resume_file.is_file())
            self.assertGreater(resume_file.stat().st_size, 0)

            # Restart daemon without seeder: fastresume reloads completed torrent immediately.
            daemon2 = LtDaemon(config=cfg)
            daemon2.start()
            srv_thread2 = threading.Thread(target=daemon2.serve_forever, daemon=True)
            srv_thread2.start()
            try:
                deadline = time.monotonic() + 3.0
                st = {}
                while time.monotonic() < deadline:
                    st = client.call('status', hash=infohash)
                    if st.get('ok') and st.get('complete'):
                        break
                    time.sleep(0.05)
                self.assertTrue(st.get('complete'))
            finally:
                daemon2.stop()
                srv_thread2.join(timeout=5.0)


if __name__ == '__main__':
    unittest.main()
