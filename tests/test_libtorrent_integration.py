"""End-to-end integration tests with a real libtorrent 2.0 loopback swarm.

Skipped cleanly when python3-libtorrent is not installed in the local Python environment.
Run inside the provided Ubuntu Dockerfile to execute against real libtorrent 2.0.
"""
import base64
import contextlib
import hashlib
import logging
from pathlib import Path
import random
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

try:
    import libtorrent as lt
except ImportError:
    lt = None

from spectre_lt.config import Config
from spectre_lt.daemon import LtDaemon
from spectre_lt.engine import DISK_RETRY_SECONDS, LtEngine
from spectre_lt.ledger import Ledger, RpcClient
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
    def test_disk_error_and_restart_without_a_usable_resume(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = Config(root / 'state', root / 'data', root / 'tmp', root / 'ctl.sock',
                         port=0, listen_interfaces='127.0.0.1:0', network_mode='ethernet',
                         enable_dht=False, enable_lsd=False)
            path = root / 'sample.mkv'
            path.write_bytes(b'a' * 65536)
            raw = _make_real_torrent(path)
            eng = LtEngine(config=cfg)
            try:
                h = eng.claim(raw)['hash']
                mt = eng._lookup_mt(h)
                flag = lt.torrent_flags.upload_mode
                mt.handle.set_flags(flag)
                with self.assertLogs('spectre_lt.engine', 'WARNING'):
                    eng._on_file_error(SimpleNamespace(handle=mt.handle,
                                                       error=SimpleNamespace(message=lambda: 'no space')))
                now = time.monotonic()
                eng._retry_disk(mt, mt.handle, now)
                self.assertTrue(mt.handle.flags() & flag)
                eng._retry_disk(mt, mt.handle, now + DISK_RETRY_SECONDS + 1)
                self.assertFalse(mt.handle.flags() & flag)
            finally:
                eng.shutdown()

            for resume in (b'damaged', None):
                with self.subTest(resume=resume), patch.object(Ledger, 'read_resume', return_value=resume):
                    eng = LtEngine(config=cfg)
                    try:
                        self.assertFalse(eng.torrents[h].handle.status().paused)
                    finally:
                        eng.shutdown()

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


    def test_a_restart_reads_nothing_again_and_goes_on_with_the_rest(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / 'seed').mkdir()
            payload = random.Random(4).randbytes(2 * 1024 * 1024)
            (root / 'seed' / 'film.mkv').write_bytes(payload)
            raw = _make_real_torrent(root / 'seed' / 'film.mkv')
            cfg = Config(root / 'state', root / 'data', root / 'tmp', root / 'ctl.sock', port=0,
                         listen_interfaces='127.0.0.1:0', network_mode='ethernet', enable_dht=False)
            seeds = lt.session({**QUIET, 'upload_rate_limit': 1024 * 1024})
            everybody = lt.ip_filter()
            everybody.add_rule('0.0.0.0', '255.255.255.255', 1 << seeds.global_peer_class_id)
            seeds.set_peer_class_filter(everybody)
            seed = seeds.add_torrent({'ti': lt.torrent_info(raw), 'save_path': str(root / 'seed'),
                                      'flags': lt.torrent_flags.seed_mode})
            read, done, check = [], [], LtEngine._verify_piece_disk

            def look(eng, mt, target, idx):
                read.append(idx)
                return check(eng, mt, target, idx)

            def until(true):
                deadline = time.monotonic() + 30
                while not true() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(true())

            @contextlib.contextmanager
            def engine():
                read.clear()
                done.clear()
                eng = LtEngine(config=cfg, on_complete=lambda *args, **_: done.append(args[0]))
                try:
                    yield eng
                finally:
                    eng.shutdown()

            with patch.object(LtEngine, '_verify_piece_disk', look):
                with engine() as eng:
                    h = eng.claim(raw)['hash']
                    mt = eng._lookup_mt(h)
                    mt.handle.connect_peer(('127.0.0.1', seeds.listen_port()))
                    until(lambda: len(mt.primary.disk_verified) >= 8)
                    self.assertFalse(mt.primary.complete)
                with engine() as eng:
                    mt = eng._lookup_mt(h)
                    until(lambda: mt.primary.verified)
                    had = set(mt.primary.verified)
                    self.assertTrue(8 <= len(had) < 32, had)
                    time.sleep(0.5)
                    mt.handle.connect_peer(('127.0.0.1', seeds.listen_port()))
                    until(lambda: done)
                    self.assertEqual(sorted(read), sorted(set(range(32)) - had))
                    self.assertEqual(done, [h])
                with engine() as eng:
                    mt = eng._lookup_mt(h)
                    until(lambda: mt.primary.complete)
                    time.sleep(1)
                    self.assertFalse(read)
                    self.assertFalse(done)
                    # A reader still gets nothing that was not checked.
                    self.assertTrue(eng.attach(h, 'r'))
                    reply = eng.wait_piece(h, 'r', 5, timeout=5)
                    self.assertTrue(reply['ready'])
                    self.assertEqual(read, [5])
            self.assertEqual(next((root / 'data').rglob('film.mkv')).read_bytes(), payload)
            del seed

    def test_what_comes_after_a_restart_is_not_taken_for_what_was_there(self):
        # The first alert of a film without a single piece is about one that has just come.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / 'seed').mkdir()
            (root / 'seed' / 'film.mkv').write_bytes(random.Random(5).randbytes(1024 * 1024))
            raw = _make_real_torrent(root / 'seed' / 'film.mkv')
            cfg = Config(root / 'state', root / 'data', root / 'tmp', root / 'ctl.sock', port=0,
                         listen_interfaces='127.0.0.1:0', network_mode='ethernet', enable_dht=False)
            seeds = lt.session(QUIET)
            seed = seeds.add_torrent({'ti': lt.torrent_info(raw), 'save_path': str(root / 'seed'),
                                      'flags': lt.torrent_flags.seed_mode})
            read, done, check = [], [], LtEngine._verify_piece_disk

            def look(eng, mt, target, idx):
                read.append(idx)
                return check(eng, mt, target, idx)

            eng = LtEngine(config=cfg)
            h = eng.claim(raw)['hash']
            eng.shutdown()
            with patch.object(LtEngine, '_verify_piece_disk', look):
                eng = LtEngine(config=cfg, on_complete=lambda *args, **_: done.append(args[0]))
                try:
                    mt = eng._lookup_mt(h)
                    mt.handle.connect_peer(('127.0.0.1', seeds.listen_port()))
                    deadline = time.monotonic() + 30
                    while not done and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertEqual(sorted(set(read)), list(range(mt.num_pieces)))
                    self.assertEqual(done, [h])
                finally:
                    eng.shutdown()
            del seed


BLOCK = 16 * 1024
QUIET = {'listen_interfaces': '127.0.0.1:0', 'enable_dht': False, 'enable_lsd': False,
         'enable_upnp': False, 'enable_natpmp': False}
# libtorrent 2.1 keeps a piece in memory until it is complete, so none of its blocks is announced earlier.
writes_blocks = unittest.skipUnless(lt is not None and lt.__version__.startswith('2.0.'), 'needs libtorrent 2.0')


@unittest.skipUnless(lt is not None, 'python3-libtorrent is not installed')
class UnverifiedReadTests(unittest.TestCase):
    """A slow seed takes seconds for a 1 MiB piece, so its first blocks are readable long before its hash."""

    PIECE = 1024 * 1024

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        # No zero byte anywhere: a single one in a reply would come from a hole.
        self.payload = random.Random(7).randbytes(4 * self.PIECE).replace(b'\0', b'\1')
        self.good = self.seed_file('good', self.payload)
        self.raw = _make_real_torrent(self.good, piece_size=self.PIECE)

    def seed_file(self, name, data):
        (self.root / name).mkdir()
        path = self.root / name / 'sample.mkv'
        path.write_bytes(data)
        return path

    def seed(self, path, rate, **settings):
        session = lt.session({**QUIET, **settings})
        params = lt.add_torrent_params()
        params.ti = lt.torrent_info(self.raw)
        params.save_path = str(path.parent)
        params.flags |= lt.torrent_flags.seed_mode
        session.add_torrent(params).set_upload_limit(rate)
        return session

    @contextlib.contextmanager
    def daemon(self):
        cfg = Config(state_dir=self.root / 'state', data_dir=self.root / 'downloads',
                     stream_tmp_dir=self.root / 'stream-tmp', sock_path=self.root / 'ctl.sock', port=0,
                     listen_interfaces='127.0.0.1:0', network_mode='ethernet', enable_dht=False)
        daemon = LtDaemon(config=cfg)
        daemon.start()
        # Every peer of these tests has the same address.
        daemon.engine.session.apply_settings({'allow_multiple_connections_per_ip': True})
        thread = threading.Thread(target=daemon.serve_forever, daemon=True)
        thread.start()
        try:
            yield daemon.engine, RpcClient(cfg.sock_path)
        finally:
            daemon.stop()
            thread.join(timeout=5.0)

    def reader(self, eng, client, **kwargs):
        meta = client.call('claim', torrent_b64=base64.b64encode(self.raw).decode('ascii'), file_index=0, intent='play')
        pf = LtPieceFile(meta['hash'], meta=meta, rpc_client=client, **kwargs)
        self.addCleanup(pf.close)
        self.assertTrue(pf.start())
        return eng._lookup_mt(meta['hash']), pf

    def slices(self, pf, start, stop):
        """(offset, bytes, piece already verified) for each reply."""
        wait, out = pf.rpc_client.call, []

        def call(cmd, **kw):
            res = wait(cmd, **kw)
            if cmd == 'wait_piece' and res.get('ready') and 'ram_bytes' in res:
                out.append((res['data_offset'], bytes(res['ram_bytes']), not res.get('unverified')))
            return res

        pf.rpc_client.call = call
        try:
            return pf.read(start, stop - start), out
        finally:
            del pf.rpc_client.call

    def assertComplete(self, mt):
        limit = time.monotonic() + 20
        while not mt.primary.complete and time.monotonic() < limit:
            time.sleep(0.02)
        self.assertTrue(mt.primary.complete)
        self.assertEqual(mt.primary.file_path.read_bytes(), self.payload)

    @writes_blocks
    def test_blocks_arrive_before_their_piece_and_never_as_a_hole(self):
        seed = self.seed(self.good, self.PIECE // 2)
        with self.daemon() as (eng, client):
            mt, pf = self.reader(eng, client, verified=False)
            mt.handle.connect_peer(('127.0.0.1', seed.listen_port()))
            # Start in the middle of piece 0: some blocks were written before anyone followed them.
            written = 0
            while not written:
                for piece in mt.handle.get_download_queue():
                    if piece['piece_index'] == 0:
                        written = sum(block['state'] == 3 for block in piece['blocks'])
                time.sleep(0.005)
            start = self.PIECE + 5 * BLOCK + 123
            for a, b in [(0, self.PIECE), (start, start + 2 * self.PIECE)]:
                data, slices = self.slices(pf, a, b)
                for offset, part, _ in slices:
                    self.assertEqual(part, self.payload[offset:offset + len(part)], f'{len(part)} bytes at {offset}')
                self.assertEqual(data, self.payload[a:b])
                self.assertGreater(sum(not proven for _, _, proven in slices), 3)
            pf.close()
            seed.get_torrents()[0].set_upload_limit(0)
            self.assertComplete(mt)
            self.assertFalse(mt.proof_only)

    def test_verified_reader_gets_nothing_before_the_hash(self):
        seed = self.seed(self.good, 2 * self.PIECE)
        with self.daemon() as (eng, client):
            mt, pf = self.reader(eng, client)
            mt.handle.connect_peer(('127.0.0.1', seed.listen_port()))
            data, slices = self.slices(pf, 0, BLOCK)
            self.assertEqual(data, self.payload[:BLOCK])
            self.assertTrue(all(proven for _, _, proven in slices))
            self.assertIsNone(mt.blocks)
            self.assertFalse(eng._blocks_until)

    def test_slow_peer_does_not_hold_up_the_first_piece(self):
        # At 8 KiB/s the first two blocks alone keep it busy for four seconds.
        slow, fast = self.seed(self.good, BLOCK // 2), self.seed(self.good, self.PIECE)
        with self.daemon() as (eng, client):
            mt, pf = self.reader(eng, client)
            mt.handle.connect_peer(('127.0.0.1', slow.listen_port()))

            def asked():
                if eng.direct:  # What the native scheduler asks for does not show in the download queue.
                    return any(not int(p.flags) & lt.peer_info.remote_choked for p in mt.handle.get_peer_info())
                return any(b['state'] == 1 for piece in mt.handle.get_download_queue() for b in piece['blocks'])

            while not asked():
                time.sleep(0.02)
            mt.handle.connect_peer(('127.0.0.1', fast.listen_port()))
            began = time.monotonic()
            with self.assertLogs('spectre_lt.engine', 'INFO') as logs:
                self.assertEqual(pf.read(0, self.PIECE), self.payload[:self.PIECE])
                logging.getLogger('spectre_lt.engine').info('read')
            if eng.direct:
                self.assertLess(time.monotonic() - began, 3.8)
            else:
                self.assertTrue(any('asked again' in line for line in logs.output), logs.output)

    @writes_blocks
    def test_corrupt_block_may_be_read_once_and_the_file_ends_up_right(self):
        bad = bytearray(self.payload)
        bad[BLOCK:2 * BLOCK] = b'\xee' * BLOCK
        liar = self.seed(self.seed_file('bad', bad), self.PIECE // 2, disable_hash_checks=True)
        with self.daemon() as (eng, client):
            mt, pf = self.reader(eng, client, verified=False)
            mt.handle.connect_peer(('127.0.0.1', liar.listen_port()))
            self.assertEqual(pf.read(0, 2 * BLOCK), bad[:2 * BLOCK])
            self.assertNotIn(0, mt.primary.verified)
            limit = time.monotonic() + 20
            while mt.handle.status().total_failed_bytes == 0 and time.monotonic() < limit:
                time.sleep(0.005)
            time.sleep(0.2)
            del liar
            seed = self.seed(self.good, self.PIECE)
            mt.handle.connect_peer(('127.0.0.1', seed.listen_port()))
            data, slices = self.slices(pf, 0, self.PIECE)
            self.assertEqual(data, self.payload[:self.PIECE])
            self.assertTrue(all(proven for _, _, proven in slices))
            seed.get_torrents()[0].set_upload_limit(0)
            pf.close()
            self.assertComplete(mt)

    @writes_blocks
    def test_half_piece_from_an_earlier_run_waits_for_its_hash(self):
        seed = self.seed(self.good, self.PIECE // 4)
        with self.daemon() as (eng, client):
            mt, pf = self.reader(eng, client, verified=False)
            mt.handle.connect_peer(('127.0.0.1', seed.listen_port()))
            self.assertEqual(pf.read(0, 3 * BLOCK), self.payload[:3 * BLOCK])
            path = mt.primary.file_path
        self.assertFalse(mt.primary.verified)
        # What a power cut leaves: resume data that counts blocks which never reached the disk.
        path.write_bytes(b'\0' * path.stat().st_size)
        with self.daemon() as (eng, client):
            mt = eng._lookup_mt(mt.hash)
            self.assertEqual(eng.attach(mt.hash, 'r')['verified'], [])
            res = eng.wait_piece(mt.hash, 'r', 0, 0.3, read_offset=0, read_size=BLOCK, verified=False)
            self.assertFalse(res['ready'])
        del seed


if __name__ == '__main__':
    unittest.main()
