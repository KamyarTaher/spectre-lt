"""Behavior of the partial and changing peers in the real profile."""
from pathlib import Path
import socket
import struct
import tempfile
import time
import unittest
from unittest.mock import Mock

from benchmarks.swarm import real, run


class RealProfileTests(unittest.TestCase):
    def test_same_availability_each_viewing_with_gaps_and_full_seeds(self):
        names = [line.split()[0] for line in Path(run.__file__).with_name('seeds.txt').read_text().splitlines()]
        self.assertEqual(set(names), real.FULL | real.PARTIAL.keys())
        self.assertEqual(len(real.FULL), 3)
        for name in names:
            pieces = real.availability(name, 1003)
            self.assertEqual(pieces, real.availability(name, 1003))
            self.assertEqual(len(pieces), 1003)
            self.assertTrue(any(pieces))
            self.assertEqual(all(pieces), name in real.FULL)
        self.assertEqual(len({tuple(real.availability(n, 1003)) for n in real.PARTIAL}), len(real.PARTIAL))

    def test_join_and_departure_reset_for_every_viewing(self):
        session, handle = Mock(), Mock()
        for _ in range(2):
            for name in ['s12', 's8']:
                real.reset(name, session, handle)
                self.assertFalse(real.update(name, session, handle, .2, False))
                self.assertTrue(real.update(name, session, handle, 4, False))
                self.assertTrue(real.update(name, session, handle, 5, True))
        self.assertEqual(handle.pause.call_count, 2)
        self.assertEqual(handle.resume.call_count, 2)
        self.assertEqual([c.args[0]['download_rate_limit'] for c in session.apply_settings.call_args_list],
                         [1, 0, 1, 0])

    def test_every_changing_peer_must_reset_and_only_the_current_view_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'client').write_text('1.25')
            for name in real.CHANGING:
                (root / f'{name}.reset').touch()
            real.prepare(root)
            self.assertFalse(list(root.iterdir()))
            real.begin(root)
            epoch = (root / 'client').read_text()
            self.assertEqual(real.observed(root), [])
            (root / 'changes').write_text(f'1.25 3.124 s8 offline\n{epoch} 1.251 s12 open\n')
            self.assertEqual(real.observed(root), ['1.251 s12 open'])

    def test_cycle_chokes_and_reopens_before_next_viewing(self):
        self.assertTrue(real.choking('s5', 1.5))
        self.assertFalse(real.choking('s5', 4))
        self.assertTrue(real.choking('s5', 7.5))
        self.assertFalse(real.choking('s5', 0))

    def test_partial_peer_advertises_its_actual_map_and_chokes_on_the_wire(self):
        try:
            import libtorrent as lt
        except ImportError:
            self.skipTest('python3-libtorrent is not installed')
        from benchmarks.bench_seek import make_torrent
        from benchmarks.swarm.peers import open_peer

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / 'sample.mkv'
            path.write_bytes(bytes(48 * 65536))
            raw, _ = make_torrent(path, 'http://127.0.0.1:7000/announce', 65536)
            session, handle = open_peer('127.0.0.1:0', 'tcp', raw, path, 's5')
            expected = real.availability('s5', 48)
            self.assertEqual(list(handle.status().pieces), expected)
            self.assertTrue(handle.flags() & lt.torrent_flags.upload_mode)
            with socket.create_connection(('127.0.0.1', session.listen_port()), timeout=4) as sock:
                sock.sendall(b'\x13BitTorrent protocol' + bytes(8) + handle.info_hash().to_bytes() + b'0' * 20)
                with sock.makefile('rb') as stream:
                    self.assertEqual(len(stream.read(68)), 68)

                    def message():
                        length, = struct.unpack('!I', stream.read(4))
                        return stream.read(length)

                    self.assertEqual(message(), b'\x05' + int(''.join(str(int(p)) for p in expected), 2).to_bytes(6, 'big'))
                    sock.sendall(b'\0\0\0\1\2')
                    self.assertEqual(message(), b'\x01')
                    for slots, flag in [(0, b'\x00'), (8, b'\x01')]:
                        session.apply_settings({'unchoke_slots_limit': slots})
                        until = time.monotonic() + 4
                        while message() != flag:
                            self.assertLess(time.monotonic(), until)
                    handle.pause(0)
                    self.assertEqual(stream.read(1), b'')
            # A late peer can accept TCP, but cannot finish a handshake until its scheduled arrival.
            session, handle = open_peer('127.0.0.1:0', 'tcp', raw, path, 's12')
            for i in (1, 2):
                real.reset('s12', session, handle)
                with socket.create_connection(('127.0.0.1', session.listen_port()), timeout=.15) as sock:
                    sock.sendall(b'\x13BitTorrent protocol' + bytes(8) + handle.info_hash().to_bytes() + bytes([i])*20)
                    with self.assertRaises(TimeoutError):
                        sock.recv(68)
                    real.update('s12', session, handle, 2, False)
                    sock.settimeout(2)
                    self.assertEqual(sock.recv(68, socket.MSG_WAITALL)[:20], b'\x13BitTorrent protocol')
