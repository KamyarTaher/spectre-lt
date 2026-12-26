"""End-to-end integration tests with a real libtorrent 2.0 loopback swarm.

Skipped cleanly when python3-libtorrent is not installed in the local Python environment.
Run inside the provided Ubuntu Dockerfile to execute against real libtorrent 2.0.
"""
import base64
from concurrent.futures import ThreadPoolExecutor
import contextlib
import itertools
from dataclasses import replace
import hashlib
import logging
from pathlib import Path
import random
import socket
import sqlite3
import struct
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

from spectre_lt import engine, torrent_id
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

    def test_a_removal_leaves_an_addition_alone_that_is_not_all_there_yet(self):
        resume = self.resume(32)
        with self.engine() as eng:
            eng.stop_announce_timeout, register, lookup = 0, eng.ledger.register_permanent, eng._lookup_mt

            def only_its_row(add):
                def then_somebody_removes(*args, **kwargs):
                    register(*args, **kwargs)
                    eng.remove_torrent([self.hash])

                with patch.object(eng.ledger, 'register_permanent', then_somebody_removes):
                    add()

            def between_two_looks(add):
                def nothing_yet(_):
                    eng._lookup_mt = lookup
                    add()

                eng._lookup_mt = nothing_yet
                eng.remove_torrent([self.hash])

            for (name, add), when in itertools.product(
                    (('torrent', lambda: eng.add_manual(raw_torrent=self.raw)),
                     ('link', lambda: eng.add_manual(magnet=f'magnet:?xt=urn:btih:{self.hash}')),
                     ('import', lambda: eng.import_torrent(self.raw, resume, save_path=self.folder))),
                    (only_its_row, between_two_looks)):
                with self.subTest(name, when=when.__name__):
                    when(add)
                    self.assertIsNotNone(eng._lookup_mt(self.hash))
                    self.assertIsNotNone(eng.ledger.get_owner(self.hash))
                    self.assertTrue(name != 'import' or self.resume_file.is_file())
                    self.assertEqual(eng._claiming, [])
                    eng.remove_torrent([self.hash])  # Now it is all there, and goes.
                    self.assertIsNone(eng._lookup_mt(self.hash))
                    self.assertIsNone(eng.ledger.get_owner(self.hash))

    def ways_in(self, eng, trackers=()):
        link = f'magnet:?xt=urn:btih:{self.hash}&' + urlencode([('tr', url) for url in trackers])
        resume = self.resume(32)
        return {'torrent': lambda: eng.add_manual(raw_torrent=self.raw), 'link': lambda: eng.add_manual(magnet=link),
                'import': lambda: eng.import_torrent(self.raw, resume, save_path=self.folder),
                'claim': lambda: eng.claim(self.raw), 'claimed link': lambda: eng.claim(magnet=link, metadata_timeout=0.5)}

    def test_two_who_add_the_same_film_at_once_get_the_same(self):
        with self.engine() as eng, ThreadPoolExecutor(2) as pool:
            eng.stop_announce_timeout, enter, ways = 0, eng._add_torrent, self.ways_in(eng)
            for one, other in itertools.product(ways, repeat=2):
                with self.subTest(one=one, other=other):
                    entered, inside, looked, look = [], threading.Event(), threading.Event(), eng._lookup_any

                    def slowly(params):
                        entered.append(params)
                        inside.set()
                        looked.wait(0.1)  # The other one looks for the film now, if it may.
                        return enter(params)

                    def look_too(ids):
                        if inside.is_set():
                            looked.set()
                        return look(ids)

                    with patch.object(eng, '_add_torrent', slowly), patch.object(eng, '_lookup_any', look_too):
                        first = pool.submit(ways[one])
                        self.assertTrue(inside.wait(5))
                        second = pool.submit(ways[other])
                        for added in first, second:  # Nobody here has the metadata of the link.
                            exc = added.exception(20)
                            self.assertIn(type(exc), (type(None), TimeoutError))
                            if exc is None:
                                self.assertIsNotNone(added.result())
                    self.assertEqual(len(entered), 1)
                    self.assertEqual(len(eng.session.get_torrents()), 1)
                    self.assertIsNotNone(eng.ledger.get_owner(self.hash))
                    self.assertEqual((eng._claiming, eng._adding), ([], []))
                    eng.remove_torrent([self.hash])

    def test_a_film_that_cannot_be_entered_everywhere_leaves_again(self):
        with self.engine() as eng:
            eng.stop_announce_timeout = 0
            ways = self.ways_in(eng, ['http://127.0.0.1:1/one', 'http://127.0.0.1:2/two'])
            for (name, add), (where, what) in itertools.product(ways.items(), ((eng.ledger, 'register_permanent'), (eng, '_register'))):
                if what == 'register_permanent' and name.startswith('claim'):
                    continue
                with self.subTest(name, what=what):
                    with patch.object(where, what, side_effect=sqlite3.OperationalError('disk I/O error')), \
                            self.assertRaises(sqlite3.OperationalError):
                        add()
                    self.assertEqual(eng.session.get_torrents(), [])
                    self.assertIsNone(eng.ledger.get_owner(self.hash))
                    self.assertFalse(self.resume_file.exists())
                    self.assertEqual((eng._claiming, eng._adding, eng._in_turn), ([], [], []))
                    with contextlib.suppress(TimeoutError):
                        add()  # And nothing is in the way of the next try.
                    self.assertIsNotNone(eng._lookup_mt(self.hash))
                    eng.remove_torrent([self.hash])

    def test_a_failed_addition_leaves_the_row_alone_that_was_there_before(self):
        resume = self.resume(32)
        with self.engine() as eng:
            self.imports(eng, resume, state='LT_SEEDING')
        with patch.object(LtEngine, '_add_torrent', side_effect=RuntimeError), self.engine() as eng:
            self.assertFalse(eng.torrents)  # It could not be loaded this time.
        with patch.object(LtEngine, '_load_persistent'), self.engine() as eng:
            with patch.object(eng.ledger, 'register_permanent', side_effect=sqlite3.OperationalError), \
                    self.assertRaises(sqlite3.OperationalError):
                eng.add_manual(raw_torrent=self.raw)
            self.assertEqual(eng.session.get_torrents(), [])
            self.assertIsNotNone(eng.ledger.get_owner(self.hash))

    def test_a_film_of_both_versions_is_the_same_under_each_of_its_hashes(self):
        ids = torrent_id.identities(self.raw)
        self.assertEqual((len(ids), ids[0]), (3, self.hash))
        link = f'magnet:?xt=urn:btih:{ids[1]}'
        with self.engine() as eng:
            eng.stop_announce_timeout = 0
            ways = lambda: eng.add_manual(raw_torrent=self.raw), lambda: eng.add_manual(magnet=link)
            for first, then in itertools.permutations(ways):
                h = first()['hash']
                self.assertEqual(then(), {'ok': True, 'hash': h, 'duplicate': True})
                self.assertEqual([row['hash'] for row in eng.ledger.list_owners()], [h])
                eng.remove_torrent([h])
            eng.claim(self.raw)
            self.assertEqual(eng.claim(magnet=link, metadata_timeout=0.5)['hash'], self.hash)

    def test_a_link_that_is_given_up_while_it_is_claimed_does_not_run_on(self):
        with self.engine() as eng:
            claim = eng.ledger.claim

            def then_somebody_gives_up(*args, **kwargs):
                claim(*args, **kwargs)
                self.assertTrue(eng.abandon(self.hash)['abandoned'])

            with patch.object(eng.ledger, 'claim', then_somebody_gives_up), self.assertRaises(RuntimeError):
                eng.claim(magnet=f'magnet:?xt=urn:btih:{self.hash}', intent='prebuffer', metadata_timeout=0.5)
            self.assertIsNone(eng._lookup_mt(self.hash))
            self.assertEqual(eng.session.get_torrents(), [])
            self.assertFalse(self.resume_file.exists())

    def test_review_fixes_hybrid_metadata_timeouts_shutdown_and_rollbacks(self):
        ids = torrent_id.identities(self.raw)
        v2_trunc, v1, v2_full = ids[0], ids[1], ids[2]
        v1_link = f'magnet:?xt=urn:btih:{v1}'
        v2_link = f'magnet:?xt=urn:btmh:1220{v2_full}'
        resume = self.resume(32)

        with self.engine() as eng:
            eng.stop_announce_timeout = 0

            # 1 & 9: v1 magnet upgraded by claim(raw) registers v2 aliases and returns metadata (not None).
            eng.add_manual(magnet=v1_link)
            got = eng.claim(self.raw)
            self.assertIsNotNone(got)
            self.assertEqual(got['hash'], v1)
            self.assertEqual(eng.add_manual(magnet=v2_link), {'ok': True, 'hash': v1, 'duplicate': True})
            self.assertEqual(len(eng.torrents), 1)
            self.assertEqual(len(eng.session.get_torrents()), 1)
            self.assertEqual(set(eng.ledger.get_owner(v1)['ids']), set(ids))
            eng.remove_torrent([v1])

            # 2: _one_at_a_time fails closed on timeout instead of entering concurrently.
            real_wait_for = eng._added.wait_for
            with eng._one_at_a_time([self.hash]), ThreadPoolExecutor(1) as pool:
                with patch.object(eng._added, 'wait_for', side_effect=lambda pred, timeout=None: real_wait_for(pred, 0.05)):
                    with self.assertRaises(TimeoutError):
                        pool.submit(eng.add_manual, raw_torrent=self.raw).result(5)

            # 3: _or_out_again unregisters mt when _take_stock raises inside _register.
            with patch.object(eng, '_take_stock', side_effect=OSError('No space left on device')):
                real_add = eng._add_torrent

                def mark_early(params):
                    h = real_add(params)
                    with eng.lock:
                        eng._checked_early.add(h)
                    return h

                with patch.object(eng, '_add_torrent', mark_early), self.assertRaises(OSError):
                    eng.import_torrent(self.raw, resume, save_path=self.folder)
            self.assertIsNone(eng._lookup_mt(self.hash))
            self.assertEqual(eng.session.get_torrents(), [])
            self.assertIsNone(eng.ledger.get_owner(self.hash))

            # 4: wake_all unblocks a thread waiting in _one_at_a_time immediately.
            with eng._one_at_a_time([self.hash]), ThreadPoolExecutor(1) as pool:
                fut = pool.submit(eng.add_manual, raw_torrent=self.raw)
                time.sleep(0.05)
                t0 = time.monotonic()
                eng.wake_all()
                with self.assertRaises(RuntimeError):
                    fut.result(2)
                self.assertLess(time.monotonic() - t0, 1.0)
            eng._rpc_closing.clear()

            # 5: claim waits for a stopping torrent instead of failing with already-owned.
            eng.claim(self.raw)
            mt = eng._lookup_mt(self.hash)
            with ThreadPoolExecutor(2) as pool:
                mt.removal.acquire()
                try:
                    rem = pool.submit(eng.remove_torrent, [self.hash], delete_files=True)
                    deadline = time.monotonic() + 2
                    while not mt.stopping and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(mt.stopping)
                    reclaim = pool.submit(eng.claim, self.raw)
                    time.sleep(0.05)
                    self.assertFalse(reclaim.done())
                finally:
                    mt.removal.release()
                rem.result(5)
                self.assertEqual(reclaim.result(5)['hash'], self.hash)
            eng.remove_torrent([self.hash])

            # 6a: add_manual refuses to overwrite an active CLAIMED row.
            eng.ledger.claim(self.hash, ids, self.raw, intent='play')
            with self.assertRaises(ValueError):
                eng.add_manual(raw_torrent=self.raw)
            self.assertEqual(eng.ledger.get_owner(self.hash)['state'], 'CLAIMED')
            self.assertEqual(eng.session.get_torrents(), [])

            # 6b: already_claimed=True refuses to steal a replaced CLAIMED row (prebuffer -> play).
            eng.ledger.delete_owner(self.hash)
            eng.ledger.claim(self.hash, ids, self.raw, intent='prebuffer')
            real_mkdir = Path.mkdir

            tmp_path = eng.ledger.safe_tmp_path(self.hash)
            swapped = [False]

            def swap_to_play(path_self, *args, **kwargs):
                real_mkdir(path_self, *args, **kwargs)
                if path_self == tmp_path and not swapped[0]:
                    swapped[0] = True
                    eng.ledger.delete_owner(self.hash)
                    eng.ledger.claim(self.hash, ids, self.raw, intent='play')

            with patch.object(Path, 'mkdir', swap_to_play), self.assertRaises(RuntimeError):
                eng.claim(self.raw, intent='prebuffer', already_claimed=True)
            self.assertTrue(swapped[0])
            row_after = eng.ledger.get_owner(self.hash)
            self.assertEqual((row_after['state'], row_after['intent']), ('CLAIMED', 'play'))
            self.assertEqual(eng.claim(self.raw, intent='play', already_claimed=True)['hash'], self.hash)
            eng.remove_torrent([self.hash])

            # 6c: failing add_manual(v1) does not leak a duplicate row when an unloaded v2 row exists.
            eng.ledger.register_permanent(v2_trunc, ids, self.raw, save_path=self.folder, state='LT_SEEDING')
            with patch.object(eng, '_register', side_effect=sqlite3.OperationalError('db error')), \
                    self.assertRaises(sqlite3.OperationalError):
                eng.add_manual(magnet=v1_link)
            self.assertEqual([r['hash'] for r in eng.ledger.list_owners()], [v2_trunc])
            eng.ledger.delete_owner(v2_trunc)

            # 7: import_torrent cleans up on failure before register AND deletes resume when delete_owner fails.
            with patch.object(torrent_id, 'is_video_name', side_effect=RuntimeError('gap failure')), \
                    self.assertRaises(RuntimeError):
                eng.import_torrent(self.raw, resume, save_path=self.folder)
            self.assertEqual(eng.session.get_torrents(), [])
            self.assertEqual((eng._claiming, eng._adding, eng._in_turn), ([], [], []))

            with patch.object(eng.ledger, 'register_permanent', side_effect=sqlite3.OperationalError('readonly')), \
                    patch.object(eng.ledger, 'delete_owner', side_effect=sqlite3.OperationalError('readonly')), \
                    self.assertRaises(sqlite3.OperationalError):
                eng.import_torrent(self.raw, resume, save_path=self.folder)
            self.assertFalse(self.resume_file.exists())
            self.assertEqual(eng.session.get_torrents(), [])

            # 8: _claim_torrent cleans up its CLAIMED row when ledger.transition raises.
            with patch.object(eng.ledger, 'transition', side_effect=sqlite3.OperationalError('busy')), \
                    self.assertRaises(sqlite3.OperationalError):
                eng.claim(self.raw)
            self.assertIsNone(eng.ledger.get_owner(self.hash))

            # 9: upgrading a tracker-less private magnet with claim(raw) preserves trackers, web seeds, _in_turn, and restart.
            t_urls = ['http://127.0.0.1:1/one', 'http://127.0.0.1:2/two']
            d_tr = lt.bdecode(self.raw)
            d_tr[b'info'][b'private'] = 1
            d_tr[b'announce'] = t_urls[0].encode()
            d_tr[b'announce-list'] = [[u.encode()] for u in t_urls]
            d_tr[b'url-list'] = [b'http://127.0.0.1:3/seed']
            raw_tr = bytes(lt.bencode(d_tr))
            self.assertTrue(lt.torrent_info(raw_tr).priv())
            tr_ids = torrent_id.identities(raw_tr)
            eng.add_manual(magnet=f'magnet:?xt=urn:btih:{tr_ids[1]}')
            upgraded = eng.claim(raw_tr)
            self.assertEqual(upgraded['hash'], tr_ids[1])
            mt_up = eng._lookup_mt(tr_ids[1])
            self.assertEqual([t['url'] for t in mt_up.handle.trackers()], t_urls)
            self.assertEqual(list(mt_up.handle.url_seeds()), ['http://127.0.0.1:3/seed'])
            self.assertIn(mt_up.handle, eng._in_turn)
            blob_tr = torrent_id.trackers(eng.ledger.get_torrent_blob(tr_ids[1]))
            self.assertEqual(blob_tr, t_urls)
            eng.remove_torrent([tr_ids[1]])

            # 10: v2 magnet racing before _accept_metadata registers aliases cannot duplicate ManagedTorrent.
            with patch.object(eng, '_accept_metadata'):
                eng.add_manual(magnet=v1_link)
                mt_race = eng._lookup_mt(v1)
                mt_race.handle.set_metadata(bytes(lt.torrent_info(self.raw).info_section()))
                with self.assertRaises(ValueError):
                    eng.add_manual(magnet=v2_link)
                self.assertEqual(len(eng.torrents), 1)
                self.assertTrue(mt_race.handle.is_valid())
            eng.remove_torrent([v1])

            # 11: already_claimed=True waiting in _one_at_a_time refuses to steal a replaced row.
            eng.ledger.claim(self.hash, ids, self.raw, intent='prebuffer')
            with ThreadPoolExecutor(1) as pool:
                with eng._one_at_a_time(ids):
                    pre = pool.submit(eng.claim, self.raw, intent='prebuffer', already_claimed=True)
                    time.sleep(0.05)
                    eng.ledger.delete_owner(self.hash)
                    eng.ledger.claim(self.hash, ids, self.raw, intent='play')
                with self.assertRaises(RuntimeError):
                    pre.result(5)
            row_kept = eng.ledger.get_owner(self.hash)
            self.assertEqual((row_kept['state'], row_kept['intent']), ('CLAIMED', 'play'))
            eng.ledger.delete_owner(self.hash)

            # 11b: already_claimed=True whose row is already gone before entering claim() cannot steal a play row added during the wait.
            with ThreadPoolExecutor(1) as pool:
                with eng._one_at_a_time(ids):
                    pre_gone = pool.submit(eng.claim, self.raw, intent='prebuffer', already_claimed=True)
                    time.sleep(0.05)
                    eng.ledger.claim(self.hash, ids, self.raw, intent='play')
                with self.assertRaises(RuntimeError):
                    pre_gone.result(5)
            row_kept2 = eng.ledger.get_owner(self.hash)
            self.assertEqual((row_kept2['state'], row_kept2['intent']), ('CLAIMED', 'play'))
            eng.ledger.delete_owner(self.hash)

            # 12: bad file_name on waiting magnet falls through to a fresh claim instead of returning None.
            with ThreadPoolExecutor(1) as pool:
                bad_mag = pool.submit(eng.claim, magnet=v1_link, file_name='nope.mkv', metadata_timeout=1.0)
                self.until(lambda: eng._lookup_mt(v1) is not None)
                got_fresh = eng.claim(self.raw)
                self.assertIsNotNone(got_fresh)
                self.assertEqual(got_fresh['hash'], self.hash)
                with self.assertRaises((ValueError, TimeoutError)):
                    bad_mag.result(5)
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

    def test_add_manual_adds_paused_before_register_and_resumes_after(self):
        with self.engine() as eng:
            eng.stop_announce_timeout = 0
            link = f'magnet:?xt=urn:btih:{self.hash}'
            for label, add in (('torrent', lambda: eng.add_manual(raw_torrent=self.raw, paused=False)),
                               ('magnet', lambda: eng.add_manual(magnet=link, paused=False))):
                with self.subTest(label=label):
                    seen_flags = []
                    real_add = eng._add_torrent
                    real_register = eng._register
                    registered_before_resume = []

                    def spy_add(params):
                        seen_flags.append(bool(params.flags & lt.torrent_flags.paused))
                        return real_add(params)

                    def spy_register(mt):
                        real_register(mt)
                        # At registration time the handle must still be paused so no alerts ran early.
                        registered_before_resume.append(bool(mt.handle.flags() & lt.torrent_flags.paused))

                    try:
                        with patch.object(eng, '_add_torrent', side_effect=spy_add), \
                                patch.object(eng, '_register', side_effect=spy_register):
                            res = add()
                        self.assertTrue(res['ok'])
                        self.assertEqual(seen_flags, [True])
                        self.assertEqual(registered_before_resume, [True])
                        mt = eng._lookup_mt(self.hash)
                        self.assertIsNotNone(mt)
                        self.assertFalse(mt.paused)
                        self.assertFalse(bool(mt.handle.flags() & lt.torrent_flags.paused))
                    finally:
                        eng.remove_torrent([self.hash])

            # Concurrent pause_torrent before resume must not be undone by add_manual.
            real_register = eng._register

            def pause_during_register(mt):
                real_register(mt)
                eng.pause_torrent([mt.hash])

            try:
                with patch.object(eng, '_register', side_effect=pause_during_register):
                    res = eng.add_manual(raw_torrent=self.raw, paused=False)
                self.assertTrue(res['ok'])
                mt = eng._lookup_mt(self.hash)
                self.assertTrue(mt.paused)
                self.assertTrue(bool(mt.handle.flags() & lt.torrent_flags.paused))
            finally:
                eng.remove_torrent([self.hash])

            # Supervise poll running between _register and resume must NOT leave an unpaused add or import paused.
            resume_buf = self.resume(32)
            for label, add in (
                ('torrent', lambda: eng.add_manual(raw_torrent=self.raw, paused=False)),
                ('magnet', lambda: eng.add_manual(magnet=link, paused=False)),
                ('import', lambda: eng.import_torrent(self.raw, resume_buf, save_path=self.folder, paused=False)),
            ):
                with self.subTest(poll_race=label):
                    def hold_after_register(mt):
                        real_register(mt)
                        # Wait long enough for _supervise_loop (0.5 s cadence) to poll st.paused while still paused.
                        self.until(lambda: mt.last_status_poll > 0)

                    try:
                        with patch.object(eng, '_register', side_effect=hold_after_register):
                            res = add()
                        self.assertTrue(res['ok'])
                        mt = eng._lookup_mt(self.hash)
                        self.assertFalse(mt.paused)
                        self.assertFalse(mt.starting)
                        self.assertFalse(bool(mt.handle.flags() & lt.torrent_flags.paused))
                    finally:
                        eng.remove_torrent([self.hash])

            # import_torrent saves the requested pause flag into fastresume in both directions.
            for want_paused in (True, False):
                with self.subTest(import_save_paused=want_paused):
                    src_params = lt.read_resume_data(resume_buf)
                    if want_paused:
                        src_params.flags &= ~lt.torrent_flags.paused
                    else:
                        src_params.flags |= lt.torrent_flags.paused
                    src_bytes = lt.write_resume_data_buf(src_params)
                    try:
                        res = eng.import_torrent(self.raw, src_bytes, save_path=self.folder, paused=want_paused)
                        self.assertTrue(res['ok'])
                        def saved_paused():
                            raw_fr = eng.ledger.read_resume(self.hash)
                            if not raw_fr:
                                return None
                            p = lt.read_resume_data(raw_fr)
                            return bool(p.flags & lt.torrent_flags.paused)
                        self.until(lambda: saved_paused() is want_paused)
                    finally:
                        eng.remove_torrent([self.hash])

    def test_kill_switch_disabled_keeps_other_torrents_unblocked(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = Config(
                state_dir=root / 'state',
                data_dir=root / 'data',
                stream_tmp_dir=root / 'tmp',
                sock_path=root / 'ctl.sock',
                enable_dht=False,
                kill_switch=False,
            )
            cfg.ensure_dirs()
            eng = LtEngine(config=cfg, port=0, listen_interfaces='127.0.0.1:0', load_persistent=False)
            self.addCleanup(eng.shutdown)
            eng.stop_announce_timeout = 0
            eng.add_manual(raw_torrent=self.raw, paused=True)
            mt = eng._lookup_mt(self.hash)
            alert = SimpleNamespace(
                handle=mt.handle,
                failure_reason=lambda: 'Client not allowed',
                error_message=lambda: '',
                tracker_url=lambda: 'http://tracker.example/announce',
                error=None,
            )
            with self.assertLogs('spectre_lt.engine', 'WARNING'):
                eng._on_tracker_error(alert)
            self.assertIn('Client not allowed', mt.error)
            self.assertEqual(eng.ledger.kill_switches(), [])
            self.assertEqual(eng._refused_by, set())
            # Another torrent on the same tracker is NOT blocked.
            eng._check_trackers(['http://tracker.example/announce'])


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


class DhtNode(threading.Thread):
    """A node of the DHT on this machine. It names those that names(target) says, and for one torrent these ports as peers."""

    def __init__(self, test, number, names, torrent=b'', ports=()):
        super().__init__(daemon=True)
        self.number, self.names, self.torrent, self.ports, self.asked = number, names, torrent, ports, []
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.socket.bind(('127.0.0.1', 0))
        self.address = self.socket.getsockname()
        self.socket.settimeout(0.2)
        self.over = threading.Event()
        test.addCleanup(self.stop)
        self.start()

    def stop(self):
        self.over.set()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
            other.sendto(b'de', self.address)  # So that it looks up at once.
        self.join()
        self.socket.close()

    def compact(self):
        return self.number + socket.inet_aton('127.0.0.1') + struct.pack('>H', self.address[1])

    def run(self):
        while not self.over.is_set():
            try:
                data, sender = self.socket.recvfrom(4096)
            except TimeoutError:
                continue
            question = lt.bdecode(data)
            if question.get(b'y') != b'q':
                continue
            target = question[b'a'].get(b'info_hash') or question[b'a'].get(b'target') or b''
            self.asked.append(target)
            answer = {b'id': self.number, b'token': b'x', b'nodes': b''.join(n.compact() for n in self.names(target))}
            if self.ports and target == self.torrent:
                answer[b'values'] = [socket.inet_aton('127.0.0.1') + struct.pack('>H', port) for port in self.ports]
            self.socket.sendto(lt.bencode({b't': question[b't'], b'y': b'r', b'r': answer}), sender)


@unittest.skipUnless(lt is not None, 'python3-libtorrent is not installed')
class DhtTests(unittest.TestCase):
    """A film whose only source is the DHT."""

    setUp, until = RestartTests.setUp, RestartTests.until
    WIDTH = RestartTests.WIDTH

    def test_nodes_that_name_only_each_other_do_not_keep_a_film_waiting(self):
        film, numbers = bytes.fromhex(self.hash), random.Random(5)
        self.until(self.seeds.listen_port)
        ring = []
        for _ in range(30):  # As far from the film as those of 2026-12-24: the first bit is the same, the second is not.
            ring.append(DhtNode(self, bytes([film[0] ^ 0x40]) + numbers.randbytes(19),
                                lambda _, i=len(ring): [ring[(i + k) % len(ring)] for k in range(1, 9)]))
        knows = DhtNode(self, film[:3] + numbers.randbytes(17), lambda _: [], film, [self.seeds.listen_port()])
        server = DhtNode(self, numbers.randbytes(20), lambda target: [knows] if target == film else ring[:3])
        self.cfg = replace(self.cfg, enable_dht=True)
        # Everybody has the same address here. libtorrent otherwise takes one node of each, and nothing from those that say much.
        same_address = {'dht_restrict_routing_ips': False, 'dht_restrict_search_ips': False, 'dht_ignore_dark_internet': False,
                        'dht_block_ratelimit': 1_000_000}
        with patch.object(engine, 'DHT_SERVERS', '127.0.0.1:%d' % server.address[1]):
            eng = LtEngine(config=self.cfg, extra_settings=same_address)
            try:
                self.until(lambda: sum(bool(n.asked) for n in ring) > 20)
                mt = eng._lookup_mt(eng.claim(self.raw)['hash'])
                with mt.cond:
                    mt.waits[object()] = 0, None  # Somebody waits for the beginning.
                self.until(lambda: mt.handle.status().total_payload_download)
            finally:
                eng.shutdown()

    def test_what_the_servers_of_the_dht_name_next_to_a_film(self):
        film, second = bytes.fromhex(self.hash), bytes(range(20))
        far, near, other = (DhtNode(self, bytes(20), lambda _: []) for _ in range(3))
        servers = [DhtNode(self, bytes(20), lambda target, there=there: [there] if target == film else [other] if target == second else []).address
                   for there in (far, near)]
        self.assertEqual({*engine._nodes_near([film], servers, ['127.0.0.1'])}, {far.address, near.address})
        self.assertEqual({*engine._nodes_near([film, second], servers, ['127.0.0.1'])}, {far.address, near.address, other.address})

    def answers(self, *answers, address='127.0.0.1', seconds=5.0):
        """What the engine takes from a server that gives these answers to one question, and how long it waits for more.

        An answer is a function: from the question it makes a message, and maybe says who sends it instead of the server.
        """
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as stranger:
            for each in server, stranger:
                each.settimeout(5)
                each.bind(('127.0.0.1', 0))

            def serve():
                data, sender = server.recvfrom(4096)
                for answer in answers:
                    message, by_stranger = answer(lt.bdecode(data))
                    (stranger if by_stranger else server).sendto(message, sender)

            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            began = time.monotonic()
            nodes = [*engine._nodes_near([bytes(20)], [server.getsockname()], [address], seconds)]
            took = time.monotonic() - began
            thread.join(5)
            return nodes, took

    @staticmethod
    def answer(*nodes, by_stranger=False, **other):
        packed = b''.join(bytes(20) + socket.inet_aton(ip) + struct.pack('>H', port) for ip, port in nodes)
        return lambda question: (lt.bencode({b't': question[b't'], b'y': b'r', b'r': {b'nodes': packed},
                                             **{name.encode(): value for name, value in other.items()}}), by_stranger)

    def test_only_an_answer_to_the_own_question_counts(self):
        right, wrong = self.answer(('192.0.2.1', 1)), ('192.0.2.2', 2)
        for name, junk in (('number', self.answer(wrong, t=b'near')), ('kind', self.answer(wrong, y=b'q')), ('no kind', self.answer(wrong, y=7)),
                           ('sender', self.answer(wrong, by_stranger=True)), ('text', lambda _: (b'x', False)), ('empty', lambda _: (b'de', False)),
                           ('list', lambda _: (b'le', False))):
            with self.subTest(name):
                self.assertEqual(self.answers(junk, junk, junk, right)[0], [('192.0.2.1', 1)])
        # Each server says it once, and then nobody waits for more.
        nodes, took = self.answers(right, self.answer(wrong))
        self.assertEqual(nodes, [('192.0.2.1', 1)])
        self.assertLess(took, 4)
        for name, useless in ('short', {b'nodes': b'short'}), ('a number', {b'nodes': 7}), ('nothing', {}), ('no dictionary', 7):
            with self.subTest(name):
                nodes, took = self.answers(self.answer(r=useless))
                self.assertEqual(nodes, [])
                self.assertLess(took, 4)

    def test_a_server_cannot_send_the_engine_anywhere(self):
        many = [(f'8.8.{i}.8', 1) for i in range(150)]
        self.assertEqual(self.answers(self.answer(*many))[0], many[:16])
        self.assertEqual(self.answers(self.answer(*[('8.8.8.8', 1)] * 9, ('8.8.8.8', 0)))[0], [('8.8.8.8', 1)])
        inside = [(ip, 1) for ip in ('127.0.0.1', '10.0.0.1', '192.168.1.1', '169.254.1.1', '100.64.0.1', '0.0.0.0', '224.0.0.1', '255.255.255.255')]
        self.assertEqual(self.answers(self.answer(*inside))[0], inside)  # From one on this machine.
        real = engine.ipaddress.IPv4Address

        class Elsewhere(real):  # Nobody on the internet is asked here, so this machine is taken for one there.
            is_global = property(lambda self: str(self) == '127.0.0.1' or real(self).is_global)

        with patch.object(engine.ipaddress, 'IPv4Address', Elsewhere):
            self.assertEqual(self.answers(self.answer(*inside[1:], ('8.8.8.8', 1)))[0], [('8.8.8.8', 1)])

    def test_the_servers_are_asked_from_the_first_address_that_reaches_them(self):
        near = DhtNode(self, bytes(20), lambda _: [])
        server = DhtNode(self, bytes(20), lambda _: [near])

        class Cut(socket.socket):
            def sendto(self, *args):
                if self.getsockname()[0] == '127.0.0.1':
                    raise OSError('no way from here')
                return super().sendto(*args)

        with patch.object(engine.socket, 'socket', Cut):  # The first belongs to somebody else, and the second leads nowhere.
            self.assertEqual([*engine._nodes_near([bytes(20)], [server.address], ['192.0.2.1', '127.0.0.1', '0.0.0.0'])], [near.address])
        began = time.monotonic()
        # Nobody to ask: a server that is still known by its name only, whose resolver hangs and would do so again, and one with IPv6.
        for servers in [('localhost', server.address[1])], [('::1', server.address[1])], []:
            self.assertEqual([*engine._nodes_near([bytes(20)], servers, ['0.0.0.0'], 10)], [])
        self.assertLess(time.monotonic() - began, 5)

    def test_the_engine_asks_nobody_past_the_way_that_libtorrent_was_given(self):
        for interfaces, addresses in (('0.0.0.0:6881', ['0.0.0.0']), ('[::]:6881, 127.0.0.1:0 ,tun9:6881,0.0.0.0:5', ['127.0.0.1', '0.0.0.0']),
                                      ('192.0.2.7:6881,10.8.0.2:6881', []),  # Perhaps that of a tunnel.
                                      ('tun9:6881', []), ('[::]:6881', []), ('', []), ('localhost:0', []), ('0:0,127.1:0', [])):
            self.assertEqual(engine._own_addresses({'listen_interfaces': interfaces}), addresses, interfaces)
        for settings in ({'proxy_type': 2, 'proxy_hostname': '127.0.0.1', 'proxy_port': 9}, {'outgoing_interfaces': 'tun9'},
                         {'i2p_hostname': '127.0.0.1', 'i2p_port': 9}, {'anonymous_mode': True}, {}):
            with self.subTest(settings):
                eng = LtEngine(config=self.cfg, extra_settings=settings)
                try:
                    self.assertEqual(eng._own_addresses, [] if settings else ['127.0.0.1'])
                finally:
                    eng.shutdown()


if __name__ == '__main__':
    unittest.main()
