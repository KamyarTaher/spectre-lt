"""Unit tests for spectre_lt.stream (LtPieceFile and 127.0.0.1 HttpRangeBridge)."""
import base64
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from spectre_lt import stream
from spectre_lt.stream import HttpRangeBridge, LtPieceFile, _ReaderPool, parse_byte_range


class _FakeRpcClient:
    """In-memory RPC responder backing LtPieceFile and HttpRangeBridge tests."""

    def __init__(self, infohash, file_path, data, *, piece_length, file_offset=0, shared_pieces=(), verified=None):
        self.infohash = infohash
        self.file_path = Path(file_path)
        self.data = bytes(data)
        self.piece_length = piece_length
        self.file_offset = file_offset
        self.shared_pieces = set(shared_pieces)
        self.first_piece = file_offset // piece_length
        self.last_piece = (file_offset + len(data) - 1) // piece_length
        self.verified = set(verified) if verified is not None else set(range(self.first_piece, self.last_piece + 1))
        self.calls = []
        self.epoch_by_reader = {}

    def _span(self, idx):
        lo = max(0, idx * self.piece_length - self.file_offset)
        hi = min(len(self.data), (idx + 1) * self.piece_length - self.file_offset)
        return lo, hi

    def _prefix(self):
        p = self.first_piece
        pref = 0
        while pref < len(self.data) and p in self.verified:
            pref = self._span(p)[1]
            p += 1
        return pref

    def _meta(self):
        complete = len(self.verified) >= (self.last_piece - self.first_piece + 1)
        return {
            'ok': True,
            'hash': self.infohash,
            'file_index': 0,
            'file_name': self.file_path.name,
            'file_path': str(self.file_path),
            'file_size': len(self.data),
            'file_offset': self.file_offset,
            'piece_length': self.piece_length,
            'first_piece': self.first_piece,
            'last_piece': self.last_piece,
            'shared_pieces': sorted(self.shared_pieces),
            'verified': sorted(self.verified),
            'prefix': self._prefix(),
            'complete': complete,
            'dl': {'speed': 0, 'seeders': 1, 'progress': 1.0 if complete else 0.5, 'state': 'downloading', 'eta': 0},
            'observed_rate': 0.0,
            'error': '',
        }

    def call(self, cmd, timeout=5.0, **params):
        self.calls.append((cmd, dict(params)))
        if cmd == 'health':
            return {'ok': True, 'count': 1, 'libtorrent': 'mock-2.0'}
        if cmd == 'list_torrents':
            return {'ok': True, 'torrents': [{'hash': self.infohash, 'name': self.file_path.name}]}
        if cmd in ('attach', 'status'):
            if params.get('hash') != self.infohash:
                return {'ok': False, 'error': 'absent'}
            return self._meta()
        if cmd == 'detach':
            return {'ok': True}
        if cmd == 'seek_hint':
            rid = params['reader_id']
            ep = params.get('cursor_epoch')
            if ep is not None:
                if ep < self.epoch_by_reader.get(rid, 0):
                    return {'ok': True, 'stale': True, 'piece': 0}
                self.epoch_by_reader[rid] = ep
            off = int(params['byte_offset'])
            piece = (self.file_offset + off) // self.piece_length
            # Simulate torrent engine fetching sought piece on demand.
            self.verified.add(piece)
            return {'ok': True, 'piece': piece}
        if cmd in ('need_tail', 'release_tail'):
            if cmd == 'need_tail':
                self.verified.add(self.last_piece)
            return {'ok': True}
        if cmd == 'wait_piece':
            idx = int(params['piece_index'])
            rid = params['reader_id']
            ep = params.get('cursor_epoch')
            if ep is not None and ep < self.epoch_by_reader.get(rid, 0):
                return {'ok': True, 'stale': True, 'ready': False}
            self.verified.add(idx)
            shared_b64 = None
            if idx in self.shared_pieces:
                lo, hi = self._span(idx)
                shared_b64 = base64.b64encode(self.data[lo:hi]).decode('ascii')
            return {
                'ok': True,
                'ready': True,
                'piece': idx,
                'prefix': self._prefix(),
                'complete': len(self.verified) >= (self.last_piece - self.first_piece + 1),
                'dl': {'speed': 1024, 'seeders': 1, 'progress': 0.5, 'state': 'downloading', 'eta': 0},
                'observed_rate': 1024.0,
                'error': '',
                'removed': False,
                'shared_b64': shared_b64,
                'disk_verified': idx not in self.shared_pieces,
            }
        return {'ok': False, 'error': 'unknown_command'}


class StreamTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.infohash = 'e' * 40
        # 8 pieces of 64 KiB = 512 KiB synthetic Blender media stream.
        self.piece_length = 64 * 1024
        self.payload = bytes(((i * 31 + 7) % 251) for i in range(8 * self.piece_length))
        self.file_path = self.root / 'BigBuckBunny_test.mkv'
        self.file_path.write_bytes(self.payload)

    def tearDown(self):
        self._tmp.cleanup()

    def test_block_failure_affects_only_that_file_and_expires(self):
        rpc = Mock()
        rpc.call.return_value = dict(ok=True, ready=True, unverified=True, data_offset=0, ram_bytes=b'x')
        meta = dict(file_size=32, piece_length=8, last_piece=3, disk_ranges=[])
        pf = LtPieceFile(self.infohash, meta=meta, rpc_client=rpc)
        self.addCleanup(pf.close)
        self.addCleanup(stream._verified_only.clear)
        self.assertFalse(pf.distrust())
        with self.assertRaises(InterruptedError):
            pf.read(0, 1)
        self.assertFalse(pf.early)
        self.assertEqual(pf.read(0, 1, verified=False), b'x')
        self.assertTrue(pf.early)
        self.assertFalse(pf.ready or pf.disk_verified)
        with patch.object(stream.time, 'monotonic', return_value=100) as clock:
            self.assertTrue(pf.distrust())
            self.assertFalse(pf.distrust())
            again = LtPieceFile(self.infohash, meta=meta, rpc_client=rpc, verified=False)
            self.addCleanup(again.close)
            clock.return_value += 590
            self.assertFalse(again.blocks_allowed())
            self.assertTrue(LtPieceFile(self.infohash, file_index=1).blocks_allowed())
            with self.assertRaises(InterruptedError):
                again.read(0, 1, verified=False)
            self.assertTrue(rpc.call.call_args.kwargs.get('verified', True))
            clock.return_value += 20
            self.assertTrue(again.blocks_allowed())
            self.assertEqual(again.read(0, 1), b'x')
            with self.assertRaises(InterruptedError):
                again.read(0, 1, verified=True)

    def test_contiguous_handoff_counts_consumed_picture_bytes_only(self):
        rpc = Mock()
        def reply(cmd, **kw):
            return dict(ok=True, ready=True, unverified=True, data_offset=kw['read_offset'],
                        ram_bytes=b'b' * min(3, kw['read_size']))
        rpc.call.side_effect = reply
        pf = LtPieceFile(self.infohash, rpc_client=rpc,
                         meta=dict(file_size=64, piece_length=8, last_piece=7, disk_ranges=[]))
        self.addCleanup(pf.close)
        chunks = pf.chunks(10, 16, verified=False)
        next(chunks)
        self.assertEqual(pf.handed_bytes(10), 0)
        mark = pf.jumps()
        next(chunks)
        self.assertEqual(pf.handed_bytes(11), 2)
        self.assertEqual(pf.handed_bytes(9), 0)
        self.assertEqual(pf.jumps(), mark)
        chunks.close()
        pf.read(29, 1, verified=False, track_cursor=False)
        self.assertEqual(pf.handed, (10, 13))
        pf.read(32, 5, verified=False)
        self.assertEqual(pf.handed, (32, 37))
        self.assertGreater(pf.jumps(), mark)
        pf.begin_selection()
        self.assertFalse(pf.early or pf.handed_bytes(32))

    def test_reader_registers_again_after_restart_and_drops_old_disk_permissions(self):
        rpc = Mock()
        rpc.call.side_effect = [ConnectionResetError(), dict(ok=True, disk_ranges=[]),
                                dict(ok=True, ready=True, ram_bytes=b'new', data_offset=8)]
        pf = LtPieceFile(self.infohash, meta=dict(file_size=64, piece_length=8, last_piece=7,
                         disk_ranges=[[0, 0]]), rpc_client=rpc, reader_id='r')
        pf._attached = True
        self.addCleanup(pf.close)
        with patch.object(pf.done, 'wait'):
            self.assertEqual(pf.read(8, 3), b'new')
        self.assertEqual([c.args[0] for c in rpc.call.call_args_list], ['wait_piece', 'attach', 'wait_piece'])
        self.assertEqual(rpc.call.call_args_list[1].kwargs['reader_id'], 'r')
        self.assertNotIn('first_cuts_seconds', rpc.call.call_args_list[1].kwargs)
        self.assertFalse(pf.disk_verified)

    def test_verified_disk_pieces_stay_readable_while_daemon_is_away_and_reopen_on_reattach(self):
        moved = self.root / 'moved.mkv'
        moved_data = b'M' * len(self.payload)
        moved.write_bytes(moved_data)
        rpc = Mock()
        pf = LtPieceFile(
            self.infohash,
            meta=dict(
                file_path=str(self.file_path),
                save_path=str(self.root),
                file_size=len(self.payload),
                piece_length=self.piece_length,
                first_piece=0,
                last_piece=len(self.payload) // self.piece_length - 1,
                disk_ranges=[[0, 0]],
                verified=[0],
            ),
            rpc_client=rpc,
            reader_id='r',
        )
        pf._attached = True
        self.addCleanup(pf.close)
        # First read opens fd and reads verified piece 0 directly from disk.
        self.assertEqual(pf.read(0, 16), self.payload[:16])
        self.assertIsNotNone(pf.fd)
        self.assertEqual(rpc.call.call_count, 0)

        # Transient daemon outage on status must NOT drop disk_verified or close fd.
        rpc.call.side_effect = ConnectionResetError('daemon restarting')
        with self.assertRaises(ConnectionResetError):
            pf._rpc('status')
        self.assertTrue(pf._lost)
        self.assertIn(0, pf.disk_verified)
        self.assertIsNotNone(pf.fd)
        # Already-verified piece 0 stays readable while daemon is away.
        self.assertEqual(pf.read(16, 16), self.payload[16:32])

        # Once the daemon returns, attach replaces disk_verified and refreshes fd for the new path.
        rpc.call.side_effect = [
            dict(ok=True, file_path=str(moved), save_path=str(self.root), disk_ranges=[[0, 0]], verified=[0]),
            dict(ok=True, complete=False),
        ]
        res = pf._rpc('status')
        self.assertTrue(res['ok'])
        self.assertFalse(pf._lost)
        self.assertEqual(pf.file_path, moved)
        self.assertIsNone(pf.fd)
        self.assertEqual(pf.read(0, 16), moved_data[:16])

        # If the daemon answers ok=False (absent) on reattach, drop disk_verified and close fd at once.
        pf._lost = True
        rpc.call.side_effect = [dict(ok=False, error='absent')]
        with self.assertRaises(OSError):
            pf._rpc('status')
        self.assertFalse(pf.disk_verified)
        self.assertIsNone(pf.fd)

    def test_chunks_retries_when_reattach_clears_disk_verified_mid_read(self):
        rpc = Mock()
        rpc.call.return_value = dict(ok=True, ready=True, piece=0, ram_bytes=self.payload[:16], data_offset=0)
        pf = LtPieceFile(
            self.infohash,
            meta=dict(
                file_path=str(self.file_path),
                save_path=str(self.root),
                file_size=len(self.payload),
                piece_length=self.piece_length,
                first_piece=0,
                last_piece=len(self.payload) // self.piece_length - 1,
                disk_ranges=[[0, 0]],
                verified=[0],
            ),
            rpc_client=rpc,
            reader_id='r',
        )
        pf._attached = True
        self.addCleanup(pf.close)
        real_wait = pf._wait_piece
        flapped = [False]

        def wait_then_clear(*args, **kwargs):
            res = real_wait(*args, **kwargs)
            if not flapped[0]:
                flapped[0] = True
                with pf.changed:
                    pf.disk_verified.clear()
                    if pf.fd is not None:
                        import os
                        os.close(pf.fd)
                        pf.fd = None
            return res

        with patch.object(pf, '_wait_piece', side_effect=wait_then_clear):
            self.assertEqual(pf.read(0, 16), self.payload[:16])
        self.assertEqual([c.args[0] for c in rpc.call.call_args_list], ['wait_piece'])

    def test_unstarted_reader_still_reattaches_after_transient_rpc_failure(self):
        rpc = Mock()
        rpc.call.side_effect = [ConnectionRefusedError(), dict(ok=True), dict(ok=True, complete=True)]
        pf = LtPieceFile(self.infohash, rpc_client=rpc, reader_id='late')
        self.addCleanup(pf.close)
        with patch.object(pf.done, 'wait'):
            pf.run()
        self.assertEqual([c.args[0] for c in rpc.call.call_args_list], ['status', 'attach', 'status'])
        self.assertTrue(pf._attached)
        self.assertTrue(pf.complete)

    def test_status_waits_for_restart_but_stops_after_twenty_seconds(self):
        rpc = Mock()
        pf = LtPieceFile(self.infohash, rpc_client=rpc)
        pf._attached = True
        self.addCleanup(pf.close)
        rpc.call.side_effect = ConnectionRefusedError
        with patch.object(stream.time, 'monotonic', side_effect=[0, 1, 2, 3, 10, 20]), patch.object(pf.done, 'wait'):
            pf.run()
        self.assertEqual(rpc.call.call_count, 6)
        self.assertEqual(pf.error, 'download unavailable')

    def test_close_during_reattach_releases_the_late_registration(self):
        rpc = Mock()
        reader = LtPieceFile(self.infohash, rpc_client=rpc, reader_id='viewer')
        reader._attached = reader._lost = True
        active = set()

        def call(cmd, **kwargs):
            if cmd == 'attach':
                reader.close()  # Its detach reaches the daemon before the outstanding attach.
                active.add(kwargs['reader_id'])
            elif cmd == 'detach':
                active.discard(kwargs['reader_id'])
            return {'ok': True}

        rpc.call.side_effect = call
        with self.assertRaises(InterruptedError):
            reader._rpc('status')
        self.assertEqual([c.args[0] for c in rpc.call.call_args_list], ['attach', 'detach', 'detach'])
        self.assertFalse(active)

    def test_parse_byte_range(self):
        self.assertIsNone(parse_byte_range(None, 1000))
        self.assertEqual(parse_byte_range('bytes=0-', 1000), (0, 999))
        self.assertEqual(parse_byte_range('bytes=100-199', 1000), (100, 199))
        self.assertEqual(parse_byte_range('bytes=900-5000', 1000), (900, 999))
        self.assertEqual(parse_byte_range('bytes=-250', 1000), (750, 999))
        self.assertEqual(parse_byte_range('bytes=-5000', 1000), (0, 999))

        for bad in ('bytes=1000-1010', 'bytes=500-400', 'bytes=-0', 'bytes=0-1,2-3', 'items=0-5', 'bytes=-'):
            with self.assertRaises(ValueError, msg=bad):
                parse_byte_range(bad, 1000)

    def test_lt_piece_file_seek_shared_hydration_and_read_verified(self):
        # Mark piece 0 as shared boundary and only pieces 0 and 1 initially verified.
        rpc = _FakeRpcClient(
            self.infohash,
            self.file_path,
            self.payload,
            piece_length=self.piece_length,
            shared_pieces={0},
            verified={0, 1},
        )
        with LtPieceFile(self.infohash, rpc_client=rpc) as pf:
            self.assertEqual(pf.verified_lead_bytes(0), 2 * self.piece_length)
            # Non-blocking read_verified hydrates shared piece 0 from daemon memory + piece 1 from disk.
            head = pf.read_verified(0, self.piece_length + 128)
            self.assertEqual(head, self.payload[: self.piece_length + 128])
            with self.assertRaises(ValueError):
                pf.read_verified(4 * self.piece_length, 64)

            # Random seek to piece 4 triggers seek_hint and streams exact verified bytes.
            mid_off = 4 * self.piece_length + 100
            mid_bytes = pf.read(mid_off, 1000)
            self.assertEqual(mid_bytes, self.payload[mid_off: mid_off + 1000])
            hint_calls = [p for c, p in rpc.calls if c == 'seek_hint']
            self.assertTrue(any(p['byte_offset'] == mid_off for p in hint_calls))

            # Reading already-verified header (offset 0) must NOT emit a seek_hint wiping piece 4.
            hints_before = len(hint_calls)
            again_head = pf.read(0, 256)
            self.assertEqual(again_head, self.payload[:256])
            self.assertEqual(len([p for c, p in rpc.calls if c == 'seek_hint']), hints_before)

    def test_pool_single_flight_per_key_and_retry_after_failure(self):
        started, proceed = threading.Event(), threading.Event()
        created = []

        class Reader:
            error = ''
            size = 100

            def __init__(self, infohash, idx):
                created.append(idx)
                self.idx = idx
                self.done = threading.Event()

            def start(self):
                if self.idx == 0:
                    started.set()
                    return proceed.wait(2)
                return self.idx != 2 or created.count(2) > 1

            def close(self):
                self.done.set()

        pool = _ReaderPool(None, idle_ttl=0, piece_file_factory=Reader)
        self.addCleanup(pool.close_all)
        with ThreadPoolExecutor(9) as threads:
            waiting = [threads.submit(pool.acquire, self.infohash, 0) for _ in range(8)]
            self.assertTrue(started.wait(1))
            other = threads.submit(pool.acquire, self.infohash.upper(), 1).result(1)
            self.assertEqual(other.idx, 1)
            proceed.set()
            readers = [future.result(1) for future in waiting]
        self.assertEqual(created.count(0), 1)
        self.assertTrue(all(pf is readers[0] for pf in readers))
        for pf in readers[:-1]:
            pool.release(self.infohash, 0, pf)
        pool.reap_idle()
        self.assertFalse(readers[0].done.is_set())
        pool.release(self.infohash, 0, readers[-1])
        pool.reap_idle()
        self.assertTrue(readers[0].done.is_set())
        with self.assertRaises(FileNotFoundError):
            pool.acquire(self.infohash, 2)
        self.assertEqual(pool.acquire(self.infohash, 2).idx, 2)

    def test_combined_wait_hydrates_prefix_and_lead_without_granting_disk(self):
        w = self.piece_length
        rpc = _FakeRpcClient(self.infohash, self.file_path, self.payload, piece_length=w, verified=set())
        meta = dict(rpc._meta(), disk_ranges=[])
        pf = LtPieceFile(self.infohash, meta=meta, rpc_client=rpc)
        self.addCleanup(pf.close)
        calls = []

        def call(cmd, timeout, **params):
            calls.append((cmd, params))
            start, n = params['read_offset'], params['read_size']
            return {'ok': True, 'ready': True, 'disk_verified': False, 'prefix': 2 * w,
                    'piece': params['piece_index'], 'verified_lead': 2 * w,
                    'data_offset': start, 'ram_b64': base64.b64encode(b'x' * n).decode()}

        rpc.call = call
        self.assertEqual(pf.read(3 * w + 12, 32), b'x' * 32)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], 'wait_piece')
        self.assertEqual(calls[0][1]['seek_offset'], 3 * w + 12)
        self.assertEqual(pf.ready, {0, 1, 3, 4})
        self.assertFalse(pf.disk_verified)
        self.assertEqual(pf.read(4 * w, 16), b'x' * 16)
        self.assertIsNone(calls[1][1]['seek_offset'])
        self.assertEqual(pf.read(0, 4), b'xxxx')
        self.assertIsNone(calls[2][1]['seek_offset'])
        rpc.call = lambda *a, **kw: {'ok': True, 'ready': True, 'disk_verified': False}
        with self.assertRaises(InterruptedError):
            pf.read(0, 5)

    def test_http_aborted_tail_releases_request_without_advancing_epoch(self):
        w = self.piece_length
        waiting, released = threading.Event(), threading.Event()
        rpc = _FakeRpcClient(self.infohash, self.file_path, self.payload, piece_length=w, verified={0})
        real_call = rpc.call
        tokens = []

        def call(cmd, timeout, **params):
            if cmd == 'wait_piece':
                tokens.append(params['request_id'])
                self.assertIsNone(params['cursor_epoch'])
                self.assertFalse(params['track_cursor'])
                waiting.set()
                released.wait(0.02)
                return {'ok': True, 'ready': False}
            if cmd == 'release_tail':
                tokens.append(params['request_id'])
                released.set()
            return real_call(cmd, timeout=timeout, **params)

        rpc.call = call
        bridge = HttpRangeBridge(port=0, rpc_client=rpc)
        self.assertTrue(bridge._server.RequestHandlerClass.disable_nagle_algorithm)
        thread = threading.Thread(target=bridge.serve_forever, daemon=True)
        thread.start()
        try:
            with socket.create_connection(bridge.server_address, timeout=2) as client:
                client.sendall((f'GET /stream/{self.infohash}/0 HTTP/1.1\r\n'
                                'Host: localhost\r\nRange: bytes=-128\r\n\r\n').encode())
                self.assertIn(b'206', client.recv(1024))
                self.assertTrue(waiting.wait(1))
            self.assertTrue(released.wait(1))
            self.assertGreaterEqual(len(tokens), 2)
            self.assertTrue(tokens[0])
            self.assertEqual(len(set(tokens)), 1)
            self.assertFalse(rpc.epoch_by_reader)
        finally:
            bridge.shutdown()
            thread.join(2)

    def test_http_range_bridge_full_seek_head_and_416(self):
        rpc = _FakeRpcClient(
            self.infohash,
            self.file_path,
            self.payload,
            piece_length=self.piece_length,
            verified={0},
        )
        bridge = HttpRangeBridge(host='127.0.0.1', port=0, rpc_client=rpc)
        host, port = bridge.server_address
        self.assertEqual(host, '127.0.0.1')
        t = threading.Thread(target=bridge.serve_forever, daemon=True)
        t.start()
        base = f'http://127.0.0.1:{port}'
        try:
            with urlopen(f'{base}/health', timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn(b'"ok":true', resp.read())

            # HEAD returns exact length and Accept-Ranges without body.
            req = Request(f'{base}/stream/{self.infohash}/0', method='HEAD')
            with urlopen(req, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers['Accept-Ranges'], 'bytes')
                self.assertEqual(int(resp.headers['Content-Length']), len(self.payload))
                self.assertEqual(resp.read(), b'')

            # Mid-file HTTP 206 Range seek triggers seek_hint and returns exact bytes.
            start = 5 * self.piece_length + 33
            end = start + 4095
            req = Request(f'{base}/stream/{self.infohash}/0', headers={'Range': f'bytes={start}-{end}'})
            with urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 206)
                self.assertEqual(resp.headers['Content-Range'], f'bytes {start}-{end}/{len(self.payload)}')
                self.assertEqual(resp.read(), self.payload[start: end + 1])

            # Tail suffix Range request.
            req = Request(f'{base}/stream/{self.infohash}/0', headers={'Range': 'bytes=-512'})
            with urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 206)
                self.assertEqual(resp.read(), self.payload[-512:])

            # Out-of-bounds range returns HTTP 416.
            req = Request(f'{base}/stream/{self.infohash}/0', headers={'Range': f'bytes={len(self.payload) + 10}-'})
            with self.assertRaises(HTTPError) as ctx:
                urlopen(req, timeout=3)
            try:
                self.assertEqual(ctx.exception.code, 416)
                self.assertEqual(ctx.exception.headers['Content-Range'], f'bytes */{len(self.payload)}')
            finally:
                ctx.exception.close()
        finally:
            bridge.shutdown()
            t.join(timeout=3)


if __name__ == '__main__':
    unittest.main()
