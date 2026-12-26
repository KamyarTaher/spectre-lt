"""Unit tests for spectre_lt.engine scheduling, landing windows, settings, and throttling.

Runs completely without python3-libtorrent installed by testing the pure scheduler,
FileTarget/ManagedTorrent data structures, and mocked handle interactions.
"""
import contextlib
import datetime
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from spectre_lt import build_native, engine
from spectre_lt.config import WIFI_IDLE_DL_LIMIT, Config
from spectre_lt.engine import (
    BACKGROUND_DL_LIMIT,
    MAX_CONNS_BACKGROUND,
    MAX_CONNS_DOWNLOAD,
    MAX_CONNS_SEED,
    MAX_CONNS_WIFI,
    NEXT_DEADLINE_MS,
    OPENING_SECONDS,
    OPENING_SLOTS,
    TAIL_WARM_DEADLINE_MS,
    FileTarget,
    LtEngine,
    ManagedTorrent,
    _deadline_count,
    _encode_ranges,
    _seeding_time,
    build_settings,
    compute_window_locked,
)


class _FakeFileStorage:
    def __init__(self, entries):
        # entries: list of (name, size)
        self._entries = []
        off = 0
        for name, size in entries:
            self._entries.append((name, size, off))
            off += size

    def file_flags(self, index):
        return 0

    def num_files(self):
        return len(self._entries)

    def file_path(self, i):
        return self._entries[i][0]

    def file_size(self, i):
        return self._entries[i][1]

    def file_offset(self, i):
        return self._entries[i][2]


class _FakeTorrentInfo:
    def __init__(self, entries, piece_length, name='BlenderOpenMovies'):
        self._fs = _FakeFileStorage(entries)
        self._plen = piece_length
        self._total = sum(sz for _, sz in entries)
        self._name = name

    def name(self):
        return self._name

    def files(self):
        return self._fs

    def piece_length(self):
        return self._plen

    def total_size(self):
        return self._total

    def num_pieces(self):
        return (self._total + self._plen - 1) // self._plen

    def trackers(self):
        return []

    def web_seeds(self):
        return []


class _FakeHandle:
    def __init__(self, num_files=1):
        self.calls = []
        self._fprios = [1] * num_files
        self.download_limit_applied = None
        self.max_connections_applied = None

    def clear_piece_deadlines(self):
        self.calls.append(('clear_piece_deadlines',))

    def reset_piece_deadline(self, p):
        self.calls.append(('reset_piece_deadline', p))

    def prioritize_pieces(self, prios):
        self.calls.append(('prioritize_pieces', list(prios)))

    def piece_priority(self, p, val):
        self.calls.append(('piece_priority', p, val))

    def set_piece_deadline(self, p, ms, *flags):
        self.calls.append(('set_piece_deadline', p, ms, *flags))

    def get_file_priorities(self):
        return list(self._fprios)

    def set_download_limit(self, lim):
        self.download_limit_applied = lim

    def set_max_connections(self, slots):
        self.max_connections_applied = slots

    def get_peer_info(self):
        return []


def _make_fake_lt():
    cat = SimpleNamespace(
        status_notification=1,
        error_notification=2,
        tracker_notification=4,
        piece_progress_notification=8,
        storage_notification=16,
        performance_warning=32,
    )
    return SimpleNamespace(
        alert=SimpleNamespace(category_t=cat),
        io_buffer_mode_t=SimpleNamespace(enable_os_cache=0),
        default_settings=lambda: {
            'mmap_file_size_cutoff': 40,
            'disk_write_mode': 2,
            'recv_socket_buffer_size': 0,
            'send_socket_buffer_size': 0,
        },
    )


class EngineUnitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.save_path = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_build_settings_tuning_and_network_profiles(self):
        fake_lt = _make_fake_lt()
        wifi_cfg = Config(
            state_dir=self.save_path / 's',
            data_dir=self.save_path / 'd',
            stream_tmp_dir=self.save_path / 't',
            sock_path=self.save_path / 'ctl.sock',
            port=7777,
            network_mode='wifi',
            enable_dht=True,
            enable_lsd=False,
        )
        s_wifi = build_settings(wifi_cfg, lt_module=fake_lt)
        self.assertEqual(s_wifi['listen_interfaces'], '0.0.0.0:7777')
        self.assertEqual(s_wifi['whole_pieces_threshold'], 0)
        self.assertGreaterEqual(s_wifi['alert_queue_size'], 100_000)
        self.assertEqual(s_wifi['utp_connect_timeout'], 400)
        self.assertEqual(s_wifi['utp_syn_resends'], 1)
        self.assertTrue(s_wifi['enable_incoming_utp'])
        self.assertFalse(s_wifi['enable_outgoing_utp'])     # Only for a torrent without any peer.
        self.assertEqual(s_wifi['recv_socket_buffer_size'], 256 * 1024)
        self.assertEqual(s_wifi['send_socket_buffer_size'], 128 * 1024)
        self.assertFalse(s_wifi['strict_end_game_mode'])
        self.assertEqual(s_wifi['request_timeout'], 3)
        self.assertEqual(s_wifi['piece_timeout'], 3)
        self.assertEqual(s_wifi['tick_interval'], 25)
        self.assertEqual(s_wifi['mixed_mode_algorithm'], 0)
        self.assertEqual(s_wifi['rate_limit_ip_overhead'], False)
        self.assertEqual(s_wifi['mmap_file_size_cutoff'], 4 * 1024 * 1024)
        self.assertEqual(s_wifi['disk_write_mode'], 0)
        self.assertEqual(s_wifi['disk_io_write_mode'], 0)
        self.assertEqual(s_wifi['connections_limit'], 180)
        self.assertEqual(s_wifi['max_out_request_queue'], 48)
        self.assertEqual(s_wifi['download_rate_limit'], WIFI_IDLE_DL_LIMIT)
        self.assertTrue(s_wifi['enable_dht'])
        self.assertGreater(len({server.split('.')[-2] for server in s_wifi['dht_bootstrap_nodes'].split(',')}), 2)
        self.assertFalse(s_wifi['enable_lsd'])

        eth_cfg = Config(
            state_dir=self.save_path / 's',
            data_dir=self.save_path / 'd',
            stream_tmp_dir=self.save_path / 't',
            sock_path=self.save_path / 'ctl.sock',
            network_mode='ethernet',
            enable_dht=False,
            enable_lsd=True,
        )
        s_eth = build_settings(eth_cfg, lt_module=fake_lt)
        self.assertEqual(s_eth['mixed_mode_algorithm'], 0)
        self.assertEqual(s_eth['recv_socket_buffer_size'], 0)
        self.assertEqual(s_eth['connections_limit'], 240)
        self.assertEqual(s_eth['max_out_request_queue'], 500)
        self.assertEqual(s_eth['download_rate_limit'], 0)
        self.assertFalse(s_eth['enable_dht'])
        self.assertTrue(s_eth['enable_lsd'])

    def test_helpers_deadline_count_and_encode_ranges(self):
        self.assertEqual(_deadline_count(4 * 1024**2, 2 * 1024**3), 2)
        self.assertEqual(_deadline_count(16 * 1024**2, 2 * 1024**3), 1)
        self.assertEqual(_deadline_count(512 * 1024, 1 * 1024**3), 4)
        self.assertEqual(_encode_ranges([0, 1, 2, 5, 7, 8]), [[0, 2], [5, 5], [7, 8]])
        self.assertEqual(_encode_ranges([]), [])

    def test_file_target_shared_pieces_and_landing_window(self):
        plen = 4 * 1024**2
        ti = _FakeTorrentInfo(
            [
                ('Sintel_2010.mkv', 10 * 1024**2),      # pieces 0..2 (ends mid piece 2)
                ('BigBuckBunny.mkv', 64 * 1024**2),     # starts mid piece 2, ends mid piece 18
                ('TearsOfSteel.mkv', 6 * 1024**2),      # starts mid piece 18
            ],
            piece_length=plen,
        )
        t = FileTarget(ti, self.save_path, file_index=1)
        self.assertEqual(t.first_piece, 2)
        self.assertEqual(t.last_piece, 18)
        self.assertEqual(t.shared_pieces, {2, 18})

        # Landing window with bitrate and MKV Cues VBR cluster expansion.
        t.set_playback_hints(
            playback_bps=1_000_000,
            seek_cues=[(0.0, 0), (10.0, 20 * 1024**2), (16.0, 31 * 1024**2), (25.0, 45 * 1024**2)],
        )
        win = t.landing_window(20 * 1024**2)
        # Offset 20 MiB inside file -> global offset 30 MiB -> piece 7; cues at +6s reach 31 MiB (global 41 MiB -> piece 10)
        self.assertEqual(win, (7, 8, 9, 10))

        # Large >= 8 MiB pieces keep the strict 2-piece landing cap.
        big_ti = _FakeTorrentInfo([('BigBuckBunny_4K.mkv', 256 * 1024**2)], piece_length=8 * 1024**2)
        t_big = FileTarget(big_ti, self.save_path, file_index=0)
        t_big.set_playback_hints(playback_bps=2_500_000)
        self.assertEqual(len(t_big.landing_window(32 * 1024**2)), 2)

    def test_window_cold_open_and_auto_tail_warming(self):
        plen = 2 * 1024**2
        # intro.nfo = 1 MiB -> file 1 starts at 1 MiB (opening slice = 1 MiB < 2 MiB)
        # file 1 size = 41 MiB + 256 KiB -> ends at 42 MiB + 256 KiB (final slice = 256 KiB < 1 MiB)
        ti = _FakeTorrentInfo(
            [
                ('intro.nfo', 1 * 1024**2),
                ('BigBuckBunny.mkv', 41 * 1024**2 + 256 * 1024),
            ],
            piece_length=plen,
        )
        handle = _FakeHandle(num_files=2)
        mt = ManagedTorrent('a' * 40, ['a' * 40], handle, ti, self.save_path, file_index=1)
        t = mt.primary
        t.readers.add('r1')

        # A cold open can queue the full 6 MiB with the urgent first piece before we know the line speed.
        # The rest is filtered so libtorrent never floods its request queue with unrelated pieces.
        with mt.cond:
            prios, deadlines = compute_window_locked(mt)
        self.assertEqual(deadlines, {t.first_piece: 0, t.first_piece + 1: NEXT_DEADLINE_MS})
        self.assertEqual(prios[:4], [7, 2, 2, 2])
        self.assertTrue(all(p == 0 for p in prios[4:]))

        # Once opening piece is verified, auto_tail warms only the exact last/Cues piece (not last-1).
        now = time.monotonic()
        with mt.cond:
            mt.record_verified_locked(t.first_piece, now)
            mt.record_verified_locked(t.first_piece + 1, now + 0.2)
            prios, deadlines = compute_window_locked(mt)
        self.assertEqual(deadlines[t.last_piece], TAIL_WARM_DEADLINE_MS)
        self.assertNotIn(t.last_piece - 1, deadlines)
        self.assertEqual(prios[t.last_piece], 6)
        self.assertEqual(deadlines[t.first_piece + 2], 0)
        self.assertEqual(prios[t.first_piece + 3], 2)

    def test_window_landing_window_prevents_seek_flap(self):
        plen = 4 * 1024**2
        # Same focus rule applies regardless of file size.
        ti = _FakeTorrentInfo([('Sintel_2010.mkv', 2 * 1024**3)], piece_length=plen)
        handle = _FakeHandle()
        mt = ManagedTorrent('b' * 40, ['b' * 40], handle, ti, self.save_path, file_index=0)
        t = mt.primary
        t.readers.add('r1')
        now = time.monotonic()
        with mt.cond:
            mt.record_verified_locked(0, now)
            mt.record_verified_locked(1, now + 0.1)
            t.reader_cursors['r1'] = 20
            t.landing_windows['r1'] = (20, 21)
            prios, deadlines = compute_window_locked(mt)
        # Focus on blocking seek target 20 and its successor, due after it. Pieces behind are filtered.
        self.assertEqual(deadlines, {20: 0, 21: NEXT_DEADLINE_MS})
        self.assertEqual(prios[20], 7)
        self.assertEqual(prios[21], 2)
        self.assertEqual(prios[2], 0)

        # Verifying piece 20 first does NOT flap back to sequential: piece 21 remains focused until complete.
        with mt.cond:
            mt.record_verified_locked(20, now + 0.3)
            prios, deadlines = compute_window_locked(mt)
        self.assertIn('r1', t.landing_windows)
        self.assertEqual(deadlines, {21: 0, 22: NEXT_DEADLINE_MS})
        self.assertEqual(prios[21], 7)
        self.assertEqual(prios[22], 6)

        # Once piece 21 is also verified, landing window retires and cruising pipeline advances cleanly.
        with mt.cond:
            mt.record_verified_locked(21, now + 0.5)
            prios, deadlines = compute_window_locked(mt)
        self.assertNotIn('r1', t.landing_windows)
        self.assertEqual(deadlines[22], 0)
        self.assertEqual(prios[22], 7)
        self.assertEqual(prios[23], 6)
        self.assertEqual(prios[24:29], [2, 2, 2, 2, 2])
        self.assertEqual(prios[29], 0)

    def test_window_urgent_tail_prebuffer_and_multi_reader(self):
        plen = 2 * 1024**2
        ti = _FakeTorrentInfo([('TearsOfSteel_2012.mkv', 40 * 1024**2)], piece_length=plen)
        handle = _FakeHandle()
        mt = ManagedTorrent('d' * 40, ['d' * 40], handle, ti, self.save_path, file_index=0, intent='prebuffer', cap_bytes=10 * 1024**2)
        t = mt.primary
        head, tail = t.prebuffer_plan()
        # 10 MiB / 2 MiB = 5 slots: 4 head + 1 tail reserved for Cues.
        self.assertEqual(list(head), [0, 1, 2, 3])
        self.assertEqual(tail, [19])

        # Promote to play with 1 reader requesting urgent tail -> exclusive focus on last_piece.
        t.intent = 'play'
        mt.intent = 'play'
        t.readers.add('r1')
        t.tail_requests['r1', None] = (True, set())
        now = time.monotonic()
        with mt.cond:
            mt.record_verified_locked(0, now)
            prios, deadlines = compute_window_locked(mt)
        # One other piece stays wanted: with none, every peer is told so and some choke for ten seconds.
        self.assertEqual(deadlines, {19: 0})
        self.assertEqual(prios, [0, 1] + [0] * 17 + [7])

        # Adding a second concurrent reader lifts single-reader exclusivity so sequential playback continues.
        t.readers.add('r2')
        t.reader_cursors['r2'] = 1
        with mt.cond:
            prios, deadlines = compute_window_locked(mt)
        self.assertEqual(prios[1], 7)
        self.assertEqual(prios[19], 7)

    def test_apply_window_resets_only_stale_and_force_reapplies_priorities(self):
        plen = 2 * 1024**2
        ti = _FakeTorrentInfo([('ElephantsDream.mkv', 20 * 1024**2)], piece_length=plen)
        handle = _FakeHandle()
        mt = ManagedTorrent('c' * 40, ['c' * 40], handle, ti, self.save_path, file_index=0)
        t = mt.primary
        t.readers.add('r1')
        now = time.monotonic()
        with mt.cond:
            mt.record_verified_locked(0, now)
            mt.record_verified_locked(1, now + 0.1)

        # Construct a bare LtEngine instance without starting libtorrent threads to test _apply_window_serialized.
        eng = LtEngine.__new__(LtEngine)
        eng._apply_window_serialized(mt)
        handle.calls.clear()

        # A remote seek retires only prior deadlines (frontier 2 and 3, warming tail 9) and updates the diff.
        with mt.cond:
            t.reader_cursors['r1'] = 7
            t.landing_windows['r1'] = (7, 8)
        eng._apply_window_serialized(mt)
        names = [c[0] for c in handle.calls]
        self.assertEqual([c[1] for c in handle.calls if c[0] == 'reset_piece_deadline'], [2, 3, 9])
        self.assertNotIn('clear_piece_deadlines', names)
        self.assertNotIn('prioritize_pieces', names)
        self.assertIn(('piece_priority', 7, 7), handle.calls)
        self.assertIn(('piece_priority', 8, 2), handle.calls)
        handle.calls.clear()
        eng._apply_window_serialized(mt, force=True)
        self.assertEqual([c[0] for c in handle.calls[:2]], ['clear_piece_deadlines', 'prioritize_pieces'])

    def test_reconcile_download_limits_wifi_splitting_and_background_yield(self):
        plen = 2 * 1024**2
        ti1 = _FakeTorrentInfo([('BigBuckBunny.mkv', 20 * 1024**2)], piece_length=plen)
        ti2 = _FakeTorrentInfo([('Sintel.mkv', 20 * 1024**2)], piece_length=plen)
        ti3 = _FakeTorrentInfo([('TearsOfSteel.mkv', 20 * 1024**2)], piece_length=plen)
        ti4 = _FakeTorrentInfo([('ElephantsDream.mkv', 20 * 1024**2)], piece_length=plen)

        h1, h2, h3, h4 = _FakeHandle(), _FakeHandle(), _FakeHandle(), _FakeHandle()
        mt1 = ManagedTorrent('1' * 40, ['1' * 40], h1, ti1, self.save_path)
        mt2 = ManagedTorrent('2' * 40, ['2' * 40], h2, ti2, self.save_path)
        mt3 = ManagedTorrent('3' * 40, ['3' * 40], h3, ti3, self.save_path)
        mt4 = ManagedTorrent('4' * 40, ['4' * 40], h4, ti4, self.save_path, seeding=True)

        # Two simultaneous live readers (mt1, mt2) + one background download (mt3) + one seeder (mt4).
        mt1.primary.readers.add('player-a')
        mt2.primary.readers.add('player-b')

        eng = LtEngine.__new__(LtEngine)
        eng.lock = threading.RLock()
        eng._limits_lock = threading.Lock()
        eng._wireless = True
        eng._background_dl_limit = BACKGROUND_DL_LIMIT
        eng.torrents = {mt1.hash: mt1, mt2.hash: mt2, mt3.hash: mt3, mt4.hash: mt4}

        eng._reconcile_download_limits()
        # Wi-Fi splits 40 slots across 2 active readers -> 20 each.
        self.assertEqual(h1.max_connections_applied, MAX_CONNS_WIFI // 2)
        self.assertEqual(h2.max_connections_applied, MAX_CONNS_WIFI // 2)
        self.assertEqual(h1.download_limit_applied, 0)
        # Background download yields to BACKGROUND_DL_LIMIT and MAX_CONNS_BACKGROUND.
        self.assertEqual(h3.download_limit_applied, BACKGROUND_DL_LIMIT)
        self.assertEqual(h3.max_connections_applied, MAX_CONNS_BACKGROUND)
        # Seeder stays capped at MAX_CONNS_SEED.
        self.assertEqual(h4.max_connections_applied, MAX_CONNS_SEED)

        # Switch to Ethernet with 1 reader: active gets MAX_CONNS_DOWNLOAD.
        eng._wireless = False
        mt2.primary.readers.clear()
        eng._reconcile_download_limits()
        self.assertEqual(h1.max_connections_applied, MAX_CONNS_DOWNLOAD)
        self.assertEqual(h2.download_limit_applied, BACKGROUND_DL_LIMIT)

        # A film that opens tries more addresses at first, with the native scheduler. Nobody else gets less for it.
        seeds, eng.direct = h4.max_connections_applied, True
        eng._reconcile_download_limits()
        self.assertEqual(h1.max_connections_applied, OPENING_SLOTS)
        self.assertEqual((h2.max_connections_applied, h3.max_connections_applied, h4.max_connections_applied),
                         (MAX_CONNS_BACKGROUND, MAX_CONNS_BACKGROUND, seeds))
        mt1.called_at -= OPENING_SECONDS
        eng._reconcile_download_limits()
        self.assertEqual(h1.max_connections_applied, MAX_CONNS_DOWNLOAD)
        # The same when it is opened again and there is something left to fetch.
        eng.session, eng._failcount = Mock(), 3
        eng._call_peers(mt1, h1)
        self.assertEqual(h1.max_connections_applied, OPENING_SLOTS)
        eng._wireless = True
        eng._reconcile_download_limits()
        self.assertEqual(h1.max_connections_applied, MAX_CONNS_WIFI)


class Libtorrent21Tests(unittest.TestCase):
    """What Python learns from libtorrent 2.1 in another way than from 2.0."""

    def engine(self, handle):
        eng = LtEngine.__new__(LtEngine)
        eng._lookup_mt = lambda h: SimpleNamespace(removed=False, handle=handle)
        return eng

    def test_trackers(self):
        # Both have been captured from the bindings. 2.0 says everything twice.
        state = {'message': '', 'last_error': {'value': 0}, 'fails': 0, 'updating': False, 'scrape_complete': -1}
        of_v2 = {**state, 'message': 'of the hash that this torrent does not have'}
        works, fails = {**state, 'scrape_complete': 7}, {**state, 'message': 'no', 'last_error': {'value': 201}, 'fails': 1}
        rows = []
        for outside in (False, True):
            told = [{'url': url, 'verified': verified, 'endpoints': endpoints and [{'info_hashes': [endpoints, of_v2]}],
                     **(endpoints or state if outside else {})}
                    for url, verified, endpoints in (('a', True, works), ('b', False, fails), ('c', False, None))]
            rows.append(self.engine(SimpleNamespace(trackers=lambda told=told: told)).torrent_trackers('00'))
        self.assertEqual(rows[0], rows[1])
        self.assertEqual([(row['status'], row['num_seeds'], row['msg']) for row in rows[0]], [(2, 7, ''), (4, 0, 'no'), (1, 0, '')])

    def test_a_tracker_is_what_it_is_to_the_address_that_reaches_it(self):
        # As both versions tell it with an address of IPv6 that has no way to the tracker. 2.0 also says outside what the first one met.
        never = {'message': '', 'last_error': {'value': 0}, 'fails': 0, 'updating': False, 'scrape_complete': -1, 'start_sent': False}
        no_way, works = {**never, 'last_error': {'value': 180}, 'fails': 1}, {**never, 'scrape_complete': 7, 'start_sent': True}
        for outside in {}, no_way:
            for states in (no_way, works), (works, no_way), (never, works):
                told = [{'url': 'a', 'verified': True, **outside, 'endpoints': [{'info_hashes': [state, never]} for state in states]}]
                row, = self.engine(SimpleNamespace(trackers=lambda told=told: told)).torrent_trackers('00')
                self.assertEqual((row['status'], row['num_seeds']), (2, 7))
            refused = {**never, 'message': 'no', 'last_error': {'value': 0}, 'fails': 1}
            for states, status in (((no_way, no_way), 4), ((no_way, {**never, 'updating': True}), 3), ((refused, never), 4), ((no_way, refused), 4),
                                   # The second tracker of a torrent whose first one works: only an address without a way got as far as this one.
                                   ((never, no_way), 1), ((no_way, never), 1)):
                told = [{'url': 'a', 'verified': False, **outside, 'endpoints': [{'info_hashes': [state, never]} for state in states]}]
                row, = self.engine(SimpleNamespace(trackers=lambda told=told: told)).torrent_trackers('00')
                self.assertEqual(row['status'], status)

    def test_a_tracker_that_never_heard_of_a_start(self):
        # As 2.0 tells it for a torrent of which only some files are wanted. libtorrent says "paused" there, not "started".
        no_way = {'message': '', 'last_error': {'value': 180}, 'fails': 4, 'updating': False, 'scrape_complete': -1, 'start_sent': False}
        for seeds in 39, 0:
            answered = {**no_way, 'last_error': {'value': 0}, 'fails': 0, 'scrape_complete': seeds}
            told = [{'url': 'a', 'verified': True, **no_way, 'endpoints': [{'info_hashes': [state]} for state in (no_way, answered)]}]
            row, = self.engine(SimpleNamespace(trackers=lambda told=told: told)).torrent_trackers('00')
            self.assertEqual((row['status'], row['num_seeds']), (2, seeds))

    def test_the_libraries_that_the_builder_finds(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, 'libtorrent.py').write_text('__version__ = "2.1.3.0"')
            maps = Path(folder, 'maps')
            maps.write_text('7f0-7f1 r-xp 0 08:01 11    /opt/my libs/libtorrent-rasterbar.so.2.1.3\n7f1-7f2 r-xp 0 08:01 12  /usr/lib/libboost_python314.so.1.92.0\n'
                            '7f2-7f3 r--p 0 08:01 13  /usr/share/libtorrent-rasterbar-notes\n7f3-7f4 rw-p 0 00:00 0\n')
            look = build_native.LOADED.replace('/proc/self/maps', str(maps))
            self.assertIn(str(maps), look)
            out = subprocess.run([sys.executable, '-c', look], cwd=folder, capture_output=True, text=True, check=True).stdout
        self.assertEqual(out.split('\n')[:3], ['2.1.3.0', '/opt/my libs/libtorrent-rasterbar.so.2.1.3', '/usr/lib/libboost_python314.so.1.92.0'])

    def test_the_disk_of_a_session(self):
        for bits, name in (64, 'mmap'), (32, 'posix'):
            params = SimpleNamespace(disk_io_constructor='')
            with patch.object(engine, 'lt', SimpleNamespace(session_params=type('P', (), {'disk_io_constructor': '', '__new__': lambda _: params}),
                                                            session=lambda told: told)), \
                    patch.object(engine.sys, 'maxsize', 2 ** (bits - 1) - 1):
                self.assertIs(engine.open_session({'a': 1}), params)
            self.assertEqual((params.disk_io_constructor, params.settings), (f'{name}_disk_io_constructor', {'a': 1}))

    def test_the_library_is_found_whatever_the_other_names_are(self):
        lines = (b'7f0000-7f1000 r-xp 00000000 08:01 11 /usr/lib/libtorrent-rasterbar.so.2.1.3\n'
                 b'7f1000-7f2000 r--p 00001000 08:01 11 /usr/lib/libtorrent-rasterbar.so.2.1.3\n'
                 b'7f2000-7f3000 r-xp 00000000 08:01 12 /opt/Cellar/libtorrent-rasterbar/2.1.3/python/libtorrent/__init__.so\n'
                 b'7f3000-7f4000 r--p 00000000 08:01 13 /home/caf\xe9/film\n'
                 b'7f4000-7f5000 rw-p 00000000 00:00 0\n')
        with tempfile.TemporaryDirectory() as folder:
            maps = Path(folder, 'maps')
            maps.write_bytes(lines)
            with patch.object(engine, 'open', lambda _, *how: maps.open(*how), create=True):
                self.assertEqual(engine._libraries(), {(b'08:01', b'11')})
            with patch.object(engine, 'open', side_effect=PermissionError, create=True):
                self.assertIsNone(engine._libraries())

    def test_every_fault_is_told_once_a_minute(self):
        eng = self.engine(None)
        with self.assertLogs('spectre_lt.engine', 'WARNING') as said, patch.object(engine.time, 'monotonic', side_effect=lambda: now):
            for now in 1000, 1000.5, 1059:
                for number in range(150):
                    eng._complain('look at film', ValueError(number))
            self.assertEqual(len(said.output), 100)  # So many kinds at most, and no kind twice.
            now = 1061
            eng._complain('look at film', ValueError(149))
            self.assertEqual(len(said.output), 101)

    def test_seeding_time(self):
        second = datetime.timedelta(seconds=1)
        self.assertEqual(_seeding_time(SimpleNamespace(finished_time=9, seeding_time=5)), 9)
        self.assertEqual(_seeding_time(SimpleNamespace(finished_duration=9 * second, seeding_duration=5 * second)), 9)


class NativeModuleTests(unittest.TestCase):
    def test_a_missing_module_is_told_from_one_that_does_not_load(self):
        with tempfile.TemporaryDirectory() as folder:
            package = Path(folder) / 'spectre_lt'
            shutil.copytree(Path(build_native.__file__).parent, package,
                            ignore=shutil.ignore_patterns('_swarm*.so', '__pycache__'))

            def missing():
                look = 'import spectre_lt.engine as engine; print(type(engine._swarm_missing).__name__)'
                return subprocess.run([sys.executable, '-c', look], cwd=folder, env={**os.environ, 'PYTHONPATH': folder},
                                      capture_output=True, text=True, check=True).stdout.strip()

            # The engine tells how to build it in the one case, and warns in the other.
            self.assertEqual(missing(), 'ModuleNotFoundError')
            (package / ('_swarm' + sysconfig.get_config_var('EXT_SUFFIX'))).write_bytes(b'no library')
            self.assertEqual(missing(), 'ImportError')

    LIBRARY, CONFIG, HEADER = ('/usr/lib/libtorrent-rasterbar.so.2.1.3', '/usr/lib/pkgconfig/libtorrent-rasterbar.pc',
                               '/usr/include/libtorrent/version.hpp')

    @contextlib.contextmanager
    def machine(self, packages, *, loaded='2.1.3.0', library=LIBRARY, boost='/usr/lib/libboost_python314.so.1.92.0', variables=()):
        """What the commands of a machine say. packages: the version of the package that each file comes from."""
        variables = {'pcfiledir': '/usr/lib/pkgconfig', 'prefix': '/usr', 'libdir': '/usr/lib', **dict(variables)}

        def said(*command):
            if command[0] == 'dpkg-query' and packages is None:
                raise FileNotFoundError(command[0])
            if command[:2] == ('dpkg-query', '-S'):
                if command[2] not in packages:
                    raise subprocess.CalledProcessError(1, command, stderr=f'no path found matching pattern {command[2]}')
                return f'{command[2]}-package:amd64: {command[2]}'
            if command[0] == 'dpkg-query':
                return packages[command[-1].removesuffix('-package:amd64')]
            what = ' '.join(command)
            for name, value in variables.items():
                if f'--variable={name} ' in what:
                    return value
            return next(answer for part, answer in (
                (build_native.LOADED, f'{loaded}\n{library}\n{boost}'.strip()), ('--libs', '-ltorrent-rasterbar'),
                ('-dM', '#define BOOST_LIB_VERSION "1_92"'), ('-M', f'null.o: /dev/null {self.HEADER}'),
                ('readelf', '  Build ID: 12ab')) if part in what)

        with patch.object(build_native, 'said', said), \
                patch.object(build_native.Path, 'read_text', lambda path: '#define LIBTORRENT_VERSION "2.1.3.0"'):
            yield

    def refused(self, why, *args, **kw):
        with self.machine(*args, **kw), self.assertRaisesRegex(SystemExit, why):
            build_native.library()

    def test_it_is_only_built_for_the_versions_it_knows(self):
        for version in ('1.2.19.0', '2.2.0.0'):
            self.refused(f'not available for libtorrent {version}', {}, loaded=version)

    def test_a_libtorrent_without_headers_is_named(self):
        self.refused('has the library inside, like the packages of PyPI', {}, library='', boost='')

    def test_it_is_built_for_the_installed_package_as_well(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            for name in ('checkout', 'site-packages', 'old'):
                (root / name / 'spectre_lt').mkdir(parents=True)
                (root / name / 'spectre_lt/build_native.py').touch()
            for name in ('checkout', 'site-packages'):  # The old one had no native scheduler yet.
                (root / name / 'spectre_lt/_swarm.cpp').touch()
            here = root / 'checkout/spectre_lt'
            path = [str(root / 'checkout'), str(root / 'nothing'), str(root / 'site-packages'), str(root / 'old'), str(root / 'site-packages')]
            with patch.object(build_native, 'PACKAGE', here), patch.object(build_native.sys, 'path', path):
                self.assertEqual(build_native.copies(), [here, root / 'site-packages/spectre_lt'])
                with patch.object(build_native, 'build', side_effect=lambda folder: folder / 'module') as build, \
                        contextlib.redirect_stdout(io.StringIO()) as said:
                    build_native.main([])
            both = [here, root / 'site-packages/spectre_lt']
            self.assertEqual([call.args[0] for call in build.call_args_list], both)
            self.assertEqual(said.getvalue().splitlines(), [f'Built {package / "module"}' for package in both])

    def test_it_is_only_built_from_one_set_of_packages(self):
        # What Python loads, what tells the compiler how that was built, and the headers.
        versions = dict.fromkeys((self.LIBRARY, self.CONFIG, self.HEADER), '2.1.3-1')
        with self.machine(versions):
            self.assertEqual(build_native.library(), ('12ab', '-ltorrent-rasterbar'))
        another = 'another libtorrent than the one there are headers for'
        self.refused(another, {**versions, self.LIBRARY: '2.1.3-2'})
        del versions[self.LIBRARY]  # Somebody has built it on their own, beside the headers of the packages.
        self.refused(another, versions)

    def test_without_packages_everything_has_to_come_from_one_place(self):
        for packages in (None, {}):  # A machine without dpkg, and a library that is not from one of its packages.
            with self.subTest(packages=packages), self.machine(packages):
                self.assertEqual(build_native.library(), ('12ab', '-ltorrent-rasterbar'))
        another = 'another libtorrent .* than the one there are headers for'
        self.refused(another, {}, library='/usr/local/lib/libtorrent-rasterbar.so.2.1.3')
        self.refused(another, {}, variables={'prefix': '/usr/local'})
        self.refused(another, {}, loaded='2.1.2.0')

    def test_the_headers_of_another_boost_are_refused(self):
        self.refused('was built with Boost 1.84, and the headers here are of Boost 1.92', {},
                     boost='/usr/lib/libboost_python314.so.1.84.0')

    def test_it_is_only_built_on_linux(self):
        with patch.object(build_native.sys, 'platform', 'darwin'), self.assertRaisesRegex(SystemExit, 'only available on Linux'):
            build_native.build(Path('/nowhere'))

    def test_the_flags_of_libtorrent_do_not_choose_the_language(self):
        command = build_native.command(Path('out'), 'id', '-std=c++14 -DTORRENT_LINKING_SHARED -ltorrent-rasterbar')
        self.assertEqual([part for part in command if part.startswith('-std=')][-1], '-std=c++17')


class ConfigProfileUnitTests(unittest.TestCase):
    def test_wifi_connection_limits_come_from_config(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = Config(
                state_dir=root / 'state',
                data_dir=root / 'data',
                stream_tmp_dir=root / 'tmp',
                sock_path=root / 'ctl.sock',
                network_mode='wifi',
                wifi_connections=96,
                wifi_torrent_connections=24,
            )
            fake_lt = SimpleNamespace(
                alert=SimpleNamespace(category_t=SimpleNamespace(
                    status_notification=1, error_notification=2, tracker_notification=4,
                    piece_progress_notification=8, storage_notification=16, performance_warning=32,
                )),
                io_buffer_mode_t=SimpleNamespace(enable_os_cache=0),
                default_settings=lambda: {'recv_socket_buffer_size': 0},
            )
            settings = build_settings(config=cfg, lt_module=fake_lt)
            self.assertEqual(settings['connections_limit'], 96)

            eng = object.__new__(LtEngine)
            eng.config = cfg
            eng._wireless = True
            eng.direct = False
            eng._limits_lock = threading.Lock()
            eng.lock = threading.Lock()
            eng._background_dl_limit = BACKGROUND_DL_LIMIT
            eng._explicit_rates = {}
            eng._boost_until = 0.0
            eng.session = Mock()
            eng.torrents = {}
            self.assertEqual(eng._download_connections, 24)

            # 20 seeds + 1 live reader on wifi_connections=96, wifi_torrent_connections=24 -> 3 slots per seed.
            ti = _FakeTorrentInfo([('film.mkv', 1024 * 1024)], piece_length=65536)
            for i in range(20):
                h = f'{i:040x}'
                mt = ManagedTorrent(h, [h], _FakeHandle(), ti, root / 'data', 0, seeding=True)
                eng.torrents[h] = mt
            live_h = 'f' * 40
            live_mt = ManagedTorrent(live_h, [live_h], _FakeHandle(), ti, root / 'data', 0, seeding=False)
            live_mt.primary.readers.add('r1')
            eng.torrents[live_h] = live_mt

            eng._reconcile_download_limits()
            seed_slots = [mt.applied_limits[1] for h, mt in eng.torrents.items() if h != live_h]
            self.assertEqual(seed_slots, [3] * 20)
            self.assertEqual(live_mt.applied_limits[1], 24)
            self.assertLessEqual(sum(seed_slots) + 24, 96)

            # Switching back to ethernet and back to wifi honors config.wifi_connections in _refresh_network.
            eng._wireless = False
            eng._refresh_network()
            applied = eng.session.apply_settings.call_args.args[0]
            self.assertEqual(applied['connections_limit'], 96)
            self.assertTrue(eng._wireless)


if __name__ == '__main__':
    unittest.main()
