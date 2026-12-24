"""The native block scheduler, built here and loaded into a real libtorrent with peers on loopback.

Skipped without libtorrent, its headers or a compiler.
"""
import atexit
import contextlib
import functools
import http.server
import importlib.util
import itertools
import os
from pathlib import Path
import queue
import random
import resource
import shutil
import socket
import stat
import struct
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import urllib.parse

try:
    import libtorrent as lt
except ImportError:
    lt = None

from spectre_lt import build_native, engine
from spectre_lt.config import Config
from spectre_lt.engine import build_settings

MIB = 1 << 20
PIECES = 32


def headers():
    return bool(lt and shutil.which('c++') and shutil.which('pkg-config')
                and not subprocess.run(['pkg-config', '--exists', 'libtorrent-rasterbar']).returncode)


def load(path):
    spec = importlib.util.spec_from_file_location('_swarm', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@functools.lru_cache
def native_module(flags=''):
    """The module, built once for all live tests. Its directory stays until the end: it is loaded from there."""
    root = tempfile.TemporaryDirectory()
    atexit.register(root.cleanup)
    with patch.dict(os.environ, CXX=f"{os.environ.get('CXX', 'c++')} {flags}"):
        path = build_native.build(Path(root.name))
    native_module.left = os.listdir(root.name)
    return load(path)


@unittest.skipUnless(headers(), 'needs libtorrent with its headers, Boost.Python and a C++ compiler')
class NativeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.root = Path(folder.name)
        cls.native = native_module()
        # The last piece is short, and so is its last block.
        data = random.Random(1).randbytes(PIECES * MIB - 300_000)
        for name in ('good', 'bad'):
            (cls.root / name).mkdir()
        (cls.root / 'good' / 'film.mkv').write_bytes(data)
        fs = lt.file_storage()
        lt.add_files(fs, str(cls.root / 'good' / 'film.mkv'))
        # v1 only, like the peers here. In others, libtorrent (since 2.0.16) relies on hashes that they do not have to
        # find out who sent a wrong block.
        torrent = lt.create_torrent(fs, MIB, 1 << 6)
        lt.set_piece_hashes(torrent, str(cls.root / 'good'))
        cls.info = lt.torrent_info(lt.bencode(torrent.generate()))
        cls.data = data

    def setUp(self):
        self.seeds, self.peers = [], 0
        self.addCleanup(self.seeds.clear)

    def add(self, session, folder, flags=0):
        params = lt.add_torrent_params()
        params.ti = self.info
        params.save_path = str(folder)
        params.flags = (params.flags | flags) & ~(lt.torrent_flags.auto_managed | lt.torrent_flags.paused)
        return session.add_torrent(params)

    def seed(self, rate=0, *, garbage=False):
        """A peer with everything, its uploads limited in bytes per second. libtorrent sends them twice a second."""
        # Each has an address of its own: libtorrent looks up who sent a bad block by address.
        session = lt.session({
            'listen_interfaces': f'127.0.0.{len(self.seeds) + 2}:0', 'enable_dht': False, 'enable_lsd': False, 'enable_upnp': False,
            'enable_natpmp': False, 'allow_multiple_connections_per_ip': True, 'upload_rate_limit': rate,
            'rate_limit_ip_overhead': False})
        everyone = lt.ip_filter()
        everyone.add_rule('0.0.0.0', '255.255.255.255', 1 << session.global_peer_class_id)
        session.set_peer_class_filter(everyone)  # The limit counts on loopback too.
        self.seeds.append(session)  # It ends with its last reference.
        if garbage:
            # A seed hashes what it sends when nobody has checked it. This one checks first, then the file changes.
            (self.root / 'bad' / 'film.mkv').write_bytes(self.data)
            handle = self.add(session, self.root / 'bad')
            limit = time.monotonic() + 20
            while not handle.status().is_seeding:
                self.assertLess(time.monotonic(), limit, 'the seed never finished checking')
                time.sleep(0.02)
            with (self.root / 'bad' / 'film.mkv').open('r+b') as file:
                file.write(bytes(len(self.data)))
        else:
            self.add(session, self.root / 'good', lt.torrent_flags.seed_mode)
        return session

    def peer(self, *, pace=0.0, delay=0.0, answers=lambda n, seconds: True, far=False, garbage=False, heard=None, partial=False):
        """A peer in a few lines: seconds per block, seconds on the way, and which requests it answers at all.

        It notes in `heard` what it is told: message number, piece, block, and how many requests it has then.
        A partial one lacks the last piece."""
        server = socket.socket()
        self.addCleanup(server.close)
        self.peers = number = self.peers + 1
        server.bind((f'127.0.1.{number}', 0))
        server.listen(0 if far else 8)
        if far:
            # The queue is full, so the first attempt to connect goes unheard. The next one comes a second later.
            blocker = socket.create_connection(server.getsockname())
            self.addCleanup(blocker.close)

        def read(connection, size):
            data = b''
            while len(data) < size:
                more = connection.recv(size - len(data))
                if not more:
                    raise ConnectionError
                data += more
            return data

        def send(connection, replies):
            with contextlib.suppress(OSError):
                while (reply := replies.get()) is not None:
                    time.sleep(max(0, reply[0] - time.monotonic()))
                    connection.sendall(reply[1])

        def serve(connection):
            replies = queue.Queue()
            with connection, contextlib.suppress(OSError):
                if read(connection, 20) != b'\x13BitTorrent protocol':
                    return  # An encrypted hello. libtorrent comes back without.
                read(connection, 48)
                threading.Thread(target=send, args=(connection, replies), daemon=True).start()
                began = free = time.monotonic()
                has = b'\0\0\0\5\x05\xff\xff\xff\xfe' if partial else b'\0\0\0\1\x0e'  # bitfield, or has all
                replies.put((began + delay, b'\x13BitTorrent protocol' + bytes(7) + b'\x04' + bytes.fromhex(str(self.info.info_hash()))
                             + b'-TS0001-%012d' % number + has + b'\0\0\0\1\x01'))  # unchoke
                for n in itertools.count():
                    message = b''
                    while message[:1] != b'\x06':
                        message = read(connection, int.from_bytes(read(connection, 4), 'big'))
                        if message[:1] in (b'\x06', b'\x08') and heard is not None:
                            piece, start, length = struct.unpack('>3I', message[1:])
                            heard.append((message[0], piece, start // 16384, replies.qsize() + 1))
                    if answers(n, time.monotonic() - began):
                        piece, start, length = struct.unpack('>3I', message[1:])
                        free = max(free, time.monotonic()) + pace
                        replies.put((free + delay, struct.pack('>IBII', 9 + length, 7, piece, start)
                                     + (bytes(length) if garbage else self.data[piece * MIB + start:piece * MIB + start + length])))
            replies.put(None)

        def accept():
            time.sleep(0.5 if far else 0)
            with contextlib.suppress(OSError):
                while True:
                    threading.Thread(target=serve, args=(server.accept()[0],), daemon=True).start()

        threading.Thread(target=accept, daemon=True).start()
        return server.getsockname()

    def client(self, *seeds, native=True, plain=False):
        folder = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(folder.cleanup)
        config = Config(*(self.root / name for name in ('state', 'data', 'tmp', 'sock')), network_mode='ethernet')
        category = lt.alert.category_t
        self.session = engine.open_session(build_settings(config, listen_interfaces='127.0.0.1:0', extra={
            'enable_dht': False, 'allow_multiple_connections_per_ip': True, 'alert_queue_size': 100_000,
            'out_enc_policy': 2 if plain else 1,  # Encryption takes a second connection to a peer without.
            'alert_mask': category.piece_progress_notification | category.block_progress_notification
            | category.status_notification | category.error_notification}))
        if native:
            self.native.attach(self.session)
        self.handle = self.add(self.session, folder.name, lt.torrent_flags.sequential_download)
        self.folder = Path(folder.name)
        self.began = time.monotonic()
        self.blocks, self.finished, self.failed = [], {}, 0
        for seed in seeds:
            self.connect(seed)

    def connect(self, seed):
        self.handle.connect_peer((f'127.0.0.{self.seeds.index(seed) + 2}', seed.listen_port()))

    def order(self, *ranges, waited=1):
        self.native.read_order(self.handle, list(ranges), waited)

    def until(self, done, seconds):
        """Collect what arrives until done() or for so many seconds. Says whether it was done in time."""
        limit = time.monotonic() + seconds
        while time.monotonic() < limit:
            for alert in self.session.pop_alerts():
                now = time.monotonic() - self.began
                if isinstance(alert, lt.block_finished_alert):
                    self.blocks.append((now, alert.piece_index, alert.block_index))
                elif isinstance(alert, lt.piece_finished_alert):
                    self.finished[int(alert.piece_index)] = now
                elif isinstance(alert, lt.hash_failed_alert):
                    self.failed += 1
            if done():
                return True
            time.sleep(0.005)
        return False

    def ready(self, count):
        """Wait until so many peers have unchoked us."""
        not_yet = lt.peer_info.connecting | lt.peer_info.handshake | lt.peer_info.remote_choked
        self.assertTrue(self.until(lambda: sum(not p.flags & not_yet for p in self.handle.get_peer_info()) == count, 5))

    def whole(self, first=0, last=PIECES):
        return [(p, 0, 64) for p in range(first, last)]

    def check(self, pieces):
        pieces = list(pieces)

        def wrong():
            content = (self.folder / 'film.mkv').read_bytes()
            return [p for p in pieces if content[p * MIB:(p + 1) * MIB] != self.data[p * MIB:(p + 1) * MIB]]

        self.until(lambda: not wrong(), 5)  # A piece passes its hash a moment before its last block is written.
        self.assertEqual(wrong(), [])

    def test_build_leaves_only_the_module(self):
        self.assertEqual(native_module.left, ['_swarm' + sysconfig.get_config_var('EXT_SUFFIX')])

    def test_a_module_that_does_not_fit_is_not_installed(self):
        # The headers were told of other features than the library has. Then its functions are elsewhere, or with the second
        # one everything works, but one member of a torrent is not where the module looks for it.
        for lie in 'LOGGING', 'STREAMING':
            with self.subTest(lie), tempfile.TemporaryDirectory() as folder, \
                    patch.dict(os.environ, CXX=f'c++ -DTORRENT_DISABLE_{lie}'):
                with self.assertRaises(subprocess.CalledProcessError) as raised:
                    build_native.build(Path(folder))
                self.assertEqual(raised.exception.cmd[0], sys.executable)  # It was compiled. The trial refused it.
                self.assertEqual(os.listdir(folder), [])

    def test_the_trial_takes_the_new_module(self):
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as here:
            Path(here, '_swarm.py').write_text('raise SystemExit("the wrong one")')
            self.addCleanup(os.chdir, os.getcwd())
            os.chdir(here)
            build_native.build(Path(folder))
            with patch.dict(os.environ, PYTHONPATH=here, PYTHONSAFEPATH='1'):  # Python then does not look in the current folder.
                build_native.build(Path(folder))

    def test_a_module_built_for_another_library_is_not_used(self):
        with tempfile.TemporaryDirectory() as folder:
            module = Path(folder) / Path(self.native.__file__).name
            subprocess.run(build_native.command(module, '0' * 40, build_native.library()[1]), check=True)
            other = load(module)
            with self.assertRaisesRegex(RuntimeError, 'built for another libtorrent, run build_native again'):
                other.attach(lt.session({'listen_interfaces': '127.0.0.1:0', 'enable_dht': False}))

    def test_starts_in_the_middle_of_a_piece_and_follows_a_jump(self):
        self.client(self.seed(4 * MIB), self.seed(4 * MIB))
        self.order((5, 40, 64), (6, 0, 10), (5, 0, 64), *self.whole(6, 10), waited=2)
        first = {(5, b) for b in range(40, 64)} | {(6, b) for b in range(10)}
        self.assertTrue(self.until(lambda: first <= {b[1:] for b in self.blocks}, 8))
        # The second peer is unknown at first, and is tried on a block nobody waits for.
        self.assertLessEqual(len({b[1:] for b in self.blocks[:20]} - first), 1, self.blocks[:20])
        self.assertTrue(self.until(lambda: 5 in self.finished, 8))  # The part that was skipped came after.
        # A jump. What was asked before may still come, not much of it, and nothing new is asked there.
        before = len(self.blocks)
        self.order((20, 8, 64), (20, 0, 64))
        self.assertTrue(self.until(lambda: 20 in self.finished, 8))
        old = [b for b in self.blocks[before:] if b[1] != 20]
        self.assertLess(len(old), 140)
        self.until(lambda: False, 1)
        self.assertEqual({b[1] for b in self.blocks if b[1] >= 10}, {20})
        self.assertFalse(self.failed)
        self.check([5, 20])

    def test_libtorrent_asks_for_nothing_while_there_is_an_order(self):
        self.client(self.seed(4 * MIB), self.seed(4 * MIB))
        self.handle.prioritize_pieces([int(4 <= p < 8) for p in range(PIECES)])
        self.ready(2)  # It has begun by itself.
        self.order(*self.whole(4, 8), waited=2)
        self.assertTrue(self.until(lambda: self.blocks, 10))
        # Whenever a piece becomes wanted, libtorrent goes through all peers and asks them for blocks.
        for p in range(PIECES):
            self.handle.piece_priority(p, 1)
            self.until(lambda: False, 0.05)
        self.assertTrue(self.until(lambda: set(range(4, 8)) <= self.finished.keys(), 10))
        self.until(lambda: False, 1)
        self.assertEqual({b[1] for b in self.blocks}, set(range(4, 8)))
        self.assertLess(self.handle.status().total_redundant_bytes, MIB // 8)

    def test_requests_leave_at_once_while_somebody_reads(self):
        seed = self.seed(2 * MIB)
        self.client(seed)

        def at_once():
            found = []
            for fd in map(int, os.listdir('/dev/fd')):
                with contextlib.suppress(OSError):  # Closed meanwhile, or not connected.
                    if stat.S_ISSOCK(os.fstat(fd).st_mode):
                        with socket.socket(fileno=os.dup(fd)) as copy:
                            if copy.getpeername() == ('127.0.0.2', seed.listen_port()):
                                found.append(bool(copy.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY)))
            return found

        self.assertTrue(self.until(lambda: self.blocks, 10))
        self.assertEqual(at_once(), [False])  # As libtorrent leaves it.
        self.order(*self.whole(4, 8))
        self.assertTrue(self.until(lambda: at_once() == [True], 2))
        self.order()
        self.assertTrue(self.until(lambda: at_once() == [False], 2))
        # A peer that comes later.
        self.order(*self.whole(8, 12))
        self.handle.pause()
        self.assertTrue(self.until(lambda: not at_once(), 5))
        self.handle.resume()
        self.connect(seed)
        self.assertTrue(self.until(lambda: at_once() == [True], 10))

    def test_an_upload_limit_does_not_hold_up_requests(self):
        self.client(self.seed(4 * MIB), self.seed(4 * MIB))
        everyone = lt.ip_filter()
        everyone.add_rule('0.0.0.0', '255.255.255.255', 1 << self.session.global_peer_class_id)
        self.session.set_peer_class_filter(everyone)
        self.order(*self.whole(0, 12), waited=2)
        self.assertTrue(self.until(lambda: self.blocks, 10))
        self.session.apply_settings({'upload_rate_limit': 500})  # Its requests alone are three times that.
        self.assertTrue(self.until(lambda: set(range(12)) <= self.finished.keys(), 5), self.finished)

    def test_a_new_peer_is_greeted_and_asked_at_once(self):
        self.client(plain=True)
        everyone = lt.ip_filter()
        everyone.add_rule('0.0.0.0', '255.255.255.255', 1 << self.session.global_peer_class_id)
        self.session.set_peer_class_filter(everyone)
        # Whatever has to wait for the upload limit does so until the next tick.
        self.session.apply_settings({'upload_rate_limit': 100_000, 'tick_interval': 500})
        self.order(*self.whole(0, 4))
        waited = []

        def meet(server):
            connection = server.accept()[0]
            with connection, connection.makefile('rb') as line:
                began = time.monotonic()
                self.assertEqual(line.read(68)[:20], b'\x13BitTorrent protocol')
                waited.append(time.monotonic() - began)
                connection.sendall(b'\x13BitTorrent protocol' + bytes(7) + b'\x04' + bytes.fromhex(str(self.info.info_hash()))
                                   + b'-TS0001-%012d' % len(waited) + b'\0\0\0\1\x0e\0\0\0\1\x01')  # has all, unchoke
                began = time.monotonic()
                while line.read(int.from_bytes(line.read(4), 'big'))[:1] != b'\x06':
                    pass
                waited.append(time.monotonic() - began)

        for number in range(1, 6):
            with socket.create_server((f'127.0.2.{number}', 0)) as server:
                thread = threading.Thread(target=meet, args=(server,), daemon=True)
                thread.start()
                self.handle.connect_peer(server.getsockname())
                thread.join(10)
        self.assertEqual(len(waited), 10)
        self.assertLess(sorted(waited)[7], 0.1, waited)

    def test_whom_a_tracker_names_is_dialled_at_once(self):
        # libtorrent does so up to an allowance. Once somebody has refused, it wastes the rest, and all others wait for its next second.
        named, answered = [], []

        class Tracker(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                peers = b''.join(socket.inet_aton(ip) + struct.pack('>H', port) for ip, port in named)
                answered.append(time.monotonic())
                with contextlib.suppress(ConnectionError):
                    self.wfile.write(b'd8:intervali1800e5:peers%d:%be' % (len(peers), peers))

            def log_message(self, *args):
                pass

        tracker = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Tracker)
        self.addCleanup(tracker.server_close)
        self.addCleanup(tracker.shutdown)
        threading.Thread(target=tracker.serve_forever, daemon=True).start()
        with socket.create_server(('127.0.2.100', 0)) as server:
            named.append(server.getsockname())  # Nobody is there any more.
        self.client()
        self.order(*self.whole(0, 4))
        self.handle.add_tracker({'url': f'http://127.0.0.1:{tracker.server_port}/announce'})
        self.assertTrue(self.until(lambda: answered, 5))
        waited = []
        for number in range(1, 9):
            self.until(lambda: False, 0.3)  # Somewhere in its second.
            with socket.create_server((f'127.0.2.{number}', 0)) as server:
                server.settimeout(5)
                named[1:] = [server.getsockname()]
                self.handle.force_reannounce(0, -1, 1)
                self.addCleanup(server.accept()[0].close)
                waited.append(time.monotonic() - answered[-1])
        self.assertLess(sorted(waited)[4], 0.1, waited)

    def test_a_download_limit_is_used_up(self):
        received = []
        for native in (False, True):
            self.client(self.seed(), self.seed(), native=native)
            self.session.apply_settings({'download_rate_limit': MIB})  # Any machine is faster than that.
            everyone = lt.ip_filter()
            everyone.add_rule('0.0.0.0', '255.255.255.255', 1 << self.session.global_peer_class_id)
            self.session.set_peer_class_filter(everyone)
            if native:
                self.order(*self.whole())
            self.assertTrue(self.until(lambda: self.blocks, 10))
            self.until(lambda: False, 5)
            # libtorrent hands out the limit by what a connection received lately, so it takes a moment.
            received.append(sum(2 < t - self.blocks[0][0] < 4.8 for t, *_ in self.blocks))
            self.handle = self.session = None
            self.seeds.clear()
        # It does so in bursts: from run to run either of the two can be a sixth higher or lower.
        self.assertGreater(received[1], 0.75 * received[0], received)

    def test_viewers_that_jump_while_the_torrent_is_paused_moved_and_removed(self):
        self.client(self.seed(5 * MIB), self.seed(2 * MIB), self.seed(64 * 1024))  # The film must last to the end.
        handle, stop, errors = self.handle, threading.Event(), []

        def jump(seed):
            rng = random.Random(seed)
            while not stop.is_set():
                p = rng.randrange(PIECES - 4)
                try:
                    self.native.read_order(handle, [(p, rng.randrange(60), 64), (p + 1, 0, 64), *self.whole(p + 2, p + 4)], 2)
                except Exception as exc:
                    errors.append(exc)
                stop.wait(rng.random() / 5)

        viewers = [threading.Thread(target=jump, args=(n,), daemon=True) for n in range(2)]
        for viewer in viewers:
            viewer.start()
        try:
            self.assertTrue(self.until(lambda: len(self.blocks) > 100, 10))
            for _ in range(4):
                handle.pause()
                self.until(lambda: False, 0.1)
                handle.resume()
                for seed in self.seeds:
                    self.connect(seed)
                self.until(lambda: False, 0.4)
            before = len(self.blocks)
            other = tempfile.TemporaryDirectory(dir=self.root)
            self.addCleanup(other.cleanup)
            handle.move_storage(other.name)
            self.assertTrue(self.until(lambda: Path(handle.status().save_path) == Path(other.name), 10))
            self.assertTrue(self.until(lambda: len(self.blocks) > before + 100, 15), (before, len(self.blocks)))
            # A calm end: what has passed its hash is right, in the new place.
            stop.set()
            for viewer in viewers:
                viewer.join()
            self.order(*self.whole(0, 3), waited=3)
            self.assertTrue(self.until(lambda: all(map(handle.have_piece, range(3))), 15))
            self.folder = Path(other.name)
            self.check(p for p in range(PIECES) if handle.have_piece(p))
            stop.clear()
            viewers = [threading.Thread(target=jump, args=(n,), daemon=True) for n in range(2)]
            for viewer in viewers:
                viewer.start()
            self.until(lambda: False, 0.3)
            self.session.remove_torrent(handle)
            self.until(lambda: False, 0.3)
            # The same torrent once more, then the session ends in the middle of it.
            handle = self.handle = self.add(self.session, other.name)
            for seed in self.seeds:
                self.connect(seed)
            self.until(lambda: False, 1)
            self.handle = self.session = None
            time.sleep(0.3)
        finally:
            stop.set()
            for viewer in viewers:
                viewer.join()
        self.assertFalse(errors)

    def test_a_block_is_written_when_the_module_says_so(self):
        """Jumps about among unfinished pieces, and compares each block that is said to be written with the film.

        libtorrent keeps the blocks of all pieces in one buffer, which the module fills anew at each jump. With the
        binding's get_download_queue() instead, some 1,500 blocks are wrong in each run."""
        # Every eighth block, others in each piece than in the next: so no piece is ever finished, and it shows when one
        # is given the blocks of another.
        ranges = {p: [(p, b, b + 1) for b in range(p % 8, 60, 8)] for p in range(PIECES - 1)}
        self.client(self.seed(4 * MIB), self.seed(4 * MIB))
        self.ready(2)
        over, errors, dice = threading.Event(), [], random.Random(3)

        def jump():
            try:
                for n in itertools.count():
                    if over.is_set():
                        return
                    # libtorrent lists the pieces nobody wants after the others, so this gives them other places. And the
                    # module looks at all pieces that were not in the order before.
                    self.handle.prioritize_pieces([dice.randrange(2) for _ in range(PIECES)])
                    self.native.read_order(self.handle, [r for p in range(n % 2, PIECES - 1, 2) for r in ranges[p]], 1)
                    if not n % 4:
                        self.native.look(self.handle)  # Waits for libtorrent's thread. Or its work piles up for seconds.
            except Exception as exc:
                errors.append(exc)

        viewer = threading.Thread(target=jump)
        viewer.start()
        right, wrong, limit = set(), set(), time.monotonic() + 5
        try:
            while time.monotonic() < limit:
                for piece, states in self.native.partial_pieces(self.handle):
                    for block, state in enumerate(states):
                        if state != 3 or (piece, block) in right:
                            continue
                        at = piece * MIB + block * 16384
                        with (self.folder / 'film.mkv').open('rb') as film:
                            film.seek(at)
                            same = film.read(16384) == self.data[at:at + 16384]
                        (right if same else wrong).add((piece, block))
        finally:
            over.set()
            viewer.join()
        self.assertFalse(errors)
        self.assertEqual(sorted(wrong), [])
        self.assertGreater(len(right), 100)

    def test_the_module_and_the_binding_agree(self):
        self.client(self.seed(4 * MIB))
        self.order((3, 0, 9), (5, 60, 64), (PIECES - 1, 0, 2))
        self.assertTrue(self.until(lambda: len(self.blocks) == 15, 10), self.blocks)
        self.until(lambda: False, 0.2)
        states = {piece: list(blocks) for piece, blocks in self.native.partial_pieces(self.handle)}
        self.assertEqual(states, {p['piece_index']: [b['state'] for b in p['blocks']] for p in self.handle.get_download_queue()})
        self.assertEqual({p: [b for b, state in enumerate(s) if state == 3] for p, s in states.items()},
                         {3: list(range(9)), 5: list(range(60, 64)), PIECES - 1: [0, 1]})
        self.session.remove_torrent(self.handle)
        with self.assertRaises(RuntimeError):
            for _ in range(500):  # Until it is gone.
                self.native.partial_pieces(self.handle)
                time.sleep(0.01)

    def test_an_engine_whose_module_does_not_fit_works_without_it(self):
        def refuse(session):
            raise TypeError('Python argument types did not match\nsecond line')

        config = Config(*(self.root / 'engine' / name for name in ('state', 'data', 'tmp', 'sock')),
                        listen_interfaces='127.0.0.1:0', network_mode='ethernet', enable_dht=False)
        for module, missing in ((Mock(attach=refuse), None), (None, ImportError('built for libtorrent 1.0')),
                                (Mock(spec=['attach', 'read_order', 'failure', 'give_up', 'partial_pieces']), None)):  # Of 0.5.1.
            with (patch.object(engine, '_swarm', module), patch.object(engine, '_swarm_missing', missing, create=True),
                  self.assertLogs('spectre_lt.engine', 'WARNING') as logs):
                eng = engine.LtEngine(config)
                try:
                    self.assertFalse(eng.direct)
                    self.assertFalse(eng.health()['native_scheduler'])
                    self.assertTrue(eng._late_thread.is_alive())
                finally:
                    eng.shutdown()
            self.assertIn('Native scheduler not in use', logs.output[0])
            self.assertNotIn('second line', ''.join(logs.output))

    def test_the_module_can_be_switched_off(self):
        config = Config(*(self.root / 'engine' / name for name in ('state', 'data', 'tmp', 'sock')),
                        listen_interfaces='127.0.0.1:0', network_mode='ethernet', enable_dht=False, native_scheduler=False)
        with patch.object(engine, '_swarm', self.native), self.assertLogs('spectre_lt.engine', 'INFO') as logs:
            eng = engine.LtEngine(config)
        try:
            self.assertFalse(eng.health()['native_scheduler'])
            self.assertTrue(eng._late_thread.is_alive())
            self.assertLess(eng.session.get_settings()['torrent_connect_boost'], engine.MANY_PEERS['torrent_connect_boost'])
        finally:
            eng.shutdown()
        self.assertIn('switched off', ''.join(logs.output))

    def test_an_engine_goes_for_more_peers_only_with_the_module(self):
        config = Config(*(self.root / 'engine' / name for name in ('state', 'data', 'tmp', 'sock')),
                        listen_interfaces='127.0.0.1:0', network_mode='ethernet', enable_dht=False)
        for module, direct in ((self.native, True), (None, False)):
            with (patch.object(engine, '_swarm', module),
                  patch.object(engine, '_swarm_missing', ModuleNotFoundError(), create=True)):
                eng = engine.LtEngine(config)
            try:
                self.assertEqual(eng.direct, direct)
                settings = eng.session.get_settings()
                self.assertEqual(settings['torrent_connect_boost'] >= 2 * engine.MAX_CONNS_DOWNLOAD, direct)
                self.assertEqual(settings['peer_connect_timeout'] < 5, direct)
                self.assertEqual(settings['dht_search_branching'] > 8, direct)
            finally:
                eng.shutdown()

    def test_an_engine_does_without_a_module_for_another_libtorrent(self):
        # Of the first kind is one that was built for 2.0 when Python has 2.1 by now: both libraries are loaded, and the module
        # finds the one it knows. It would take a session of the other for one of its own.
        config = Config(*(self.root / 'engine' / name for name in ('state', 'data', 'tmp', 'sock')),
                        listen_interfaces='127.0.0.1:0', network_mode='ethernet', enable_dht=False)
        self.assertEqual(len(engine._libraries()), 1)
        stranger = Mock(**{'attach.side_effect': TypeError('Python argument types in')})
        own, both = engine._libraries(), {(b'8:1', b'1'), (b'8:1', b'2')}
        # The first came with the module, the second was there before (somebody else had loaded it), the third has the library inside,
        # and of the fourth the system says nothing.
        for module, before, now in ((self.native, own, both), (self.native, both, both), (self.native, set(), set()),
                                    (self.native, None, None), (stranger, own, own)):
            with self.subTest(before=before, now=now), patch.object(engine, '_swarm', module), patch.object(engine, '_of_python', before), \
                    patch.object(engine, '_libraries', return_value=now), self.assertLogs('spectre_lt.engine', 'WARNING') as said:
                eng = engine.LtEngine(config)
            try:
                self.assertFalse(eng.direct)
                self.assertIn('built for another libtorrent, run build_native again', said.output[0])
            finally:
                eng.shutdown()

    def test_a_piece_that_is_gone_is_fetched_again(self):
        self.client(self.seed())
        self.order(*self.whole(2, 4))
        self.assertTrue(self.until(lambda: {2, 3} <= self.finished.keys(), 8))
        with (self.folder / 'film.mkv').open('r+b') as file:
            file.seek(3 * MIB)
            file.write(bytes(MIB))
        self.finished.clear()
        self.handle.force_recheck()
        self.assertTrue(self.until(lambda: 2 in self.finished or self.handle.have_piece(2) and not self.handle.have_piece(3), 8))
        self.order(*self.whole(3, 5))
        self.assertTrue(self.until(lambda: {3, 4} <= self.finished.keys(), 12), self.finished)
        self.check([2, 3, 4])

    @unittest.skipIf(os.environ.get('LIBTORRENT_ASSERTS'), 'libtorrent has an assertion that fails here, without us too')
    def test_a_full_disk_stops_the_requests_until_the_next_try(self):
        heard = []
        self.client(plain=True)
        self.handle.connect_peer(self.peer(pace=0.005, heard=heard, partial=True))
        limits = resource.getrlimit(resource.RLIMIT_FSIZE)
        self.addCleanup(resource.setrlimit, resource.RLIMIT_FSIZE, limits)
        resource.setrlimit(resource.RLIMIT_FSIZE, (10 * MIB, limits[1]))  # No write behind the first 10 MiB.
        self.order(*self.whole(12, 20), waited=2)
        self.assertTrue(self.until(lambda: self.handle.flags() & lt.torrent_flags.upload_mode, 10))
        self.until(lambda: False, 0.3)
        asked = [note for note in heard if note[0] == 6]
        self.until(lambda: False, 1)
        self.assertEqual(len([note for note in heard if note[0] == 6]), len(asked))
        # The engine tries again after a while.
        resource.setrlimit(resource.RLIMIT_FSIZE, limits)
        self.handle.unset_flags(lt.torrent_flags.upload_mode)
        self.assertTrue(self.until(lambda: {12, 13} <= self.finished.keys(), 15), self.finished)
        self.check([12, 13])

    def test_the_end_of_the_file_is_short(self):
        self.client(self.seed())
        self.order((PIECES - 1, 0, 64))
        self.assertTrue(self.until(lambda: PIECES - 1 in self.finished, 8))
        self.check([PIECES - 1])

    def test_a_slow_peer_does_not_hold_the_reader(self):
        # 32 KiB/s: one block takes half a second, and would come last with everything else long there.
        self.client(self.seed(32 * 1024), self.seed(4 * MIB))
        self.order((3, 0, 64), (4, 0, 64), *self.whole(5, 9), waited=2)
        self.assertTrue(self.until(lambda: {3, 4} <= self.finished.keys(), 10))
        self.assertLess(max(self.finished[3], self.finished[4]), 3)

    def test_a_peer_that_comes_late_is_used_when_there_is_nothing_to_read_ahead(self):
        first = self.seed(2 * MIB)
        self.client(first)
        self.order(*self.whole(PIECES - 8, PIECES), waited=8)
        self.assertTrue(self.until(lambda: len(self.blocks) > 20, 10))
        late = self.seed()
        self.connect(late)

        def sent():
            return {p.ip[1]: p.total_download for p in self.handle.get_peer_info()}

        self.ready(2)
        before = sent()
        self.assertTrue(self.until(lambda: set(range(PIECES - 8, PIECES)) <= self.finished.keys(), 15), self.finished)
        since = {port: n - before.get(port, 0) for port, n in sent().items()}
        self.assertGreater(since[late.listen_port()], since[first.listen_port()], (before, since))

    def test_a_peer_that_forgets_our_requests_is_asked_again(self):
        self.client(plain=True)
        self.handle.connect_peer(self.peer(answers=lambda n, seconds: seconds >= 8))
        self.order(*self.whole(2, 4), waited=2)
        self.assertTrue(self.until(lambda: {2, 3} <= self.finished.keys(), 20), len(self.blocks))
        self.check([2, 3])

    def test_what_a_silent_peer_holds_is_asked_of_another(self):
        self.client(plain=True)
        self.handle.connect_peer(self.peer(pace=0.004, answers=lambda n, seconds: n < 100))
        self.order(*self.whole(0, 6), waited=6)
        self.assertTrue(self.until(lambda: len(self.blocks) >= 60, 10))
        self.handle.connect_peer(self.peer(pace=0.004))
        self.assertTrue(self.until(lambda: set(range(6)) <= self.finished.keys(), 6), (len(self.blocks), self.finished))

    def test_a_far_peer_gets_going(self):
        heard = []
        self.client(plain=True)
        self.handle.connect_peer(self.peer(delay=1, far=True, heard=heard))
        self.order(*self.whole(0, 12))
        # Twice as many under way after each round trip. It used to stay at ten.
        self.assertTrue(self.until(lambda: max((held for *_, held in heard), default=0) >= 60, 30), len(self.blocks))

    def test_a_peer_that_was_busy_while_we_connected(self):
        # It took a second to connect, but a block takes 0.1 s from here on. That is a slow peer, not a far one.
        heard = []
        self.client(plain=True)
        self.handle.connect_peer(self.peer(pace=0.1, far=True, heard=heard))
        self.order(*self.whole(0, 12))
        self.assertTrue(self.until(lambda: len(self.blocks) >= 30, 25))
        self.assertLess(max(held for _, _, _, held in heard), 15, heard)  # It used to get 20 at a time.

    def test_a_jump_cancels_what_is_under_way(self):
        heard = []
        self.client(plain=True)
        self.handle.connect_peer(self.peer(pace=0.02, heard=heard))
        self.order(*self.whole(5, 10), waited=2)
        self.assertTrue(self.until(lambda: len(self.blocks) >= 30, 10))
        self.order((20, 0, 64))
        self.until(lambda: False, 0.02)
        here = {block[1:] for block in self.blocks}
        self.until(lambda: False, 0.3)
        asked, cancelled = ({(p, b) for kind, p, b, _ in heard if kind == number and p < 20} for number in (6, 8))
        self.assertGreater(len(cancelled), 5)
        self.assertLessEqual(len(asked - here - cancelled), 1)

    def test_hardly_anything_is_asked_twice(self):
        heard = [], [], []
        self.client(plain=True)
        for pace, notes in zip((0.004, 0.008, 0.016), heard):
            self.handle.connect_peer(self.peer(pace=pace, heard=notes))
        # A reader that goes on: the next MiB is waited for as soon as the first of its blocks is here.
        for first in range(12):
            self.order(*self.whole(first, 16), waited=1)
            self.assertTrue(self.until(lambda: sum(b[1] == first for b in self.blocks) >= 48, 10))
        asked = [note[1:3] for notes in heard for note in notes if note[0] == 6]
        self.assertLess(len(asked) - len(set(asked)), 0.03 * len(set(asked)), (len(asked), len(set(asked))))

    def test_a_slow_peer_reads_ahead_where_it_is_in_time(self):
        heard, ahead, seen = [], [], 0
        self.client(plain=True)
        self.handle.connect_peer(self.peer(pace=0.002))
        self.handle.connect_peer(self.peer(pace=0.2, heard=heard))
        for first in range(24):
            self.order(*self.whole(first), waited=1)
            while not self.until(lambda: sum(b[1] == first for b in self.blocks) >= 48, 0.02):
                self.assertTrue(time.monotonic() - self.began < 20)
                # How far behind the first piece that is waited for are its new requests?
                ahead += [(piece - first) * 64 + block for kind, piece, block, _ in heard[seen:] if kind == 6]
                seen = len(heard)
        ahead = ahead[2:]  # The first ones find out how fast it is.
        self.assertGreater(len(ahead), 5)
        # It takes 0.2 s for a block. The other one does 100 meanwhile.
        self.assertGreater(sorted(ahead)[len(ahead) // 4], 80, ahead)

    def test_nothing_is_asked_the_moment_a_reader_is_satisfied(self):
        heard = []
        self.client(plain=True)
        self.handle.connect_peer(self.peer(pace=0.004, heard=heard))
        self.order(*self.whole(0, 24), waited=3)
        self.assertTrue(self.until(lambda: len(self.blocks) >= 3 * 64, 10))
        before = len(heard)
        self.until(lambda: False, 0.03)
        self.assertLessEqual(len(heard) - before, 1)  # It may be about to jump.
        # It stays. A moment later the read-ahead starts.
        self.until(lambda: False, 0.4)
        self.assertGreater(max(held for *_, held in heard[before:]), 26)

    def test_a_far_peer_does_not_leave_holes(self):
        self.client(plain=True)
        for peer in (self.peer(pace=0.004), self.peer(pace=0.02, delay=0.5)):
            self.handle.connect_peer(peer)
        self.order(*self.whole(0, 16), waited=16)
        self.assertTrue(self.until(lambda: len(self.blocks) >= 700, 10))
        # What has arrived behind the first block that is missing is of no use yet.
        here, first, behind = set(), 0, []
        for _, piece, block in self.blocks:
            here.add(piece * 64 + block)
            while first in here:
                first += 1
            behind.append(len(here) - first)
        behind = behind[100:]  # Before that the peers are new.
        self.assertLess(sum(behind) / len(behind), 8, behind[::20])

    def test_a_peer_that_falls_silent_gets_another_chance(self):
        mute, other = self.seed(3 * MIB), self.seed(3 * MIB)
        self.client(mute, other)
        self.order(*self.whole(0, 4), waited=4)
        self.assertTrue(self.until(lambda: len(self.blocks) > 20, 10))
        mute.apply_settings({'upload_rate_limit': 1})
        silent = self.blocks[-1][0]
        self.assertTrue(self.until(lambda: set(range(4)) <= self.finished.keys(), 12), self.finished)
        self.assertLess(max(self.finished.values()) - silent, 4)
        self.until(lambda: False, 11)
        mute.apply_settings({'upload_rate_limit': 3 * MIB})
        self.until(lambda: False, 1.5)
        other.pause()  # Now everything has to come from the first one.
        self.order(*self.whole(20, 22), waited=2)
        self.assertTrue(self.until(lambda: {20, 21} <= self.finished.keys(), 12), self.finished)

    def test_a_peer_that_sends_garbage_and_one_that_leaves(self):
        leaving, good = self.seed(2 * MIB), self.seed(6 * MIB)
        self.client(self.seed(2 * MIB, garbage=True))
        self.order(*self.whole(0, 6), waited=6)
        # However busy the machine is, the first piece begins with garbage.
        self.assertTrue(self.until(lambda: self.blocks, 15))
        self.connect(leaving)
        self.connect(good)
        self.until(lambda: self.blocks[-1][0] > 1.2, 8)
        leaving.pause()
        self.assertTrue(self.until(lambda: set(range(6)) <= self.finished.keys(), 25),
                        (self.finished, self.failed, len(self.blocks)))
        self.assertTrue(self.failed)
        self.check(range(6))
        # Only the culprit is banned.
        self.assertIn(good.listen_port(), [p.ip[1] for p in self.handle.get_peer_info()])

    def test_a_bad_piece_gets_no_good_peer_banned(self):
        # libtorrent's trust in a peer overflows with the eighth good piece it had a part in. Nobody reads here.
        good = [self.peer(pace=0.002) for _ in range(2)]
        self.client(plain=True)
        self.handle.prioritize_pieces([int(p < 24) for p in range(PIECES)])
        for peer in good:
            self.handle.connect_peer(peer)
        self.assertTrue(self.until(lambda: len(self.finished) == 24, 15))
        self.handle.connect_peer(self.peer(pace=0.005, garbage=True))
        self.ready(3)
        self.handle.prioritize_pieces([int(p < 27) for p in range(PIECES)])
        # Not whether these come: libtorrent lets peers that had a part in a bad piece go on only with pieces nobody else
        # has a part in. When all of them had one, and in the last piece too, it stands still, with and without us.
        self.assertTrue(self.until(lambda: self.failed, 20), self.finished)
        self.until(lambda: False, 1)
        self.assertLessEqual(set(good), {p.ip for p in self.handle.get_peer_info()})

    def test_many_bad_pieces_at_once_get_no_good_peer_banned(self):
        good = [self.peer(pace=0.004) for _ in range(2)]
        bad = self.peer(pace=0.01, garbage=True)
        self.client(plain=True)
        for peer in (*good, bad):
            self.handle.connect_peer(peer)
        self.order(*self.whole(0, 12), waited=12)  # All three have a part in all of them.
        self.assertTrue(self.until(lambda: set(range(12)) <= self.finished.keys(), 40), (self.finished, self.failed))
        self.assertGreater(self.failed, 3)
        self.check(range(12))
        # libtorrent compares the blocks when the piece is there, and then bans who sent the wrong ones.
        self.assertTrue(self.until(lambda: bad not in {p.ip for p in self.handle.get_peer_info()}, 5))
        self.assertLessEqual(set(good), {p.ip for p in self.handle.get_peer_info()})

    def test_a_reader_goes_on_beside_a_peer_that_sends_garbage(self):
        self.client(plain=True)
        for peer in (self.peer(pace=0.004), self.peer(pace=0.004), self.peer(pace=0.01, garbage=True)):
            self.handle.connect_peer(peer)
        self.ready(3)
        times = [time.monotonic()]
        for first in range(12):
            self.order(*self.whole(first, 20), waited=2)
            self.assertTrue(self.until(lambda: first in self.finished, 20), (self.finished, self.failed))
            times.append(time.monotonic())
        self.assertTrue(self.failed)
        # Another peer sends all of a spoilt piece again. That takes a quarter of a second here.
        self.assertLess(max(b - a for a, b in zip(times, times[1:])), 1.2, (self.finished, self.failed))

    def test_the_tracker_hears_the_same_figures(self):
        heard = []

        class Tracker(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                heard.append({key: query.get(key, [''])[0] for key in ('event', 'downloaded', 'uploaded', 'left')})
                self.send_response(200)
                self.end_headers()
                with contextlib.suppress(ConnectionError):  # Nobody waits long for the answer to a goodbye.
                    self.wfile.write(b'd8:intervali1800e5:peers0:e')

            def log_message(self, *args):
                pass

        tracker = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Tracker)
        self.addCleanup(tracker.server_close)
        self.addCleanup(tracker.shutdown)
        threading.Thread(target=tracker.serve_forever, daemon=True).start()
        for native in (False, True):
            heard.clear()
            # The slow peer makes both ask for some blocks twice.
            self.client(self.seed(), self.seed(64 * 1024), native=native)
            self.handle.add_tracker({'url': f'http://127.0.0.1:{tracker.server_port}/announce'})
            if native:
                self.order(*self.whole(), waited=PIECES)
            self.assertTrue(self.until(lambda: self.handle.status().is_seeding, 30), len(self.finished))
            status = self.handle.status()
            self.assertTrue(self.until(lambda: any(h['event'] == 'completed' for h in heard), 10), heard)
            for said in heard:
                if said.pop('event') == 'completed':
                    self.assertEqual(said, {'downloaded': str(len(self.data)), 'uploaded': '0', 'left': '0'})
            # What came twice is counted apart, and the peers are not blamed for it.
            self.assertEqual(status.total_payload_download - status.total_redundant_bytes, len(self.data))
            self.assertEqual(status.total_failed_bytes, 0)
            self.handle = self.session = None
            self.seeds.clear()

    def test_upload_limits_are_used_up(self):
        received = []
        for native in (False, True):
            self.client(self.seed(6 * MIB), self.seed(128 * 1024), native=native)
            if native:
                self.order(*self.whole())
            self.assertTrue(self.until(lambda: self.blocks, 10))
            self.until(lambda: False, 2.7)
            received.append(sum(t < self.blocks[0][0] + 2.6 for t, *_ in self.blocks))
            self.handle = self.session = None
            self.seeds.clear()
        # libtorrent may begin with a burst, and a busy machine may be slower than the limits: 392 blocks a second.
        self.assertGreater(received[1], 0.85 * min(received[0], 2.6 * 392), received)

    def test_libtorrent_looks_at_all_its_peers_when_the_module_gives_up(self):
        """Memory runs out when a peer is asked, and there is none to cancel what another was asked either."""
        self.native, heard = native_module('-DMEMORY_RUNS_OUT'), []
        self.addCleanup(self.native.start_over)
        self.addCleanup(self.native.fail_after, -1, 0)
        self.client(plain=True)
        self.order(*self.whole(PIECES - 1))
        self.handle.connect_peer(self.peer(answers=lambda n, seconds: False))
        self.handle.connect_peer(self.peer(partial=True, heard=heard))  # It has nothing of what is wanted.
        self.ready(2)
        self.until(lambda: False, 0.2)
        self.assertEqual(heard, [])
        self.native.fail_next('request', 1)
        self.handle.connect_peer(self.peer(pace=0.5))
        self.assertTrue(self.until(self.native.failure, 10))
        self.assertTrue(self.until(lambda: heard, 1))

    def test_libtorrent_goes_on_when_nobody_reads(self):
        self.client(self.seed(), self.seed())
        self.order(*self.whole(8, 10))
        self.assertTrue(self.until(lambda: {8, 9} <= self.finished.keys(), 8))
        self.until(lambda: False, 0.3)
        self.assertEqual(self.finished.keys(), {8, 9})
        self.order(waited=0)
        self.assertTrue(self.until(lambda: len(self.finished) == PIECES, 15), len(self.finished))
        self.check(range(PIECES))
        # An order for a torrent that is gone is no error.
        self.session.remove_torrent(self.handle)
        self.order((1, 0, 64))


if __name__ == '__main__':
    unittest.main()
