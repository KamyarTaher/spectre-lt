"""End-to-end scheduling and verification tests with a deterministic native handle."""
import base64
import contextlib
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
import errno
import gc
import hashlib
import inspect
import itertools
import json
import os
from pathlib import Path
import queue
import socket
import struct
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch
from urllib.request import Request, urlopen
import weakref

from spectre_lt import _matroska, _ram, engine
from spectre_lt.config import Config, PLAY_BUFFER_DL_LIMIT, PLAY_UPLOAD_RATE_LIMIT
from spectre_lt.daemon import LtDaemon
from spectre_lt.engine import AIM_SECONDS, NEXT_DEADLINE_MS as NEXT, LtEngine, ManagedTorrent, compute_window_locked
from spectre_lt.ledger import MAX_BINARY_FRAME_BYTES, Ledger, RpcClient
from spectre_lt.stream import HttpRangeBridge, LtPieceFile, _ReaderPool
from tests.test_engine import _FakeHandle, _FakeTorrentInfo
from tests.test_torrent_id import make_v1_single_torrent

MIB = 1024**2
HASH = 'f' * 40


def seek_head(offset):
    # Empty EBML header and unknown-sized Segment, followed by an unrelated Void.
    root = bytes.fromhex('1a45dfa380 18538067ff')
    seek = bytes.fromhex('53ab84 1c53bb6b 53ac84') + (offset - len(root)).to_bytes(4, 'big')
    entry = bytes.fromhex('4dbb') + bytes([128 + len(seek)]) + seek
    return root + bytes.fromhex('ec820000 114d9b74') + bytes([128 + len(entry)]) + entry


class Handle(_FakeHandle):
    def info_hash(self):
        return HASH

    def have_piece(self, idx):
        return False

    def read_piece(self, idx):
        self.calls.append(('read_piece', idx))

    def resume(self):
        self.calls.append(('resume',))


class LocalRPC:
    def __init__(self, eng):
        self.daemon = LtDaemon(config=eng.config)
        self.daemon.engine = eng
        self.calls = []

    def call(self, cmd, timeout=1, **params):
        self.calls.append((cmd, params))
        return self.daemon.dispatch({'cmd': cmd, **params})


class StreamingPaths(unittest.TestCase):
    def setUp(self):
        binding = patch.object(engine, 'lt', None)
        binding.start()
        self.addCleanup(binding.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        eng = self.eng = LtEngine.__new__(LtEngine)
        eng.lock = threading.RLock()
        eng._limits_lock = threading.Lock()
        eng._background_dl_limit = 65536
        eng._wireless = False
        eng.metadata_loader = None
        eng.verify_q = queue.PriorityQueue()
        eng._verify_seq = itertools.count()
        eng._ram_slots = threading.BoundedSemaphore(4)
        eng._ram_workers = ThreadPoolExecutor(max_workers=1, thread_name_prefix='test-ram')
        eng._resume_writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix='test-resume')
        eng._bg_lock = threading.Lock()
        eng._bg_threads = set()
        eng._rpc_closing = threading.Event()
        eng.shutdown_ev = threading.Event()
        eng._explicit_rates = {}
        eng._alerts_lost = False
        eng._checked_early = set()
        eng._turns, eng._in_turn, eng._held_back, eng._dht = threading.Lock(), [], [], True
        eng._claiming, eng._claiming_lock = [], threading.Lock()
        eng._adding, eng._added = [], threading.Condition()
        eng._utp_out = False
        eng._pump_pass = 0
        eng._blocks_lock = threading.Lock()
        eng._queue_lock = threading.Lock()
        eng._blocks_until = float('inf')
        eng._own_addresses, eng._dht_waiting, eng._dht_worker, eng._dht_nodes = ['0.0.0.0'], set(), None, 100
        eng.session = Mock()
        eng.config = Config(self.root / 'state', self.root / 'data', self.root / 'tmp', self.root / 'sock')
        eng.ledger = Ledger(eng.config)
        eng._on_permanent_complete = Mock()
        self.disk_thread = None
        self.install()
        self.addCleanup(self.cleanup_engine)

    def install(self, width=MIB, entries=None, file_index=0, intent='play', cap_bytes=0):
        ti = _FakeTorrentInfo(entries or [('movie.mkv', 40 * width)], width)
        self.handle = Handle(ti.files().num_files())
        self.mt = ManagedTorrent(HASH, [HASH], self.handle, ti, self.root, file_index,
                                 intent=intent, cap_bytes=cap_bytes)
        self.t = self.mt.primary
        self.t.readers.add('r')
        self.mt.reader_file['r'] = file_index
        self.eng.torrents = {HASH: self.mt}
        self.eng.handle_map = {HASH: self.mt}

    def cleanup_engine(self):
        self.eng.shutdown_ev.set()
        self.eng._ram_workers.shutdown()
        self.eng._resume_writer.shutdown()
        if self.disk_thread:
            self.disk_thread.join(1)
        if self.mt.guard_timer:
            self.mt.guard_timer.cancel()
        self.eng._join_bg_threads()
        self.t.clear_cache()

    def start_disk(self):
        self.disk_thread = threading.Thread(target=self.eng._verify_loop, daemon=True)
        self.disk_thread.start()

    def alert(self, idx, buf):
        self.eng._on_read_piece(SimpleNamespace(handle=self.handle, piece=idx, buffer=buf, error=None))

    def drain_ram(self):
        self.eng._ram_workers.submit(lambda: None).result(2)

    def window(self):
        with self.mt.cond:
            return compute_window_locked(self.mt)

    def test_blocked_reader_bounds_requests_by_speed_not_landing_reservation(self):
        w = MIB // 4
        self.install(w)
        self.eng.seek_hint(HASH, 'r', 10 * w)
        self.mt.rate_until = time.monotonic() + 4.0
        for speed, count in ((MIB, 4), (4 * MIB, 4), (7.5 * MIB, 6), (40 * MIB, 24)):
            with self.subTest(speed=speed):
                self.mt.line_rate = speed
                prios, deadlines = self.window()
                self.assertEqual([i for i, p in enumerate(prios) if p], [0] + list(range(10, 10 + count)))
                self.assertEqual(deadlines, {10: 0, 11: NEXT})
                self.assertEqual(self.t.landing_windows['r'], tuple(range(10, 34)))

    def test_pace_only_after_measuring_delivery_and_reopen_on_a_burst(self):
        peer = SimpleNamespace(ip=('127.0.0.1', 1), total_download=0)
        self.handle.get_peer_info = lambda: [peer]
        stall = engine.Stall(10)
        with patch.object(engine.time, 'monotonic', return_value=10.0) as clock:
            self.eng._apply_window(self.mt)
            self.assertEqual(sum(map(bool, self.mt.last_prios or ())), 6)
            self.eng._check_late(self.mt, self.handle, {(0, None)}, stall, 10.0)
            for n in range(1, 7):
                peer.total_download += MIB // 4
                clock.return_value = 10.0 + n * 0.05
                self.eng._check_late(self.mt, self.handle, {(0, None)}, stall, clock.return_value)
            self.assertEqual(sum(map(bool, self.mt.last_prios or ())), 2)
            peer.total_download += 2 * MIB
            clock.return_value = 10.35
            self.eng._check_late(self.mt, self.handle, {(0, None)}, stall, 10.35)
            self.assertEqual(sum(map(bool, self.mt.last_prios or ())), 6)
            self.assertFalse(self.t.verified)
            clock.return_value = 11.0
            self.eng.seek_hint(HASH, 'r', 10 * MIB)
            self.assertEqual(sum(map(bool, self.window()[0][1:])), 6)
            clock.return_value = 20
            self.assertEqual(sum(map(bool, self.window()[0][1:])), 6)

    def test_small_piece_landing_promotion_and_unselected_pack(self):
        w = MIB // 2
        self.install(w, [('first.mkv', w * 8), ('second.mkv', w * 40), ('last.mkv', w * 8)], 1)
        # Before measuring the line, allow 6 MiB, thirteen of these pieces. Promote a short first slice's successor.
        for left, expected in [(256 * 1024, [7] + [2] * 12), (256 * 1024 - 1, [7, 7] + [2] * 11)]:
            self.eng.seek_hint(HASH, 'r', 11 * w - left)
            p = 18
            self.assertEqual(self.t.landing_windows['r'], tuple(range(p, p + 13)))
            prios, deadlines = self.window()
            self.assertEqual(prios[p:p + 14], expected + [0])
            self.assertEqual(prios[:8] + prios[-8:], [0] * 16)
            self.assertEqual(prios[8:p], [2] + [0] * (p - 9))
            urgent = [p + i for i, v in enumerate(expected) if v == 7]
            self.assertEqual(deadlines, {**dict.fromkeys(urgent, 0), urgent[-1] + 1: NEXT})
        with self.mt.cond:
            self.mt.record_verified_locked(p, time.monotonic())
        self.assertEqual(self.window()[0][p:p + 9], [0, 7, 6, 2, 2, 2, 2, 2, 0])

    def test_prefetch_and_prebuffer_stay_under_cap(self):
        for intent in ('prefetch', 'prebuffer'):
            self.install(intent=intent, cap_bytes=3 * MIB)
            with self.mt.cond:
                self.mt.record_verified_locked(0, time.monotonic())
            prios, _ = self.window()
            self.assertTrue(prios[1])
            self.assertFalse(any(prios[3:]))

    def test_deadlines_are_absolute_across_force_and_diff(self):
        with patch.object(engine.time, 'monotonic', return_value=1.0) as clock:
            with self.mt.cond:
                self.mt.record_verified_locked(0, 1.0)
            self.eng._apply_window(self.mt)
            due = self.mt.deadline_due.copy()
            self.assertIn(39, due)
            self.handle.calls.clear()
            clock.return_value = 1.04
            self.eng._apply_window(self.mt)
            self.assertEqual(self.handle.calls, [])
            self.eng._apply_window(self.mt, force=True)
            self.assertEqual(self.mt.deadline_due, due)
            self.assertIn(('set_piece_deadline', 39, 310), self.handle.calls)
            self.assertIn(('piece_priority', 39, 6), self.handle.calls)
            self.handle.calls.clear()
            self.eng.need_tail(HASH, 'r', urgent=True)
            # The read-ahead of piece 1 is dropped, and an empty list makes libtorrent cancel its requests.
            self.assertEqual(self.handle.calls[0], ('clear_piece_deadlines',))
            self.assertIn(('set_piece_deadline', 39, 0), self.handle.calls)
            self.assertLess(self.mt.deadline_due[39], due[39])

    def test_exact_cues_from_verified_seekhead_and_header(self):
        w = 64 * 1024
        self.install(w, [('notes.txt', 113), ('movie.mkv', 38 * w)], 1)
        offset = 31 * w - 113 - 15
        opening = seek_head(offset)
        piece = (b'x' * 113 + opening).ljust(w, b'\x00')
        self.mt.ti.hash_for_piece = lambda i: hashlib.sha1(piece).digest()
        self.assertEqual(self.t.tail_pieces(), [38])
        self.alert(0, piece)
        self.drain_ram()
        self.assertEqual(self.t.cues_offset, offset)
        self.assertEqual(self.t.tail_pieces(), [30])
        self.assertEqual(self.window()[0][30], 6)
        self.assertNotIn(38, self.window()[1])
        self.t.learn_container(offset, bytes.fromhex('1c53bb6b 94'))
        self.assertEqual(self.t.tail_pieces(), [30, 31])
        for bad in (b'', b'ftyp' + opening, opening[:-1], b'\0' + opening, seek_head(99999999)):
            self.assertIsNone(_matroska.cues_offset(bad, self.t.file_size))
        self.assertIsNone(_matroska.cues_size(bytes.fromhex('1c53bb6b ff'), 25))
        self.assertIsNone(_matroska.cues_size(bytes.fromhex('1c53bb6b 94'), 24))

    def test_disk_parser_sees_only_verified_opening_bytes(self):
        self.install(4096)
        data = seek_head(65535).ljust(4096, b'x')
        self.t.file_path.write_bytes(data)
        self.mt.ti.hash_for_piece = lambda i: hashlib.sha1(data).digest()
        self.assertTrue(self.eng._verify_piece_disk(self.mt, self.t, 0))
        self.assertEqual(self.t.cues_offset, 65535)
        self.assertEqual(self.t.tail_pieces(), [15, 16])

    def test_one_verified_piece_can_hold_both_the_duration_and_the_index(self):
        self.install(2 * MIB)
        offset = MIB + 20
        self.t.cues_offset = offset
        opening = seek_head(offset) + bytes.fromhex('1549a966 8b 4489 88') + struct.pack('>d', 40000)
        data = (opening.ljust(offset, b'x') + bytes.fromhex('1c53bb6b 94')).ljust(2 * MIB, b'x')
        self.t.file_path.write_bytes(data)
        self.mt.ti.hash_for_piece = lambda i: hashlib.sha1(data).digest()
        self.assertTrue(self.eng._verify_piece_disk(self.mt, self.t, 0))
        self.assertEqual((self.t.container_bps, self.t.cues_end), (2 * MIB, offset + 25))

    def test_disk_retry_is_delayed_and_does_not_resume_a_paused_torrent(self):
        fake = SimpleNamespace(file_error_alert=SimpleNamespace, torrent_flags=SimpleNamespace(upload_mode=8))
        self.handle.unset_flags = Mock()
        self.mt.paused = True
        alert = SimpleNamespace(handle=self.handle, error=Mock(message=lambda: 'no space'))
        with patch.object(engine, 'lt', fake), patch.object(engine.time, 'monotonic', return_value=100):
            with self.assertLogs('spectre_lt.engine', 'WARNING'):
                self.eng._handle_alert(alert)
            self.eng._retry_disk(self.mt, self.handle, 129)
            self.handle.unset_flags.assert_not_called()
            self.eng._retry_disk(self.mt, self.handle, 130)
            self.eng._retry_disk(self.mt, self.handle, 170)
            self.handle.unset_flags.assert_called_once_with(8)
            self.assertTrue(self.mt.paused)

    def test_pump_slows_for_old_background_downloads_and_finished_readers(self):
        self.t.readers.clear()
        self.assertTrue(self.eng._someone_waits())
        self.mt.created_at -= 61
        self.assertFalse(self.eng._someone_waits())
        self.t.readers.add('r')
        self.assertTrue(self.eng._someone_waits())
        self.t.complete = True
        self.assertFalse(self.eng._someone_waits())
        self.mt.active_waiters = 1
        self.assertTrue(self.eng._someone_waits())

    def test_supervisor_repairs_a_failed_window_even_without_another_read(self):
        self.mt.window_dirty = True
        self.eng._last_ledger_retry = time.monotonic()
        self.eng.ledger_retry_interval = 30
        self.eng.opening_watchdog_seconds = self.eng._disk_queue = 0
        self.eng._refresh_network = self.eng._expire_boost = self.eng._allow_utp = Mock()
        self.handle.status = Mock(return_value=SimpleNamespace(total_wanted=100, download_payload_rate=0,
            upload_payload_rate=0, num_peers=0, num_seeds=0, progress=0, paused=False))
        with patch.object(self.eng.shutdown_ev, 'wait', side_effect=[False, True]), \
                patch.object(engine, '_torrent_state', return_value='downloading'):
            self.eng._supervise_loop()
        self.assertFalse(self.mt.window_dirty)
        self.assertEqual(self.mt.last_prios[0], 7)

    def test_supervisor_says_when_it_cannot_look_at_a_torrent(self):
        self.eng._last_ledger_retry = time.monotonic()
        self.eng.ledger_retry_interval = 30
        self.eng._refresh_network = self.eng._expire_boost = self.eng._allow_utp = Mock()
        self.handle.status = Mock(side_effect=AttributeError('no such name'))
        other = Mock(hash='b' * 40, stopping=False, removed=False, all_readers={}, active_waiters=0, seeding=False, cond=threading.Condition())
        other.handle.status.side_effect = ValueError('another fault')
        gone = Mock(hash='c' * 40, stopping=False, removed=False, all_readers={}, active_waiters=0, seeding=False, cond=threading.Condition())

        def leaves():
            gone.stopping = True
            raise RuntimeError('invalid torrent handle')

        gone.handle.status.side_effect = leaves
        with patch.object(self.eng.shutdown_ev, 'wait', side_effect=[False, False, True]), \
                patch.object(self.eng, '_iter_mts', return_value=[self.mt, other, gone]), \
                patch.object(self.eng, '_retry_disk'), patch.object(self.eng, '_reconcile_download_limits'), \
                self.assertLogs('spectre_lt.engine', 'WARNING') as said:
            self.eng._supervise_loop()
        self.assertEqual((self.handle.status.call_count, other.handle.status.call_count, gone.handle.status.call_count), (2, 2, 1))
        self.assertEqual(len(said.output), 2, said.output)  # Each fault once, and none for the torrent that was being removed.
        self.assertIn('no such name', said.output[0])
        self.assertIn('another fault', said.output[1])

    def test_the_dht_is_entered_by_every_server_found_in_time(self):
        late = threading.Event()
        self.addCleanup(late.set)
        known = {'one.example': ['192.0.2.1'], 'two.example': ['192.0.2.2', '192.0.2.3']}

        def look_up(host, port, family, kind):
            if host == 'slow.example':
                late.wait(10)
            if host not in known:
                raise OSError('no such name')
            return [(family, kind, 17, '', (address, int(port))) for address in known[host]]

        with patch.object(engine.socket, 'getaddrinfo', look_up):
            servers = 'slow.example:1,one.example:6881,gone.example:2,two.example:80'
            began = time.monotonic()
            self.assertEqual(engine._dht_addresses(servers, seconds=1),
                             '[192.0.2.1]:6881,[192.0.2.2]:80,[192.0.2.3]:80')
            self.assertLess(time.monotonic() - began, 5)
            # Without any address libtorrent goes on trying the names.
            servers = 'slow.example:1,gone.example:2'
            self.assertEqual(engine._dht_addresses(servers, seconds=0.05), servers)
            # Their last addresses go on when the resolver does not answer in time, or not at all.
            for host in known.copy():
                known[f'then.{host}'] = known[host]
            servers = 'then.one.example:1,then.two.example:2'
            found = engine._dht_addresses(servers, seconds=10)
            self.assertEqual(found, '[192.0.2.1]:1,[192.0.2.2]:2,[192.0.2.3]:2')
            known.clear()
            self.assertEqual(engine._dht_addresses(servers), found)
            with patch.object(engine.socket, 'getaddrinfo', lambda *_: late.wait(10) and []):
                for _ in range(2):
                    self.assertEqual(engine._dht_addresses(servers, seconds=0.05), found)

    def test_who_may_try_utp(self):
        """A film after two seconds without a single peer, and a magnet link that leads nowhere for as long."""
        self.eng._refresh_network = self.eng._expire_boost = self.eng._reconcile_download_limits = Mock()
        self.eng._last_ledger_retry, self.eng.ledger_retry_interval, self.eng.opening_watchdog_seconds = time.monotonic(), 1e9, 0
        self.eng._disk_queue, self.eng._spawn_bg = 0, Mock()
        peers, clock, film = 0, 1000.0, self.mt.ti
        self.handle.status = lambda: SimpleNamespace(total_wanted=100, download_payload_rate=0, upload_payload_rate=0, num_peers=peers,
                                                     num_seeds=0, progress=0, paused=False)
        self.mt.created_at = self.mt.alone_at = clock

        def look(after=0.5):
            nonlocal clock
            clock += after
            with patch.object(self.eng.shutdown_ev, 'wait', side_effect=[False, True]), \
                    patch.object(engine.time, 'monotonic', side_effect=lambda: clock), \
                    patch.object(engine, '_torrent_state', return_value='downloading'):
                self.eng._supervise_loop()
            return self.eng._utp_out

        self.mt.primary.readers.add('a')
        self.assertEqual([look() for _ in range(5)], [False, False, False, True, True])
        peers = 1
        self.assertFalse(look())
        self.mt.ti = None  # As a magnet link, whose one peer does not help.
        self.mt.alone_at = clock
        self.assertEqual([look() for _ in range(5)], [False, False, False, True, True])
        self.assertTrue(look(50))
        self.assertFalse(look(10))  # It has had its time while somebody reads from a peer.
        self.mt.primary.readers.clear()
        self.assertTrue(look())  # Nobody is slowed down.
        self.mt.ti = film
        self.assertFalse(look())

    def test_a_reader_that_names_no_file_gets_the_one_that_was_claimed(self):
        self.install(entries=[('a.srt', 5), ('movie.mkv', 40 * MIB)], file_index=1)
        pool = _ReaderPool(LocalRPC(self.eng))
        self.addCleanup(pool.close_all)
        self.assertEqual(pool.acquire(HASH, None).size, 40 * MIB)
        self.assertIs(pool.acquire(HASH, None), pool.acquire(HASH, None))
        for named, opened in (None, 1), (1, 1), (0, 0):
            pf = LtPieceFile(HASH, rpc_client=LocalRPC(self.eng), **({} if named is None else {'file_index': named}))
            self.addCleanup(pf.close)
            self.assertTrue(pf.start())
            self.assertEqual((pf.file_index, pf.size), (opened, (5, 40 * MIB)[opened]))

    def test_padding_is_not_a_file(self):
        fs = SimpleNamespace(num_files=lambda: 3, file_path=['.pad/9', 'a.pdf', 'b.pdf'].__getitem__, file_size=[99, 5, 6].__getitem__,
                             file_flags=[1, 0, 0].__getitem__)
        with patch.object(engine, 'lt', SimpleNamespace(file_storage=SimpleNamespace(flag_pad_file=1))):
            self.assertEqual(engine._resolve_file_index(SimpleNamespace(files=lambda: fs)), 1)

    def test_when_a_magnet_link_asks_the_dht(self):
        self.eng._refresh_network = self.eng._expire_boost = self.eng._reconcile_download_limits = self.eng._allow_utp = Mock()
        self.eng._last_ledger_retry, self.eng.ledger_retry_interval, self.eng.opening_watchdog_seconds = time.monotonic(), 1e9, 0
        self.eng._disk_queue, self.eng._spawn_bg = 0, Mock()
        self.handle.status = lambda: SimpleNamespace(total_wanted=100, download_payload_rate=0, upload_payload_rate=0, num_peers=0,
                                                     num_seeds=0, progress=0, paused=False)
        flags = SimpleNamespace(disable_dht=8, disable_lsd=16, disable_pex=32)
        self.mt.ti = None
        plain, key = 'http://tracker.example.org/announce', 'http://tracker.example.org/0123456789abcdef/announce'
        for trackers, private_only, again, asked in (
            ([], False, None, [0.5, 1.5, 2.5, 4.5, 8.5]), ([plain], False, None, [3, 4, 5, 7]), ([key], False, None, []), ([plain, key], False, None, []),
            ([], True, None, []), ([plain], False, (2, [key]), []), ([plain], False, (2, [plain]), [3, 4, 5, 7]), ([plain], False, (4, [key]), [3]),
        ):
            with self.subTest(trackers=trackers, private_only=private_only, again=again), patch.object(engine, 'lt', SimpleNamespace(torrent_flags=flags)), \
                    patch.object(engine, '_torrent_state', return_value='downloading'):
                self.eng.config = replace(self.eng.config, private_only=private_only)
                self.mt.tracker_urls, self.mt.on_dht, self.mt.dry_looks, self.mt.alone_at = trackers, None, 0, 1000.0
                said, now = [], 0
                self.handle.unset_flags, self.handle.set_flags = Mock(), Mock()
                self.handle.force_dht_announce = lambda said=said: said.append(now)
                for look in range(1, 19):
                    now = look / 2
                    if again and again[0] == now:
                        self.eng._same_link_again(self.mt, again[1])
                    with patch.object(self.eng.shutdown_ev, 'wait', side_effect=[False, True]), \
                            patch.object(engine.time, 'monotonic', side_effect=lambda now=now: 1000 + now):
                        self.eng._supervise_loop()
                self.assertEqual(said, asked)
                self.assertEqual(self.handle.unset_flags.call_args_list, [call(8)] if asked else [])  # LSD and PEX wait for the metadata.
                self.assertEqual(self.handle.set_flags.call_args_list, [call(56)] if again and key in again[1] else [])

    def dry_reader(self, data=(20, 21), end=30):
        """A reader waits for thirty seconds, two looks a second. Something comes at 20 and 21, and at 30 it gives up.

        Returns when the DHT was asked for peers, and when it was entered again and where. It knows nobody up to look 7.
        """
        self.eng._last_ledger_retry = 1000.0
        self.eng.ledger_retry_interval = 1e9
        self.eng.opening_watchdog_seconds = self.eng._disk_queue = 0
        self.eng._refresh_network = self.eng._expire_boost = self.eng._allow_utp = Mock()
        looks, asked, entered, speed = itertools.count(1), [], [], 0
        self.handle.force_dht_announce = lambda: asked.append(look)
        self.eng.session.add_dht_node = lambda server: entered.append((look, server))
        self.eng._spawn_bg = lambda target, *args, name: target(*args)
        self.eng._dht_family = engine.socket.AF_UNSPEC
        self.handle.status = lambda: SimpleNamespace(total_wanted=100, download_payload_rate=speed,
            upload_payload_rate=0, num_peers=1, num_seeds=0, progress=0, paused=False)
        waiter = object()
        self.mt.created_at = self.mt.advanced_at = 1000.0

        def wait(seconds):
            nonlocal look, speed
            look = next(looks)
            if look == 1:
                self.mt.waits[waiter] = 0, None
            speed = 1000 if look in data else 0
            self.eng._dht_nodes = 0 if look < 8 else 100
            if look == end:
                self.mt.waits.clear()
            return look > end + 30

        look = 0
        with patch.object(self.eng.shutdown_ev, 'wait', side_effect=wait), \
                patch.object(engine.time, 'monotonic', side_effect=lambda: 1000 + look / 2), \
                patch.object(engine, '_dht_addresses', return_value='[192.0.2.1]:6881,two.example:80') as self.lookups, \
                patch.object(engine, '_nodes_near', side_effect=lambda _, __, own, **___: [('192.0.2.9', 9)] if own else []) as self.near, \
                patch.object(engine, '_torrent_state', return_value='downloading'):
            self.eng._supervise_loop()
        return asked, entered

    SERVERS = [('192.0.2.1', 6881), ('two.example', 80)]

    def test_a_reader_that_gets_nothing_asks_the_dht_again(self):
        asked, entered = self.dry_reader()
        # After 1, 2, 4 and 8 seconds, from the start and from the moment nothing comes any more.
        self.assertEqual(asked, [2, 4, 8, 16, 23, 25, 29])
        # It is entered again before that and each time, by its servers and by whom they name next to the film. The nodes that it
        # knows may be dead or name only each other.
        self.assertEqual(entered, [(n, node) for n in (1, 2, 4, 8, 16) for node in (*self.SERVERS, ('192.0.2.9', 9))])
        self.assertEqual(self.near.call_args.args, ([bytes.fromhex(self.mt.hash)], self.SERVERS, ['0.0.0.0']))
        self.assertEqual(self.lookups.call_args.args, (engine.DHT_SERVERS, engine.socket.AF_UNSPEC))

    def test_a_film_that_comes_in_drops_does_not_ask_the_servers_each_time(self):
        entered = lambda: sorted({n for n, _ in self.dry_reader(data=range(3, 200, 2), end=200)[1]})
        self.assertEqual(entered(), [1, 2, 62, 122, 182])  # Thirty seconds later at the soonest.
        self.install()
        # A row that has begun too early may ask once that time is over, and then goes on as every other.
        self.assertEqual(sorted({n for n, _ in self.dry_reader(data=(20,), end=300)[1]}), [1, 2, 4, 8, 16, 84, 148, 276])

    def test_without_a_way_of_its_own_the_engine_enters_the_dht_only_when_it_knows_nobody(self):
        self.eng._own_addresses = []
        asked, entered = self.dry_reader()
        self.assertEqual(asked, [2, 4, 8, 16, 23, 25, 29])
        self.assertEqual(entered, [(n, server) for n in (2, 4) for server in self.SERVERS])
        self.assertEqual(self.lookups.call_count, 2)

    def test_one_thread_asks_the_dht_for_all_films_that_wait(self):
        self.eng._refresh_network = self.eng._expire_boost = self.eng._reconcile_download_limits = self.eng._allow_utp = Mock()
        self.eng._last_ledger_retry, self.eng.ledger_retry_interval, self.eng.opening_watchdog_seconds = time.monotonic(), 1e9, 0
        self.eng._disk_queue, self.eng._dht_family = 0, engine.socket.AF_INET
        self.handle.force_dht_announce = Mock()
        self.handle.status = lambda: SimpleNamespace(total_wanted=100, download_payload_rate=0, upload_payload_rate=0, num_peers=1,
                                                     num_seeds=0, progress=0, paused=False)
        films = [ManagedTorrent(ids[0], ids, self.handle, self.mt.ti, self.root, 0) for ids in
                 (['1' * 40], ['2' * 40, '3' * 40, '2' * 64], ['4' * 40], ['5' * 40])]
        hashes = [bytes.fromhex(digit * 40) for digit in '12345']
        for film in films[:3]:
            film.waits[self] = 0, None
        self.eng.torrents = {film.hash: film for film in films}
        out, release, looks = threading.Event(), threading.Event(), itertools.count(1)
        self.addCleanup(release.set)
        gone = []

        def near(asked, *_, **__):
            gone.append(sorted(asked))
            out.set()
            release.wait(10)
            return []

        def wait(_):
            look = next(looks)
            if look == 2:
                self.assertTrue(out.wait(5))
                films[3].waits[self] = 0, None  # While the others are being asked for.
            if look == 3:
                films[2].private = True  # It has turned out to be, and waits already.
            if look == 5:
                self.assertEqual(len(gone), 1)
                release.set()
                self.eng._dht_worker.join(5)
            return look > 5

        with patch.object(self.eng.shutdown_ev, 'wait', side_effect=wait), patch.object(engine, '_dht_addresses', return_value='[192.0.2.1]:1'), \
                patch.object(engine, '_nodes_near', near), patch.object(engine, '_torrent_state', return_value='downloading'):
            self.eng._supervise_loop()
            self.eng._join_bg_threads()
        self.assertEqual(gone, [hashes[:4], [*hashes[:3], hashes[4]]])
        self.assertEqual(self.eng.session.add_dht_node.call_args_list, [call(('192.0.2.1', 1))] * 2)

    def test_the_dht_is_left_alone_when_the_engine_stops(self):
        def near(*_, stopped, **__):
            self.assertFalse(stopped())
            self.eng.shutdown_ev.set()
            self.eng.session = None
            yield '192.0.2.9', 9

        session, self.eng._dht_family = self.eng.session, engine.socket.AF_INET
        with patch.object(engine, '_dht_addresses', return_value='[192.0.2.1]:1'), patch.object(engine, '_nodes_near', near):
            self.eng._enter_dht([HASH])
            self.eng._enter_dht([HASH])
        session.add_dht_node.assert_called_once_with(('192.0.2.1', 1))
        release = threading.Event()
        self.addCleanup(release.set)
        began = time.monotonic()
        with patch.object(engine.socket, 'getaddrinfo', lambda *_: release.wait(10) and []):
            engine._dht_addresses('stopping.example:1', seconds=10, stopped=lambda: True)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as silent:
            silent.bind(('127.0.0.1', 0))
            with patch.object(engine, 'lt', SimpleNamespace(bencode=lambda _: b'?')):
                self.assertEqual([*engine._nodes_near([bytes(20)], [silent.getsockname()], ['127.0.0.1'], 10, lambda: time.monotonic() > began + 0.2)], [])
        self.assertLess(time.monotonic() - began, 3)

    def test_no_dht_and_no_lookup_for_a_private_film_or_without_dht(self):
        for dht, private in ((False, False), (True, True)):
            with self.subTest(dht=dht, private=private):
                self.install()
                self.eng._dht, self.mt.private = dht, private
                self.assertEqual(self.dry_reader(), ([], []))
                self.lookups.assert_not_called()
                self.near.assert_not_called()

    def test_a_resolver_that_hangs_gets_no_more_lookups(self):
        release, asked = threading.Event(), []
        self.addCleanup(release.set)

        def look_up(host, *_):
            asked.append(host)
            release.wait(10)
            raise OSError

        with patch.object(engine.socket, 'getaddrinfo', look_up):
            for _ in range(5):
                self.assertEqual(engine._dht_addresses('one.example:1,two.example:2', seconds=0.02),
                                 'one.example:1,two.example:2')
            self.assertEqual(sorted(asked), ['one.example', 'two.example'])
            release.set()
            while any(t.name == 'lt-dht-lookup' for t in threading.enumerate()):
                time.sleep(0.01)
            engine._dht_addresses('one.example:1', seconds=0.02)
            self.assertEqual(len(asked), 3)

    def test_two_films_at_once_do_not_look_up_the_same_server(self):
        class Slow(set):
            def update(self, names):
                time.sleep(0.05)  # Long enough for the other one to look as well.
                super().update(names)

        release, asked = threading.Event(), []
        self.addCleanup(release.set)

        def look_up(host, *_):
            asked.append(host)
            release.wait(10)
            raise OSError

        with patch.object(engine.socket, 'getaddrinfo', look_up), patch.object(engine, '_looking_up', Slow()):
            both = [threading.Thread(target=engine._dht_addresses, args=('one.example:1', engine.socket.AF_INET, 0.02))
                    for _ in range(2)]
            for one in both:
                one.start()
            for one in both:
                one.join()
        self.assertEqual(asked, ['one.example'])

    def test_damaged_resume_rebuilds_selection_from_metainfo(self):
        self.eng.torrents.clear()
        self.eng.ledger.list_owners = Mock(return_value=[dict(hash=HASH, torrent=b'blob',
            state='LT_ACTIVE', save_path=str(self.root), selected_files=[1], file_index=1)])
        self.eng.ledger.read_resume = Mock(return_value=b'damaged')
        ti = _FakeTorrentInfo([('one.mkv', MIB), ('two.mkv', MIB)], MIB)
        ti.priv = lambda: True
        params = SimpleNamespace(flags=3, unfinished_pieces={})
        fake = SimpleNamespace(torrent_flags=SimpleNamespace(paused=1, auto_managed=2, sequential_download=4,
                               disable_dht=8, disable_lsd=16, disable_pex=32),
                               storage_mode_t=SimpleNamespace(storage_mode_sparse=0), torrent_info=lambda _: ti,
                               add_torrent_params=lambda: params, read_resume_data=Mock(side_effect=RuntimeError),
                               torrent_status=SimpleNamespace(states=SimpleNamespace(checking_files=1, checking_resume_data=2)),
                               torrent_handle=SimpleNamespace(query_pieces=1))
        self.eng.session.add_torrent.return_value = self.handle
        self.handle.torrent_file = lambda: ti
        self.handle.status = lambda _: SimpleNamespace(save_path=str(self.root), pieces=[], state=1, paused=False,
            is_seeding=False, is_finished=False, num_seeds=0, download_payload_rate=0, progress=0, total_wanted=MIB)
        with patch.object(engine, 'lt', fake), patch.object(engine, '_torrent_state', return_value='downloading'), \
                self.assertLogs('spectre_lt.engine', 'WARNING'):
            self.eng._load_persistent()
        self.assertEqual(self.eng.torrents[HASH].primary.file_index, 1)
        self.assertEqual(params.file_priorities, [0, 1])
        self.assertEqual(params.flags, 1 | 4 | 8 | 16 | 32)  # Paused until its alerts find it.
        self.assertIn(('resume',), self.handle.calls)

    def test_verified_bitrate_sets_one_second_floor_unless_player_supplies_it(self):
        self.install(MIB // 4)
        opening = seek_head(65535)

        def info(duration, scale=b'', fmt='d'):
            size = struct.calcsize(fmt)
            fields = b'\x44\x89' + bytes([128 + size]) + struct.pack('>' + fmt, duration) + scale
            return bytes.fromhex('1549a966') + bytes([128 + len(fields)]) + fields

        def count():
            return sum(map(bool, self.window()[0]))

        header = opening + info(4000)
        piece = header.ljust(self.mt.piece_length, b'\0')
        self.mt.ti.hash_for_piece = lambda i: hashlib.sha1(piece).digest()
        self.alert(0, piece[:-1] + b'?')
        self.drain_ram()
        self.mt.line_rate, self.mt.rate_until = 4 * MIB, time.monotonic() + 4.0
        self.assertEqual(count(), 4)
        self.t.learn_container(0, opening)
        self.t.learn_container(len(opening), info(4000))
        self.assertEqual(self.t.first_cuts_end(0), 6 * MIB - 1)
        self.assertEqual(count(), 10)  # 10 MiB in 4 s
        self.t.set_playback_hints(playback_bps=2 * MIB)
        self.assertEqual(count(), 8)
        self.t.set_playback_hints(playback_bps=0)
        self.assertEqual(count(), 10)
        scale = bytes.fromhex('2ad7b1 83 1e8480')  # 2 ms per tick, after Duration
        self.assertEqual(_matroska.byte_rate(opening + info(2000, scale, 'f'), 40 * MIB), 10 * MIB)
        for bad in (header[:-1], b'ftyp' + header, opening + info(0), opening + info(-1),
                    opening + info(float('inf')), opening + info(float('nan')),
                    opening + info(4000, bytes.fromhex('2ad7b1 81 00'))):
            self.assertEqual(_matroska.byte_rate(bad, 40 * MIB), 0)

    def test_reader_requests_two_cuts_using_the_selected_files_duration_and_index(self):
        width = MIB // 4
        self.install(width, [('other.mkv', MIB), ('film.mkv', 10 * MIB)], file_index=1)
        rpc = LocalRPC(self.eng)
        self.mt.rate_until, self.mt.line_rate = time.monotonic() + 60, MIB
        pf = LtPieceFile(HASH, reader_id='r', file_index=1, rpc_client=rpc, first_cuts_seconds=4)
        with patch.object(pf, 'run'):
            self.assertTrue(pf.start())
            self.addCleanup(pf.close)
        self.assertTrue(pf.set_playback_hints(duration=20, seek_cues=[[0, 0], [6, 3 * MIB]]))
        self.assertEqual(self.t.playback_bps, MIB / 2)
        self.assertEqual(self.t.seek_cues, [(0, 0), (6, 3 * MIB)])
        self.assertEqual(sum(map(bool, self.mt.last_prios)), 8)
        self.eng.attach(HASH, 'new', file_index=1)
        self.eng.detach(HASH, 'r')
        self.assertEqual(sum(map(bool, self.window()[0])), 4)
        with self.assertRaises(ValueError):
            rpc.call('attach', hash=HASH, reader_id='bad', first_cuts_seconds=-1)
        self.assertNotIn('bad', self.t.readers)

    def test_metadata_hook_accepts_duration_and_fetches_cues_on_a_far_seek(self):
        calls = []
        def loader(h, index, size, name, *, cues):
            calls.append((self.mt.cond._is_owned(), h, index, size, name, cues))
            return {'duration': 40, 'seek_cues': [[0, 0], [5, MIB]] if cues else None}
        self.eng.metadata_loader = loader
        self.eng.attach(HASH, 'r')
        self.assertEqual(self.t.playback_bps, MIB)
        self.eng.seek_hint(HASH, 'r', 0)
        self.eng.seek_hint(HASH, 'r', 18 * MIB)
        self.assertEqual(calls, [(False, HASH, 0, 40 * MIB, 'movie.mkv', cues) for cues in (False, True)])
        self.assertEqual(self.t.seek_cues[-1], (5, MIB))
        self.t.set_playback_hints(duration=20, playback_bps=MIB // 2)
        self.assertEqual(self.t.playback_bps, MIB / 2)

    def test_permanent_completion_preserves_an_active_readers_boundary_slice(self):
        self.install(MIB, [('intro.txt', 10), ('film.mkv', 3 * MIB)], file_index=1)
        self.t.complete = True
        self.t.ram_verified.put(0, b'active')
        self.eng.on_complete = Mock()
        self.eng._request_resume_save = Mock()
        self.eng._check_completion_announce = Mock()
        LtEngine._on_permanent_complete(self.eng, self.mt)
        self.eng.on_complete.assert_called_once_with(HASH, self.mt.name, is_pack=False)
        self.assertIn(0, self.t.ram_verified)
        self.eng.detach(HASH, 'r')
        self.assertNotIn(0, self.t.ram_verified)

    def test_tail_waiters_are_request_scoped_and_guard_is_cancellable(self):
        w = 128 * 1024
        self.install(w)
        self.t.reader_epochs['r'] = 3
        for token in ('first', 'second'):
            self.eng.need_tail(HASH, 'r', urgent=False, request_id=token, cursor_epoch=5)
            self.eng.wait_piece(HASH, 'r', 29, 0, track_cursor=False, request_id=token)
        self.assertEqual(self.t.reader_epochs['r'], 3)
        self.assertEqual(self.window()[1], {29: 0})
        self.eng.release_tail(HASH, 'r', request_id='first')
        self.assertEqual(self.window()[1], {29: 0})
        self.eng.release_tail(HASH, 'r', request_id='second')
        self.assertNotIn(29, self.window()[1])
        self.assertFalse(self.t.tail_wait_pieces)
        self.eng.need_tail(HASH, 'r')
        with self.mt.cond:
            self.mt.record_verified_locked(39, time.monotonic())
            self.eng._tail_ready_locked(self.mt, self.t, 39)
            self.assertGreater(self.t.expand_after, time.monotonic())
            prios, deadlines = self.window()
            # Keep exactly 1 unverified keepalive piece so libtorrent never sees num_want_left==0.
            self.assertEqual(sum(1 for p in prios if p > 0), 1)
            self.assertFalse(deadlines)
        self.eng.seek_hint(HASH, 'r', 8 * w)
        self.assertEqual(self.t.expand_after, 0)
        self.assertEqual(self.window()[1][8], 0)
        self.assertNotIn(29, self.window()[1])

    def test_seek_supersedes_own_tail_token_and_preserves_other_reader(self):
        self.t.readers.add('other')
        self.eng.wait_piece(HASH, 'r', 39, 0, track_cursor=False, request_id='old')
        self.eng.wait_piece(HASH, 'other', 38, 0, track_cursor=False, request_id='live')
        self.eng.seek_hint(HASH, 'r', 15 * MIB)
        self.assertEqual(self.t.tail_wait_pieces, {('other', 'live'): {38}})
        self.assertEqual(self.window()[1][15], 0)
        self.assertEqual(self.window()[1][38], 0)
        self.assertNotIn(39, self.window()[1])

    def test_guard_ignores_header_restores_and_old_timer_cannot_clear_a_new_one(self):
        self.t.verified.add(0)
        self.t.expand_after = time.monotonic() + 60
        with patch.object(engine.threading, 'Timer') as timer:
            self.eng._schedule_expansion_locked(self.mt, 1)
            old = timer.call_args.args[1]
            self.eng.seek_hint(HASH, 'r', 0)
            self.eng.need_tail(HASH, 'r', urgent=False)
            self.eng.wait_piece(HASH, 'r', 0, timeout=0)
            self.assertTrue(self.t.expand_after)
            self.eng.seek_hint(HASH, 'r', 10 * MIB)
            timer.return_value.cancel.assert_called_once()
            self.assertIsNone(self.mt.guard_timer)
            self.mt.guard_timer = later = Mock()
            old()
            self.assertIs(self.mt.guard_timer, later)

    def test_a_film_that_is_gone_does_not_wait_for_the_garbage_collector(self):
        self.addCleanup(gc.enable)
        gc.disable()
        with self.mt.cond:
            self.eng._schedule_expansion_locked(self.mt, 0.01)
            timer = self.mt.guard_timer
        timer.join(5)
        self.assertIsNone(self.mt.guard_timer)
        gone = weakref.ref(self.mt)
        del timer
        self.install()
        self.assertIsNone(gone())

    def test_tail_request_without_cursor_option_does_not_move_the_picture(self):
        self.eng.seek_hint(HASH, 'r', 10 * MIB)
        self.eng.need_tail(HASH, 'r')
        self.eng.wait_piece(HASH, 'r', self.t.last_piece, timeout=0)
        self.assertEqual(self.t.reader_cursors, {'r': 10})
        self.assertEqual(self.t.tail_wait_pieces, {('r', None): {self.t.last_piece}})

    def test_a_background_read_gets_its_block_without_triggering_peer_retries(self):
        self.eng.seek_hint(HASH, 'r', 25 * MIB)  # Outside the 16 MiB window for partly read pieces.
        self.write_blocks(4, [0])
        def arrives(_seconds):
            self.assertFalse(self.mt.waits)
            self.assertEqual(self.window()[0][4], 2)
            self.assertEqual(self.window()[1], {25: 0, 26: NEXT})
            with patch.object(self.mt.cond, 'notify_all') as wake:
                self.write_blocks(4, [2])
                wake.assert_not_called()
                self.write_blocks(4, [1])
                wake.assert_called_once()
        with patch.object(self.mt.cond, 'wait', side_effect=arrives):
            reply = self.eng.wait_piece(HASH, 'r', 4, 1, read_offset=4 * MIB + 16384, read_size=9,
                                        raw_ram=True, track_cursor=False, verified=False)
        self.assertEqual(reply['ram_bytes'], b'b' * 9)
        self.assertFalse(self.mt.quiet_waits or self.t.secondary_waits)
        self.assertEqual(self.mt.last_prios[4], 0)

    def test_first_piece_remains_wanted_after_a_jump_until_verified(self):
        self.t.reader_cursors['r'] = 30
        self.assertEqual(self.window()[0][:3], [2, 0, 0])
        self.assertEqual(self.window()[1][30], 0)
        self.t.record_verified_locked(0, time.monotonic())
        self.assertEqual(self.window()[0][0], 0)

    def test_early_landing_is_reported_once_before_the_hash(self):
        self.handle.status = lambda *a: SimpleNamespace(total_payload_download=0)
        self.eng.seek_hint(HASH, 'r', 12 * MIB)
        self.eng._join_bg_threads()
        self.write_blocks(12, [0])
        with self.assertLogs('spectre_lt.engine', 'INFO') as logs:
            for offset in (5, 9):
                reply = self.eng.wait_piece(HASH, 'r', 12, 0, read_offset=12 * MIB + offset,
                                            read_size=9, verified=False)
                self.assertTrue(reply['ready'])
            self.eng._join_bg_threads()
        self.assertEqual(sum('LT landed' in line and 'early=1' in line for line in logs.output), 1)
        self.assertFalse(self.t.landings)

    def test_cold_pack_opening_precedes_background_and_prefetch_then_restores_cache(self):
        self.install(MIB, [('one.mkv', 20 * MIB), ('two.mkv', 20 * MIB), ('three.mkv', MIB)])
        self.t.readers.clear()
        with self.mt.cond:
            sibling, _ = self.mt.ensure_target_locked(1, intent='prefetch')
            self.assertFalse(any(compute_window_locked(self.mt, [1, 1, 1])[0][20:]))
            self.mt.record_verified_locked(0, time.monotonic())
            self.assertTrue(all(compute_window_locked(self.mt, [1, 1, 1])[0][20:]))
            self.mt.ensure_target_locked(1, intent='play')
        self.assertTrue(sibling.cache_enabled)

    def test_not_track_cursor_inside_two_mib_tail_never_gentle(self):
        self.install(64 * 1024, [('file.mkv', 8 * MIB)])
        self.eng.wait_piece(HASH, 'r', 101, timeout=0, track_cursor=False)
        self.assertEqual(self.window()[1], {101: 0})
        self.eng.release_tail(HASH, 'r')
        self.assertFalse(self.t.tail_wait_pieces)

    def test_verified_ram_before_disk_then_independent_disk_completion(self):
        w = 32 * 1024
        self.install(w, [('file.mkv', w * 2)])
        data = b'v' * w
        self.mt.ti.hash_for_piece = lambda i: hashlib.sha1(data).digest()
        entered, unblock = threading.Event(), threading.Event()
        original = self.eng._verify_piece_disk

        def slow_disk(*args):
            entered.set()
            unblock.wait(2)
            return original(*args)

        self.eng._verify_piece_disk = slow_disk
        self.start_disk()
        self.eng._on_piece_finished(SimpleNamespace(handle=self.handle, piece_index=0))
        self.assertTrue(entered.wait(1))
        waiting = threading.Event()
        self.handle.have_piece = lambda i: waiting.set() or True
        rpc = LocalRPC(self.eng)
        pf = LtPieceFile(HASH, meta=self.t.metadata_dict(self.mt), reader_id='r', rpc_client=rpc)
        self.addCleanup(pf.close)
        self.t.file_path.write_bytes(b'?' * w)
        with ThreadPoolExecutor(1) as pool:
            def blocked():
                return pf.read(5, 130)
            read = pool.submit(blocked)
            self.assertTrue(waiting.wait(1))
            self.alert(0, data)
            self.assertEqual(read.result(1), data[5:135])
        self.drain_ram()
        self.assertIn(0, self.t.ram_verified)
        self.assertNotIn(0, self.t.disk_verified)
        self.assertNotIn(0, self.t.verified)
        self.assertEqual(self.t.prefix, 0)
        self.assertFalse(self.t.complete)
        self.assertFalse(self.eng.verify_q.qsize())
        self.assertEqual(pf.read_verified(32, 4), b'vvvv')
        self.assertNotIn(0, pf.disk_verified)
        self.assertFalse(self.eng.wait_piece(HASH, 'r', 0, timeout=0, accept_ram=False)['ready'])
        self.t.file_path.write_bytes(data)
        unblock.set()
        self.eng.verify_q.join()
        self.assertIn(0, self.t.disk_verified)
        self.assertNotIn(0, self.t.ram_verified)
        self.assertEqual(pf.read(0, 4), b'vvvv')
        self.assertIn(0, pf.disk_verified)

    def test_bad_hash_short_alert_and_resume_bit_cannot_authorize_disk(self):
        self.install(4096)
        data = b'a' * 4096
        self.t.file_path.write_bytes(b'b' * 4096)
        for value in (b'x' * 4096, data[:-1]):
            # Even a matching digest for a truncated payload must fail length validation.
            self.mt.ti.hash_for_piece = lambda i: hashlib.sha1(data if len(value) == 4096 else value).digest()
            self.alert(0, value)
            self.drain_ram()
            self.assertNotIn(0, self.t.ram_verified)
            self.assertNotIn(0, self.t.disk_verified)
        with self.mt.cond:
            self.mt.seed_from_have_bits_locked([True] * 40)
        self.assertTrue(self.t.complete)
        res = self.eng.wait_piece(HASH, 'r', 0, timeout=0)
        self.assertFalse(res['ready'])
        self.assertFalse(res['disk_verified'])
        self.assertEqual(self.eng.verify_q.qsize(), 1)

    def test_armed_shared_piece_no_duplicate_and_only_verified_file_slice(self):
        self.install(4096, [('first.txt', 17), ('file.mkv', 40000)], 1)
        data = b'a' * 17 + b'b' * (4096 - 17)
        self.mt.ti.hash_for_piece = lambda i: hashlib.sha1(data).digest()
        fake = SimpleNamespace(deadline_flags_t=SimpleNamespace(alert_when_available=1))
        with patch.object(engine, 'lt', fake):
            self.eng._apply_window(self.mt)
            self.assertIn(('set_piece_deadline', 0, 0, 1), self.handle.calls)
            self.eng._on_piece_finished(SimpleNamespace(handle=self.handle, piece_index=0))
            self.assertNotIn(('read_piece', 0), self.handle.calls)
            self.alert(0, data)
            self.drain_ram()
            res = self.eng.wait_piece(HASH, 'r', 0, timeout=0)
        self.assertEqual(base64.b64decode(res['shared_b64']), data[17:])
        self.assertFalse(res['disk_verified'])
        self.assertTrue(self.eng.verify_q.empty())
        self.eng.detach(HASH, 'r')
        self.assertNotIn(0, self.t.ram_verified)

    def write_blocks(self, piece, blocks, byte=b'b'):
        """Blocks on disk, everything else a hole, and the alerts that announce them."""
        self.mt.blocks = self.mt.blocks or {}
        fake = SimpleNamespace(block_finished_alert=SimpleNamespace)
        with self.t.file_path.open('r+b' if self.t.file_path.exists() else 'w+b') as f:
            f.truncate(self.t.file_size)
            for block in blocks:
                f.seek(max(0, piece * self.mt.piece_length - self.t.file_offset + block * 16384))
                f.write(byte * 16384)
        with patch.object(engine, 'lt', fake):
            for block in blocks:
                self.eng._handle_alert(SimpleNamespace(handle=self.handle, piece_index=piece, block_index=block))

    def test_unverified_wait_returns_the_written_run_and_never_a_hole(self):
        # The file starts inside a block, so block edges and file offsets do not line up.
        self.install(MIB, [('first.txt', 1000), ('movie.mkv', 40 * MIB)], 1)
        a, _ = self.t.span(2)
        self.write_blocks(2, [0, 1, 3])

        def wait(pos, **kw):
            kw = {'read_size': 300000, 'raw_ram': True, 'verified': False, **kw}
            return self.eng.wait_piece(HASH, 'r', 2, 0, read_offset=pos, **kw)

        self.assertFalse(wait(a, verified=True)['ready'])
        self.assertFalse(wait(a, probe=True)['ready'])
        self.assertFalse(self.t.early_pieces)
        for pos, size in [(a, 32768), (a + 5, 32763), (a + 16384, 16384), (a + 3 * 16384 + 1, 16383)]:
            res = wait(pos)
            self.assertTrue(res['ready'] and res['unverified'])
            self.assertFalse(res['disk_verified'])
            self.assertEqual((res['data_offset'], res['ram_bytes']), (pos, b'b' * size))
        self.assertEqual(wait(a + 5, read_size=10)['ram_bytes'], b'b' * 10)
        for pos in (a + 32768, a + 3 * 16384 - 1, a + 4 * 16384):
            self.assertFalse(wait(pos)['ready'])
        self.assertFalse(self.mt.waits)
        self.assertNotIn(2, self.t.verified)

        with self.t.file_path.open('rb') as f:
            hole = os.lseek(f.fileno(), a + 32768, os.SEEK_HOLE) if hasattr(os, 'SEEK_HOLE') else -1
        if hole == a + 32768:
            # A block announced but absent from the file (part file) is not served, and nothing else of that piece.
            self.mt.blocks[2].add(2)
            self.assertFalse(wait(a)['ready'])
            self.assertIn(2, self.mt.proof_only)

    def test_a_block_of_zeros_waits_for_its_hash(self):
        # The file starts inside a block, and the first one of zeros is the fourth of its piece.
        self.install(MIB, [('first.txt', 1000), ('movie.mkv', 40 * MIB)], 1)
        a, _ = self.t.span(2)
        self.write_blocks(2, [0, 1, 2, 4])
        self.write_blocks(2, [3], b'\0')
        with self.t.file_path.open('r+b') as f:
            f.seek(a + 100)
            f.write(bytes(16000))  # Many zeros, but the block holds more than that.

        def wait(pos, size):
            return self.eng.wait_piece(HASH, 'r', 2, 0, read_offset=pos, read_size=size, raw_ram=True, verified=False)

        self.assertEqual(wait(a + 200, 50)['ram_bytes'], bytes(50))
        self.assertNotIn(2, self.mt.proof_only)
        res = wait(a + 16384 + 5, 300000)  # What comes before it, and nothing after.
        self.assertEqual((res['ram_bytes'], res['unverified']), (b'b' * (2 * 16384 - 5), True))
        self.assertIn(2, self.mt.proof_only)
        for block in range(5):
            self.assertFalse(wait(a + block * 16384, 10)['ready'])
        # Also when it comes first, and the reader wants only a part of it.
        self.write_blocks(5, [0], b'\0')
        a, _ = self.t.span(5)
        res = self.eng.wait_piece(HASH, 'r', 5, 0, read_offset=a + 16000, read_size=9, raw_ram=True, verified=False)
        self.assertFalse(res['ready'])
        self.assertIn(5, self.mt.proof_only)

    def test_a_block_of_zeros_that_another_peer_confirms_does_not_wait(self):
        self.direct()
        a, _ = self.t.span(2)
        self.write_blocks(2, [0, 2, 4])
        self.write_blocks(2, [1, 3], b'\0')
        said, asked = {}, []

        def agreed(handle, piece, block, seconds):
            asked.append((piece, block, seconds > 0))
            return said.get(block)

        def wait(pos):
            asked.clear()
            res = self.eng.wait_piece(HASH, 'r', 2, 0, read_offset=pos, read_size=300000, raw_ram=True, verified=False)
            return res.get('ram_bytes')

        engine._swarm.agreed = agreed
        size = 16384
        self.assertEqual(wait(a), b'b' * size)  # What comes before it does not wait for the answer.
        self.assertEqual((asked, 2 in self.mt.proof_only), ([(2, 1, False)], False))
        said[1] = True
        self.assertEqual(wait(a + size), bytes(size) + b'b' * size)
        self.assertEqual((asked, 2 in self.mt.proof_only), ([(2, 1, True), (2, 3, False)], False))
        said[3] = False
        self.assertIsNone(wait(a + 3 * size))
        self.assertIn(2, self.mt.proof_only)
        # As long as there may be an answer, nothing else is done about it.
        self.write_blocks(5, [0], b'\0')
        read = dict(read_offset=self.t.span(5)[0], read_size=9, raw_ram=True, verified=False)
        self.assertFalse(self.eng.wait_piece(HASH, 'r', 5, 0, **read)['ready'])
        self.assertNotIn(5, self.mt.proof_only)
        said[0] = False
        self.assertFalse(self.eng.wait_piece(HASH, 'r', 5, 0, **read)['ready'])
        self.assertIn(5, self.mt.proof_only)

    def test_a_block_that_its_peer_has_broken_off_waits_for_its_hash(self):
        size, width, begin = 16384, self.mt.piece_length, self.t.span(2)[0]

        def next_block(piece, start):
            return struct.pack('>IBII', 9 + size, 7, piece, start)

        def read(at, middle, piece=2):
            """Three blocks, and this in the second one."""
            self.mt.proof_only.clear()
            self.write_blocks(piece, [0, 1, 2])
            with self.t.file_path.open('r+b') as f:
                f.seek(self.t.span(piece)[0] + size + at)
                f.write(middle)
            res = self.eng.wait_piece(HASH, 'r', piece, 0, read_offset=self.t.span(piece)[0], read_size=3 * size, raw_ram=True, verified=False)
            return len(res.get('ram_bytes') or b''), piece in self.mt.proof_only

        self.assertGreater(begin, 0)
        for at, middle in ((5000, next_block(3, 4 * size)), (0, next_block(0, 0)), (size - 13, next_block(1, size)),
                           (size - 5, next_block(3, 0)[:5]), (100, next_block(0, 5) + next_block(self.mt.num_pieces - 1, width - size))):
            with self.subTest(at):
                self.assertEqual(read(at, middle), (size, True))  # What comes before it is good.
        # No header of a block of this torrent, or no whole one.
        for at, middle in ((5000, next_block(self.mt.num_pieces, 0)), (5000, next_block(3, 5)), (5000, next_block(3, width)),
                           (5000, next_block(3, 0)[:4]), (size - 4, next_block(3, 0)[:4])):
            with self.subTest(at):
                self.assertEqual(read(at, middle), (3 * size, False))

    def test_a_block_waits_for_its_hash_where_holes_cannot_be_seen(self):
        self.write_blocks(2, [0])
        with patch.object(engine.os, 'SEEK_HOLE', 4, create=True), patch.object(engine.os, 'lseek', side_effect=OSError(22, 'x')):
            self.assertFalse(self.eng.wait_piece(
                HASH, 'r', 2, 0, read_offset=2 * MIB, read_size=9, raw_ram=True, verified=False)['ready'])
        self.assertIn(2, self.mt.proof_only)

    def test_block_alert_wakes_the_unverified_reader_in_any_piece_file(self):
        rpc = LocalRPC(self.eng)
        self.write_blocks(3, [0])
        pf = LtPieceFile(HASH, meta=self.t.metadata_dict(self.mt), reader_id='r', rpc_client=rpc, verified=False)
        self.addCleanup(pf.close)
        with ThreadPoolExecutor(1) as pool:
            read = pool.submit(pf.read, 3 * MIB + 7, 40000)
            limit = time.monotonic() + 2
            while (3, 1) not in self.mt.waits.values() and time.monotonic() < limit:
                time.sleep(0.001)
            self.assertFalse(read.done())
            self.write_blocks(3, [2, 1])
            self.assertEqual(read.result(2), b'b' * 40000)
        self.assertNotIn(3, pf.ready)
        self.assertFalse(pf.disk_verified)
        with self.assertRaises(ValueError):
            pf.read_verified(3 * MIB, 5)
        # A verified reader never accepts such a reply, whatever the daemon says.
        strict = LtPieceFile(HASH, meta=self.t.metadata_dict(self.mt), reader_id='r', rpc_client=rpc)
        self.addCleanup(strict.close)
        early = {'ok': True, 'ready': True, 'unverified': True, 'data_offset': 0, 'ram_bytes': b'x'}
        with patch.object(rpc, 'call', return_value=early), self.assertRaises(InterruptedError):
            strict.read(0, 1)

    def test_failed_shared_and_restored_pieces_wait_for_their_hash(self):
        self.install(MIB, [('first.mkv', MIB // 2), ('movie.mkv', 40 * MIB)], 1)
        fake = SimpleNamespace(block_finished_alert=(), alerts_dropped_alert=(), hash_failed_alert=SimpleNamespace)

        def served(piece):
            pos = self.t.span(piece)[0]
            return self.eng.wait_piece(HASH, 'r', piece, 0, read_offset=pos, read_size=9, verified=False)['ready']

        for piece in range(6):
            self.write_blocks(piece, range(64))
        self.assertFalse(served(0))  # Half of it belongs to first.mkv.
        self.assertTrue(served(1) and served(2) and served(3))
        with patch.object(engine, 'lt', fake):
            self.eng._handle_alert(SimpleNamespace(handle=self.handle, piece_index=1))
        self.write_blocks(1, range(64))
        self.assertFalse(served(1))
        self.mt.disk_failed.add(2)
        self.assertFalse(served(2))
        self.assertTrue(served(4))
        del self.mt.blocks[5]  # Nobody followed that one yet when the failure got lost.
        self.eng._on_alerts_dropped()
        self.write_blocks(5, range(64))
        self.assertFalse(served(3) or served(5))

    def test_block_alerts_run_only_while_an_unverified_reader_waits(self):
        self.write_blocks(5, [0, 1])
        self.mt.blocks = None
        self.eng._blocks_until = 0.0
        self.eng._alert_settings = {'alert_mask': 1, 'alert_queue_size': 2000}
        settings = self.eng.session.apply_settings
        blocks = [{'state': s} for s in (3, 3, 2, 1, 0, 3)]

        def snapshot():
            # Piece 6 failed and came again: its alert is still in the queue when the snapshot is taken.
            return [{'piece_index': p, 'blocks': blocks} for p in (5, 6)]

        def pump(_seconds):
            self.eng._on_hash_failed(SimpleNamespace(handle=self.handle, piece_index=6))
            self.eng._pump_pass += 1

        self.handle.get_download_queue = snapshot
        self.eng.shutdown_ev.wait = pump
        category = SimpleNamespace(category_t=SimpleNamespace(block_progress_notification=64))
        with patch.object(engine, 'lt', SimpleNamespace(alert=category)):
            self.eng.wait_piece(HASH, 'r', 5, 0)
            settings.assert_not_called()
            res = self.eng.wait_piece(HASH, 'r', 5, 0, read_offset=5 * MIB, read_size=MIB, raw_ram=True, verified=False)
            self.assertEqual(res['ram_bytes'], b'b' * 32768)
            self.assertEqual(self.mt.blocks, {5: {0, 1, 5}})
            settings.assert_called_once_with({'alert_mask': 65, 'alert_queue_size': engine.BLOCK_ALERT_QUEUE})
            self.eng.wait_piece(HASH, 'r', 5, 0, verified=False)
            self.eng._unwatch_blocks()
            settings.assert_called_once()
        self.eng._blocks_until = time.monotonic()
        self.eng._unwatch_blocks()
        settings.assert_called_with(self.eng._alert_settings)
        self.assertIsNone(self.mt.blocks)
        # Without a pass of the pump nothing in the snapshot is trusted.
        del self.eng.shutdown_ev.wait
        self.handle.get_download_queue = lambda: [{'piece_index': 5, 'blocks': blocks}]
        self.eng._blocks_until = float('inf')
        self.eng._watch_blocks(self.mt, 0)
        self.assertIsNone(self.mt.blocks)

    def test_blocks_in_the_hands_of_slow_peers_are_asked_again(self):
        fast, slow, other = ('10.0.0.1', 1), ('10.0.0.1', 2), ('10.0.0.3', 1)

        def peers(*rates):
            return dict(zip((fast, slow, other), rates))

        def blocks(*owners):
            # A peer that holds the block, None when it is free, True once it is written.
            return [{'state': 3 if o is True else 1 if o else 0, 'peer': o if isinstance(o, tuple) else ('', 0),
                     'num_peers': 1 if o else 0} for o in owners]

        held = engine.slow_holders
        swarm = peers(6_000_000, 100_000, 300_000)
        self.assertTrue(held(blocks(True, slow, True, other), None, swarm))
        self.assertTrue(held(blocks(True, slow, fast, None), 1, swarm))  # An unverified reader needs that one.
        self.assertFalse(held(blocks(True, slow, fast), None, swarm))    # The fast peer is still at work.
        self.assertFalse(held(blocks(True, slow, None), None, swarm))    # It has something left to ask for.
        self.assertFalse(held(blocks(slow, True), 1, swarm))
        self.assertFalse(held(blocks(True, True), None, swarm))
        self.assertFalse(held((), None, swarm))
        self.assertFalse(held(blocks(slow), None, peers(250_000, 100_000, 0)))  # Nobody is much faster.
        self.assertFalse(held(blocks(slow), None, peers(50_000, 0, 0)))  # Nor worth the trouble.
        self.assertFalse(held([dict(b, num_peers=2) for b in blocks(slow)], None, swarm))  # On its way twice.
        self.assertFalse(held(blocks(slow), None, swarm, lambda peer: peer != fast))  # It lacks that piece.

        self.eng._apply_window(self.mt)
        flags, pieces, rtt, clock, stuck, end = engine.SEED, [], 0, [100.0], True, 0
        self.handle.get_peer_info = lambda: [
            SimpleNamespace(ip=ip, total_download=int(rate * (clock[0] - 100)), flags=flags, pieces=pieces, rtt=rtt)
            for ip, rate in swarm.items()]
        reader = object()
        self.mt.waits[reader] = 0, 1
        calls, asks, call_peers = self.handle.calls, [], Mock()

        def tick(seconds):
            clock[0] += seconds
            # The slow peer lets the reader through, one block at a time.
            step = self.mt.waits[reader][1] % 4 + 1
            self.mt.waits[reader] = 0, step
            holder = slow if stuck or round(clock[0] * 20) % 4 else fast
            self.handle.get_download_queue = lambda: [
                {'piece_index': 0, 'blocks': blocks(*[True] * step, *[holder] * 5)}]
            return clock[0] > end

        def run(seconds):
            nonlocal end
            end = clock[0] + seconds
            calls.clear()
            asks.clear()
            ask = self.eng._ask_again
            self.eng._call_peers = call_peers
            with patch.object(engine.time, 'monotonic', side_effect=lambda: clock[0]), \
                    patch.object(self.eng, '_ask_again', side_effect=lambda *a: asks.append(clock[0]) or ask(*a)), \
                    patch.object(self.eng, 'shutdown_ev', SimpleNamespace(wait=tick)):
                self.eng._late_loop()

        run(0.18)
        # The next piece of the window, wanted anyway, is what makes libtorrent cancel the rest.
        # The list is emptied once: a second time would cancel what the next piece keeps.
        self.assertEqual(calls[:2], [('clear_piece_deadlines',), ('set_piece_deadline', 1, NEXT)])
        self.assertEqual(calls[2:], [('prioritize_pieces', self.mt.last_prios), ('set_piece_deadline', 0, 0)])
        self.assertEqual(self.mt.active_deadlines, {0, 1})
        self.assertFalse(self.mt.window_dirty)
        call_peers.assert_not_called()  # The torrent did not just wake up.
        self.assertEqual(len(asks), 1)  # Then the new requests get their chance.

        # Asking again does not help: less and less often, once a second in the end.
        run(10)
        self.assertIn(len(asks), range(10, 15))
        self.assertGreater(min(b - a for a, b in zip(asks[5:], asks[6:])), 0.99)
        # Not more often when the block changes hands in between.
        stuck = False
        run(10)
        self.assertIn(len(asks), range(5, 15))
        self.assertGreater(min(b - a for a, b in zip(asks[5:], asks[6:])), 0.99)
        stuck = True

        # The next piece starts afresh: it does not pay for the pauses of the last one.
        stall = engine.Stall(0, tries=5, asked_at=50.0)
        self.assertFalse(stall.rested(50.9))
        stall.tries = 0
        self.assertTrue(stall.rested(50.2))

        # A peer that has sent nothing yet may only be far away.
        swarm[slow], rtt = 0, 150
        run(0.18)
        self.assertEqual(asks, [])
        run(0.3)
        self.assertEqual(len(asks), 1)

        # The fast peer does not serve us, or does not have the piece: leave its other requests alone.
        flags = engine.SEED | 1 << 3
        run(2)
        self.assertEqual(asks + calls, [])
        flags, pieces = 0, [False] * 40
        run(2)
        self.assertEqual(asks + calls, [])

        # The piece arrived while the check was under way: nothing to cancel.
        self.assertFalse(self.eng._ask_again(self.mt, self.handle, {7}))
        with self.mt.cond:
            self.mt.record_verified_locked(0, clock[0])
        self.assertFalse(self.eng._ask_again(self.mt, self.handle, {0}))
        self.assertEqual(calls, [])
        self.assertTrue(engine.Stall(0, tries=5000, asked_at=0).rested(1.0))

    def test_patient_with_slow_peers_only_on_a_slow_line(self):
        fast, slow = ('10.0.0.1', 1), ('10.0.0.2', 2)
        self.eng._apply_window(self.mt)
        self.handle.get_download_queue = lambda: [
            {'piece_index': 1, 'blocks': [{'state': 1, 'peer': slow, 'num_peers': 1}]}]
        self.mt.waits['r'] = 1, None

        def first_ask(rate, opened):
            clock, asked = 100.0, []
            self.mt.line_rate, self.mt.rate_until = float(rate), 0.0  # Measured during an earlier wait.
            self.mt.verified_all = {0} if opened else set()
            self.handle.get_peer_info = lambda: [
                SimpleNamespace(ip=ip, total_download=int(r * (clock - 100)), flags=engine.SEED, rtt=0)
                for ip, r in ((fast, rate), (slow, 100_000))]
            stall = engine.Stall(clock)
            with patch.object(engine.time, 'monotonic', side_effect=lambda: clock), \
                    patch.object(self.eng, '_ask_again', side_effect=lambda *_: asked.append(clock) or True):
                while not asked:
                    clock += 0.05
                    self.eng._check_late(self.mt, self.handle, {(1, None)}, stall, clock)
            return asked[0] - 100

        self.assertGreater(first_ask(4 * MIB, True), engine.LATE_PATIENCE)
        self.assertLess(first_ask(4 * MIB, False), 0.3)   # The film is only opening.
        self.assertLess(first_ask(40 * MIB, True), 0.3)   # The line has room for what comes twice.

    def test_slow_holders_are_found_beside_an_index_read(self):
        # The window then holds nothing but the two pieces that are waited for.
        self.eng.need_tail(HASH, 'r')
        self.eng._apply_window(self.mt)
        self.mt.waits.update(a=(0, None), b=(1, None), c=(39, None))
        self.assertEqual([p for p, v in enumerate(self.mt.last_prios) if v], [0, 39])
        self.handle.calls.clear()
        self.assertTrue(self.eng._ask_again(self.mt, self.handle, {39}))
        self.assertEqual(self.handle.calls[1], ('set_piece_deadline', 38, NEXT))
        self.assertEqual(self.mt.last_prios[38], 0)  # Not wanted: the window gives it up at once.
        self.assertIn(('prioritize_pieces', self.mt.last_prios), self.handle.calls)
        self.assertIn(('set_piece_deadline', 39, 0), self.handle.calls)

    def test_a_failed_request_leaves_the_window_to_be_repaired(self):
        self.eng._apply_window(self.mt)
        self.mt.waits['a'] = 0, None
        with patch.object(self.handle, 'set_piece_deadline', side_effect=RuntimeError), \
                self.assertRaises(RuntimeError):
            self.eng._ask_again(self.mt, self.handle, {0})
        self.handle.calls.clear()
        self.eng._apply_window(self.mt)
        self.assertIn(('set_piece_deadline', 0, 0), self.handle.calls)

    def test_finished_subtitle_does_not_freeze_the_film(self):
        self.install(MIB, [('movie.mkv', 40 * MIB), ('movie.srt', 2 * MIB)])
        self.eng._apply_window(self.mt)
        self.eng.attach(HASH, 'subs', file_index=1)
        with self.mt.cond:
            for piece in (40, 41):
                self.mt.record_verified_locked(piece, time.monotonic())
        self.assertTrue(self.mt.primary.complete)
        self.eng.detach(HASH, 'subs')
        self.handle.calls.clear()
        self.eng.seek_hint(HASH, 'r', 20 * MIB)
        self.assertIn(('set_piece_deadline', 20, 0), self.handle.calls)

    def test_the_check_for_slow_peers_never_takes_over(self):
        waits, clock = [], [0.0]
        self.mt.waits['a'] = 0, None

        def wait(seconds):
            waits.append(seconds)
            clock[0] += seconds
            return len(waits) > 2

        def check(*_args):
            clock[0] += 0.03

        with patch.object(engine.time, 'monotonic', side_effect=lambda: clock[0]), \
                patch.object(self.eng, '_check_late', side_effect=check), \
                patch.object(self.eng, 'shutdown_ev', SimpleNamespace(wait=wait)):
            self.eng._late_loop()
        self.assertEqual([round(w, 6) for w in waits], [engine.LATE_POLL_SECONDS, 0.3, 0.3])
        # With peers of one kind there is nothing to look up at all.
        self.handle.get_download_queue = Mock(side_effect=AssertionError)
        self.handle.get_peer_info = lambda: [
            SimpleNamespace(ip=('10.0.0.1', i), total_download=int(300_000 * clock[0]), flags=engine.SEED, rtt=0)
            for i in range(3)]
        stall = engine.Stall(clock[0])
        for _ in range(3):
            clock[0] += 0.05
            self.eng._check_late(self.mt, self.handle, {(0, None)}, stall, clock[0])

    def test_reading_on_in_a_piece_served_early_is_not_a_seek(self):
        rpc = LocalRPC(self.eng)
        pf = LtPieceFile(HASH, meta=self.t.metadata_dict(self.mt), reader_id='r', rpc_client=rpc, verified=False)
        self.addCleanup(pf.close)
        self.write_blocks(3, range(8))
        first = pf.chunks(3 * MIB, 3 * MIB + 200_000)
        next(first)
        epoch = pf._cursor_epoch
        for start in (3 * MIB + 4096, 3 * MIB + 8192):  # A second connection, a bit further, then on.
            self.assertEqual(pf.read(start, 4096), b'b' * 4096)
        self.assertEqual(pf._cursor_epoch, epoch)
        self.write_blocks(3, range(16))
        self.assertGreater(sum(len(v) for v, *_ in first), 0)  # The first connection is still served.
        hints = [p['seek_offset'] for c, p in rpc.calls if c == 'wait_piece' and p.get('seek_offset') is not None]
        self.assertEqual(hints, [3 * MIB])
        self.write_blocks(9, range(8))
        pf.read(9 * MIB, 10)
        self.assertEqual(pf._cursor_epoch, epoch + 1)

    def test_going_back_to_the_start_asks_for_what_follows(self):
        # A player reads the header again at every jump, so a read from what is already there moves nothing.
        # One that goes on and waits is a viewer who went back.
        for verified in (True, False):
            with self.subTest(verified=verified):
                self.install()
                self.mt.blocks = {}
                rpc = LocalRPC(self.eng)
                pf = LtPieceFile(HASH, meta=self.t.metadata_dict(self.mt), reader_id='r', rpc_client=rpc,
                                 verified=verified)
                self.addCleanup(pf.close)
                if verified:
                    self.t.file_path.write_bytes(b'b' * MIB)
                    with self.mt.cond:
                        self.t.disk_verified.add(0)
                        self.mt.record_verified_locked(0, time.monotonic())
                else:
                    self.write_blocks(0, range(8))
                there = MIB if verified else 8 * 16384
                self.assertEqual(pf.read(0, there), b'b' * there)
                pf.seek_hint(20 * MIB)

                gone = threading.Event()

                def header():
                    for _, _, end in pf.chunks(0, 3 * MIB, cancelled=gone.is_set):
                        if end == there:
                            gone.set()  # The player has what it wanted and closes the connection.

                with self.assertRaises(InterruptedError):
                    header()
                self.assertEqual(self.t.reader_cursors, {'r': 20})
                self.assertEqual(self.window()[0][20], 7)

                left = threading.Event()
                with ThreadPoolExecutor(1) as pool:
                    back = pool.submit(lambda: list(pf.chunks(0, 3 * MIB, cancelled=left.is_set)))
                    limit = time.monotonic() + 2
                    missing = there // MIB
                    try:
                        while self.t.reader_cursors != {'r': missing} and time.monotonic() < limit:
                            time.sleep(0.005)
                        cursors, wanted = dict(self.t.reader_cursors), self.window()[0][missing]
                    finally:
                        left.set()
                    with self.assertRaises(InterruptedError):
                        back.result(2)
                self.assertEqual((cursors, wanted), ({'r': missing}, 7))

    def test_unverified_reader_recovers_from_a_failed_snapshot(self):
        self.write_blocks(5, [0])
        self.mt.blocks = None
        self.eng._alert_settings = {'alert_mask': 1, 'alert_queue_size': 2000}
        snapshots = []

        def pump(_seconds):
            if len(snapshots) > 1:  # The pump is stuck during the first one.
                self.eng._pump_pass += 1

        def queue():
            snapshots.append(1)
            return [{'piece_index': 5, 'blocks': [{'state': 3}]}]

        clock = itertools.count(100, 0.02)
        self.handle.get_download_queue = queue
        with patch.object(engine.time, 'monotonic', side_effect=lambda: next(clock)), \
                patch.object(self.eng.shutdown_ev, 'wait', side_effect=pump):
            res = self.eng.wait_piece(HASH, 'r', 5, 1, read_offset=5 * MIB, read_size=9, raw_ram=True, verified=False)
        self.assertEqual(res.get('ram_bytes'), b'b' * 9)
        self.assertEqual(len(snapshots), 2)

    def test_two_threads_never_read_the_download_queue_at_once(self):
        # libtorrent hands both the same buffer, whatever the torrent.
        inside, overlaps = [], []

        def queue():
            inside.append(1)
            overlaps.append(len(inside))
            time.sleep(0.01)
            inside.pop()
            return []

        handles = [SimpleNamespace(get_download_queue=queue) for _ in range(4)]
        threads = [threading.Thread(target=self.eng._partial_pieces, args=(h,)) for h in handles]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(overlaps, [1] * 4)
        source = inspect.getsource(engine)
        self.assertEqual(source.count('.get_download_queue()'), 1, 'Go through _partial_pieces')

    def test_with_the_native_scheduler_the_states_come_from_its_thread(self):
        self.direct()
        engine._swarm.partial_pieces.return_value = [(5, b'\0\1\2\3')]
        self.handle.get_download_queue = Mock(side_effect=AssertionError)
        self.assertEqual(self.eng._partial_pieces(self.handle),
                         [{'piece_index': 5, 'blocks': [{'state': state} for state in range(4)]}])

    def test_only_a_jump_cancels_what_is_in_flight(self):
        listed = set()

        def cancels():
            # What libtorrent does: a deadline that enters an empty list cancels everything else.
            done = False
            for name, *args in self.handle.calls:
                if name == 'clear_piece_deadlines':
                    listed.clear()
                elif name == 'reset_piece_deadline':
                    listed.discard(args[0])
                elif name == 'set_piece_deadline':
                    done |= not listed
                    listed.add(args[0])
            self.handle.calls.clear()
            return done

        def verify(piece):
            with self.mt.cond:
                self.mt.record_verified_locked(piece, time.monotonic())
            self.eng._apply_window(self.mt)

        self.eng._apply_window(self.mt)
        verify(0)
        cancels()
        for piece in (1, 2):  # Playback moves from one piece to the next.
            self.t.reader_cursors['r'] = piece
            verify(piece)
            self.assertFalse(cancels())
        self.assertIn(39, listed)
        self.eng.need_tail(HASH, 'r')  # Already listed, and pieces 3 and 4 are on their way.
        self.assertTrue(cancels())
        # Another reader far away needs its piece as much as this one needs the index.
        self.eng.attach(HASH, 'second')
        self.eng.seek_hint(HASH, 'second', 30 * MIB)
        self.eng.need_tail(HASH, 'r')
        self.eng._apply_window(self.mt)
        cancels()
        self.assertTrue({30, 39} <= listed)
        with self.mt.cond:
            self.t.drop_tail('r', all_requests=True)
        self.eng._apply_window(self.mt)
        self.assertFalse(cancels())
        self.assertNotIn(39, listed)
        self.eng.detach(HASH, 'second')
        self.eng._apply_window(self.mt)
        cancels()
        self.eng.seek_hint(HASH, 'r', 20 * MIB)
        self.assertTrue(cancels())
        # An unverified reader goes on while the piece behind it still lacks blocks.
        self.t.early_pieces.add(20)
        self.t.reader_cursors['r'] = 21
        self.eng._apply_window(self.mt)
        self.assertFalse(cancels())

    def direct(self, **install):
        """The native scheduler, as far as the engine sees it. Returns the orders it gets."""
        self.install(**install)
        native = Mock(failure=Mock(return_value=''))
        for name, value in (('_swarm', native), ('PICTURE_BYTES', 1536 * 1024), ('ORDER_STEP', 512 * 1024)):
            binding = patch.object(engine, name, value)
            binding.start()
            self.addCleanup(binding.stop)
        self.eng.direct = True
        return native.read_order

    def order(self):
        with self.mt.cond:
            return engine.reading_order_locked(self.mt, compute_window_locked(self.mt)[0])

    def test_order_of_a_verified_reader(self):
        orders = self.direct()
        # Before anybody reads there is no order. Then come the pieces of the picture, whole, and the window.
        self.t.readers.clear()
        self.assertEqual(self.order(), ([], 0))
        self.t.readers.add('r')
        ranges, waited = self.order()
        self.assertEqual((ranges[:waited], waited), ([(0, 0, 64), (1, 0, 64)], 2))
        self.assertEqual(ranges[waited:], [(p, 0, 64) for p in range(2, 6)])
        self.eng.seek_hint(HASH, 'r', 20 * MIB + 900_000)
        handle, ranges, waited = orders.call_args.args
        self.assertIs(handle, self.handle)
        self.assertEqual(ranges[:waited], [(20, 0, 64), (21, 0, 64), (22, 0, 64)])
        # The first piece has no hash yet and stays wanted, behind everything else.
        self.assertEqual([p for p, *_ in ranges[waited:]][-1], 0)
        self.assertEqual({p for p, *_ in ranges}, {0, *range(20, 27)})
        # Nothing cancels by deadline. The whole file stays wanted, or libtorrent would tell every peer without a
        # piece of the window that it is not interested, and be choked for that.
        self.assertFalse({'set_piece_deadline', 'clear_piece_deadlines'} & {c[0] for c in self.handle.calls})
        self.assertEqual(self.mt.last_prios, [1] * 40)
        self.handle.calls.clear()
        self.eng.seek_hint(HASH, 'r', 5 * MIB)
        self.eng.seek_hint(HASH, 'r', 20 * MIB + 900_000)
        self.assertFalse(self.handle.calls)
        # With web seeds libtorrent's own picker goes on for them, and needs the window.
        self.mt.web_seeded = True
        self.eng._apply_window(self.mt)
        self.assertEqual({p for p, prio in enumerate(self.mt.last_prios) if prio}, {p for p, *_ in ranges})
        self.mt.web_seeded = False
        self.eng._apply_window(self.mt)
        # The same window is not sent twice.
        orders.reset_mock()
        self.eng._apply_window(self.mt)
        orders.assert_not_called()
        # The reader goes on: nothing is waited for, the pieces ahead follow in order, the index before them.
        with self.mt.cond:
            for p in (0, 20):
                self.mt.record_verified_locked(p, time.monotonic())
        self.t.landing_windows.clear()
        ranges, waited = self.order()
        self.assertEqual((ranges[0], waited), ((21, 0, 64), 0))
        # Nobody reads any more: libtorrent finishes the file by itself.
        self.eng.detach(HASH, 'r')
        self.assertEqual(orders.call_args.args[1:], ([], 0))

    def test_without_a_reader_nothing_differs(self):
        def window(direct, **install):
            orders = self.direct(**install)
            self.eng.direct = direct
            self.t.readers.clear()
            with patch.object(engine, 'compute_window_locked', wraps=compute_window_locked) as work:
                for p in (None, 0, 1, 2):
                    if p is not None:
                        with self.mt.cond:
                            self.mt.record_verified_locked(p, time.monotonic())
                    self.eng._apply_window(self.mt)
            orders.assert_not_called()
            return [c[:2] for c in self.handle.calls], self.mt.last_prios, self.mt.active_deadlines, work.call_count

        for install in (dict(), dict(intent='prebuffer', cap_bytes=8 * MIB), dict(intent='prefetch'),
                        dict(intent='prefetch', cap_bytes=3 * MIB)):
            with self.subTest(**install):
                before, now = window(False, **install), window(True, **install)
                self.assertTrue(before[0])
                self.assertEqual(before, now)

    def test_deadlines_end_when_a_reader_comes_and_return_when_it_leaves(self):
        orders = self.direct(intent='prebuffer', cap_bytes=8 * MIB)
        self.t.readers.clear()
        self.eng._apply_window(self.mt)
        self.assertTrue(self.mt.active_deadlines)
        calls = self.handle.calls
        calls.clear()
        orders.side_effect = lambda handle, ranges, waited: calls.append(('order', len(ranges), waited))
        self.t.intent = 'play'
        self.eng.attach(HASH, 'r')
        self.eng.seek_hint(HASH, 'r', 0)
        names = [c[0] for c in calls]
        self.assertLess(names.index('clear_piece_deadlines'), names.index('order'))
        self.assertNotIn('set_piece_deadline', names)
        self.assertFalse(self.mt.active_deadlines or self.mt.deadline_due or self.mt.armed_pieces or self.mt.urgent)
        calls.clear()
        self.t.intent = 'prebuffer'
        self.eng.detach(HASH, 'r')
        self.assertEqual([c for c in calls if c[0] == 'order'], [('order', 0, 0)])
        self.assertTrue(self.mt.active_deadlines)

    def test_order_starts_in_the_middle_of_a_piece_without_hashes(self):
        orders = self.direct(width=16 * MIB)
        at = 16 * MIB * 10 + 9 * MIB + 5
        wait = dict(read_offset=at, read_size=MIB, raw_ram=True, cursor_epoch=1)
        self.eng.wait_piece(HASH, 'r', 10, 0, seek_offset=at, verified=False, **wait)
        ranges, waited = orders.call_args.args[1:]
        self.assertEqual(ranges[:waited], [(10, 576, 673)])  # 1.5 MiB from its first block on,
        # Then the rest of the piece. What is waited for is no read-ahead: a peer too slow for it would find it again.
        self.assertEqual(ranges[waited:waited + 3], [(10, 673, 1024), (10, 0, 576), (11, 0, 1024)])
        # It moves on within the piece, and the order follows in steps.
        orders.reset_mock()
        for step, calls in ((100_000, 0), (600_000, 1), (700_000, 1)):
            self.eng.wait_piece(HASH, 'r', 10, 0, verified=False, **{**wait, 'read_offset': at + step})
            self.assertEqual(orders.call_count, calls)
        self.assertEqual(orders.call_args.args[1][0][1], (9 * MIB + 5 + 600_000) // 16384)
        # The same position with hashes needs the whole piece. So does a piece that failed one.
        self.mt.proof_only.add(10)
        self.assertEqual(self.order()[0][0], (10, 0, 1024))
        self.mt.proof_only.clear()
        self.eng.wait_piece(HASH, 'r', 10, 0, **wait)
        self.assertEqual(self.order()[0][0], (10, 0, 1024))
        # Near the end of a piece the picture continues in the next one.
        self.eng.wait_piece(HASH, 'r', 10, 0, verified=False, **{**wait, 'read_offset': 16 * MIB * 11 - 20_000})
        ranges, waited = self.order()
        self.assertEqual(ranges[:waited], [(10, 1022, 1024), (11, 0, 95)])

    def test_order_of_an_index_read_and_of_two_readers(self):
        orders = self.direct(width=16 * MIB)
        size = self.t.file_size
        read = dict(track_cursor=False, request_id='index', read_offset=size - 14_820, read_size=14_820)
        self.eng.seek_hint(HASH, 'r', 0)
        self.eng.wait_piece(HASH, 'r', 39, 0, verified=False, **read)
        ranges, waited = orders.call_args.args[1:]
        self.assertEqual(ranges[:waited], [(39, 1023, 1024)])  # One block, not 16 MiB.
        # The position can wait. What is under way there must not be cancelled: players do this at every jump.
        self.assertEqual(ranges[waited], (0, 0, 1024))
        # The index of an MP4 can take several MiB. The order goes along with the reader.
        orders.reset_mock()
        long = {**read, 'read_size': MIB}
        for at, calls in ((size - 5 * MIB, 1), (size - 5 * MIB + 100_000, 1), (size - 4 * MIB, 2)):
            self.eng.wait_piece(HASH, 'r', 39, 0, verified=False, **{**long, 'read_offset': at})
            self.assertEqual(orders.call_count, calls)
        ranges, waited = orders.call_args.args[1:]
        self.assertEqual(ranges[:waited], [(39, 768, 832)])
        self.eng.wait_piece(HASH, 'r', 39, 0, verified=False, **read)
        self.eng.attach(HASH, 'second')
        self.eng.seek_hint(HASH, 'second', 16 * MIB * 20)
        ranges, waited = orders.call_args.args[1:]
        self.assertEqual(ranges[:waited], [(39, 1023, 1024), (20, 0, 1024)])
        self.eng.release_tail(HASH, 'r', request_id='index')
        self.assertFalse(self.t.tail_blocks)
        ranges, waited = orders.call_args.args[1:]
        self.assertEqual(set(ranges[:waited]), {(0, 0, 1024), (20, 0, 1024)})
        self.eng.detach(HASH, 'second')
        self.eng.detach(HASH, 'r')
        self.assertFalse({'r', 'second'} & (self.t.early_readers | self.t.ordered_at.keys()))

    def test_order_of_a_background_read_and_of_a_reader_that_wants_more(self):
        orders = self.direct()
        self.eng.seek_hint(HASH, 'r', 10 * MIB)
        orders.reset_mock()
        # Subtitles: right behind the picture, from the block they need on. The position stays where it is.
        at = 30 * MIB + 5 * 16384
        self.eng.wait_piece(HASH, 'r', 30, 0, track_cursor=False, verified=False, read_offset=at, read_size=1000)
        first, last = orders.call_args_list[0].args[1:], orders.call_args.args[1:]
        ranges, waited = first
        self.assertEqual(ranges[:waited], [(10, 0, 64), (11, 0, 64)])
        self.assertEqual(ranges[waited:waited + 2], [(30, 5, 64), (30, 0, 5)])
        self.assertNotIn(30, [p for p, *_ in last[0]])
        # A player that needs four seconds before it shows anything.
        self.eng.set_playback_hints(HASH, playback_bps=MIB)
        self.eng.attach(HASH, 'more', first_cuts_seconds=4)
        self.eng.detach(HASH, 'r')
        self.eng.seek_hint(HASH, 'more', 20 * MIB)
        ranges, waited = orders.call_args.args[1:]
        self.assertEqual(ranges[:waited], [(p, 0, 64) for p in range(20, 24)])

    def test_an_index_that_needs_its_hash_is_waited_for_as_a_whole(self):
        self.direct()
        size = self.t.file_size
        end = dict(track_cursor=False, request_id='index', read_offset=size - 10_000, read_size=10_000)

        def waited():
            ranges, count = self.order()
            return ranges[:count]

        self.eng.wait_piece(HASH, 'r', 39, 0, verified=False, **end)
        self.assertIn((39, 63, 64), waited())
        # Its hash was wrong once, so nobody gets a block of it before the next one is right.
        self.mt.proof_only.add(39)
        self.assertIn((39, 0, 64), waited())
        self.eng.wait_piece(HASH, 'r', 39, 0, verified=False, **end)
        self.assertFalse(self.t.tail_blocks)
        self.assertIn((39, 0, 64), waited())
        self.mt.proof_only.clear()
        # The same request goes on elsewhere, and now wants verified bytes. The old place is not waited for any more.
        self.eng.wait_piece(HASH, 'r', 39, 0, verified=False, **end)
        self.eng.wait_piece(HASH, 'r', 38, 0, verified=True, track_cursor=False, request_id='index',
                            read_offset=38 * MIB, read_size=1000)
        self.assertIn((38, 0, 64), waited())
        self.assertNotIn(39, {piece for piece, _, _ in waited()})

    def test_index_comes_right_behind_the_first_picture(self):
        orders = self.direct(width=16 * MIB)
        size = self.t.file_size
        self.t.file_path.write_bytes(seek_head(size - 14_820).ljust(3 * 16384, b'x'))
        os.truncate(self.t.file_path, size)
        self.mt.blocks = {0: {0, 1}}
        read = dict(read_offset=0, read_size=MIB, raw_ram=True)
        self.assertTrue(self.eng.wait_piece(HASH, 'r', 0, 0, verified=False, **read)['unverified'])
        ranges, waited = orders.call_args.args[1:]
        self.assertEqual(ranges[:waited + 1], [(0, 0, 96), (39, 1023, 1024)])
        self.assertEqual(self.mt.last_prios[39], 1)
        # Bytes without a hash decide what is fetched first, never what a reader is told.
        self.assertIsNone(self.t.metadata_dict(self.mt)['cues_offset'])
        self.assertEqual(self.t.tail_pieces(), [39])
        # A reader that wants hashes gets the piece of the index whole, once the start of the file has one. That
        # takes a while here, and must not stop the film.
        self.t.early_readers.clear()
        self.t.cues_hint = None
        with self.mt.cond:
            self.t.learn_container(0, seek_head(size - 14_820))
        ranges, waited = self.order()
        self.assertEqual(ranges[:waited], [(0, 0, 1024)])
        self.assertEqual(ranges[waited:waited + 2], [(1, 0, 1024), (39, 0, 1024)])

    def test_order_knows_short_and_shared_pieces(self):
        # The file starts and ends within pieces, and the last piece of the torrent is short.
        self.direct(width=MIB, entries=[('a.txt', 1000), ('movie.mkv', 3 * MIB), ('b.txt', 20_000)], file_index=1)
        self.t.early_readers.add('r')
        ranges, waited = self.order()
        self.assertEqual(ranges[:waited], [(0, 0, 64), (1, 0, 33)])  # Piece 0 is shared: all of it.
        self.eng.seek_hint(HASH, 'r', 3 * MIB - 10)
        self.assertEqual(self.order()[0][0], (3, 0, 2))

    def test_a_failed_window_is_sent_again(self):
        orders = self.direct()
        self.mt.window_dirty = True
        with patch.object(self.handle, 'prioritize_pieces', side_effect=RuntimeError):
            self.eng.seek_hint(HASH, 'r', 10 * MIB)
        self.assertTrue(self.mt.window_dirty)
        orders.reset_mock()
        self.eng._apply_window(self.mt)
        orders.assert_called_once()
        self.assertEqual(self.mt.last_prios[10], 1)

    def test_a_module_that_fails_is_given_up_for_good(self):
        orders = self.direct()
        self.eng.seek_hint(HASH, 'r', 4 * MIB)
        self.assertTrue(self.mt.last_order)
        self.eng._late_thread, self.eng._plain = Mock(), {'connection_speed': 40}
        orders.side_effect = RuntimeError('broken')
        orders.reset_mock()
        with self.assertLogs('spectre_lt.engine', 'WARNING') as logs:
            self.eng.seek_hint(HASH, 'r', 10 * MIB)
            self.eng.seek_hint(HASH, 'r', 20 * MIB)
        self.assertEqual(len(logs.output), 1)
        orders.assert_called_once()
        engine._swarm.give_up.assert_called_once_with('broken')  # The other torrents go back to libtorrent as well.
        self.eng._late_thread.start.assert_called_once_with()
        self.eng.session.apply_settings.assert_any_call({'connection_speed': 40})
        # The ordinary scheduler has taken over in the same moment: the piece of the reader has a deadline.
        self.assertFalse(self.eng.direct)
        self.assertIsNone(self.mt.last_order)
        self.assertIn(20, self.mt.active_deadlines)

    def test_a_module_that_runs_out_of_memory_is_given_up_too(self):
        orders = self.direct()
        self.eng._late_thread, self.eng._plain = Mock(), {}
        orders.side_effect = MemoryError()  # Without a word, and to the module no reason means that nothing is wrong.
        with self.assertLogs('spectre_lt.engine', 'WARNING'):
            self.eng.seek_hint(HASH, 'r', 4 * MIB)
        engine._swarm.give_up.assert_called_once_with('MemoryError')

    def test_a_module_that_fails_where_nobody_calls_it_is_given_up(self):
        self.direct()
        self.eng.seek_hint(HASH, 'r', 4 * MIB)
        self.eng._late_thread, self.eng._plain = Mock(), {}
        self.eng._refresh_network = self.eng._expire_boost = self.eng._allow_utp = Mock()
        self.eng._last_ledger_retry, self.eng.ledger_retry_interval = time.monotonic(), 30
        engine._swarm.failure.return_value = 'broken'
        with patch.object(self.eng.shutdown_ev, 'wait', side_effect=[False, False, True]), \
                self.assertLogs('spectre_lt.engine', 'WARNING') as logs:
            self.eng._supervise_loop()
        self.assertEqual([line for line in logs.output if 'broken' in line], logs.output[:1])
        self.assertFalse(self.eng.direct)
        self.assertTrue(self.mt.window_dirty)

    def test_libtorrent_has_its_peers_back_only_when_it_knows_what_is_wanted(self):
        # With the first deadline it drops everything it was about to ask for.
        orders, calls = self.direct(), []
        self.eng.seek_hint(HASH, 'r', 4 * MIB)
        orders.side_effect = lambda _, ranges, waited: calls.append(('order', len(ranges)))
        with patch.object(self.handle, 'set_piece_deadline', lambda *_: calls.append('deadline')):
            self.eng.detach(HASH, 'r')
        self.assertIn('deadline', calls)
        self.assertEqual(calls[-1], ('order', 0))
        self.assertEqual(calls.count(('order', 0)), 1)

    def test_the_order_ends_with_the_film_and_with_the_audience(self):
        orders = self.direct()
        self.eng.seek_hint(HASH, 'r', 0)
        self.assertTrue(self.mt.last_order)
        orders.reset_mock()
        self.t.complete = True
        self.eng._apply_window(self.mt)
        self.assertEqual(orders.call_args.args[1:], ([], 0))
        self.eng._apply_window(self.mt)
        orders.assert_called_once()

    def test_direct_shared_piece_comes_from_verified_memory(self):
        self.direct(width=4096, entries=[('first.txt', 17), ('file.mkv', 40000)], file_index=1)
        data = b'a' * 17 + b'b' * (4096 - 17)
        self.mt.ti.hash_for_piece = lambda i: hashlib.sha1(data).digest()
        self.eng._apply_window(self.mt)
        self.eng._on_piece_finished(SimpleNamespace(handle=self.handle, piece_index=0))
        self.assertIn(('read_piece', 0), self.handle.calls)  # No deadline asks libtorrent to send it by itself.
        self.assertFalse(self.eng.wait_piece(HASH, 'r', 0, timeout=0)['ready'])
        self.alert(0, data)
        self.drain_ram()
        res = self.eng.wait_piece(HASH, 'r', 0, timeout=0)
        self.assertEqual(base64.b64decode(res['shared_b64']), data[17:])
        self.assertFalse(res['disk_verified'])
        # A whole piece of the file goes to the check of the disk, first in line when a reader waits for it.
        self.mt.waits['w'] = 3, None
        for piece in (5, 3):
            self.eng._on_piece_finished(SimpleNamespace(handle=self.handle, piece_index=piece))
        self.assertEqual([self.eng.verify_q.get_nowait()[-1] for _ in range(2)], [3, 5])

    def test_piece_left_early_stays_wanted_until_verified(self):
        self.install(16 * MIB)
        self.eng.seek_hint(HASH, 'r', 10 * 16 * MIB + 9 * MIB)
        self.t.early_pieces.add(10)
        self.t.reader_cursors['r'] = 11
        prios, deadlines = self.window()
        self.assertEqual(prios[9:13], [0, 2, 7, 2])
        self.assertNotIn(10, deadlines)
        self.t.reader_cursors['r'] = 20
        self.assertEqual(self.window()[0][10], 0)
        with self.mt.cond:
            self.mt.record_verified_locked(10, time.monotonic())
        self.assertFalse(self.t.early_pieces)
        self.install(32 * MIB)  # Pieces beyond the reach of 16 MiB: the last one left still counts.
        self.t.early_pieces.add(10)
        self.t.reader_cursors['r'] = 11
        self.assertEqual(self.window()[0][10], 2)

    def test_lru_bounds_global_eviction_and_in_use_slice(self):
        self.assertEqual(_ram.STREAM_LIMIT, 16 * MIB)
        self.assertEqual(_ram.GLOBAL_LIMIT, 64 * MIB)
        with patch.object(_ram, 'STREAM_LIMIT', 16), patch.object(_ram, 'GLOBAL_LIMIT', 64):
            caches = [_ram.VerifiedRAM() for _ in range(5)]
            for cache in caches[:4]:
                cache.put(1, b'a' * 8)
                cache.put(2, b'b' * 8)
            pinned = memoryview(caches[0].acquire(1))
            caches[0].put(3, b'c' * 8)
            self.assertNotIn(2, caches[0])
            caches[4].put(1, b'e' * 16)
            self.assertEqual(_ram.VerifiedRAM._total, 64)
            self.assertNotIn(1, caches[1])
            caches[4].put(2, b'z' * 17)
            self.assertNotIn(2, caches[4])
            for cache in caches:
                cache.clear()
            self.assertEqual(_ram.VerifiedRAM._total, 8)
            self.assertEqual(bytes(pinned), b'a' * 8)
            caches[0].release(1)
            self.assertEqual(_ram.VerifiedRAM._total, 0)

    def test_stream_collected_while_the_cache_lock_is_held(self):
        before = _ram.VerifiedRAM._total
        cache, other = _ram.VerifiedRAM(), _ram.VerifiedRAM()
        cache.put(1, b'a' * 8)

        def collect():
            nonlocal cache
            with _ram.VerifiedRAM._lock:
                cache = None  # As a garbage collection started by put() would.

        thread = threading.Thread(target=collect, daemon=True)
        thread.start()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        other.put(1, b'b' * 4)
        self.assertEqual(_ram.VerifiedRAM._total, before + 4)
        other.clear()

    def test_blocking_handle_calls_outside_condition(self):
        self.install(MIB, [('first.mkv', 20 * MIB), ('last.mkv', 20 * MIB)])

        def outside(value):
            self.assertFalse(self.mt.cond._is_owned())
            return value

        self.handle.have_piece = Mock(side_effect=lambda i: outside(True))
        self.eng.wait_piece(HASH, 'r', 0, 0)
        self.assertEqual(self.eng.verify_q.qsize(), 1)
        self.t.readers.clear()
        self.handle.get_file_priorities = Mock(side_effect=lambda: outside([1, 1]))
        self.eng._apply_window(self.mt)
        self.assertEqual(self.mt.last_prios[-1], 0)
        with self.mt.cond:
            self.mt.record_verified_locked(0, time.monotonic())
        self.eng._apply_window(self.mt)
        self.assertEqual(self.mt.last_prios[-1], 1)

    def test_pump_adaptive_wait_and_resume_write_runs_on_worker(self):
        eng = self.eng
        eng.session.pop_alerts.return_value = []
        waits = []
        orig_wait = eng.shutdown_ev.wait

        def record_wait(timeout):
            waits.append(timeout)
            eng.shutdown_ev.set()
            return True

        eng.shutdown_ev.wait = record_wait
        try:
            eng._pump_loop()
        finally:
            eng.shutdown_ev.wait = orig_wait
        eng.session.wait_for_alert.assert_not_called()
        self.assertEqual(waits, [0.002])
        workers = []
        eng._resume_bytes = lambda mt, params: b'resume'
        eng.ledger.write_resume_atomic = lambda h, buf: workers.append(threading.current_thread())
        eng._on_save_resume_data(SimpleNamespace(handle=self.handle, params=object()))
        eng._resume_writer.shutdown()
        self.assertEqual(len(workers), 1)
        self.assertIsNot(workers[0], threading.current_thread())

    def test_wired_unlimited_and_wireless_boost(self):
        self.t.readers.clear()
        self.eng._boost_throttle_if_idle()
        self.eng.session.apply_settings.assert_not_called()
        self.eng._wireless = True
        self.eng._boost_throttle_if_idle()
        self.eng.session.apply_settings.assert_called_once_with({
            'download_rate_limit': PLAY_BUFFER_DL_LIMIT, 'upload_rate_limit': PLAY_UPLOAD_RATE_LIMIT})
        self.eng.set_throttle(MIB, upload_bps=65536)
        self.eng._boost_throttle_if_idle()
        self.assertEqual(self.eng.session.apply_settings.call_args.args[0],
                         {'download_rate_limit': MIB, 'upload_rate_limit': 65536})
        self.eng.set_throttle(None)
        self.eng._boost_throttle_if_idle()
        self.assertEqual(self.eng.session.apply_settings.call_args.args[0], {
            'download_rate_limit': PLAY_BUFFER_DL_LIMIT, 'upload_rate_limit': PLAY_UPLOAD_RATE_LIMIT})

    def test_forward_read_cancels_guard_and_guard_reapplies_without_poll(self):
        self.eng.need_tail(HASH, 'r')
        expired = threading.Event()
        real_apply = self.eng._apply_window

        def apply(mt):
            real_apply(mt)
            if not self.t.expand_after:
                expired.set()

        self.eng._apply_window = apply
        with self.mt.cond:
            self.mt.record_verified_locked(39, time.monotonic())
            self.eng._tail_ready_locked(self.mt, self.t, 39)
            self.assertEqual(self.mt.guard_timer.interval, 0.05)
        self.assertTrue(expired.wait(1))
        self.assertEqual(self.mt.last_prios[0], 7)
        self.t.expand_after = time.monotonic() + 0.05
        self.eng.wait_piece(HASH, 'r', 1, timeout=0)
        self.assertEqual(self.t.expand_after, 0)
        self.assertEqual(self.mt.last_prios[1], 7)

    def test_ram_eviction_on_completion_and_no_repopulation_after_detach(self):
        data = b'a' * 4096
        self.install(len(data), [('movie.mkv', 8192)])
        self.mt.ti.hash_for_piece = lambda i: hashlib.sha1(data).digest()
        self.alert(0, data)
        self.drain_ram()
        self.assertIn(0, self.t.ram_verified)
        with self.mt.cond:
            for idx in range(2):
                self.mt.record_verified_locked(idx, time.monotonic())
        self.assertTrue(self.t.complete)
        self.assertNotIn(0, self.t.ram_verified)
        self.install(len(data))
        self.mt.ti.hash_for_piece = lambda i: hashlib.sha1(data).digest()
        self.eng.detach(HASH, 'r')
        self.alert(0, data)
        self.drain_ram()
        self.assertNotIn(0, self.t.ram_verified)

    def test_http_range_reads_verified_ram_over_bad_disk(self):
        data = bytes(range(256)) * 256
        self.install(len(data))
        self.mt.ti.hash_for_piece = lambda i: hashlib.sha1(data).digest()
        self.t.file_path.write_bytes(b'?' * len(data))
        self.alert(0, data)
        self.drain_ram()
        rpc = LocalRPC(self.eng)
        bridge = HttpRangeBridge(port=0, rpc_client=rpc)
        thread = threading.Thread(target=bridge.serve_forever, daemon=True)
        thread.start()
        try:
            url = f'http://127.0.0.1:{bridge.server_address[1]}/stream/{HASH}/0'
            with urlopen(Request(url, headers={'Range': 'bytes=51-4096'}), timeout=2) as response:
                self.assertEqual(response.status, 206)
                self.assertEqual(response.read(), data[51:4097])
            waits = [args for cmd, args in rpc.calls if cmd == 'wait_piece']
            self.assertEqual(len(waits), 1)
            self.assertEqual(waits[0]['read_size'], 4046)
            self.assertFalse(self.t.disk_verified)
        finally:
            bridge.shutdown()
            thread.join(2)

    def test_alert_flag_stale_cancellation_and_off_pump_hash(self):
        data = b'a' * MIB
        hashed = []
        expected = hashlib.sha1(data).digest()
        self.mt.ti.hash_for_piece = lambda i: hashed.append(threading.current_thread()) or expected
        fake = SimpleNamespace(deadline_flags_t=SimpleNamespace(alert_when_available=1))
        with patch.object(engine, 'lt', fake):
            self.eng._apply_window(self.mt)
            self.assertEqual(self.mt.armed_pieces, {0})
            cancelled = SimpleNamespace(handle=self.handle, piece=0, error=SimpleNamespace(value=lambda: errno.ECANCELED))
            self.eng._on_read_piece(cancelled)
            self.assertEqual(self.mt.armed_pieces, {0})
            self.alert(0, data)
            self.drain_ram()
            self.assertEqual(len(hashed), 1)
            self.assertIsNot(hashed[0], threading.current_thread())
            self.assertEqual(self.mt.armed_pieces, {1})
            self.assertEqual(self.eng.verify_q.qsize(), 1)

    def test_initial_private_claim_has_no_unwanted_pack_files_or_paused_race(self):
        raw, h = make_v1_single_torrent(private=True)
        self.eng.torrents.clear()
        ti = _FakeTorrentInfo([('first.mkv', 3 * MIB), ('second.mkv', 8 * MIB)], MIB)
        ti.priv = lambda: True
        flags = SimpleNamespace(paused=1, auto_managed=2, sequential_download=4,
                                disable_dht=8, disable_lsd=16, disable_pex=32)
        params = SimpleNamespace(flags=3)
        fake = SimpleNamespace(torrent_flags=flags, storage_mode_t=SimpleNamespace(storage_mode_sparse=0),
                               torrent_info=lambda _: ti, add_torrent_params=lambda: params)
        handle = Handle(2)
        handle._fprios = [0, 1]
        handle.resume = Mock()
        self.eng.session.add_torrent.return_value = handle
        with patch.object(engine, 'lt', fake):
            meta = self.eng.claim(raw, file_index=1)
        self.assertEqual(meta['hash'], h)
        self.assertEqual(params.flags, 1 | 4 | 8 | 16 | 32)
        self.assertEqual(params.file_priorities, [0, 1])
        self.assertEqual(params.piece_priorities[:3], [0, 0, 0])
        self.assertEqual(params.piece_priorities[3:9], [7, 2, 2, 2, 2, 2])
        self.assertTrue(all(p == 0 for p in params.piece_priorities[9:]))
        handle.resume.assert_called_once()

    def test_tracker_switch_checks_raw_magnet_and_global_before_claim(self):
        raw, _ = make_v1_single_torrent(private=True)
        self.eng.ledger.set_kill_switch('client rejected', host='tracker.example.org')
        with self.assertRaisesRegex(RuntimeError, 'kill switch'):
            self.eng.claim(raw)
        magnet = 'magnet:?xt=urn:btih:' + HASH + '&tr=https%3A%2F%2Ftracker.example.org%2Fa'
        with self.assertRaisesRegex(RuntimeError, 'kill switch'):
            self.eng.claim(magnet=magnet)
        self.eng.ledger.set_kill_switch('global')
        with self.assertRaisesRegex(RuntimeError, 'kill switch'):
            self.eng.claim(magnet='magnet:?xt=urn:btih:' + HASH)
        self.eng.session.add_torrent.assert_not_called()

    def test_a_tracker_that_refuses_the_client_is_named_and_gets_another_chance(self):
        ledger, urls = self.eng.ledger, ['https://tracker.example.org/a']
        self.eng._refused_by, self.mt.private = set(), True
        alert = SimpleNamespace(tracker_url=lambda: urls[0], num_peers=1, failure_reason=lambda: 'Client not allowed')
        with patch.object(self.eng, '_find_by_alert', return_value=self.mt):
            self.eng._on_tracker_error(alert)
            self.assertEqual(ledger.kill_switches()[0]['host'], 'tracker.example.org')
            with self.assertRaisesRegex(RuntimeError, 'for tracker.example.org: Client not allowed'):
                self.eng._check_trackers(urls)
            self.eng._check_trackers(['https://other.example.org/a'])
            # It takes another torrent of this client.
            self.eng._on_tracker_reply(alert)
        for thread in list(self.eng._bg_threads):
            thread.join(5)
        self.eng._check_trackers(urls)
        self.assertEqual(ledger.kill_switches(), [])
        # Or a day has passed. What a person has switched off stays off.
        ledger.set_kill_switch('banned', host='tracker.example.org')
        ledger.set_kill_switch('by hand')
        self.assertEqual([refusal['host'] for refusal in ledger.kill_switches()], ['', 'tracker.example.org'])
        with ledger.db() as conn:
            conn.execute('UPDATE lt_meta SET updated_at = updated_at - 86401')
        self.assertEqual([refusal['host'] for refusal in ledger.kill_switches()], [''])

    def test_a_public_film_goes_on_without_a_tracker_that_refuses_the_client(self):
        alert = SimpleNamespace(tracker_url=lambda: 'udp://one.example:80', failure_reason=lambda: 'Client not allowed')
        self.eng._refused_by = set()
        with patch.object(self.eng, '_find_by_alert', return_value=self.mt):
            for dht, trackers in ((True, ['udp://one.example:80']), (False, ['udp://one.example:80', 'udp://two.example:80'])):
                self.eng._dht, self.mt.tracker_urls = dht, trackers
                self.eng._on_tracker_error(alert)
                self.assertFalse(self.mt.error or self.eng._refused_by or self.eng.ledger.kill_switches())
            # Nobody else would name a peer, or it is not known yet that the torrent is public.
            for dht, ti in ((False, self.mt.ti), (True, None)):
                self.eng._dht, self.mt.ti, self.mt.tracker_urls, self.mt.error = dht, ti, ['udp://one.example:80'], ''
                self.eng._on_tracker_error(alert)
                self.assertIn('Client not allowed', self.mt.error)

    def test_only_public_torrents_ask_all_their_trackers_at_once(self):
        said, handles = [], {}
        self.eng.session.apply_settings.side_effect = lambda settings: said.append(
            settings['announce_to_all_tiers'] and settings['announce_to_all_trackers'])

        def enter(params):
            said.append(params.name)
            again = SimpleNamespace(force_reannounce=lambda *_: said.append(f'{params.name} again'))
            return handles.setdefault(params.name, again)  # libtorrent takes one twice, and it is the same.

        def add(name, *urls, private=None):
            """None: a magnet link, that does not tell."""
            said.clear()
            ti = None if private is None else SimpleNamespace(priv=lambda: private, trackers=lambda: [SimpleNamespace(url=u) for u in urls])
            self.eng._add_torrent(SimpleNamespace(name=name, ti=ti, trackers=list(urls) if ti is None else []))
            return said

        def leave(name, **how):
            said.clear()
            self.eng._leave_turn(handles[name], **how)
            return said

        self.eng.session.add_torrent.side_effect = enter
        for one in (dict(private=False), dict(private=True), {}):
            self.assertEqual(add('single', 'a', **one), ['single'])
        # libtorrent asks a tracker for each time that a torrent file names it, but takes it only once from a magnet link.
        self.assertEqual(add('twice', 'a', 'a', private=True), [False, 'twice'])
        self.assertEqual(leave('twice'), [True])
        self.assertEqual(add('twice in a link', 'a', 'a'), ['twice in a link'])
        ti = SimpleNamespace(priv=lambda: True, trackers=lambda: [SimpleNamespace(url='a')])
        self.assertIsNone(engine._asks_all(SimpleNamespace(ti=ti, trackers=['a'])))  # From resume data.
        self.assertEqual(add('public', 'a', 'b', private=False), ['public'])  # The switch is on, and stays so.
        for _ in range(2):
            self.assertEqual(add('private', 'a', 'b', private=True), [False, 'private'])
        for name in ('magnet', 'other magnet'):
            self.assertEqual(add(name, 'a', 'b'), [False, name])
        for name in ('late', 'gone'):
            self.assertEqual(add(name, 'a', 'b', private=False), [name])
        self.assertEqual(add('private with one', 'a', private=True), ['private with one'])
        self.assertEqual(leave('public') + leave('gone') + leave('magnet', public=True) + leave('other magnet'), [])
        # The last of them has gone. The public ones that came meanwhile ask the rest of their trackers.
        self.assertEqual(leave('private'), [True, 'late again', 'magnet again'])
        # One that does not get in leaves nothing behind.
        said.clear()
        with patch.object(self.eng.session, 'add_torrent', side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.eng._add_torrent(SimpleNamespace(name='x', ti=None, trackers=['a', 'b']))
        self.assertEqual((said, self.eng._in_turn, self.eng._held_back), ([False, True], [], []))

    def test_fresh_magnet_clears_paused_and_disables_discovery_until_public(self):
        self.eng.torrents.clear()
        self.eng.handle_map.clear()
        self.mt.ti.priv, self.handle.set_flags = lambda: True, Mock()
        flags = SimpleNamespace(paused=1, auto_managed=2, sequential_download=4,
                                disable_dht=8, disable_lsd=16, disable_pex=32)
        params = SimpleNamespace(flags=3, name='movie')
        fake = SimpleNamespace(torrent_flags=flags, storage_mode_t=SimpleNamespace(storage_mode_sparse=0),
                               parse_magnet_uri=lambda _: params, write_resume_data_buf=lambda _: b'link')
        self.eng.session.add_torrent.return_value = self.handle
        self.handle.torrent_file = lambda: self.mt.ti
        self.handle.trackers = self.handle.url_seeds = lambda: []
        self.eng.select_file = Mock(return_value={'hash': HASH})
        self.eng._request_resume_save = Mock()
        fake.create_torrent = Mock()
        fake.bencode = lambda data: b'torrent'
        with patch.object(engine, 'lt', fake):
            res = self.eng.claim(magnet='magnet:?xt=urn:btih:' + HASH + '&tr=udp://tracker.example.org:80')
        self.assertEqual(res['hash'], HASH)
        self.assertEqual(params.flags, 4 | 8 | 16 | 32)
        self.handle.set_flags.assert_called_once_with(8 | 16 | 32)  # It has turned out to be private.

    def test_a_magnet_link_asks_all_its_trackers_once_it_is_known_to_be_public(self):
        masks = SimpleNamespace(paused=1, auto_managed=2, sequential_download=4, disable_dht=8, disable_lsd=16, disable_pex=32)
        fake = SimpleNamespace(torrent_flags=masks, create_torrent=Mock(), bencode=lambda _: b'torrent')
        ti = self.mt.ti
        for private in (True, False):
            with self.subTest(private=private), patch.object(engine, 'lt', fake):
                ti.priv = lambda private=private: private
                said, handle = [], Mock(torrent_file=lambda: ti, trackers=lambda: [], url_seeds=lambda: [])
                self.eng.session.apply_settings.side_effect = lambda settings, said=said: said.append(settings['announce_to_all_tiers'])
                handle.force_reannounce.side_effect = lambda *how, said=said: said.append(how)
                self.eng.session.add_torrent.side_effect = lambda _, handle=handle: handle
                self.mt.ti, self.mt.handle = None, self.eng._add_torrent(SimpleNamespace(ti=None, trackers=['a', 'b']))
                self.eng._request_resume_save = Mock()
                self.eng._accept_metadata(self.mt)
                self.assertIs(self.mt.ti, ti)
                self.assertEqual(said, [False] if private else [False, True, (0, -1, 0)])
                # Two threads may bring the metadata at once.
                self.eng._in_turn.append('another')
                self.eng._held_back.append(handle)
                self.eng._leave_turn(handle, public=True)
                self.assertIn(handle, self.eng._held_back)
                self.eng._in_turn.clear()
                self.eng._held_back.clear()

    def test_a_position_aimed_at_is_fetched_while_the_reader_goes_on(self):
        """Pointing at the timeline moves the requests, never the reading position."""
        rpc = LocalRPC(self.eng)
        with self.mt.cond:
            self.mt.record_verified_locked(0, time.monotonic())
        self.eng.seek_hint(HASH, 'r', 0)
        ask = dict(hash=HASH, reader_id='r', byte_offset=20 * MIB + 5)
        with patch.object(engine.time, 'monotonic', return_value=100.0) as clock:
            self.assertEqual(rpc.call('aim', **ask), {'ok': True, 'piece': 20})
            prios, deadlines = self.window()
            self.assertEqual(deadlines, {20: 0, 21: NEXT})
            self.assertEqual(prios, [0] * 20 + [7] + [2] * 6 + [0] * 13)
            self.assertEqual(self.t.reader_cursors, {'r': 0})
            # The reader itself lacks a piece: it goes first.
            self.t.reader_cursors['r'] = 1
            self.assertIn(1, self.window()[1])
            self.assertNotIn(20, self.window()[1])
            self.t.reader_cursors['r'] = 0
            self.assertIn(20, self.window()[1])
            # Nobody points at it any more.
            clock.return_value += AIM_SECONDS
            self.assertNotIn(20, self.window()[1])
            with self.mt.cond:
                self.assertTrue(self.mt.expire_aims_locked(clock.return_value))
            self.assertFalse(self.t.aims)
            # The seek itself, or leaving, ends it too.
            rpc.call('aim', **ask)
            self.eng.seek_hint(HASH, 'r', 30 * MIB)
            self.assertFalse(self.t.aims)
            rpc.call('aim', **ask)
            self.eng.detach(HASH, 'r')
            self.assertFalse(self.t.aims)
            self.assertFalse(rpc.call('aim', **ask)['ok'])

    def test_a_file_reader_announces_a_position_and_survives_an_older_daemon(self):
        rpc = LocalRPC(self.eng)
        reader = LtPieceFile(HASH, reader_id='r', file_index=0, rpc_client=rpc)
        with self.mt.cond:
            self.mt.record_verified_locked(0, time.monotonic())
        reader.aim(20 * MIB)
        self.assertEqual(rpc.calls[-1], ('aim', dict(hash=HASH, reader_id='r', file_index=0, byte_offset=20 * MIB)))
        self.assertIn('r', self.t.aims)
        rpc.call = Mock(side_effect=ValueError('unknown command'))
        reader.aim(-5)
        self.assertEqual(rpc.call.call_args.kwargs['byte_offset'], 0)
        reader.complete = True
        reader.aim(9)
        self.assertEqual(rpc.call.call_count, 1)

    def test_a_torrent_that_wants_something_again_calls_the_peers_it_knows(self):
        """libtorrent strikes known seeds off a finished torrent: the next episode of a finished
        season, or the rest of a prebuffered title, would wait for strangers."""
        self.eng._failcount = 3
        self.mt.last_prios = [0] * 40
        self.handle.set_max_connections = Mock()
        self.eng._apply_window(self.mt)
        self.eng.session.apply_settings.assert_called_once_with({'max_failcount': 4})
        self.assertEqual(self.handle.set_max_connections.call_count, 2)
        self.eng.seek_hint(HASH, 'r', 12 * MIB)
        self.eng.session.apply_settings.assert_called_once()

    def test_a_wait_leaves_one_line_with_its_length_and_its_peers(self):
        with self.mt.cond:
            self.mt.record_verified_locked(0, time.monotonic())
        self.handle.status = lambda *a: SimpleNamespace(total_payload_download=3 * MIB)
        self.handle.get_peer_info = lambda: [SimpleNamespace(flags=1 << 17, payload_down_speed=0),
                                             SimpleNamespace(flags=0, payload_down_speed=900_000)]
        self.eng.seek_hint(HASH, 'r', 12 * MIB)
        self.eng._join_bg_threads()
        self.handle.status = lambda *a: SimpleNamespace(total_payload_download=8 * MIB)
        with self.assertLogs('spectre_lt.engine', 'INFO') as logs:
            with self.mt.cond:
                self.mt.record_verified_locked(12, time.monotonic())
            self.eng._apply_window(self.mt)
            self.eng._join_bg_threads()
        self.assertRegex(logs.output[-1], r'landed \w+ f=0 p=12 wait=0\.\d+s got=5\.0MiB for=1\.0MiB peers=2 utp=1 sending=1')
        self.assertFalse(self.t.landings)

    def test_a_wait_that_ends_with_the_removal_of_its_film_leaves_no_error(self):
        self.handle.status = lambda *a: SimpleNamespace(total_payload_download=0)
        self.eng.seek_hint(HASH, 'r', 12 * MIB)
        self.eng._join_bg_threads()
        with self.mt.cond:
            self.mt.record_verified_locked(12, time.monotonic())
        self.eng._unregister(self.mt)
        with patch.object(threading, 'excepthook') as failed:
            self.eng._apply_window(self.mt)
            self.eng._join_bg_threads()
        self.assertEqual([str(c.args[0].exc_value) for c in failed.call_args_list], [])
        self.assertFalse(self.t.landings)

    def claim_row(self, intent='play'):
        path = self.eng.ledger.safe_download_path if intent == 'play' else self.eng.ledger.safe_tmp_path
        self.eng.ledger.claim(HASH, [HASH], make_v1_single_torrent()[0], intent=intent, file_index=0, cap_bytes=0, file_size=1,
                              save_path=path(HASH), is_pack=False)

    def removable(self):
        """The film with its row, whose trackers have five seconds to say goodbye."""
        self.claim_row()
        self.eng.stop_announce_timeout, self.eng._reconcile_download_limits = 5, Mock()
        self.handle.status = lambda *a: SimpleNamespace(paused=self.handle.pause.called, flags=0)
        self.handle.pause = Mock()

    def test_two_clients_that_remove_a_film_do_not_touch_who_opens_it_again(self):
        """The second waits for the tracker as long as the first, and comes when the film is gone and back."""
        def meanwhile():
            self.handle.pause = Mock()
            self.assertEqual(self.eng.remove_torrent([HASH])['removed'], [HASH])
            self.claim_row()

        self.removable()
        self.eng.stop_announce_timeout = 0
        self.handle.status = Mock(return_value=SimpleNamespace(paused=False, flags=0))
        self.handle.pause = Mock(side_effect=meanwhile)
        self.assertEqual(self.eng.remove_torrent([HASH])['removed'], [HASH])
        self.assertIsNotNone(self.eng.ledger.get_owner(HASH), 'the row of the new claim')
        self.eng.session.remove_torrent.assert_called_once()

    def test_two_clients_that_remove_a_film_wait_for_its_trackers_together(self):
        self.removable()
        self.eng._refused_by = set()
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.eng.remove_torrent, [HASH])
            while not self.handle.pause.called:
                time.sleep(0.005)
            second = pool.submit(self.eng.remove_torrent, [HASH])
            time.sleep(0.2)
            self.eng.session.remove_torrent.assert_not_called()  # The trackers have not answered yet.
            began = time.monotonic()
            self.eng._on_tracker_reply(SimpleNamespace(handle=self.handle))
            self.assertEqual([first.result(5)['removed'], second.result(5)['removed']], [[HASH]] * 2)
            self.assertLess(time.monotonic() - began, 2)
        self.handle.pause.assert_called_once()

    def test_nobody_waits_for_the_trackers_of_a_film_that_is_gone(self):
        self.removable()
        self.handle.pause.side_effect = lambda: self.eng._unregister(self.mt)
        began = time.monotonic()
        self.assertEqual(self.eng.remove_torrent([HASH])['removed'], [HASH])
        self.assertLess(time.monotonic() - began, 2)

    def test_who_opens_a_film_at_the_moment_it_is_removed_keeps_it(self):
        self.removable()
        self.eng.stop_announce_timeout = 0
        folder, unregister = self.eng.ledger.safe_download_path(HASH), self.eng._unregister
        folder.mkdir(parents=True)
        self.mt.save_path = folder

        def opened(mt):
            self.assertFalse(folder.exists())
            folder.mkdir()
            self.claim_row()
            unregister(mt)

        with patch.object(self.eng, '_unregister', opened), patch.object(engine, 'lt', SimpleNamespace(session=SimpleNamespace(delete_files=1))):
            self.eng.remove_torrent([HASH], delete_files=True)
        self.assertIsNotNone(self.eng.ledger.get_owner(HASH))
        self.assertTrue(folder.exists())

    def test_who_adds_a_film_that_is_being_removed_waits_for_the_end_of_that(self):
        self.removable()
        with ThreadPoolExecutor(2) as pool:
            gone = pool.submit(self.eng.remove_torrent, [HASH])
            while not self.handle.pause.called:
                time.sleep(0.005)
            here = pool.submit(self.eng._still_here, [HASH])
            time.sleep(0.1)
            self.assertFalse(here.done())
            self.mt.stopped_reply.set()
            self.assertIsNone(here.result(5))
            self.assertIsNone(self.eng.ledger.get_owner(HASH))
            gone.result(5)

    def test_who_waits_for_a_removal_goes_on_when_the_film_stays(self):
        """Somebody has opened a film, or wants to keep it, that was about to be given up."""
        for keeps in 'play', 'manual':
            with self.subTest(keeps):
                self.install(intent='prebuffer')
                self.claim_row()
                self.eng.ledger.transition(HASH, ('CLAIMED',), 'LT_SEEDING')
                row = {**self.eng.ledger.get_owner(HASH), 'intent': keeps}
                self.mt.stopping, waits = True, threading.Event()
                wait_for = self.mt.cond.wait_for
                self.mt.cond.wait_for = lambda *args: waits.set() or wait_for(*args)
                with ThreadPoolExecutor(1) as pool, patch.object(self.eng.ledger, 'get_owner', return_value=row):
                    here = pool.submit(self.eng._still_here, [HASH])
                    self.assertTrue(waits.wait(5))
                    self.eng._execute_abandon(self.mt)
                    self.assertFalse(self.mt.stopping)
                    self.assertIs(here.result(5), self.mt)
                self.eng.ledger.delete_owner(HASH)

    def test_who_claims_a_film_right_after_its_row_is_gone_keeps_what_it_writes(self):
        self.claim_row()
        ledger = self.eng.ledger
        ledger.write_resume_atomic(HASH, b'old')
        db = ledger.db

        @contextlib.contextmanager
        def then_somebody_else():
            with db() as conn:
                yield conn
            ledger.db = db
            self.assertIsNone(ledger.get_owner(HASH))
            self.claim_row()
            written.append(ledger.read_resume(HASH))
            ledger.write_resume_atomic(HASH, b'new')

        written, ledger.db = [], then_somebody_else
        self.assertTrue(ledger.delete_owner(HASH))
        self.assertEqual((written, ledger.read_resume(HASH)), ([None], b'new'))

    def test_a_removal_leaves_a_claim_alone_that_has_only_its_row_yet(self):
        self.eng.torrents.clear()
        self.eng.handle_map.clear()
        raw, h = make_v1_single_torrent()
        self.eng._check_trackers = self.eng._reconcile_download_limits = Mock()
        self.eng.stop_announce_timeout = 0

        def claim(*_, **__):
            self.eng.ledger.claim(h, [h], raw)
            self.eng.remove_torrent([h])
            return self.eng.ledger.get_owner(h)

        with patch.object(self.eng, '_claim_torrent', claim):
            self.assertIsNotNone(self.eng.claim(raw))
        self.eng.remove_torrent([h])  # And one that nobody is working on goes.
        self.assertIsNone(self.eng.ledger.get_owner(h))

    def test_a_prebuffer_that_was_removed_and_claimed_again_is_not_abandoned(self):
        self.eng.stop_announce_timeout, self.eng._reconcile_download_limits = 0, Mock()
        self.eng.abandon_fn = self.eng.ledger.abandon_files
        for when in 'before', 'while the trackers are told':
            with self.subTest(when):
                self.install(intent='prebuffer')
                self.claim_row('prebuffer')

                def again():
                    self.handle.pause = Mock()
                    self.eng.remove_torrent([HASH])
                    self.claim_row('prebuffer')

                self.mt.stopping = True
                if when == 'before':
                    again()
                else:
                    self.handle.pause = again
                self.eng._execute_abandon(self.mt)
                self.assertEqual(self.eng.ledger.get_owner(HASH)['state'], 'CLAIMED')
                self.eng.ledger.delete_owner(HASH)

    def test_a_link_that_was_removed_and_claimed_again_is_neither_rejected_nor_filled_in(self):
        fake = SimpleNamespace(torrent_flags=SimpleNamespace(disable_dht=8, disable_lsd=16, disable_pex=32),
                               create_torrent=Mock(), bencode=lambda _: b'torrent')
        for leads_to in 'nothing we take', 'a film':
            with self.subTest(leads_to), patch.object(engine, 'lt', fake), patch.object(engine.log, 'warning') as warned:
                self.install()
                self.removable()
                self.eng.stop_announce_timeout = 0
                self.eng.session.remove_torrent.reset_mock()
                self.handle.trackers = self.handle.url_seeds = lambda: []
                self.handle.set_flags = Mock()
                ti, self.mt.ti = self.mt.ti, None
                ti.priv = lambda: True

                def again():
                    self.eng.remove_torrent([HASH])
                    self.claim_row()
                    self.eng.ledger.write_resume_atomic(HASH, b'new')
                    if leads_to != 'a film':
                        raise ValueError(leads_to)
                    return ti

                self.handle.torrent_file = again
                self.eng._accept_metadata(self.mt)
                self.assertEqual(self.eng.ledger.get_torrent_blob(HASH), make_v1_single_torrent()[0])
                self.assertEqual(self.eng.ledger.read_resume(HASH), b'new')
                self.assertIsNone(self.mt.ti)
                self.assertEqual(warned.called, leads_to != 'a film')
                self.eng.session.remove_torrent.assert_called_once()
                self.eng.ledger.delete_owner(HASH)

    def test_a_piece_that_fails_its_hash_leaves_one_line(self):
        self.mt.proof_only.add(6)  # A reader has met a hole in it before.
        failed = SimpleNamespace(handle=self.handle, piece_index=6)
        with self.assertLogs('spectre_lt.engine', 'INFO') as logs:
            for _ in range(3):
                self.eng._on_hash_failed(failed)
        self.assertEqual(len(logs.output), 1, logs.output)
        self.assertRegex(logs.output[0], r'LT hash failed f{8} p=6$')

    def test_cruising_ahead_six_vs_blocked_on_the_first_image(self):
        self.install(width=2 * MIB, entries=[('movie.mkv', 40 * 2 * MIB)])
        now = time.monotonic()
        with self.mt.cond:
            self.mt.record_verified_locked(0, now)
            self.mt.record_verified_locked(1, now + 0.1)

        # An unmeasured line can request the whole 6 MiB reservation while blocked.
        self.eng.seek_hint(HASH, 'r', 10 * 2 * MIB)
        prios, deadlines = self.window()
        self.assertEqual(deadlines, {10: 0, 11: NEXT})
        self.assertEqual(prios[10:13], [7, 2, 2])
        self.assertTrue(all(p == 0 for p in prios[13:25]))

        # Cruising (cursor piece verified) -> widens lookahead to ahead = 6:
        # p at (7, 0), p+1 at 6, p+2..p+6 at 2, rest 0.
        with self.mt.cond:
            self.mt.record_verified_locked(10, now + 0.2)
            self.mt.record_verified_locked(11, now + 0.3)
        prios, deadlines = self.window()
        self.assertEqual(deadlines, {12: 0, 13: NEXT})
        self.assertEqual(prios[12], 7)
        self.assertEqual(prios[13], 6)
        self.assertEqual(prios[14:19], [2, 2, 2, 2, 2])
        self.assertTrue(all(p == 0 for p in prios[19:30]))

        # Sequential cruising from verified cursor piece 0 with frontier at 2 -> ahead = 6.
        self.t.reader_cursors['r'] = 0
        self.t.reader_offsets['r'] = 0
        self.t.landing_windows.clear()
        prios, deadlines = self.window()
        self.assertEqual(deadlines[2], 0)
        self.assertEqual(prios[2], 7)
        self.assertEqual(prios[3], 6)
        self.assertEqual(prios[4:9], [2, 2, 2, 2, 2])
        self.assertEqual(prios[9], 0)

        # Stepping cursor onto missing piece 2 snaps back immediately to the first image.
        self.t.reader_cursors['r'] = 2
        self.t.reader_offsets['r'] = 2 * 2 * MIB
        prios, deadlines = self.window()
        self.assertEqual(deadlines[2], 0)
        self.assertEqual(prios[2:5], [7, 2, 2])
        self.assertTrue(all(p == 0 for p in prios[5:10]))

    def test_unix_socket_binary_ram_slice_roundtrip_and_backward_compat(self):
        # 192 KiB pieces (> 64 KiB recv chunk) with all byte values including '\n' (0x0a) and '\0'.
        w = 192 * 1024
        shared_prefix = 17
        self.install(w, [('pad.txt', shared_prefix), ('movie.mkv', 4 * w)], file_index=1)
        pattern = bytes(range(256))
        piece0 = (b'P' * shared_prefix) + (pattern * ((w - shared_prefix) // 256 + 1))[:w - shared_prefix]
        piece1 = bytes(((i * 37 + 13) % 256) for i in range(w))
        hashes = {0: hashlib.sha1(piece0).digest(), 1: hashlib.sha1(piece1).digest()}
        self.mt.ti.hash_for_piece = lambda i: hashes[i]
        # Corrupt disk file so reads MUST come from verified RAM / shared slices.
        self.t.file_path.write_bytes(b'?' * (2 * w))
        self.alert(0, piece0)
        self.alert(1, piece1)
        self.drain_ram()
        self.assertIn(0, self.t.ram_verified)
        self.assertIn(1, self.t.ram_verified)
        self.assertFalse(self.t.disk_verified)

        sock_path = self.root / 'rpc.sock'
        daemon = LtDaemon(config=self.eng.config, sock_path=sock_path)
        daemon.engine = self.eng
        daemon._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='test-rpc')
        daemon.server_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        daemon.server_sock.bind(str(sock_path))
        daemon.server_sock.listen(16)
        daemon.server_sock.settimeout(0.1)
        srv_thread = threading.Thread(target=daemon.serve_forever, daemon=True)
        srv_thread.start()
        try:
            # 1. Raw wire check: verify zero base64 overhead and exact binary payload framing.
            slice_off = w - shared_prefix + 123
            slice_len = 140 * 1024
            expected_slice = piece1[123:123 + slice_len]
            wire_req = json.dumps({
                'cmd': 'wait_piece',
                'hash': HASH,
                'reader_id': 'r',
                'file_index': 1,
                'piece_index': 1,
                'wait_timeout': 0.2,
                'read_offset': slice_off,
                'read_size': slice_len,
                'accept_ram': True,
                'binary_ram': True,
            }, separators=(',', ':')).encode() + b'\n'
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as raw_sock:
                raw_sock.settimeout(2.0)
                raw_sock.connect(str(sock_path))
                raw_sock.sendall(wire_req)
                wire = bytearray()
                while True:
                    chunk = raw_sock.recv(65536)
                    if not chunk:
                        break
                    wire.extend(chunk)
            nl = wire.find(b'\n')
            self.assertGreater(nl, 0)
            hdr = json.loads(bytes(wire[:nl]))
            payload = bytes(wire[nl + 1:])
            self.assertEqual(hdr['_bin_len'], slice_len)
            self.assertEqual(hdr['_bin_field'], 'ram_bytes')
            self.assertNotIn('ram_b64', hdr)
            self.assertNotIn('shared_b64', hdr)
            self.assertEqual(len(payload), slice_len)
            self.assertEqual(payload, expected_slice)

            # 2. RpcClient roundtrip for both non-shared ram_bytes and shared_bytes.
            client = RpcClient(sock_path=sock_path)
            res_ram = client.call(
                'wait_piece',
                timeout=2.0,
                hash=HASH,
                reader_id='r',
                file_index=1,
                piece_index=1,
                wait_timeout=0.2,
                read_offset=slice_off,
                read_size=slice_len,
                accept_ram=True,
                binary_ram=True,
            )
            self.assertTrue(res_ram['ok'] and res_ram['ready'])
            self.assertNotIn('_bin_len', res_ram)
            self.assertNotIn('_bin_field', res_ram)
            self.assertNotIn('ram_b64', res_ram)
            self.assertEqual(bytes(res_ram['ram_bytes']), expected_slice)

            res_shared = client.call(
                'wait_piece',
                timeout=2.0,
                hash=HASH,
                reader_id='r',
                file_index=1,
                piece_index=0,
                wait_timeout=0.2,
                accept_ram=True,
                binary_ram=True,
            )
            self.assertTrue(res_shared['ok'] and res_shared['ready'])
            self.assertNotIn('shared_b64', res_shared)
            self.assertEqual(bytes(res_shared['shared_bytes']), piece0[shared_prefix:])

            # 3. End-to-end LtPieceFile reading across shared piece 0 + RAM piece 1 over AF_UNIX.
            meta = self.t.metadata_dict(self.mt)
            pf = LtPieceFile(HASH, file_index=1, meta=meta, reader_id='r', rpc_client=client)
            self.addCleanup(pf.close)
            span_start = w - shared_prefix - 4096
            span_size = 4096 + 100 * 1024
            got = pf.read(span_start, span_size)
            self.assertEqual(got, piece0[-4096:] + piece1[:100 * 1024])
            self.assertFalse(pf.disk_verified)

            # 4. Backward compatibility when binary_ram=False or omitted, and in-memory dispatch().
            res_b64 = client.call(
                'wait_piece',
                timeout=2.0,
                hash=HASH,
                reader_id='r',
                file_index=1,
                piece_index=1,
                wait_timeout=0.2,
                read_offset=slice_off,
                read_size=slice_len,
                accept_ram=True,
                binary_ram=False,
            )
            self.assertIn('ram_b64', res_b64)
            self.assertNotIn('ram_bytes', res_b64)
            self.assertEqual(base64.b64decode(res_b64['ram_b64']), expected_slice)

            res_omitted = client.call(
                'wait_piece',
                timeout=2.0,
                hash=HASH,
                reader_id='r',
                file_index=1,
                piece_index=0,
                wait_timeout=0.2,
                accept_ram=True,
            )
            self.assertIn('shared_b64', res_omitted)
            self.assertNotIn('shared_bytes', res_omitted)
            self.assertEqual(base64.b64decode(res_omitted['shared_b64']), piece0[shared_prefix:])

            mem_res = daemon.dispatch({
                'cmd': 'wait_piece',
                'hash': HASH,
                'reader_id': 'r',
                'file_index': 1,
                'piece_index': 1,
                'wait_timeout': 0.2,
                'read_offset': slice_off,
                'read_size': 64,
                'accept_ram': True,
                'binary_ram': True,
            })
            self.assertEqual(base64.b64decode(mem_res['ram_b64']), piece1[123:187])
            self.assertNotIn('ram_bytes', mem_res)
        finally:
            daemon.stop_ev.set()
            daemon.server_sock.close()
            srv_thread.join(timeout=2.0)
            daemon._pool.shutdown(wait=True)
            sock_path.unlink(missing_ok=True)

    def test_rpc_client_rejects_malformed_binary_frames(self):
        bad_frames = [
            json.dumps({'ok': True, '_bin_len': MAX_BINARY_FRAME_BYTES + 1, '_bin_field': 'ram_bytes'}).encode() + b'\n',
            json.dumps({'ok': True, '_bin_len': -1, '_bin_field': 'ram_bytes'}).encode() + b'\n',
            json.dumps({'ok': True, '_bin_len': True, '_bin_field': 'ram_bytes'}).encode() + b'\n',
            json.dumps({'ok': True, '_bin_len': 4, '_bin_field': 'ok'}).encode() + b'\nabcd',
            json.dumps({'ok': True, '_bin_len': 100, '_bin_field': 'ram_bytes'}).encode() + b'\nshort',
            json.dumps({'ok': True, '_bin_field': 'ram_bytes'}).encode() + b'\n',
        ]
        for idx, frame in enumerate(bad_frames):
            sock_path = self.root / f'bad_{idx}.sock'
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock_path))
            srv.listen(2)

            def serve(payload=frame, server=srv):
                conn, _ = server.accept()
                with conn:
                    try:
                        conn.recv(4096)
                        conn.sendall(payload)
                    except OSError:
                        pass

            th = threading.Thread(target=serve, daemon=True)
            th.start()
            try:
                client = RpcClient(sock_path=sock_path)
                with self.assertRaises(OSError, msg=f'frame {idx}'):
                    client.call('wait_piece', timeout=2.0)
            finally:
                th.join(timeout=2.0)
                srv.close()
                sock_path.unlink(missing_ok=True)
