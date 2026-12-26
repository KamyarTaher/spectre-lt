"""Security hardening, DX, RPC framing, and synthetic benchmark fixture regression tests."""
import ast
import base64
from concurrent.futures import ThreadPoolExecutor
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import socket
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from benchmarks import bench_seek
from spectre_lt import _matroska, daemon as lt_daemon, engine as lt_engine, ledger as lt_ledger, stream as lt_stream, torrent_id
from spectre_lt.config import Config
from spectre_lt.daemon import LtDaemon, _build_parser as build_daemon_parser, _config_from_args
from spectre_lt.engine import LtEngine, _resolve_file_index, _validate_target_path, _validate_torrent_info
from spectre_lt.ledger import Ledger, RpcClient
from spectre_lt.stream import HttpRangeBridge, LtPieceFile, _safe_stream_content_type
from tests.test_engine import _FakeHandle, _FakeTorrentInfo
from tests.test_stream import _FakeRpcClient
from tests.test_torrent_id import bencode, make_v1_single_torrent


class _FlaggedFileStorage:
    """Fake libtorrent file_storage supporting per-file flags (BEP 47 symlink tests)."""

    def __init__(self, entries):
        # entries: list of (path, size, flags)
        self._entries = []
        off = 0
        for path, size, flags in entries:
            self._entries.append((path, size, off, flags))
            off += max(0, size)

    def num_files(self):
        return len(self._entries)

    def file_path(self, i):
        return self._entries[i][0]

    def file_size(self, i):
        return self._entries[i][1]

    def file_offset(self, i):
        return self._entries[i][2]

    def file_flags(self, i):
        return self._entries[i][3]


class _FlaggedTorrentInfo:
    def __init__(self, entries, piece_length=65536, *, private=True, has_v1=True, tracker_urls=()):
        self._fs = _FlaggedFileStorage(entries)
        self._plen = piece_length
        self._total = sum(max(0, sz) for _, sz, _ in entries)
        self._private = private
        self._has_v1 = has_v1
        self._trackers = [SimpleNamespace(url=u) for u in tracker_urls]

    def name(self):
        return 'SyntheticPack'

    def files(self):
        return self._fs

    def piece_length(self):
        return self._plen

    def total_size(self):
        return self._total

    def num_pieces(self):
        return max(1, (self._total + self._plen - 1) // self._plen)

    def priv(self):
        return self._private

    def trackers(self):
        return list(self._trackers)

    def info_hashes(self):
        return SimpleNamespace(has_v1=lambda: self._has_v1)


class StreamSecurityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.infohash = 'a' * 40
        self.piece_length = 64 * 1024
        self.payload = b'<html><script>alert(1)</script></html>'.ljust(2 * self.piece_length, b'A')

    def tearDown(self):
        self._tmp.cleanup()

    def _start_bridge(self, rpc, **kwargs):
        bridge = HttpRangeBridge(host='127.0.0.1', port=0, rpc_client=rpc, **kwargs)
        t = threading.Thread(target=bridge.serve_forever, daemon=True)
        t.start()
        self.addCleanup(lambda: (bridge.shutdown(), t.join(timeout=3.0)))
        return bridge, f'http://127.0.0.1:{bridge.server_address[1]}'

    def test_mime_allowlist_blocks_xss_and_sets_security_headers(self):
        self.assertIn(_safe_stream_content_type('movie.mkv'), ('video/x-matroska', 'video/matroska'))
        self.assertEqual(_safe_stream_content_type('clip.mp4'), 'video/mp4')
        self.assertEqual(_safe_stream_content_type('track.mp3'), 'audio/mpeg')
        for dangerous in ('payload.html', 'vector.svg', 'feed.xml', 'script.js', 'notes.txt', 'unknown.bin'):
            self.assertEqual(_safe_stream_content_type(dangerous), 'application/octet-stream', msg=dangerous)

        html_file = self.root / 'poc.html'
        html_file.write_bytes(self.payload)
        rpc = _FakeRpcClient(self.infohash, html_file, self.payload, piece_length=self.piece_length)
        _bridge, base = self._start_bridge(rpc)

        # /stream/... serves octet-stream (not text/html) + nosniff + sandbox CSP.
        with urlopen(Request(f'{base}/stream/{self.infohash}/0', headers={'Range': 'bytes=0-63'}), timeout=3) as resp:
            self.assertEqual(resp.status, 206)
            self.assertEqual(resp.headers['Content-Type'], 'application/octet-stream')
            self.assertEqual(resp.headers['X-Content-Type-Options'], 'nosniff')
            self.assertEqual(resp.headers['Content-Security-Policy'], "default-src 'none'; sandbox")

        # JSON endpoints also carry nosniff + sandbox CSP unconditionally.
        for path in ('/health', '/torrents'):
            with urlopen(f'{base}{path}', timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers['X-Content-Type-Options'], 'nosniff')
                self.assertEqual(resp.headers['Content-Security-Policy'], "default-src 'none'; sandbox")

        # 416 error also carries security headers.
        req_416 = Request(f'{base}/stream/{self.infohash}/0', headers={'Range': f'bytes={len(self.payload) + 1}-'})
        with self.assertRaises(HTTPError) as ctx:
            urlopen(req_416, timeout=3)
        try:
            self.assertEqual(ctx.exception.code, 416)
            self.assertEqual(ctx.exception.headers['X-Content-Type-Options'], 'nosniff')
            self.assertEqual(ctx.exception.headers['Content-Security-Policy'], "default-src 'none'; sandbox")
        finally:
            ctx.exception.close()

    def test_dns_rebinding_host_protection_and_allowed_hosts_override(self):
        media = self.root / 'sample.mkv'
        media.write_bytes(self.payload)
        rpc = _FakeRpcClient(self.infohash, media, self.payload, piece_length=self.piece_length)
        bridge, _base = self._start_bridge(rpc)
        port = bridge.server_address[1]

        def raw_request(headers_str):
            with socket.create_connection(('127.0.0.1', port), timeout=3) as sock:
                sock.sendall(f'GET /health HTTP/1.1\r\n{headers_str}\r\n'.encode('ascii'))
                chunks = []
                while True:
                    d = sock.recv(4096)
                    if not d:
                        break
                    chunks.append(d)
                return b''.join(chunks)

        # Allowed loopback Host headers succeed.
        for ok_host in (f'127.0.0.1:{port}', f'localhost:{port}', f'[::1]:{port}', 'localhost'):
            resp = raw_request(f'Host: {ok_host}\r\n')
            self.assertIn(b'200 OK', resp, msg=ok_host)

        # Untrusted, missing, malformed, or duplicate Host headers are rejected with 403.
        for bad_hdrs in (
            f'Host: attacker.example:{port}\r\n',
            'Host: evil.localhost\r\n',
            'Host: 127.0.0.1.attacker.example\r\n',
            'Host: ::1\r\n',
            '',
            f'Host: localhost:{port}\r\nHost: attacker.example\r\n',
        ):
            resp = raw_request(bad_hdrs)
            self.assertIn(b'403 Forbidden', resp, msg=bad_hdrs)
            self.assertIn(b'X-Content-Type-Options: nosniff', resp)
            self.assertIn(b"Content-Security-Policy: default-src 'none'; sandbox", resp)

        # SPECTRE_LT_ALLOWED_HOSTS permits explicit extra hostnames while still blocking others.
        with patch.dict(os.environ, {'SPECTRE_LT_ALLOWED_HOSTS': 'media.lan, player.local'}):
            bridge2, _ = self._start_bridge(rpc)
            port2 = bridge2.server_address[1]
            with socket.create_connection(('127.0.0.1', port2), timeout=3) as sock:
                sock.sendall(f'GET /health HTTP/1.1\r\nHost: media.lan:{port2}\r\n\r\n'.encode('ascii'))
                resp_ok = sock.recv(4096)
            self.assertIn(b'200 OK', resp_ok)
            with socket.create_connection(('127.0.0.1', port2), timeout=3) as sock:
                sock.sendall(f'GET /health HTTP/1.1\r\nHost: evil.example:{port2}\r\n\r\n'.encode('ascii'))
                resp_bad = sock.recv(4096)
            self.assertIn(b'403 Forbidden', resp_bad)

    def test_http_bridge_timeout_concurrency_semaphore_and_no_select_import(self):
        # Verify stream.py does not import select (uses selectors.DefaultSelector instead).
        src = Path(lt_stream.__file__).read_text(encoding='utf-8')
        tree = ast.parse(src)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
        self.assertNotIn('select', imported)
        self.assertIn('selectors', imported)

        # Verify default handler timeout is 30s and max_concurrent=1 rejects excess traffic with 503.
        media = self.root / 'sample.mkv'
        media.write_bytes(self.payload)
        entered = threading.Event()
        release = threading.Event()

        class BlockingRpc(_FakeRpcClient):
            def call(self, cmd, timeout=5.0, **params):
                if cmd == 'health':
                    entered.set()
                    release.wait(2.0)
                return super().call(cmd, timeout=timeout, **params)

        rpc = BlockingRpc(self.infohash, media, self.payload, piece_length=self.piece_length)
        bridge, base = self._start_bridge(rpc, max_concurrent=1)
        self.assertEqual(bridge._server.RequestHandlerClass.timeout, 30.0)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(lambda: urlopen(f'{base}/health', timeout=3).status)
            self.assertTrue(entered.wait(2.0))
            with self.assertRaises(HTTPError) as ctx:
                urlopen(f'{base}/health', timeout=3)
            try:
                self.assertEqual(ctx.exception.code, 503)
                self.assertEqual(ctx.exception.headers['X-Content-Type-Options'], 'nosniff')
                self.assertEqual(ctx.exception.headers['Content-Security-Policy'], "default-src 'none'; sandbox")
            finally:
                ctx.exception.close()
            release.set()
            self.assertEqual(first.result(timeout=3.0), 200)

        # The place is free again once the first request is over: a moment after its answer has arrived.
        self.assertTrue(bridge._conn_sem.acquire(timeout=3))
        bridge._conn_sem.release()
        with urlopen(f'{base}/health', timeout=3) as resp:
            self.assertEqual(resp.status, 200)

    def test_lt_piece_file_start_catches_oserror_and_blocks_symlink_escape(self):
        save_dir = self.root / 'save'
        save_dir.mkdir()
        outside = self.root / 'outside'
        outside.mkdir()
        secret = outside / 'secret.mkv'
        secret.write_bytes(self.payload)

        # 1. Direct symlink as file_path -> start() returns False, sets error, detaches cleanly.
        sym_file = save_dir / 'link.mkv'
        sym_file.symlink_to(secret)
        rpc1 = _FakeRpcClient(self.infohash, sym_file, self.payload, piece_length=self.piece_length)
        orig_meta = rpc1._meta
        rpc1._meta = lambda: {**orig_meta(), 'save_path': str(save_dir)}
        pf1 = LtPieceFile(self.infohash, rpc_client=rpc1)
        self.assertFalse(pf1.start())
        self.assertTrue(pf1.error)
        self.assertTrue(any(cmd == 'detach' for cmd, _ in rpc1.calls))

        # 2. Intermediate directory symlink escaping save_path -> start() returns False, sets error.
        (save_dir / 'sub').symlink_to(outside)
        escaped = save_dir / 'sub' / 'secret.mkv'
        rpc2 = _FakeRpcClient(self.infohash, escaped, self.payload, piece_length=self.piece_length)
        orig_meta2 = rpc2._meta
        rpc2._meta = lambda: {**orig_meta2(), 'save_path': str(save_dir)}
        pf2 = LtPieceFile(self.infohash, rpc_client=rpc2)
        self.assertFalse(pf2.start())
        self.assertIn('escapes save_path', pf2.error)
        self.assertTrue(any(cmd == 'detach' for cmd, _ in rpc2.calls))

        # 3. Generic OSError on os.open -> caught cleanly in start().
        legit = save_dir / 'legit.mkv'
        legit.write_bytes(self.payload)
        rpc3 = _FakeRpcClient(self.infohash, legit, self.payload, piece_length=self.piece_length)
        orig_meta3 = rpc3._meta
        rpc3._meta = lambda: {**orig_meta3(), 'save_path': str(save_dir)}
        pf3 = LtPieceFile(self.infohash, rpc_client=rpc3)
        with patch.object(lt_stream.os, 'open', side_effect=PermissionError('denied')):
            self.assertFalse(pf3.start())
        self.assertIn('denied', pf3.error)

    def test_stream_cli_port_zero_prints_actual_bound_port_and_non_loopback_warning(self):
        raw, h = make_v1_single_torrent(name=b'Sample_1080p.mkv')
        tfile = self.root / 'sample.torrent'
        tfile.write_bytes(raw)
        fake_client = Mock()
        fake_client.call.return_value = {'ok': True, 'hash': h, 'file_index': 0, 'file_name': 'Sample_1080p.mkv'}

        with patch.object(lt_stream, 'RpcClient', return_value=fake_client), \
                patch.object(HttpRangeBridge, 'serve_forever', lambda self: self.close()), \
                patch.object(lt_stream.signal, 'signal'):
            with self.assertLogs('spectre_lt.stream', level='INFO') as cm:
                lt_stream.main(['--host', '127.0.0.1', '--port', '0', '--torrent', str(tfile)])
        ready_lines = [line for line in cm.output if 'Stream ready:' in line]
        self.assertEqual(len(ready_lines), 1)
        self.assertNotIn(':0/stream/', ready_lines[0])
        self.assertIn(f'/stream/{h}/0', ready_lines[0])

        # Non-loopback host emits a clear WARNING.
        with patch.object(lt_stream, 'RpcClient', return_value=fake_client), \
                patch.object(HttpRangeBridge, 'serve_forever', lambda self: self.close()), \
                patch.object(lt_stream.signal, 'signal'):
            with self.assertLogs('spectre_lt.stream', level='WARNING') as cm_warn:
                lt_stream.main(['--host', '0.0.0.0', '--port', '0'])
        self.assertTrue(any('non-loopback' in line.lower() for line in cm_warn.output))


class TorrentAndEngineSecurityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = Config(
            state_dir=self.root / 'state',
            data_dir=self.root / 'data',
            stream_tmp_dir=self.root / 'stream-tmp',
            sock_path=self.root / 'ctl.sock',
            network_mode='ethernet',
        )
        self.cfg.ensure_dirs()
        self.ledger = Ledger(self.cfg)

    def tearDown(self):
        self._tmp.cleanup()

    def _bare_engine(self, *, private_only=False):
        cfg = Config(
            state_dir=self.cfg.state_dir,
            data_dir=self.cfg.data_dir,
            stream_tmp_dir=self.cfg.stream_tmp_dir,
            sock_path=self.cfg.sock_path,
            network_mode='ethernet',
            private_only=private_only,
        )
        eng = LtEngine.__new__(LtEngine)
        eng.config = cfg
        eng.ledger = Ledger(cfg)
        eng.lock = threading.RLock()
        eng._limits_lock = threading.Lock()
        eng._wireless = False
        eng._turns, eng._in_turn, eng._held_back = threading.Lock(), [], []
        eng._claiming, eng._claiming_lock = [], threading.Lock()
        eng._adding, eng._added = [], threading.Condition()
        eng._background_dl_limit = 65536
        eng.torrents = {}
        eng.handle_map = {}
        eng.session = Mock()
        eng.shutdown_ev = threading.Event()
        eng._reconcile_download_limits = Mock()
        eng._request_resume_save = Mock()
        eng._apply_window = Mock()
        eng._boost_throttle_if_idle = Mock()
        return eng

    def test_bep47_symlinks_rejected_in_torrent_id(self):
        # 1. v1 multi-file with attr containing b'l'
        raw_attr = bencode({
            b'info': {
                b'name': b'Pack',
                b'piece length': 65536,
                b'pieces': b'\x00' * 20,
                b'files': [
                    {b'path': [b'video.mkv'], b'length': 1024},
                    {b'path': [b'escape'], b'attr': b'l', b'symlink path': [b'..', b'etc', b'passwd']},
                ],
            }
        })
        with self.assertRaisesRegex(ValueError, 'BEP 47 symlink'):
            torrent_id.inspect(raw_attr)

        # 2. v1 multi-file with symlink path key alone (even without attr)
        raw_symkey = bencode({
            b'info': {
                b'name': b'Pack',
                b'piece length': 65536,
                b'pieces': b'\x00' * 20,
                b'files': [
                    {b'path': [b'video.mkv'], b'length': 1024},
                    {b'path': [b'escape'], b'length': 0, b'symlink path': [b'target']},
                ],
            }
        })
        with self.assertRaisesRegex(ValueError, 'BEP 47 symlink'):
            torrent_id.identities(raw_symkey)

        # 3. v1 single-file with attr b'lx'
        raw_single = bencode({
            b'info': {
                b'name': b'link.mkv',
                b'length': 1024,
                b'piece length': 65536,
                b'pieces': b'\x00' * 20,
                b'attr': b'lx',
            }
        })
        with self.assertRaisesRegex(ValueError, 'BEP 47 symlink'):
            torrent_id.inspect(raw_single)

        # 4. BEP 52 file tree leaf with attr b'l'
        raw_tree = bencode({
            b'info': {
                b'name': b'Hybrid',
                b'meta version': 2,
                b'piece length': 65536,
                b'pieces': b'\x00' * 20,
                b'file tree': {
                    b'link': {b'': {b'attr': b'l', b'symlink path': [b'..', b'secret']}},
                },
            }
        })
        with self.assertRaisesRegex(ValueError, 'BEP 47 symlink'):
            torrent_id.inspect(raw_tree)

    def test_validate_target_path_and_all_files_in_torrent_info(self):
        for bad_path in (
            '',
            '/etc/passwd',
            '../escape.mkv',
            'sub/../../escape.mkv',
            r'sub\escape.mkv',
            r'..\escape.mkv',
            'good/./bad.mkv',
            'bad\x00.mkv',
        ):
            with self.assertRaises(ValueError, msg=bad_path):
                _validate_target_path(self.cfg.data_dir, bad_path)

        # Valid nested path passes.
        ok = _validate_target_path(self.cfg.data_dir, 'Pack/Episode01.mkv')
        self.assertEqual(ok, (self.cfg.data_dir / 'Pack' / 'Episode01.mkv').resolve())

        # _validate_torrent_info inspects ALL files (including unselected file 1) for symlinks and bad paths.
        fake_lt = SimpleNamespace(file_storage=SimpleNamespace(flag_symlink=8))
        ti_sym = _FlaggedTorrentInfo([('ok.mkv', 65536, 0), ('evil_link', 0, 8)])
        with self.assertRaisesRegex(ValueError, 'BEP 47 symlink'):
            _validate_torrent_info(ti_sym, self.cfg.data_dir, lt_module=fake_lt)

        ti_bslash = _FlaggedTorrentInfo([('ok.mkv', 65536, 0), (r'dir\escape.mkv', 1024, 0)])
        with self.assertRaises(ValueError):
            _validate_torrent_info(ti_bslash, self.cfg.data_dir, lt_module=fake_lt)

        ti_pure_v2 = _FlaggedTorrentInfo([('ok.mkv', 65536, 0)], has_v1=False)
        with self.assertRaisesRegex(ValueError, 'Pure BitTorrent v2'):
            _validate_torrent_info(ti_pure_v2, self.cfg.data_dir, lt_module=fake_lt)

    def test_resolve_file_index_rejects_missing_and_ambiguous_file_name(self):
        ti = _FakeTorrentInfo(
            [
                ('Pack/Season1/Episode01.mkv', 1024),
                ('Pack/Season1/Episode02.mkv', 1024),
                ('Pack/Season2/Episode01.mkv', 1024),
                ('Pack/UniqueSpecial.mkv', 1024),
            ],
            piece_length=1024,
        )
        # Exact path works even when basename is duplicated across seasons.
        self.assertEqual(_resolve_file_index(ti, 0, 'Pack/Season2/Episode01.mkv'), 2)
        # Unique suffix/basename works.
        self.assertEqual(_resolve_file_index(ti, 0, 'UniqueSpecial.mkv'), 3)
        self.assertEqual(_resolve_file_index(ti, 0, 'Season1/Episode02.mkv'), 1)
        # Mistyped/missing file_name MUST raise ValueError (never silently fall back to file 0!).
        with self.assertRaisesRegex(ValueError, 'File not found'):
            _resolve_file_index(ti, None, 'Epsiode01.mkv')
        # Ambiguous file_name MUST raise ValueError!
        with self.assertRaisesRegex(ValueError, 'Ambiguous file_name'):
            _resolve_file_index(ti, None, 'Episode01.mkv')
        with self.assertRaisesRegex(ValueError, 'Ambiguous file_name'):
            _resolve_file_index(ti, 1, 'Episode01.mkv')
        # A number settles what the name leaves open: two files of that name, or one that libtorrent has renamed.
        self.assertEqual(_resolve_file_index(ti, 2, 'Episode01.mkv'), 2)
        self.assertEqual(_resolve_file_index(ti, 3, 'Unique\u200eSpecial.mkv'), 3)
        self.assertEqual(_resolve_file_index(ti, 1), 1)
        self.assertEqual(_resolve_file_index(ti), 0)
        with self.assertRaisesRegex(ValueError, 'out of range'):
            _resolve_file_index(ti, 4, 'Epsiode01.mkv')

    def test_import_add_manual_claim_and_accept_metadata_security_parity(self):
        raw_pub, h_pub = make_v1_single_torrent(
            name=b'OpenMovie.mkv',
            private=False,
            announce=b'https://blocked.example.org/announce',
        )
        raw_priv, h_priv = make_v1_single_torrent(
            name=b'PrivateMovie.mkv',
            private=True,
            announce=b'https://good.example.org/announce',
        )
        pure_v2_raw = bencode({
            b'info': {
                b'name': b'V2Only',
                b'meta version': 2,
                b'piece length': 65536,
                b'file tree': {b'v2.mkv': {b'': {b'length': 65536, b'pieces root': b'\x11' * 32}}},
            }
        })
        flags = SimpleNamespace(paused=1, auto_managed=2, sequential_download=4,
                                disable_dht=8, disable_lsd=16, disable_pex=32)

        # 1. import_torrent rejects mapped_files, renamed_files, private_only, pure_v2, and kill_switch.
        eng = self._bare_engine(private_only=True)
        ti_priv = _FlaggedTorrentInfo([('PrivateMovie.mkv', 1024 * 1024, 0)], private=True)
        ti_pub = _FlaggedTorrentInfo([('OpenMovie.mkv', 1024 * 1024, 0)], private=False)
        fake_lt = SimpleNamespace(
            torrent_flags=flags,
            file_storage=SimpleNamespace(flag_symlink=8),
            storage_mode_t=SimpleNamespace(storage_mode_sparse=0),
            torrent_info=lambda raw: ti_priv if raw == raw_priv else ti_pub,
            bdecode=lambda data: {b'mapped_files': [b'../../etc/cron.d/pwn']} if b'mapped' in data else {},
            read_resume_data=lambda data: SimpleNamespace(
                flags=0,
                renamed_files={0: '../../evil.mkv'} if b'renamed' in data else {},
                trackers=[],
            ),
        )
        with patch.object(lt_engine, 'lt', fake_lt):
            with self.assertRaisesRegex(ValueError, 'Pure BitTorrent v2'):
                eng.import_torrent(pure_v2_raw, b'de', save_path=self.cfg.data_dir)
            with self.assertRaisesRegex(ValueError, 'Non-private'):
                eng.import_torrent(raw_pub, b'de', save_path=self.cfg.data_dir)
            with self.assertRaisesRegex(ValueError, 'mapped_files'):
                eng.import_torrent(raw_priv, b'mapped', save_path=self.cfg.data_dir)
            with self.assertRaisesRegex(ValueError, 'renamed_files'):
                eng.import_torrent(raw_priv, b'renamed', save_path=self.cfg.data_dir)

            # Kill switch blocks import_torrent and add_manual too.
            eng.ledger.set_kill_switch('banned', host='good.example.org')
            with self.assertRaisesRegex(RuntimeError, 'kill switch'):
                eng.import_torrent(raw_priv, b'clean', save_path=self.cfg.data_dir)
            with self.assertRaisesRegex(RuntimeError, 'kill switch'):
                eng.add_manual(raw_torrent=raw_priv, save_path=self.cfg.data_dir)
            with self.assertRaisesRegex(RuntimeError, 'kill switch'):
                eng.add_manual(
                    magnet='magnet:?xt=urn:btih:' + ('c' * 40) + '&tr=https%3A%2F%2Fgood.example.org%2Fannounce',
                    save_path=self.cfg.data_dir,
                )
            eng.ledger.clear_kill_switch()

            # add_manual enforces private_only and pure_v2.
            with self.assertRaisesRegex(ValueError, 'Non-private'):
                eng.add_manual(raw_torrent=raw_pub, save_path=self.cfg.data_dir)
            with self.assertRaisesRegex(ValueError, 'Pure BitTorrent v2'):
                eng.add_manual(raw_torrent=pure_v2_raw, save_path=self.cfg.data_dir)

            # _claim_torrent(..., already_claimed=True) validates save_path from ledger.
            eng.ledger.claim(h_priv, [h_priv], raw_priv, intent='play')
            with eng.ledger.db() as c:
                c.execute('UPDATE lt_owner SET save_path=? WHERE hash=?', ('/tmp/outside_escape', h_priv))
            with self.assertRaisesRegex(ValueError, 'escapes configured'):
                eng._claim_torrent(raw_priv, already_claimed=True)

        # 2. _accept_metadata enforces private_only, symlinks, pure_v2, and kill_switch, removing bad handle.
        for label, bad_ti in (
            ('non-private', _FlaggedTorrentInfo([('a.mkv', 65536, 0)], private=False)),
            ('pure-v2', _FlaggedTorrentInfo([('a.mkv', 65536, 0)], private=True, has_v1=False)),
            ('symlink', _FlaggedTorrentInfo([('a.mkv', 65536, 0), ('sym', 0, 8)], private=True)),
            ('traversal', _FlaggedTorrentInfo([('a.mkv', 65536, 0), ('../escape.mkv', 1024, 0)], private=True)),
        ):
            eng2 = self._bare_engine(private_only=True)
            h_mag = 'd' * 40
            save_p = eng2.ledger.safe_download_path(h_mag)
            save_p.mkdir(parents=True, exist_ok=True)
            eng2.ledger.claim(h_mag, [h_mag], b'', intent='play', save_path=save_p)
            eng2.ledger.transition(h_mag, ('CLAIMED',), 'LT_ACTIVE')
            handle = _FakeHandle()
            handle.torrent_file = lambda ti=bad_ti: ti
            mt = lt_engine.ManagedTorrent(h_mag, [h_mag], handle, None, save_p)
            eng2.torrents[h_mag] = mt
            eng2.handle_map[h_mag] = mt
            fake_lt2 = SimpleNamespace(
                file_storage=SimpleNamespace(flag_symlink=8),
                session=SimpleNamespace(delete_files=1),
                torrent_flags=flags,
            )
            with patch.object(lt_engine, 'lt', fake_lt2):
                eng2._accept_metadata(mt)
            self.assertIsNone(mt.ti, msg=label)
            self.assertTrue(mt.removed, msg=label)
            self.assertTrue(mt.error, msg=label)
            self.assertIsNone(eng2.ledger.get_owner(h_mag), msg=label)
            eng2.session.remove_torrent.assert_called_once()

    def test_verify_piece_disk_blocks_symlink_escape_before_open(self):
        eng = self._bare_engine()
        save_dir = self.cfg.data_dir / ('e' * 40)
        save_dir.mkdir(parents=True)
        outside = self.root / 'outside_secret'
        outside.mkdir()
        data = b'Z' * 4096
        (outside / 'movie.mkv').write_bytes(data)

        # Create a legitimate target first, then swap parent subdir to a symlink escaping save_dir.
        (save_dir / 'sub').mkdir()
        ti = _FakeTorrentInfo([('sub/movie.mkv', 4096)], piece_length=4096)
        ti.hash_for_piece = lambda i: hashlib.sha1(data).digest()
        mt = lt_engine.ManagedTorrent('e' * 40, ['e' * 40], _FakeHandle(), ti, save_dir)
        (save_dir / 'sub').rmdir()
        (save_dir / 'sub').symlink_to(outside)

        self.assertFalse(eng._verify_piece_disk(mt, mt.primary, 0))


class LedgerDaemonAndDXTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = Config(
            state_dir=self.root / 'state',
            data_dir=self.root / 'data',
            stream_tmp_dir=self.root / 'stream-tmp',
            sock_path=self.root / 'ctl.sock',
            network_mode='ethernet',
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_state_dir_0700_and_ledger_sqlite_0600_permissions(self):
        # Pre-create with overly permissive modes to confirm ensure_dirs() and db() tighten them.
        self.cfg.state_dir.mkdir(parents=True)
        os.chmod(self.cfg.state_dir, 0o755)
        self.cfg.ensure_dirs()
        self.assertEqual(stat.S_IMODE(os.stat(self.cfg.state_dir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.cfg.resume_dir).st_mode), 0o700)

        ledger = Ledger(self.cfg)
        with ledger.db() as c:
            c.execute('SELECT 1')
        self.assertEqual(stat.S_IMODE(os.stat(self.cfg.db_path).st_mode), 0o600)

        # Even if relaxed externally, reopening tightens back to 0600.
        os.chmod(self.cfg.db_path, 0o644)
        with ledger.db() as c:
            c.execute('SELECT 1')
        self.assertEqual(stat.S_IMODE(os.stat(self.cfg.db_path).st_mode), 0o600)

    def test_rpc_client_total_deadline_and_frame_size_before_newline(self):
        self.cfg.ensure_dirs()

        # 1. Slow-drip server exceeds total monotonic deadline.
        sock1 = self.root / 'drip.sock'
        srv1 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv1.bind(str(sock1))
        srv1.listen(2)
        stop = threading.Event()

        def serve_drip():
            conn, _ = srv1.accept()
            with conn:
                try:
                    conn.recv(4096)
                    for _ in range(30):
                        if stop.is_set():
                            break
                        conn.sendall(b' ')
                        time.sleep(0.04)
                except OSError:
                    pass

        t1 = threading.Thread(target=serve_drip, daemon=True)
        t1.start()
        try:
            t0 = time.monotonic()
            with self.assertRaises(TimeoutError):
                RpcClient(sock1).call('health', timeout=0.2)
            self.assertLess(time.monotonic() - t0, 1.0)
        finally:
            stop.set()
            t1.join(timeout=2.0)
            srv1.close()

        # 2. Frame exceeding MAX_RPC_RESPONSE_BYTES with trailing newline in same chunk is rejected.
        sock2 = self.root / 'big.sock'
        srv2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv2.bind(str(sock2))
        srv2.listen(2)

        def serve_big():
            conn, _ = srv2.accept()
            with conn:
                try:
                    conn.recv(4096)
                    conn.sendall(b'{"ok":true,"pad":"' + (b'x' * 512) + b'"}\n')
                except OSError:
                    pass

        t2 = threading.Thread(target=serve_big, daemon=True)
        t2.start()
        try:
            with patch.object(lt_ledger, 'MAX_RPC_RESPONSE_BYTES', 128):
                with self.assertRaisesRegex(OSError, 'exceeded'):
                    RpcClient(sock2).call('health', timeout=2.0)
        finally:
            t2.join(timeout=2.0)
            srv2.close()

    def test_daemon_state_dir_override_derives_sock_and_stream_tmp(self):
        parser = build_daemon_parser()

        # Overriding --state-dir derives sock_path and stream_tmp_dir when env/CLI omit them.
        args = parser.parse_args(['--state-dir', str(self.root / 'custom-state')])
        cfg = _config_from_args(args, env={})
        self.assertEqual(cfg.state_dir, self.root / 'custom-state')
        self.assertEqual(cfg.sock_path, self.root / 'custom-state' / 'ctl.sock')
        self.assertEqual(cfg.stream_tmp_dir, self.root / 'custom-state' / 'stream-tmp')

        # Explicit env var overrides derived default.
        cfg_env = _config_from_args(args, env={'SPECTRE_LT_SOCK': str(self.root / 'env.sock')})
        self.assertEqual(cfg_env.sock_path, self.root / 'env.sock')
        self.assertEqual(cfg_env.stream_tmp_dir, self.root / 'custom-state' / 'stream-tmp')

        # Explicit CLI flag overrides both env and --state-dir.
        args_cli = parser.parse_args([
            '--state-dir', str(self.root / 'custom-state'),
            '--sock', str(self.root / 'cli.sock'),
            '--stream-tmp-dir', str(self.root / 'cli-tmp'),
        ])
        cfg_cli = _config_from_args(args_cli, env={'SPECTRE_LT_SOCK': str(self.root / 'env.sock')})
        self.assertEqual(cfg_cli.sock_path, self.root / 'cli.sock')
        self.assertEqual(cfg_cli.stream_tmp_dir, self.root / 'cli-tmp')

        # What has no flag of its own keeps the value of the environment.
        cfg_env = _config_from_args(args, env={'SPECTRE_LT_NATIVE_SCHEDULER': 'false', 'SPECTRE_LT_IDLE_DL_LIMIT': '7'})
        self.assertFalse(cfg_env.native_scheduler)
        self.assertEqual(cfg_env.idle_dl_limit, 7)

    def test_daemon_require_lt_before_lock_and_clean_system_exit(self):
        # Missing libtorrent fails BEFORE creating state_dir or acquiring daemon.lock.
        with patch.object(lt_engine, 'lt', None):
            with self.assertRaises(SystemExit) as ctx:
                lt_daemon.main(['--state-dir', str(self.cfg.state_dir)])
            self.assertIn('libtorrent', str(ctx.exception).lower())
            self.assertFalse(self.cfg.lock_path.exists())

        # Held lock produces concise SystemExit on BlockingIOError.
        self.cfg.ensure_dirs()
        with open(self.cfg.lock_path, 'a') as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                with patch.object(lt_engine, '_require_lt', return_value=object()):
                    with self.assertRaises(SystemExit) as ctx2:
                        lt_daemon.main(['--state-dir', str(self.cfg.state_dir)])
                self.assertIn('already running', str(ctx2.exception).lower())
            finally:
                fcntl.flock(held, fcntl.LOCK_UN)

    def test_limits_of_the_environment_and_other_c_libraries_are_left_alone(self):
        for libc, environment, calls in (
            ('glibc', {}, [call(-1, 1 << 20), call(-3, 1 << 20)]),
            ('glibc', {'MALLOC_MMAP_THRESHOLD_': '1'}, [call(-1, 1 << 20)]),
            ('', {}, []),
        ):
            with self.subTest(libc=libc, environment=environment), patch.dict(os.environ, environment, clear=True), \
                    patch('spectre_lt.daemon.platform.libc_ver', return_value=(libc, '')), \
                    patch('spectre_lt.daemon.ctypes.CDLL') as library:
                lt_daemon._give_memory_back()
                self.assertEqual(library.return_value.mallopt.mock_calls, calls)

    @unittest.skipUnless(platform.libc_ver()[0] == 'glibc', 'about the memory of glibc')
    def test_the_daemon_gives_back_what_a_burst_has_used(self):
        code = textwrap.dedent('''
            import ctypes, threading
            from unittest.mock import patch
            from spectre_lt import daemon

            libc = ctypes.CDLL(None)
            libc.malloc.restype, libc.free.argtypes = ctypes.c_void_p, [ctypes.c_void_p]

            def held():
                with open('/proc/self/status') as f:
                    return next(int(line.split()[1]) for line in f if line.startswith('RssAnon'))

            def use(count, size):
                blocks = [libc.malloc(size) for _ in range(count)]
                for b in blocks:
                    ctypes.memset(b, 1, size)
                for b in blocks:
                    libc.free(b)

            def burst():
                use(1, 16 << 20)  # as for a viewer
                use(1500, 16384)  # as in libtorrent

            class Daemon:
                def __init__(self, config): pass
                def start(self): pass
                def stop(self): pass
                def serve_forever(self):
                    before = held()
                    thread = threading.Thread(target=burst)
                    thread.start()
                    thread.join()
                    print(held() - before)

            with patch.object(daemon, 'LtDaemon', Daemon):
                daemon.main([])
        ''')
        left = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, check=True, timeout=30).stdout
        self.assertLess(int(left), 4096)  # KiB of 24 MiB

    def test_daemon_rpc_input_caps_and_socket_framing(self):
        d = LtDaemon(config=self.cfg)
        d.engine = Mock()
        d.engine.claim.return_value = {'hash': 'a' * 40}
        d.engine.need_tail.return_value = {'ok': True}
        d.engine.seek_hint.return_value = {'ok': True}
        d.engine.set_playback_hints.return_value = {'ok': True}
        d.engine.remove_torrent.return_value = {'ok': True}

        # metadata_timeout clamped to [1.0, 120.0], non-finite/bool rejected.
        d.dispatch({'cmd': 'claim', 'magnet': 'magnet:?xt=urn:btih:' + 'a' * 40, 'metadata_timeout': 9999})
        self.assertEqual(d.engine.claim.call_args.kwargs['metadata_timeout'], 120.0)
        d.dispatch({'cmd': 'claim', 'magnet': 'magnet:?xt=urn:btih:' + 'a' * 40, 'metadata_timeout': 0.1})
        self.assertEqual(d.engine.claim.call_args.kwargs['metadata_timeout'], 1.0)
        for bad_to in (float('nan'), float('inf'), float('-inf'), True):
            with self.assertRaises(ValueError):
                d.dispatch({'cmd': 'claim', 'metadata_timeout': bad_to})
        d.engine.claim.return_value = None  # Somebody else has just removed it.
        self.assertEqual(d.dispatch({'cmd': 'claim', 'torrent_b64': ''}), {'ok': False, 'error': 'absent'})

        # extra_pieces capped at 256.
        d.dispatch({'cmd': 'need_tail', 'hash': 'a' * 40, 'extra_pieces': list(range(256))})
        with self.assertRaisesRegex(ValueError, 'extra_pieces'):
            d.dispatch({'cmd': 'need_tail', 'hash': 'a' * 40, 'extra_pieces': list(range(257))})
        with self.assertRaisesRegex(ValueError, 'extra_pieces'):
            d.dispatch({'cmd': 'need_tail', 'hash': 'a' * 40, 'extra_pieces': '0123'})

        # seek_cues capped at 100_000 in both seek_hint and set_playback_hints.
        with patch.object(lt_daemon, 'MAX_SEEK_CUES', 10):
            d.dispatch({'cmd': 'seek_hint', 'hash': 'a' * 40, 'seek_cues': [[0.0, 0]] * 10})
            with self.assertRaisesRegex(ValueError, 'seek_cues'):
                d.dispatch({'cmd': 'seek_hint', 'hash': 'a' * 40, 'seek_cues': [[0.0, 0]] * 11})
            with self.assertRaisesRegex(ValueError, 'seek_cues'):
                d.dispatch({'cmd': 'set_playback_hints', 'hash': 'a' * 40, 'seek_cues': [[0.0, 0]] * 11})

        # fastresume_b64 capped at 4 MiB.
        with patch.object(lt_daemon, 'MAX_FASTRESUME_BYTES', 64):
            big_b64 = base64.b64encode(b'x' * 65).decode('ascii')
            small_b64 = base64.b64encode(b'x' * 10).decode('ascii')
            with self.assertRaisesRegex(ValueError, 'fastresume_b64'):
                d.dispatch({'cmd': 'import_torrent', 'torrent_b64': small_b64, 'fastresume_b64': big_b64, 'save_path': '/data'})

        # List-of-hashes RPCs require list (rejecting bare strings).
        for cmd in ('remove_torrent', 'pause_torrent', 'resume_torrent', 'reannounce', 'set_torrent_limit'):
            with self.assertRaisesRegex(ValueError, 'must be a list'):
                d.dispatch({'cmd': cmd, 'hashes': 'a' * 40})
        with self.assertRaisesRegex(ValueError, 'must be a list'):
            d.dispatch({'cmd': 'list_torrents', 'hashes': 'a' * 40})
        with self.assertRaisesRegex(ValueError, 'must be a list'):
            d.dispatch({'cmd': 'file_prio', 'hash': 'a' * 40, 'ids': '0'})

        # _handle_conn checks MAX_RPC_REQUEST_BYTES BEFORE newline and enforces monotonic deadline.
        c1, s1 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            with patch.object(lt_daemon, 'MAX_RPC_REQUEST_BYTES', 64):
                c1.sendall(b'{"cmd":"health","pad":"' + (b'x' * 128) + b'"}\n')
                d._handle_conn(s1)
                reply = json.loads(c1.recv(4096).decode())
            self.assertFalse(reply['ok'])
            self.assertIn('limit', reply['error'])
        finally:
            c1.close()

        c2, s2 = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        stop_drip = threading.Event()

        def drip_client():
            try:
                for _ in range(30):
                    if stop_drip.is_set():
                        break
                    c2.sendall(b' ')
                    time.sleep(0.04)
            except OSError:
                pass

        tdrip = threading.Thread(target=drip_client, daemon=True)
        tdrip.start()
        try:
            t0 = time.monotonic()
            with patch.object(lt_daemon, 'RPC_READ_TIMEOUT', 0.2):
                d._handle_conn(s2)
            self.assertLess(time.monotonic() - t0, 1.0)
            reply = json.loads(c2.recv(4096).decode())
            self.assertFalse(reply['ok'])
            self.assertIn('timed out', reply['error'])
        finally:
            stop_drip.set()
            tdrip.join(timeout=2.0)
            c2.close()

    def test_client_modules_are_stdlib_only(self):
        pkg_dir = Path(lt_stream.__file__).parent
        for mod_name in ('config.py', 'ledger.py', 'stream.py', 'torrent_id.py'):
            src = (pkg_dir / mod_name).read_text(encoding='utf-8')
            tree = ast.parse(src)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotEqual(alias.name.split('.')[0], 'libtorrent', msg=mod_name)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertNotEqual(node.module.split('.')[0], 'libtorrent', msg=mod_name)

    def test_benchmark_synthetic_mkv_fixture_and_missing_libtorrent_exit(self):
        out_mkv = self.root / 'synthetic.mkv'
        size = 512 * 1024
        info = bench_seek.build_synthetic_mkv(out_mkv, size_bytes=size, cues_bytes=8192)
        self.assertEqual(out_mkv.stat().st_size, size)
        self.assertEqual(info['size'], size)

        raw = out_mkv.read_bytes()
        parsed_cues_off = _matroska.cues_offset(raw[: _matroska.OPENING_LIMIT], size)
        self.assertEqual(parsed_cues_off, info['cues_offset'])
        parsed_cues_size = _matroska.cues_size(raw[parsed_cues_off: parsed_cues_off + 12], size - parsed_cues_off)
        self.assertEqual(parsed_cues_size, info['cues_size'])
        self.assertEqual(parsed_cues_off + parsed_cues_size, size)

        # Fail-closed median treats None timeouts as infinity.
        self.assertEqual(bench_seek.fail_closed_median([1.0, 2.0, None]), 2.0)
        self.assertIsNone(bench_seek.fail_closed_median([1.0, None, None]))

        # Missing libtorrent exits cleanly with code 2.
        with patch.object(bench_seek, 'lt', None):
            with self.assertRaises(SystemExit) as ctx:
                bench_seek.main(['--no-ffmpeg'])
            self.assertEqual(ctx.exception.code, 2)

    def test_benchmark_ffmpeg_helpers_reject_empty_or_short_decode(self):
        # Exit 0 with zero decoded frame bytes must fail closed.
        empty_proc = SimpleNamespace(returncode=0, stdout=b'', stderr=b'')
        with patch.object(bench_seek.subprocess, 'run', return_value=empty_proc):
            _dt, ok, err = bench_seek.ffmpeg_decode_frame('ffmpeg', 'http://127.0.0.1:9999/x.mkv')
        self.assertFalse(ok)
        self.assertIn('no_decoded_frame', err)

        # Exit 0 with 256-byte gray frame passes.
        good_proc = SimpleNamespace(returncode=0, stdout=b'\x80' * 256, stderr=b'')
        with patch.object(bench_seek.subprocess, 'run', return_value=good_proc):
            _dt, ok, err = bench_seek.ffmpeg_decode_frame('ffmpeg', 'http://127.0.0.1:9999/x.mkv')
        self.assertTrue(ok)
        self.assertEqual(err, '')

        with patch.object(bench_seek.subprocess, 'run', return_value=good_proc):
            references = bench_seek.reference_frames('ffmpeg', 'local.mkv', [1.5])
            for seek in (None, 1.5):
                _, ok, _ = bench_seek.ffmpeg_decode_frame('ffmpeg', 'http://127.0.0.1/x', seek, references=references)
                self.assertTrue(ok)
            references['1.500'] = 'incorrect'
            _, ok, err = bench_seek.ffmpeg_decode_frame('ffmpeg', 'http://127.0.0.1/x', 1.5, references=references)
            self.assertFalse(ok)
            self.assertIn('wrong decoded frame', err)

        # Continuous decode exiting 0 with only 0.25s decoded (expected 10s) must fail closed.
        short_proc = SimpleNamespace(returncode=0, stdout='frame=6\nout_time_us=250000\nprogress=end\n', stderr='')
        with patch.object(bench_seek.subprocess, 'run', return_value=short_proc):
            _dt, ok, err = bench_seek.ffmpeg_continuous_decode('ffmpeg', 'http://127.0.0.1:9999/x.mkv', 100.0, dur_s=10.0)
        self.assertFalse(ok)
        self.assertIn('short_decode', err)

        # Full 10s continuous decode passes.
        full_proc = SimpleNamespace(returncode=0, stdout='frame=240\nout_time_us=10000000\nprogress=end\n', stderr='')
        with patch.object(bench_seek.subprocess, 'run', return_value=full_proc):
            _dt, ok, err = bench_seek.ffmpeg_continuous_decode('ffmpeg', 'http://127.0.0.1:9999/x.mkv', 100.0, dur_s=10.0)
        self.assertTrue(ok)
        self.assertEqual(err, '')

    def test_single_file_magnet_mistyped_file_name_cleans_up_and_health_reports_bound_port(self):
        cfg = Config(
            state_dir=self.root / 'st_mag',
            data_dir=self.root / 'data_mag',
            stream_tmp_dir=self.root / 'tmp_mag',
            sock_path=self.root / 'ctl_mag.sock',
            port=0,
        )
        valid_raw = bencode({
            b'info': {
                b'name': b'BigBuckBunny.mkv',
                b'piece length': 65536,
                b'pieces': b'\x00' * 20,
                b'length': 1024 * 1024,
            }
        })
        fake_lt = SimpleNamespace(
            __version__='2.0.12',
            file_storage=SimpleNamespace(flag_symlink=2),
            torrent_flags=SimpleNamespace(disable_dht=1, disable_lsd=2, disable_pex=4),
            create_torrent=lambda ti: SimpleNamespace(generate=lambda: {}),
            bencode=lambda d: valid_raw,
            session=SimpleNamespace(delete_files=1),
        )
        eng = lt_engine.LtEngine.__new__(lt_engine.LtEngine)
        eng.config = cfg
        eng.ledger = Ledger(cfg)
        eng.lock = threading.RLock()
        eng.port = 0
        eng._wireless = False
        eng.boot_id = 'test-boot'
        eng._dht = False
        eng._turns, eng._in_turn, eng._held_back = threading.Lock(), [], []
        eng._checked_early = set()
        eng.torrents = {}
        eng.handle_map = {}
        removed_handles = []
        eng.session = SimpleNamespace(
            listen_port=lambda: 41234,
            remove_torrent=lambda h, *a: removed_handles.append(h),
        )
        eng._request_resume_save = Mock()
        with patch.object(lt_engine, 'lt', fake_lt):
            # health() must report actual bound session port when configured port == 0.
            h = eng.health()
            self.assertEqual(h['port'], 41234)
            self.assertFalse(h['dht_enabled'])  # What runs, not what the configuration allows.

            # Mistyped requested_file_name on a single-file magnet must reject and clean up.
            class _FakeFS:
                def num_files(self): return 1
                def file_path(self, i): return 'BigBuckBunny.mkv'
                def file_size(self, i): return 1024 * 1024
                def file_offset(self, i): return 0
                def file_flags(self, i): return 0
                def file_name(self, i): return 'BigBuckBunny.mkv'

            class _FakeTI:
                def files(self): return _FakeFS()
                def has_v1(self): return True
                def priv(self): return False
                def trackers(self): return []
                def web_seeds(self): return []

            fake_handle = SimpleNamespace(torrent_file=lambda: _FakeTI(), unset_flags=lambda f: None,
                                          trackers=lambda: [], url_seeds=lambda: [])
            fake_mt = SimpleNamespace(
            adopted=False,
                hash='a' * 40,
                ti=None,
                stopping=False,
                removed=False,
                save_path=cfg.data_dir,
                handle=fake_handle,
                intent='play',
                primary_file_index=0,
                requested_file_name='DefinitelyWrongName.mkv',
                requested_file_index=None,
                cap_bytes=None,
                error=None,
                guard_timer=None,
                targets={},
                cond=threading.Condition(),
                removal=threading.Lock(),
                stopped_reply=threading.Event(),
            )
            eng.torrents[fake_mt.hash] = fake_mt
            eng._accept_metadata(fake_mt)
        self.assertTrue(fake_mt.removed)
        self.assertTrue(fake_mt.stopping)
        self.assertIn('File not found in torrent', fake_mt.error or '')
        self.assertNotIn(fake_mt.hash, eng.torrents)
        self.assertEqual(len(removed_handles), 1)


if __name__ == '__main__':
    unittest.main()
