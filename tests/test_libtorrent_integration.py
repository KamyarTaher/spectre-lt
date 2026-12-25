"""End-to-end integration tests with a real libtorrent 2.0 loopback swarm.

Skipped cleanly when python3-libtorrent is not installed in the local Python environment.
Run inside the provided Ubuntu Dockerfile to execute against real libtorrent 2.0.
"""
import base64
from concurrent.futures import ThreadPoolExecutor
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
from unittest.mock import Mock, patch
from urllib.parse import urlencode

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
                        self.assertFalse(eng.torrents[h].handle.status().flags & lt.torrent_flags.paused)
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


BLOCK = 16 * 1024
QUIET = {'listen_interfaces': '127.0.0.1:0', 'enable_dht': False, 'enable_lsd': False,
         'enable_upnp': False, 'enable_natpmp': False}


@unittest.skipUnless(lt is not None, 'python3-libtorrent is not installed')
class RestartTests(unittest.TestCase):
    """What a loaded torrent had already is not read again. What comes after that is, from the first piece on."""

    WIDTH = 64 * 1024

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.payload = random.Random(4).randbytes(32 * self.WIDTH)
        (self.root / 'seed').mkdir()
        (self.root / 'seed' / 'film.mkv').write_bytes(self.payload)
        self.raw = _make_real_torrent(self.root / 'seed' / 'film.mkv')
        self.hash = str(lt.torrent_info(self.raw).info_hash())
        self.seeds = lt.session(QUIET)
        self.seeds.add_torrent({'ti': lt.torrent_info(self.raw), 'save_path': str(self.root / 'seed'),
                                'flags': lt.torrent_flags.seed_mode})
        self.cfg = Config(self.root / 'state', self.root / 'data', self.root / 'tmp', self.root / 'ctl.sock', port=0,
                          listen_interfaces='127.0.0.1:0', network_mode='ethernet', enable_dht=False)
        self.folder = self.root / 'data' / 'film'
        self.film = self.folder / 'film.mkv'
        self.resume_file = self.cfg.resume_dir / f'{self.hash}.fastresume'
        self.read, self.done, check = [], [], LtEngine._verify_piece_disk

        def look(eng, mt, target, idx):
            self.read.append(idx)
            return check(eng, mt, target, idx)

        patcher = patch.object(LtEngine, '_verify_piece_disk', look)
        patcher.start()
        self.addCleanup(patcher.stop)

    def until(self, true):
        deadline = time.monotonic() + 30
        while not true() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(true())

    @contextlib.contextmanager
    def engine(self):
        self.read.clear()
        self.done.clear()
        eng = LtEngine(config=self.cfg, on_complete=lambda h, *_, **__: self.done.append(h))
        try:
            yield eng
        finally:
            eng.shutdown()

    def resume(self, pieces):
        """The film with its first pieces, and what libtorrent writes down about that."""
        self.folder.mkdir(parents=True, exist_ok=True)
        self.film.write_bytes(self.payload[:pieces * self.WIDTH].ljust(len(self.payload), b'\0'))
        session = lt.session({**QUIET, 'alert_mask': lt.alert.category_t.all_categories})
        handle = session.add_torrent({'ti': lt.torrent_info(self.raw), 'save_path': str(self.folder)})
        said = []

        def alert(kind):
            said.extend(session.pop_alerts())
            return next((a for a in said if isinstance(a, kind)), None)

        self.until(lambda: alert(lt.torrent_checked_alert))
        handle.save_resume_data(lt.save_resume_flags_t.flush_disk_cache)
        self.until(lambda: alert(lt.save_resume_data_alert))
        params = alert(lt.save_resume_data_alert).params
        self.assertEqual(sum(params.have_pieces), pieces)
        return bytes(lt.write_resume_data_buf(params))

    def with_seed(self, resume):
        """The torrent asks the seed as soon as it is loaded."""
        params = lt.read_resume_data(resume)
        params.peers = [('127.0.0.1', self.seeds.listen_port())]
        return bytes(lt.write_resume_data_buf(params))

    def imports(self, eng, resume, state='LT_ACTIVE'):
        self.assertTrue(eng.import_torrent(self.raw, resume, save_path=self.folder, state=state,
                                           paused=False)['ok'])

    def goes_on(self, had):
        self.until(lambda: self.done and len(self.read) >= 32 - had)
        self.assertEqual(sorted(self.read), list(range(had, 32)))
        self.assertEqual(self.done, [self.hash])
        self.assertEqual(self.film.read_bytes(), self.payload)

    def test_the_engine_looks_after_a_film_while_it_loads(self):
        self.seeds.get_torrents()[0].set_upload_limit(200_000)  # Ten seconds for the film.
        with patch('spectre_lt.engine.RESUME_SAVE_INTERVAL', 0.1), self.engine() as eng, \
                patch.object(eng, '_request_resume_save', wraps=eng._request_resume_save) as save:
            eng.claim(self.raw)
            mt = eng._lookup_mt(self.hash)
            mt.handle.connect_peer(('127.0.0.1', self.seeds.listen_port()))
            self.until(lambda: mt.dl.get('peers') == 1 and mt.dl['speed'] > 0 and 0 < mt.dl['progress'] < 1)
            self.assertEqual(mt.dl['state'], 'downloading')
            before = save.call_count
            self.until(lambda: any(not call.kwargs.get('flush') for call in save.call_args_list[before:]))
            self.assertFalse(mt.primary.complete)  # So it was not the end that saved.

    def test_a_paused_film_goes_on_when_somebody_wants_to_watch_it(self):
        for name, watch in (('select_file', lambda eng: eng.select_file(self.hash, file_index=0, intent='play')),
                            ('promote', lambda eng: eng.promote(self.hash))):
            with self.subTest(name), self.engine() as eng:
                eng.claim(self.raw)
                mt = eng._lookup_mt(self.hash)
                paused = lambda: bool(mt.handle.status().flags & lt.torrent_flags.paused)
                mt.handle.pause()  # Not by the engine, which has to notice.
                self.until(lambda: paused() and mt.paused)
                self.assertTrue(watch(eng))
                self.until(lambda: not paused())
                self.assertFalse(mt.paused)
                mt.handle.connect_peer(('127.0.0.1', self.seeds.listen_port()))
                self.until(lambda: mt.primary.complete)
                eng.remove_torrent([self.hash], delete_files=True)

    def test_who_names_no_file_gets_the_film(self):
        for name, size in ('film.de.srt', 100), ('trailer.mkv', 300_000):  # Both come before it.
            (self.root / 'seed' / name).write_bytes(b'x' * size)
        fs = lt.file_storage()
        lt.add_files(fs, str(self.root / 'seed'))
        made = lt.create_torrent(fs, piece_size=self.WIDTH)
        lt.set_piece_hashes(made, str(self.root))
        raw = lt.bencode(made.generate())
        names = [fs.file_path(i).rpartition('/')[2] for i in range(fs.num_files())]
        with self.engine() as eng:
            told = eng.claim(raw)
            self.assertEqual(names[told['file_index']], 'film.mkv')
            self.assertEqual(names[eng.claim(raw, file_index=0)['file_index']], names[0])  # Zero is a number like any other.
            h = told['hash']
        for tracker, kept_off in ('http://127.0.0.1:1/announce', False), ('http://127.0.0.1:1/0123456789abcdef/announce', True):
            with self.subTest(tracker), tempfile.TemporaryDirectory() as other:
                other = Path(other)
                self.cfg = Config(*(other / name for name in ('state', 'data', 'tmp', 'sock')), port=0, listen_interfaces='127.0.0.1:0',
                                  network_mode='ethernet', enable_dht=False)
                with self.engine() as eng:
                    told = []
                    claim = threading.Thread(target=lambda eng=eng, told=told, tracker=tracker: told.append(
                        eng.claim(magnet=f'magnet:?xt=urn:btih:{h}&' + urlencode({'tr': tracker}), metadata_timeout=15)))
                    claim.start()
                    self.until(lambda eng=eng: eng._lookup_mt(h))
                    handle = eng._lookup_mt(h).handle
                    alone = lt.torrent_flags.disable_dht | lt.torrent_flags.disable_lsd | lt.torrent_flags.disable_pex
                    self.assertEqual(handle.flags() & alone, alone)
                    self.until(lambda eng=eng: eng._lookup_mt(h).on_dht is not None)
                    self.until(lambda handle=handle: bool(handle.flags() & lt.torrent_flags.disable_dht) == kept_off)
                    self.assertTrue(handle.flags() & lt.torrent_flags.disable_pex)
                    handle.set_metadata(lt.bencode(lt.bdecode(raw)[b'info']))
                    claim.join(20)
                    self.assertEqual([names[row['file_index']] for row in told], ['film.mkv'])
                    self.assertFalse(handle.flags() & alone)
                # What it has led to is there after a restart, and nothing else.
                with self.engine() as eng:
                    mt = eng._lookup_mt(h)
                    self.assertEqual([names[number] for number in mt.targets], ['film.mkv'])
                    row = eng.ledger.get_owner(h)
                    self.assertEqual((names[row['file_index']], [names[i] for i in row['selected_files']], row['is_pack']), ('film.mkv', ['film.mkv'], True))

    def test_a_link_that_waits_over_a_restart_remembers_what_was_asked(self):
        (self.root / 'seed' / 'a.srt').write_bytes(b'x' * 100)
        fs = lt.file_storage()
        lt.add_files(fs, str(self.root / 'seed'))
        made = lt.create_torrent(fs, piece_size=self.WIDTH)
        lt.set_piece_hashes(made, str(self.root))
        raw = lt.bencode(made.generate())
        h, names = str(lt.torrent_info(raw).info_hash()), [fs.file_path(i).rpartition('/')[2] for i in range(fs.num_files())]
        for number, wanted in (None, 'film.mkv'), (0, names[0]):
            with self.subTest(number=number), tempfile.TemporaryDirectory() as other:
                self.cfg = Config(*(Path(other) / name for name in ('state', 'data', 'tmp', 'sock')), port=0, listen_interfaces='127.0.0.1:0',
                                  network_mode='ethernet', enable_dht=False)
                with self.engine() as eng, self.assertRaises(TimeoutError):
                    eng.claim(magnet=f'magnet:?xt=urn:btih:{h}', file_index=number, metadata_timeout=0.5)
                with self.engine() as eng:
                    mt = eng._lookup_mt(h)
                    self.assertTrue(mt.handle.flags() & lt.torrent_flags.disable_pex)
                    mt.handle.set_metadata(lt.bencode(lt.bdecode(raw)[b'info']))
                    self.until(lambda mt=mt: mt.targets)
                    self.assertEqual([names[number] for number in mt.targets], [wanted])

    @contextlib.contextmanager
    def killed_engine(self):
        """Afterwards the state is that of the last moment. The end that every other engine has here writes it all down."""
        with self.engine() as eng:
            yield eng
            kept = {path: path.read_bytes() for path in self.cfg.resume_dir.iterdir()}
        for path in self.cfg.resume_dir.iterdir():
            path.unlink()
        for path, data in kept.items():
            path.write_bytes(data)

    def test_a_link_that_waits_survives_a_crash(self):
        tracker = 'http://127.0.0.1:1/announce'
        link = f'magnet:?xt=urn:btih:{self.hash}&' + urlencode({'tr': tracker})
        with self.killed_engine() as eng, self.assertRaises(TimeoutError):
            eng.claim(magnet=link, metadata_timeout=0.5)
        with self.engine() as eng:
            mt = eng._lookup_mt(self.hash)
            self.assertEqual((mt.ti, mt.tracker_urls), (None, [tracker]))
            mt.handle.connect_peer(('127.0.0.1', self.seeds.listen_port()))
            self.assertEqual(eng.claim(magnet=link, metadata_timeout=15)['hash'], self.hash)

    def test_a_row_that_leads_nowhere_does_not_block_a_claim(self):
        with self.engine() as eng, self.assertRaises(TimeoutError):
            eng.claim(magnet=f'magnet:?xt=urn:btih:{self.hash}', metadata_timeout=0.5)
        self.resume_file.unlink()
        with self.engine() as eng:
            self.assertFalse(eng.torrents)
            self.assertEqual(eng.claim(self.raw)['hash'], self.hash)

    def test_a_crash_after_a_link_has_led_to_a_pack_does_not_fetch_all_of_it(self):
        (self.root / 'seed' / 'other.mkv').write_bytes(bytes(3 * self.WIDTH))
        fs = lt.file_storage()
        lt.add_files(fs, str(self.root / 'seed'))
        made = lt.create_torrent(fs, piece_size=self.WIDTH)
        lt.set_piece_hashes(made, str(self.root))
        info = lt.bdecode(lt.bencode(made.generate()))[b'info']
        h = hashlib.sha1(lt.bencode(info)).hexdigest()
        wanted = [int(fs.file_path(i).endswith('film.mkv')) for i in range(fs.num_files())]
        with patch.object(LtEngine, '_request_resume_save'), self.killed_engine() as eng:
            with self.assertRaises(TimeoutError):
                eng.claim(magnet=f'magnet:?xt=urn:btih:{h}', metadata_timeout=0.5)
            mt = eng._lookup_mt(h)
            mt.handle.set_metadata(lt.bencode(info))
            self.until(lambda: mt.targets)
        with self.engine() as eng:
            self.assertEqual(eng._lookup_mt(h).handle.get_file_priorities(), wanted)

    def test_a_magnet_link_whose_peers_answer_to_utp_alone(self):
        seed = lt.session({**QUIET, 'enable_incoming_tcp': False})
        seed.add_torrent({'ti': lt.torrent_info(self.raw), 'save_path': str(self.root / 'seed'), 'flags': lt.torrent_flags.seed_mode})
        self.until(seed.listen_port)
        with self.engine() as eng:
            told = []
            claim = threading.Thread(target=lambda: told.append(eng.claim(magnet=f'magnet:?xt=urn:btih:{self.hash}', metadata_timeout=15)))
            claim.start()
            self.until(lambda: eng._lookup_mt(self.hash))
            eng._lookup_mt(self.hash).handle.connect_peer(('127.0.0.1', seed.listen_port()))
            claim.join(20)
            self.assertEqual([row['hash'] for row in told], [self.hash])

    def test_a_magnet_link_keeps_its_trackers_and_web_seeds(self):
        trackers, seed = ['http://127.0.0.1:1/one', 'http://127.0.0.1:2/two'], 'http://127.0.0.1:3/film'
        link = f'magnet:?xt=urn:btih:{self.hash}&' + urlencode([*(('tr', url) for url in trackers), ('ws', seed)])
        with self.engine() as eng:
            eng.add_manual(magnet=link, paused=True)
            mt = eng._lookup_mt(self.hash)
            mt.handle.set_metadata(lt.bencode(lt.bdecode(self.raw)[b'info']))
            self.until(lambda: mt.targets)
            self.assertEqual((mt.tracker_urls, mt.web_seeded), (trackers, True))
            self.until(lambda: eng.ledger.get_torrent_blob(self.hash))
            # One of two trackers may refuse the client. Only the last one is reason to stop.
            eng._on_tracker_error(SimpleNamespace(handle=mt.handle, tracker_url=lambda: trackers[0], failure_reason=lambda: 'Client not allowed'))
            self.assertFalse(mt.error)
        with patch.object(Ledger, 'read_resume', return_value=None), self.engine() as eng:
            mt = eng._lookup_mt(self.hash)
            self.assertEqual((mt.tracker_urls, mt.web_seeded), (trackers, True))
            self.assertEqual([t['url'] for t in mt.handle.trackers()], trackers)

    def test_who_adds_a_film_while_it_is_being_removed_gets_it_anew(self):
        resume = self.resume(32)
        with self.engine() as eng, ThreadPoolExecutor(2) as pool:
            eng.stop_announce_timeout = 0
            for name, add in (('torrent', lambda: eng.add_manual(raw_torrent=self.raw)),
                              ('link', lambda: eng.add_manual(magnet=f'magnet:?xt=urn:btih:{self.hash}')),
                              ('import', lambda: eng.import_torrent(self.raw, resume, save_path=self.folder))):
                with self.subTest(name):
                    eng.claim(self.raw)
                    before = eng._lookup_mt(self.hash)
                    with before.removal:  # The removal has begun and cannot end yet.
                        gone = pool.submit(eng.remove_torrent, [self.hash])
                        self.until(lambda: before.stopping)
                        added = pool.submit(add)
                        time.sleep(0.2)
                    self.assertEqual(gone.result(10)['removed'], [self.hash])
                    answer = added.result(15)
                    self.assertFalse(answer.get('duplicate') or answer.get('already_loaded'), answer)
                    self.assertIsNot(eng._lookup_mt(self.hash) or before, before)
                    self.assertIsNotNone(eng.ledger.get_owner(self.hash))
                    eng.remove_torrent([self.hash])

    def test_an_import_goes_on_with_the_rest(self):
        for had in (0, 16, 31):
            with self.subTest(had=had), self.engine() as eng:
                self.imports(eng, self.with_seed(self.resume(had)))
                self.goes_on(had)
                eng.remove_torrent([self.hash], delete_files=False)

    def test_a_restart_goes_on_with_the_rest_while_others_are_still_being_loaded(self):
        (self.root / 'seed' / 'other.mkv').write_bytes(bytes(self.WIDTH))
        other = _make_real_torrent(self.root / 'seed' / 'other.mkv')
        rows, read = Ledger.list_owners, Ledger.read_resume

        def slowly(ledger, h):
            if h != self.hash:
                time.sleep(1)
            return read(ledger, h)

        def film_first(*args, **kw):
            return sorted(rows(*args, **kw), key=lambda r: r['hash'] != self.hash)

        for had in (0, 16, 31):
            with self.subTest(had=had):
                with self.engine() as eng:
                    eng.claim(other)
                    self.imports(eng, self.resume(had))
                self.assertFalse(self.read)
                self.resume_file.write_bytes(self.with_seed(self.resume_file.read_bytes()))
                with patch.object(Ledger, 'read_resume', slowly), patch.object(Ledger, 'list_owners', film_first), \
                        self.engine() as eng:
                    self.goes_on(had)
                    self.assertEqual(eng.ledger.get_owner(self.hash)['state'], 'LT_SEEDING')
                with self.engine() as eng:
                    mt = eng._lookup_mt(self.hash)
                    self.until(lambda: mt.checked)
                    time.sleep(0.5)
                    self.assertTrue(mt.primary.complete)
                    self.assertFalse(self.read)
                    self.assertFalse(self.done)
                    # A reader still gets nothing that was not checked.
                    self.assertTrue(eng.attach(self.hash, 'r'))
                    self.assertTrue(eng.wait_piece(self.hash, 'r', 5, timeout=5)['ready'])
                    self.assertEqual(self.read, [5])
                    eng.remove_torrent([self.hash], delete_files=False)

    def test_a_film_without_resume_data_is_checked_once(self):
        with self.engine() as eng:
            self.imports(eng, self.resume(32), state='LT_SEEDING')
        for resume in (None, b'damaged'):
            with self.subTest(resume=resume), patch.object(Ledger, 'read_resume', return_value=resume), self.engine() as eng:
                mt = eng._lookup_mt(self.hash)
                self.until(lambda: mt.primary.complete)
                time.sleep(0.5)
                self.assertFalse(self.read)
                self.assertFalse(self.done)

    def test_a_piece_that_was_lost_is_checked_when_it_comes_again(self):
        with self.engine() as eng:
            self.imports(eng, self.resume(32), state='LT_SEEDING')
        with self.engine() as eng:
            mt = eng._lookup_mt(self.hash)
            self.until(lambda: mt.primary.complete)
            with self.film.open('r+b') as f:
                f.seek(5 * self.WIDTH)
                f.write(bytes(self.WIDTH))
            mt.handle.force_recheck()
            self.until(lambda: not mt.handle.have_piece(5) and mt.handle.have_piece(31))
            mt.handle.connect_peer(('127.0.0.1', self.seeds.listen_port()))
            self.until(lambda: 5 in mt.primary.disk_verified)

    def test_a_film_that_was_complete_when_the_engine_stopped_is_announced(self):
        with patch.object(LtEngine, '_on_permanent_complete') as complete, self.engine() as eng:
            self.imports(eng, self.with_seed(self.resume(16)))
            self.until(lambda: complete.called)
        self.assertFalse(self.done)
        with self.engine() as eng:
            self.until(lambda: self.done)
            self.assertFalse(self.read)
            self.assertEqual(eng.ledger.get_owner(self.hash)['state'], 'LT_SEEDING')
        with self.engine() as eng:
            time.sleep(0.5)
            self.assertFalse(self.done)

    def test_a_late_alert_about_a_removed_torrent_says_nothing_about_the_same_one_that_has_come_back(self):
        handle, held = LtEngine._handle_alert, []
        late = SimpleNamespace(handle=Mock(info_hash=lambda: self.hash))

        def holds(eng, alert):
            return held.append(1) if isinstance(alert, lt.torrent_checked_alert) else handle(eng, alert)

        with patch.object(LtEngine, '_handle_alert', holds), self.engine() as eng:
            eng._on_torrent_checked(late)
            self.imports(eng, self.resume(32), state='LT_SEEDING')
            eng._on_torrent_checked(late)
            mt = eng._lookup_mt(self.hash)
            self.assertFalse(mt.checked)
            self.until(lambda: held)
            eng._on_torrent_checked(SimpleNamespace(handle=mt.handle))
            self.assertTrue(mt.checked)
            self.assertFalse(self.read)

    def test_alerts_that_were_lost_do_not_keep_a_film_from_its_end(self):
        handle = LtEngine._handle_alert

        def loses(eng, alert):
            return eng._on_alerts_dropped() if isinstance(alert, lt.torrent_checked_alert) else handle(eng, alert)

        with patch.object(LtEngine, '_handle_alert', loses), self.engine() as eng, \
                self.assertLogs('spectre_lt.engine', 'WARNING'):
            self.imports(eng, self.with_seed(self.resume(16)))
            self.until(lambda: self.done)
            self.assertEqual(self.film.read_bytes(), self.payload)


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
