"""The native scheduler in the real engine: a viewer reads a film, and the peers do what the test tells them.

Skipped without libtorrent, its headers or a compiler.
"""
import collections
import contextlib
import http.server
import itertools
from pathlib import Path
import random
import socket
import struct
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import urllib.parse

try:
    import libtorrent as lt
except ImportError:
    lt = None

from spectre_lt import engine
from spectre_lt.config import Config
from spectre_lt.stream import LtPieceFile
from tests.test_native import headers, native_module
from tests.test_streaming_paths import LocalRPC

KIB, MIB = 1 << 10, 1 << 20
BLOCK = 16 * KIB
CHOKE, UNCHOKE, INTERESTED, NOT_INTERESTED, HAVE, BITFIELD, REQUEST, PIECE, CANCEL, PORT = range(10)
SUGGEST, HAVE_ALL, HAVE_NONE, REJECT, ALLOWED_FAST, EXTENDED = 13, 14, 15, 16, 17, 20


class Film:
    """A torrent with all its bytes."""

    def __init__(self, root, name, files, width, *, hybrid=False, trackers=(), private=False):
        alone = len(files) == 1
        folder = root / name
        folder.mkdir()
        storage = lt.file_storage()
        for path, data in files.items():
            (folder / path).write_bytes(data)
            storage.add_file(path if alone else f'{name}/{path}', len(data))
        v1_only = 1 << 6  # Missing in the Python binding. Without it, padding goes between the files.
        torrent = lt.create_torrent(storage, width, 0 if hybrid else v1_only)
        for tier, tracker in enumerate(trackers):
            torrent.add_tracker(tracker.url, tier)
        torrent.set_priv(private)
        lt.set_piece_hashes(torrent, str(folder if alone else root))
        self.raw = lt.bencode(torrent.generate())
        self.info = lt.torrent_info(self.raw)
        self.width, self.count = width, self.info.num_pieces()
        self.files = [self.info.files().file_path(i).split('/')[-1] for i in range(self.info.files().num_files())]
        data = bytearray(self.info.total_size())
        for i, path in enumerate(self.files):
            if path in files:
                offset = self.info.files().file_offset(i)
                data[offset:offset + len(files[path])] = files[path]
        self.data = bytes(data)

    def bytes(self, path, start, size):
        start += self.info.files().file_offset(self.files.index(path))
        return self.data[start:start + size]

    def block(self, piece, block):
        start = piece * self.width + block * BLOCK
        return self.data[start:min(start + BLOCK, (piece + 1) * self.width, len(self.data))]


class Stranger:
    """A peer that speaks the protocol and otherwise does what it is told.

    `answer(self, piece, block)` decides what to do about each request. By default it sends the block, `pace` seconds
    after the one before. `heard` is what it was told: seconds, message, piece, block. `most` is how many requests it had
    to answer at once: until the block has left, or it was refused or cancelled. When it is `deaf`, every cancel comes
    too late. Without `fast` it cannot refuse a request, and a choke takes them all away.
    """
    count = itertools.count(1)

    def __init__(self, test, film, answer=None, *, pace=0.0, has=None, unchokes=True, reqq=None, tells=True, fast=True,
                 deaf=False, client=b'TS0001', at=None):
        self.film, self.pace, self.has, self.unchokes, self.reqq = film, pace, has, unchokes, reqq
        self.tells, self.fast, self.deaf, self.client = tells, fast, deaf, client
        self.answer = answer or Stranger.give
        self.heard, self.got, self.meetings, self.sent = [], 0, 0, 0
        self.owed, self.most = [], 0
        self.open = threading.Event()  # The engine has unchoked it.
        self.wants = None  # Blocks it asks the engine for, each time one has come.
        self.met = threading.Event()
        self.number = next(self.count)
        self.turn, self.line, self.free = threading.Condition(), collections.deque(), 0.0
        self.server = socket.socket(socket.AF_INET6 if at and ':' in at else socket.AF_INET)
        test.addCleanup(self.server.close)
        self.server.bind((at or f'127.0.{2 + self.number // 250}.{1 + self.number % 250}', 0))
        self.server.listen(8)
        self.address = self.server.getsockname()[:2]
        threading.Thread(target=self._accept, daemon=True).start()

    def visit(self, port):
        """Connects to the engine, instead of waiting for it."""
        connection = socket.create_connection(('127.0.0.1', port), source_address=(self.address[0], 0))
        connection.sendall(self._hello())
        threading.Thread(target=self._serve, args=(connection, True), daemon=True).start()

    def _hello(self):
        features = bytes(5) + bytes([0x10 if self.reqq else 0, 0, 4 if self.fast else 0])
        return (b'\x13BitTorrent protocol' + features + bytes.fromhex(str(self.film.info.info_hash()))
                + b'-%s-%012d' % (self.client, self.number))

    def say(self, message, payload=b'', at=0.0):
        self._put(struct.pack('>IB', 1 + len(payload), message) + payload, at)

    def together(self, *messages):
        """In one go, so that it is all one to whoever reads."""
        self._put(b''.join(struct.pack('>IB', 1, message) for message in messages))

    def tell_reqq(self):
        self.say(EXTENDED, b'\0d1:mde4:reqqi%dee' % self.reqq)

    def give(self, piece, block, *, garbage=False, only=None):
        data = self.film.block(piece, block)
        self.free = max(self.free, time.monotonic()) + self.pace
        self._put(struct.pack('>IBII', 9 + len(data), PIECE, piece, block * BLOCK)
                  + (bytes(len(data)) if garbage else data)[:only], self.free, (piece, block))

    def refuse(self, piece, block):
        self.say(REJECT, struct.pack('>III', piece, block * BLOCK, len(self.film.block(piece, block))))
        self._over((piece, block))

    def ask(self, piece, block):
        self.say(REQUEST, struct.pack('>III', piece, block * BLOCK, len(self.film.block(piece, block))))

    def requests(self):
        return [(piece, block) for _, what, piece, block in list(self.heard) if what == REQUEST]

    def cancels(self):
        return [(piece, block) for _, what, piece, block in list(self.heard) if what == CANCEL]

    def _put(self, data, at=0.0, key=None):
        with self.turn:
            self.line.append((at, data, key))
            self.turn.notify_all()

    def _over(self, key):
        with self.turn, contextlib.suppress(ValueError):
            self.owed.remove(key)

    def _cancelled(self, key):
        with self.turn:
            if self.deaf or key not in self.owed:
                return
            waiting = next((thing for thing in self.line if thing[2] == key), None)
            if waiting:
                self.line.remove(waiting)
        if self.fast:
            self.refuse(*key)
        else:
            self._over(key)

    def _accept(self):
        with contextlib.suppress(OSError):
            while True:
                threading.Thread(target=self._serve, args=(self.server.accept()[0],), daemon=True).start()

    @staticmethod
    def _read(connection, size):
        data = b''
        while len(data) < size:
            more = connection.recv(size - len(data))
            if not more:
                raise ConnectionError
            data += more
        return data

    def _send(self, connection, line):
        with contextlib.suppress(OSError):
            while True:
                with self.turn:
                    while not line or line[0][0] > time.monotonic():
                        self.turn.wait(line[0][0] - time.monotonic() if line else None)
                    _, data, key = line.popleft()
                if data is None:
                    return
                if key:
                    self.sent += 1
                    self._over(key)  # Before the engine can answer it with the next request.
                connection.sendall(data)

    def _serve(self, connection, visiting=False):
        with connection, contextlib.suppress(OSError):
            if self._read(connection, 20) != b'\x13BitTorrent protocol':
                return  # An encrypted hello. libtorrent comes back without.
            self._read(connection, 48)
            line = self.line = collections.deque()
            self.owed.clear()
            if not visiting:
                self._put(self._hello())
            if self.reqq and self.tells:
                self.tell_reqq()
            if self.has is None and self.fast:
                self.say(HAVE_ALL)
            else:
                bits = ''.join('01'[self.has is None or piece in self.has] for piece in range(self.film.count))
                bits += '0' * (-len(bits) % 8)
                self.say(BITFIELD, int(bits, 2).to_bytes(len(bits) // 8, 'big'))
            if self.unchokes:
                self.say(UNCHOKE)
            threading.Thread(target=self._send, args=(connection, line), daemon=True).start()
            self.meetings += 1
            self.met.set()
            try:
                while True:
                    size = int.from_bytes(self._read(connection, 4), 'big')
                    message = self._read(connection, size)
                    if not size:
                        continue
                    what = message[0]
                    if what in (REQUEST, CANCEL):
                        piece, start, _ = struct.unpack('>3I', message[1:])
                        key = piece, start // BLOCK
                        self.heard.append((time.monotonic(), what, *key))
                        if what == REQUEST:
                            with self.turn:
                                self.owed.append(key)
                                self.most = max(self.most, len(self.owed))
                            self.answer(self, *key)
                        else:
                            self._cancelled(key)
                    elif what == PIECE:
                        self.got += size - 9
                        if self.wants:
                            self.ask(*next(self.wants))
                    elif what in (CHOKE, UNCHOKE):
                        (self.open.set if what == UNCHOKE else self.open.clear)()
            finally:
                with self.turn:
                    line.append((0, None, None))
                    self.turn.notify_all()


@unittest.skipUnless(headers(), 'needs libtorrent with its headers, Boost.Python and a C++ compiler')
class NativeEngineTests(unittest.TestCase):
    moments = 0, 1, 5, 20, 60, *range(148, 156), 400, 1000, 2500

    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.root = Path(folder.name)
        cls.native = native_module()
        dice = random.Random(2)
        cls.big = Film(cls.root, 'film', {'film.mkv': dice.randbytes(32 * MIB - 300_000)}, MIB)
        cls.long = Film(cls.root, 'long', {'long.mkv': dice.randbytes(12 * MIB)}, 64 * KIB)
        cls.duo = Film(cls.root, 'duo', {'film.mkv': dice.randbytes(3 * MIB), 'film.srt': dice.randbytes(700_000)},
                       256 * KIB)
        cls.pack = Film(cls.root, 'pack', {f'e{n}.mkv': dice.randbytes(10 * MIB) for n in (1, 2)}, 64 * KIB)
        cls.pads = Film(cls.root, 'pads', {f'p{n}.mkv': dice.randbytes(3 * MIB + 12_345) for n in (1, 2)},
                        256 * KIB, hybrid=True)
        # Like an image of a disk. A film has no such blocks.
        blank = bytearray(dice.randbytes(4 * MIB))
        for block in (1, 3, 70):
            blank[block * BLOCK:(block + 1) * BLOCK] = bytes(BLOCK)
        cls.blank = Film(cls.root, 'blank', {'blank.mkv': bytes(blank)}, MIB)
        cls.empty = Film(cls.root, 'empty', {'empty.img': dice.randbytes(1_500_000) + bytes(6 * MIB) + dice.randbytes(MIB)}, MIB)

    def start(self, film, *peers, file_index=0, limits=False, native=True, before=lambda: None, home=None,
              on_complete=None, **settings):
        """An engine that has claimed the film and knows these peers. `before` is called when there is no torrent yet,
        except for those of an earlier engine with the same `home`."""
        if home is None:
            folder = tempfile.TemporaryDirectory(dir=self.root)
            self.addCleanup(folder.cleanup)
            home = folder.name
        config = Config(*(Path(home) / name for name in ('state', 'data', 'tmp', 'sock')),
                        listen_interfaces='127.0.0.1:0', network_mode='ethernet', enable_dht=False, enable_lsd=False,
                        native_scheduler=native)
        self.orders, self.readers = [], []

        def read_order(handle, ranges, waited):
            self.orders.append((list(ranges), waited))
            self.native.read_order(handle, ranges, waited)

        module = patch.object(engine, '_swarm', SimpleNamespace(
            attach=self.native.attach, read_order=read_order, failure=self.native.failure, give_up=self.native.give_up,
            partial_pieces=self.native.partial_pieces, agreed=self.native.agreed))
        module.start()
        self.addCleanup(module.stop)
        self.engine = engine.LtEngine(config, apply_loopback_rate_limit=limits, on_complete=on_complete, extra_settings={
            'out_enc_policy': 2, 'allow_multiple_connections_per_ip': True, **settings})
        self.addCleanup(self.engine.shutdown)
        self.assertEqual(self.engine.direct, native)
        self.film = film
        before()
        self.hash = self.engine.claim(film.raw, file_index=file_index)['hash']
        self.mt = self.engine._lookup_mt(self.hash)
        self.meet(*peers)

    def meet(self, *peers):
        for peer in peers:
            self.mt.handle.connect_peer(peer.address)

    def viewer(self, *, file_index=0, verified=True):
        reader = LtPieceFile(self.hash, file_index=file_index, rpc_client=LocalRPC(self.engine), verified=verified)
        reader.start()
        self.addCleanup(reader.close)
        self.readers.append(reader)
        return reader

    def tracker(self):
        """A list of all events that a tracker hears of. Its address is `url`."""
        class Heard(list):
            url = None

        heard = Heard()

        class Tracker(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                heard.append(urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get('event', [''])[0])
                self.send_response(200)
                self.end_headers()
                with contextlib.suppress(ConnectionError):
                    self.wfile.write(b'd8:intervali1800e5:peers0:e')

            def log_message(self, *_):
                pass

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Tracker)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        heard.url = f'http://127.0.0.1:{server.server_port}/announce'
        return heard

    def alerts(self):
        """The names of all alerts from now on, with the state in those about one."""
        session, said = self.engine.session, []

        class Watched:
            def __getattr__(self, name):
                return getattr(session, name)

            def pop_alerts(self):
                alerts = session.pop_alerts()
                said.extend(f'{type(a).__name__} {getattr(a, "state", "")}' for a in alerts)
                return alerts

        self.engine.session = Watched()
        return said

    def read(self, reader, start, size, seconds):
        """Read this much of a file, in this time at most. Returns how long it took."""
        began = time.monotonic()
        try:
            data = reader.read(start, size, cancelled=lambda: time.monotonic() > began + seconds)
        except InterruptedError:
            self.fail(f'{size} bytes at {start} did not come within {seconds} s')
        self.assertEqual(bytes(data), self.film.bytes(self.film.files[reader.file_index], start, size))
        return time.monotonic() - began

    def until(self, done, seconds, message=None):
        limit = time.monotonic() + seconds
        while not done():
            self.assertLess(time.monotonic(), limit, message)
            time.sleep(0.02)

    def connected(self):
        return {peer.ip for peer in self.mt.handle.get_peer_info()}

    def test_a_peer_that_comes_to_us(self):
        self.start(self.big)
        viewer, peer = self.viewer(), Stranger(self, self.big, pace=0.001)
        peer.visit(self.engine.session.listen_port())
        self.read(viewer, 0, 2 * MIB, 10)
        self.read(viewer, 20 * MIB, 2 * MIB, 10)

    # ---- Peers that do not do what they are asked

    def test_a_peer_that_refuses_is_not_asked_over_and_over(self):
        ways = {'one by one': lambda peer, *which: peer.refuse(*which),
                'by a choke': lambda peer, *_: peer.together(CHOKE, UNCHOKE)}
        for way, no in ways.items():
            with self.subTest(way):
                def answer(peer, piece, block, no=no):
                    if len(peer.requests()) <= 8:
                        peer.give(piece, block)
                    else:
                        no(peer, piece, block)

                rude, honest = Stranger(self, self.big, answer), Stranger(self, self.big, pace=0.004)
                self.start(self.big, rude)
                viewer = self.viewer()
                self.until(lambda: len(rude.requests()) > 8, 10)
                self.meet(honest)
                self.read(viewer, 0, 3 * MIB, 8)
                # It kept the network thread busy with nothing else: a request, a refusal, the same request.
                self.assertLess(len(rude.requests()), 100)
                self.assertLess(self.native.look(self.mt.handle).get('cancelled', 0), 300)

    def test_a_swarm_that_refuses_for_a_while_is_asked_again(self):
        def answer(peer, piece, block):
            (peer.give if time.monotonic() > began + 1.5 else peer.refuse)(piece, block)

        began = time.monotonic()
        self.start(self.big, *(Stranger(self, self.big, answer) for _ in range(2)))
        self.read(self.viewer(), 0, MIB, 10)

    def test_a_request_that_gets_lost_does_not_hold_the_reader(self):
        # It answers everything after it, so it does not look like a peer that has gone silent.
        for alone in (False, True):
            with self.subTest(alone=alone):
                lost = []

                def answer(peer, piece, block, lost=lost):
                    if (piece, block) == (0, 20) and not lost:
                        lost.append(time.monotonic())
                    else:
                        peer.give(piece, block)

                self.start(self.big, Stranger(self, self.big, answer, pace=0.03))
                viewer = self.viewer()
                self.until(lambda: lost, 10)
                if not alone:
                    self.meet(Stranger(self, self.big, pace=0.01))
                self.assertLess(self.read(viewer, 0, MIB, 20), 8 if alone else 5)

    def test_a_block_that_a_peer_has_lost_goes_to_another(self):
        # Also when that peer is by far the fastest.
        def answer(peer, piece, block):
            if (piece, block) != (0, 20):
                peer.give(piece, block)

        careless, honest = Stranger(self, self.big, answer, pace=0.004), Stranger(self, self.big, pace=0.03)
        self.start(self.big, careless)
        viewer = self.viewer()
        self.until(lambda: (0, 20) in careless.requests(), 10)
        self.meet(honest)
        self.read(viewer, 0, MIB, 10)
        self.assertEqual(careless.requests().count((0, 20)), 1)

    def test_two_silent_peers_do_not_lock_a_block(self):
        def answer(peer, piece, block):
            if block < 40:
                peer.give(piece, block)

        # The first one has all the rest of the piece when it falls silent. The second takes over the first late block.
        first = Stranger(self, self.big, answer, pace=0.002, has={0})
        second = Stranger(self, self.big, lambda *_: None, has={0})
        self.start(self.big, first)
        viewer = self.viewer()
        self.until(lambda: (0, 63) in first.requests(), 10)
        self.meet(second)
        self.until(lambda: (0, 40) in second.requests(), 10)
        self.meet(Stranger(self, self.big, pace=0.002))
        self.assertLess(self.read(viewer, 0, MIB, 15), 5)

    def test_a_late_block_is_rescued_although_another_viewer_waits_in_vain(self):
        # The piece the second viewer is stopped at has no source at all.
        def answer(peer, piece, block):
            if block != 63:
                peer.give(piece, block)

        silent = Stranger(self, self.big, answer, pace=0.002, has={0})
        self.start(self.big, silent)
        first, second = self.viewer(), self.viewer()
        gone = threading.Event()
        self.addCleanup(gone.set)

        def wait():
            with contextlib.suppress(InterruptedError):
                second.read(MIB, MIB, cancelled=gone.is_set)

        threading.Thread(target=wait, daemon=True).start()
        self.until(lambda: any(piece == 1 for ranges, count in self.orders for piece, _, _ in ranges[:count]), 5)
        threading.Thread(target=lambda: self.until(lambda: (0, 63) in silent.requests(), 10) or self.meet(
            Stranger(self, self.big, pace=0.002, has={0})), daemon=True).start()
        self.assertLess(self.read(first, 0, MIB, 15), 5)

    def test_a_silent_peer_is_told_so_and_gets_another_chance(self):
        # It is the only one there is.
        began = time.monotonic()
        mute = Stranger(self, self.big, lambda peer, piece, block: (
            peer.give(piece, block) if time.monotonic() > began + 9 else None))
        self.start(self.big, mute)
        self.read(self.viewer(), 0, MIB, 25)
        first = mute.requests()[0]
        self.assertIn(first, [(piece, block) for _, what, piece, block in mute.heard if what == CANCEL])
        self.assertGreater(mute.requests().count(first), 1)

    def test_a_block_that_is_arriving_is_not_cancelled(self):
        """It is too late for that. And libtorrent takes a cancelled block off the list of a peer that cannot refuse: it threw
        away what still came of it, and counted it as under way for ever."""
        for fast in (True, False):
            with self.subTest(fast=fast):
                half = threading.Event()

                def answer(peer, piece, block):
                    if half.is_set():
                        return peer.give(piece, block)
                    data = self.big.block(piece, block)
                    message = struct.pack('>IBII', 9 + len(data), PIECE, piece, block * BLOCK) + data
                    peer._put(message[:9000], key=(piece, block))
                    peer._put(message[9000:], time.monotonic() + 0.6)
                    half.set()

                peer = Stranger(self, self.big, answer, pace=0.002, fast=fast, unchokes=False)
                self.start(self.big, peer)
                handle = self.mt.handle
                self.until(lambda: peer.met.is_set(), 5)
                self.native.read_order(handle, [(8, 0, 64)], 1)
                time.sleep(0.2)
                peer.say(UNCHOKE)
                self.assertTrue(half.wait(5))
                time.sleep(0.2)
                self.native.read_order(handle, [(20, 0, 64)], 1)
                self.until(lambda: handle.have_piece(20), 10)
                handle.prioritize_pieces([0] * self.big.count)
                self.native.read_order(handle, [], 0)
                self.until(lambda: not peer.owed, 5)
                time.sleep(0.3)
                self.assertEqual((handle.status().total_redundant_bytes, [p.queue_bytes for p in handle.get_peer_info()]), (0, [0]))
                self.assertNotIn(peer.requests()[0], peer.cancels())
                self.engine.shutdown()

    def test_a_second_request_for_a_block_is_cancelled_when_the_first_is_answered(self):
        """The viewer has jumped away and come back while the block was arriving."""
        block, half, again = (8, 0), threading.Event(), threading.Event()

        def answer(peer, *what):
            if what != block:
                return peer.give(*what)
            if half.is_set():
                peer.free = time.monotonic() + 3
                again.set()
                return peer.give(*what)
            data = self.big.block(*what)
            message = struct.pack('>IBII', 9 + len(data), PIECE, *block) + data
            peer._put(message[:9000], key=what)
            peer._put(message[9000:], time.monotonic() + 1.5)
            half.set()

        peer = Stranger(self, self.big, answer, pace=0.002)
        self.start(self.big, peer)
        handle = self.mt.handle
        for piece in (2, 8, 20, 8):
            self.native.read_order(handle, [(piece, 0, 64)], 1)
            if piece == 2:
                self.until(lambda: handle.have_piece(2), 10)
            else:
                self.assertTrue(half.wait(5))
                time.sleep(0.1)
        self.assertTrue(again.wait(5))
        self.until(lambda: handle.have_piece(8), 10)
        self.assertEqual((peer.requests().count(block), peer.cancels().count(block)), (2, 1))
        time.sleep(1)
        self.assertEqual(handle.status().total_redundant_bytes, 0)

    def test_a_peer_that_takes_two_requests_never_has_more(self):
        def order(*pieces):
            self.native.read_order(self.mt.handle, [(piece, 0, 64) for piece in pieces], 1)

        for fast, deaf in itertools.product((True, False), repeat=2):
            with self.subTest(fast=fast, deaf=deaf):
                peer = Stranger(self, self.big, pace=0.03, reqq=2, fast=fast, deaf=deaf)
                self.start(self.big)
                self.mt.handle.clear_piece_deadlines()  # libtorrent sends requests for those beyond any limit.
                order(3)
                self.meet(peer)  # Only now, for the same reason.
                # A viewer reads on, jumps, leaves, comes back and leaves again.
                for pieces, count in (((3, 4, 5), 70), ((9, 10), 70), ((), 20), ((20,), 20), ((), 20)):
                    order(*pieces)
                    before = len(peer.requests())
                    self.until(lambda: len(peer.requests()) > before + count, 15)
                self.assertLessEqual(peer.most, 2)

    def test_bitcomet_gets_no_more_requests_than_libtorrent_gives_it(self):
        peer = Stranger(self, self.big, pace=0.0005, client=b'BC0210')
        self.start(self.big)
        viewer = self.viewer()
        self.until(lambda: self.orders and self.orders[-1][0], 5)
        self.meet(peer)
        self.read(viewer, 0, 16 * MIB, 20)
        self.assertLessEqual(peer.most, 50)

    def test_a_peer_that_tells_late_how_many_requests_it_takes(self):
        # Until its first block is here it has a single one.
        def answer(peer, piece, block):
            if len(peer.requests()) == 1:
                peer.tell_reqq()
            peer.give(piece, block)

        peer = Stranger(self, self.big, answer, pace=0.01, reqq=2, tells=False)
        self.start(self.big)
        viewer = self.viewer()
        self.until(lambda: self.orders and self.orders[-1][0], 5)
        self.meet(peer)
        self.read(viewer, 0, 512 * KIB, 10)
        self.assertLessEqual(peer.most, 2)

    def test_after_a_choke_a_peer_may_still_have_to_answer(self):
        # With the fast extension it refuses each request, or sends the block. Without, there is nothing left to answer.
        for fast in (True, False):
            with self.subTest(fast=fast):
                peer = Stranger(self, self.big, lambda *_: None, fast=fast, deaf=True)
                self.start(self.big)
                self.native.read_order(self.mt.handle, [(5, 0, 64)], 1)
                self.meet(peer)
                self.until(peer.requests, 10)
                self.native.read_order(self.mt.handle, [(9, 0, 64)], 1)  # A jump: one is cancelled, one under way.
                self.until(lambda: len(peer.requests()) == 2, 2)
                peer.say(CHOKE)
                self.until(lambda: not self.native.look(self.mt.handle)['ours'], 2)
                self.assertEqual(self.native.look(self.mt.handle)['cancelled'], 2 if fast else 0)
                self.assertEqual(peer.cancels(), peer.requests()[:1])
                if fast:
                    for request in peer.requests():
                        peer.refuse(*request)
                    self.until(lambda: not self.native.look(self.mt.handle)['cancelled'], 1)

    # ---- Peers that send wrong bytes

    def convicted(self, bad, good, size=4 * MIB):
        """The film is read, the bad peer is gone, and the good ones are still there."""
        self.start(self.big)
        viewer = self.viewer()
        self.until(lambda: self.orders and self.orders[-1][0], 5)
        self.meet(bad, *good)  # Only now, or libtorrent would have dealt with it before anybody reads.
        self.read(viewer, 0, size, 25)
        self.until(lambda: bad.address not in self.connected(), 15, 'the bad peer is still there')
        self.assertLessEqual({peer.address for peer in good}, self.connected())

    def spoiler(self, leave):
        """A peer that is faster than all others and spoils the first piece again and again.

        It spoils one block, always the same, and leaves what comes after it to somebody else. So two have a part in
        every try, which convicts nobody. The rest of the film it sends as it should."""
        chosen = []

        def answer(peer, piece, block):
            chosen.extend([block] * (not piece and not chosen))
            if piece or block <= chosen[0]:
                peer.give(piece, block, garbage=not piece and block == chosen[0])
            if not piece and block == chosen[0]:
                leave(peer)

        return Stranger(self, self.big, answer, pace=0.0005)

    def test_a_bad_peer_that_is_faster_and_chokes_after_its_wrong_block(self):
        def choke(peer):
            peer.say(CHOKE)
            peer.say(UNCHOKE, at=time.monotonic() + 0.05)

        for number in (2, 1):
            with self.subTest(good=number):
                self.convicted(self.spoiler(choke), [Stranger(self, self.big, pace=0.02) for _ in range(number)], 2 * MIB)

    def test_a_bad_peer_that_is_faster_and_falls_silent_after_its_wrong_block(self):
        def pause(peer):
            peer.free = time.monotonic() + 1

        # About the rest of the piece only, or about everything for a second: long enough for others to take over, and too
        # short to be sent to rest for it.
        for leave, pace in ((lambda _: None, 0.006), (pause, 0.02)):
            for number in (2, 1):
                with self.subTest(good=number, pauses=leave is pause):
                    self.convicted(self.spoiler(leave), [Stranger(self, self.big, pace=pace) for _ in range(number)], 2 * MIB)

    def test_a_bad_peer_that_spoils_one_block_of_each_piece(self):
        for pace, what in ((0.012, 'slower than the good ones'), (0.001, 'faster than the good ones')):
            for number in (1, 2):
                with self.subTest(what, good=number):
                    chosen = {}

                    def answer(peer, piece, block):
                        peer.give(piece, block, garbage=chosen.setdefault(piece, block) == block)

                    self.convicted(Stranger(self, self.big, answer, pace=pace),
                                   [Stranger(self, self.big, pace=0.004) for _ in range(number)])

    def test_a_viewer_never_sees_the_hole_in_the_file_of_a_peer(self):
        """Such a peer sends zeros. Who does not wait for the hash gets what comes before them, and then the right block."""
        holes = []

        def answer(peer, piece, block):
            holes.extend([piece] * (block == 40))
            peer.give(piece, block, garbage=block == 40)

        self.start(self.big, Stranger(self, self.big, answer, pace=0.002), Stranger(self, self.big, pace=0.004))
        viewer = self.viewer(verified=False)
        self.read(viewer, 0, 8 * MIB, 40)
        self.assertTrue(holes)
        self.assertTrue(viewer.early)

    # ---- Blocks of nothing but zeros

    def unhashed(self, *more, **how):
        """Peers that all keep back the end of the first piece. So its hash has to wait, and blocks of zeros need two that agree."""
        def answer(peer, piece, block):
            if (piece, block) != (0, 63):
                peer.give(piece, block)

        return [Stranger(self, self.blank, answer, pace=0.001, **how), *more]

    def waits_for_the_hash(self, viewer, block, seconds=1.2):
        """This reader does not get this block of the first piece in that time, but the engine wants the whole piece by then."""
        limit = time.monotonic() + seconds
        with self.assertRaises(InterruptedError):
            viewer.read(block * BLOCK, BLOCK, cancelled=lambda: time.monotonic() > limit)
        self.assertIn(0, self.mt.proof_only)

    def test_a_block_of_zeros_is_read_when_two_peers_send_it(self):
        peers = self.unhashed() + self.unhashed() + self.unhashed()
        self.start(self.blank, *peers)
        self.read(self.viewer(verified=False), 0, 512 * KIB, 5)
        self.assertFalse(self.mt.proof_only)
        for block in (1, 3):
            self.assertIn(sum(peer.requests().count((0, block)) for peer in peers), (2, 3))

    def test_only_a_reader_who_is_stopped_at_a_block_of_zeros_has_it_asked_again(self):
        peers = [Stranger(self, self.empty, pace=0.001) for _ in range(3)]
        self.start(self.empty, *peers)
        self.read(self.viewer(verified=False), 0, MIB, 5)  # It stays, and reads no further.
        self.read(self.viewer(), MIB, 5 * MIB, 10)
        self.assertLess(sum(1 for peer in peers for piece, _ in peer.requests() if 1 <= piece < 6), 5 * 64 * 1.1)

    def test_many_blocks_of_zeros_are_not_asked_again(self):
        peers = [Stranger(self, self.empty, pace=0.001) for _ in range(3)]
        self.start(self.empty, *peers)
        size = len(self.empty.data)
        self.read(self.viewer(verified=False), 0, size, 15)
        self.assertLess(sum(len(peer.requests()) for peer in peers), size / BLOCK * 1.1)

    def test_a_block_of_zeros_that_nobody_else_can_confirm_waits_for_its_hash_at_once(self):
        first, = self.unhashed()
        for at in ((), (first.address[0],), ('::1',)):  # Nobody else, another client in the same home, or the same one by IPv6.
            with self.subTest(at):
                others = [peer for where in at for peer in self.unhashed(at=where)]
                self.start(self.blank, first, *others)
                viewer = self.viewer(verified=False)
                self.read(viewer, 0, BLOCK, 5)
                self.waits_for_the_hash(viewer, 1)
                first.give(0, 63)
                self.read(viewer, BLOCK, 4 * BLOCK, 5)
                self.assertTrue(all(other.requests() for other in others))
                self.engine.shutdown()

    def fetched_by_nobody(self, *peers):
        """The first piece is here except for its end, and came while nobody read. So the plugin did not see from whom."""
        self.start(self.blank, *peers)
        self.until(lambda: len({b for peer in peers for p, b in peer.requests() if not p}) == 64, 5)
        self.until(lambda: sum(peer.sent for peer in peers) >= 63, 5)
        time.sleep(0.2)

    def test_two_peers_confirm_a_block_of_zeros_that_came_when_nobody_was_looking(self):
        self.fetched_by_nobody(*self.unhashed())
        others = self.unhashed() + self.unhashed()
        self.meet(*others)
        self.assertTrue(all(peer.met.wait(5) for peer in others))
        time.sleep(0.2)
        self.assertLess(self.read(self.viewer(verified=False), 0, 512 * KIB, 5), 2)
        self.assertFalse(self.mt.proof_only)

    def test_who_may_have_sent_the_zeros_does_not_confirm_them(self):
        def lie(peer, piece, block):
            if (piece, block) != (0, 63):
                peer.give(piece, block, garbage=(piece, block) == (0, 5))

        liar = Stranger(self, self.blank, lie, pace=0.001)
        self.fetched_by_nobody(liar)
        self.waits_for_the_hash(self.viewer(verified=False), 5)
        self.assertEqual(liar.requests().count((0, 5)), 2)

    def test_who_comes_back_to_a_block_of_zeros_waits_for_an_answer_again(self):
        def silent(peer, piece, block):
            if block not in (1, 3, 63):
                peer.give(piece, block)

        others = [Stranger(self, self.blank, silent, has={0}) for _ in range(2)]
        self.start(self.blank, *self.unhashed(), *others)
        viewer = self.viewer(verified=False)
        self.read(viewer, 0, BLOCK, 5)
        limit = time.monotonic() + 0.3
        with self.assertRaises(InterruptedError):
            viewer.read(BLOCK, BLOCK, cancelled=lambda: time.monotonic() > limit)
        time.sleep(1.7)
        self.assertNotIn(0, self.mt.proof_only)

        def speak():
            for other in others:
                if (0, 1) in other.requests():
                    other.give(0, 1)

        later = threading.Timer(0.3, speak)
        later.start()
        self.addCleanup(later.join)
        self.read(viewer, BLOCK, BLOCK, 3)
        self.assertNotIn(0, self.mt.proof_only)

    def test_readers_who_are_stopped_at_different_blocks_of_zeros_do_not_hold_each_other_up(self):
        def silent(*blocks):
            def answer(peer, piece, block):
                if (piece, block) not in ((0, 63), (1, 63), *blocks):
                    peer.give(piece, block)
            return answer

        # Nobody can tell about the hash of two pieces, and nobody else about their blocks of zeros.
        first = Stranger(self, self.blank, silent(), pace=0.001)
        others = [Stranger(self, self.blank, silent((0, 1), (0, 3), (1, 6)), pace=0.03) for _ in range(2)]
        self.start(self.blank, first, *others)
        viewers = self.viewer(verified=False), self.viewer(verified=False)
        self.read(viewers[0], 0, BLOCK, 5)
        self.read(viewers[1], MIB, 6 * BLOCK, 5)
        began = time.monotonic()
        for viewer, at in zip(viewers, (BLOCK, MIB + 6 * BLOCK)):
            def read(viewer=viewer, at=at):
                with contextlib.suppress(InterruptedError):
                    viewer.read(at, BLOCK, cancelled=lambda: time.monotonic() > began + 5)
            reader = threading.Thread(target=read)
            reader.start()
            self.addCleanup(reader.join)
        self.until(lambda: {0, 1} <= self.mt.proof_only, 3.5)

    def test_an_opinion_that_does_not_come_is_asked_of_another(self):
        def refuse(peer, piece, block):
            if (piece, block) in ((0, 1), (0, 3)):
                peer.refuse(piece, block)
            elif (piece, block) != (0, 63):
                peer.give(piece, block)

        def ignore(peer, piece, block):
            if (piece, block) not in ((0, 1), (0, 3), (0, 63)):
                peer.give(piece, block)

        for reluctant in (refuse, ignore):
            with self.subTest(reluctant=reluctant.__name__):
                others = [Stranger(self, self.blank, reluctant, pace=0.001) for _ in range(2)]
                slow = [Stranger(self, self.blank, peer.answer, pace=0.03) for peer in self.unhashed() + self.unhashed()]
                self.start(self.blank, *others, *slow)
                self.read(self.viewer(verified=False), 0, 512 * KIB, 8)
                self.assertFalse(self.mt.proof_only)
                self.engine.shutdown()

    def test_zeros_of_an_attempt_that_failed_are_not_read_when_the_next_one_passes(self):
        asked, silent = threading.Event(), []  # Another peer has been, but at first it keeps its opinion to itself.

        def lie_once(peer, piece, block):
            if (piece, block) != (0, 63) or asked.is_set():  # The hash has to wait until the reader does.
                peer.give(piece, block, garbage=(piece, block) == (0, 5) and not asked.is_set())

        def keep_silent(peer, piece, block):
            if (piece, block) == (0, 63) and not asked.is_set():
                return
            if (piece, block) != (0, 5) or peer in silent:
                peer.give(piece, block)
                return
            silent.append(peer)
            if not asked.is_set():
                asked.set()
                for one in (first, *others):
                    if (0, 63) in one.requests():
                        one.give(0, 63)

        def agreed(*stopped):
            """The reader has the zeros in its hands. From now on the others can be asked."""
            for other in others:
                other.say(UNCHOKE)
            time.sleep(0.2)
            return plain(*stopped)

        first = Stranger(self, self.blank, lie_once, pace=0.001)
        others = [Stranger(self, self.blank, keep_silent, has={0}, unchokes=False) for _ in range(2)]
        self.start(self.blank)
        viewer, plain = self.viewer(verified=False), self.engine._agreed
        self.until(lambda: any(ranges for ranges, _ in self.orders), 5)  # So that the plugin sees who sends what.
        self.meet(first, *others)
        self.assertTrue(all(other.met.wait(5) for other in others))
        # The engine hears of the failure too, but that may take longer than the next attempt. Here it never does.
        with patch.object(self.engine, '_agreed', agreed), patch.object(self.engine, '_on_hash_failed'):
            self.read(viewer, 5 * BLOCK, 4 * BLOCK, 8)
        self.assertEqual(len(silent), 2)
        self.assertEqual(self.mt.handle.status().total_failed_bytes, MIB)

    def test_an_opinion_may_come_after_the_piece_has_passed(self):
        late = []

        def answer(peer, piece, block):
            if piece == 0 and block in (1, 3):
                late.append((peer, block))
            else:
                peer.give(piece, block)

        others = [Stranger(self, self.blank, answer, pace=0.02, deaf=True) for _ in range(2)]
        self.start(self.blank, Stranger(self, self.blank, pace=0.001), *others)
        viewer = self.viewer(verified=False)
        self.assertLess(self.read(viewer, 0, MIB, 5), 2)
        self.assertTrue(late)
        for peer, block in late:
            peer.give(0, block)
        self.read(viewer, MIB, 3 * MIB, 10)
        self.until(lambda: self.mt.handle.status().total_redundant_bytes >= len(late) * BLOCK, 5)
        self.assertEqual(self.mt.handle.status().total_failed_bytes, 0)
        self.assertLessEqual({peer.address for peer in others}, self.connected())
        self.assertTrue(self.engine.direct)

    def test_a_block_that_its_peer_breaks_off_is_not_read(self):
        for native in (True, False):
            with self.subTest(native=native):
                broken = []

                def lose_the_rest(peer, piece, block, broken=broken):
                    if (piece, block) != (0, 20) or broken:
                        peer.give(piece, block)
                        return
                    # And on with the next one. The engine takes that for the rest of this one, and then nothing makes sense.
                    broken.append(peer)
                    peer.give(piece, block, only=5000)
                    self.meet(Stranger(self, self.big, pace=0.005))

                self.start(self.big, Stranger(self, self.big, lose_the_rest, pace=0.001), native=native)
                self.read(self.viewer(verified=False), 0, 2 * MIB, 20)
                self.assertTrue(broken)
                self.assertIn(0, self.mt.proof_only)
                self.engine.shutdown()

    def test_a_good_peer_may_be_late_with_a_block_whatever_has_happened_since(self):
        # The piece has been spoilt by somebody else meanwhile. Whoever sends blocks of it uncalled for looks suspicious.
        def order(*pieces):
            self.native.read_order(self.mt.handle, [(piece, 0, 64) for piece in pieces], 1)

        def choke(late):  # Or else it is asked for the block once more.
            late.say(CHOKE)
            self.until(lambda: all(peer.flags & lt.peer_info.remote_choked for peer in self.mt.handle.get_peer_info()), 5)

        def the_viewer_has_left_and_come_back(late):
            order(5)
            self.until(late.requests, 10)
            order()
            self.until(late.cancels, 5)
            choke(late)
            return late.cancels()[0]

        def libtorrent_has_cancelled_it(late):
            self.until(late.requests, 10)
            piece, block = late.requests()[0]
            self.mt.handle.clear_piece_deadlines()
            self.mt.handle.set_piece_deadline(31 if piece != 31 else 30, 0)
            self.until(lambda: (piece, block) in late.cancels(), 5)
            choke(late)
            return piece, block

        def it_has_choked_us_but_allowed_this_piece(late):
            self.assertTrue(late.met.wait(10))
            late.say(ALLOWED_FAST, struct.pack('>I', 4))  # One of those that the engine wants before anybody reads.
            self.until(late.requests, 10)
            late.say(CHOKE)
            time.sleep(0.1)
            return late.requests()[0]

        def spoil(peer, piece, block):
            peer.give(piece, block, garbage=True)
            peer.say(CHOKE)

        def answer(peer, piece, block):
            if (piece, block) == asked and self.mt.handle.status().total_failed_bytes:
                missed.set()  # In the second try this one is left to the late peer.
            else:
                peer.give(piece, block)

        for what in (the_viewer_has_left_and_come_back, libtorrent_has_cancelled_it,
                     it_has_choked_us_but_allowed_this_piece):
            with self.subTest(what.__name__):
                late = Stranger(self, self.big, lambda *_: None, deaf=True, unchokes='allowed' not in what.__name__)
                self.start(self.big, late)
                asked, missed = what(late), threading.Event()
                order(asked[0])
                self.meet(Stranger(self, self.big, spoil, has={asked[0]}), Stranger(self, self.big, answer, pace=0.004))
                self.assertTrue(missed.wait(10))
                late.give(*asked)
                self.until(lambda: self.mt.handle.have_piece(asked[0]), 10)
                time.sleep(0.2)
                self.assertIn(late.address, self.connected())
                self.assertEqual(late.meetings, 1)

    def test_a_good_peer_may_be_late_with_a_block_of_a_piece_that_has_failed_twice(self):
        late, good = Stranger(self, self.big, lambda *_: None, deaf=True), Stranger(self, self.big, pace=0.02)
        self.start(self.big)
        viewer = self.viewer()
        self.until(lambda: self.orders and self.orders[-1][0], 5)
        self.meet(late)
        self.until(late.requests, 10)
        self.meet(self.spoiler(lambda _: None), good)
        reading = threading.Thread(target=self.read, args=(viewer, 0, MIB, 25))
        reading.start()
        self.until(lambda: self.mt.handle.status().total_failed_bytes >= 2 * MIB, 15)
        late.give(*late.requests()[0])
        reading.join()
        self.assertTrue(self.mt.handle.have_piece(0))
        self.assertIn(late.address, self.connected())
        self.assertEqual(late.meetings, 1)

    def test_a_late_block_is_not_held_against_a_peer_that_was_late_before(self):
        """It has had a part in two failed tries without having been asked. Then it is asked, chokes us, and sends the block."""
        spoils = threading.Event()
        spoils.set()
        spoiler = Stranger(self, self.big, lambda peer, piece, block: spoils.is_set() and block != 7 and peer.give(
            piece, block, garbage=True), pace=0.002, has={0})

        def answer(peer, piece, block):
            first = not piece and [asked for asked, _ in peer.requests()].count(0) == 1
            if first:
                peer.say(CHOKE)
            peer.give(piece, block)
            if first:
                peer.say(UNCHOKE)

        honest = Stranger(self, self.big, answer, pace=0.002, unchokes=False)
        self.start(self.big, spoiler, honest)
        viewer, handle = self.viewer(), self.mt.handle
        reading = threading.Thread(target=self.read, args=(viewer, 0, MIB, 30))
        reading.start()
        for tries in (1, 2):
            self.until(lambda: spoiler.sent >= 63 * tries, 15)
            honest.give(0, 7)
            self.until(lambda: handle.status().total_failed_bytes >= tries * MIB, 5)
        spoils.clear()
        spoiler.say(CHOKE)
        honest.say(UNCHOKE)
        reading.join()
        self.assertTrue(handle.have_piece(0))
        self.assertEqual((honest.meetings, honest.address in self.connected()), (1, True))

    def test_a_good_peer_that_is_late_with_a_second_try_stays(self):
        def spoil(peer, piece, block):
            peer.give(piece, block, garbage=True)
            peer.say(CHOKE)

        def answer(peer, piece, block):
            if piece or (piece, block) not in peer.requests()[:-1]:
                peer.give(piece, block)
                return
            # The second try, which it gets alone. It falls silent for longer than an answer to a cancel is expected.
            held.append((piece, block))
            if len(held) == 1:
                threading.Timer(4, lambda: [peer.give(*block) for block in held]).start()

        held = []
        bad = Stranger(self, self.big, spoil, has={0})
        good = Stranger(self, self.big, answer, pace=0.002, deaf=True)
        slow = Stranger(self, self.big, pace=0.15, has={0})
        self.start(self.big, bad)
        viewer = self.viewer()
        self.until(bad.requests, 10)
        self.meet(good, slow)
        self.assertLess(self.read(viewer, 0, MIB, 15), 8)
        self.assertTrue(held)
        self.assertEqual(good.meetings, 1)

    def test_a_good_peer_that_is_late_every_time_stays(self):
        # Two bad ones, one after the other, send a wrong block of each try before the good one gets to it. That is
        # cancelled too late, and the good one's block falls into the next try, as if nobody had asked for it. The fifth
        # try is for another one. Only then does the good one send a block that really nobody has asked it for.
        held = []

        def answer(peer, piece, block):
            number = peer.requests().count((piece, block)) - 1  # of the try
            if not piece and held and held[-1][0] < number:
                peer.give(0, held.pop()[1])
            if (piece, block, number) == (0, 63, 3):  # The last block of the fourth try
                other.say(UNCHOKE)
                self.until(other.requests, 5)
            if not piece and number < 4 and block == (9, 20)[number % 2]:
                bad[number // 2].give(0, block, garbage=True)
                held.append((number, block))
            else:
                peer.give(piece, block)

        def answer_alone(peer, piece, block):
            if (piece, block) == (0, 10):
                good.give(0, 63)
            peer.give(piece, block)

        good = Stranger(self, self.big, answer, pace=0.002, deaf=True)
        bad = [Stranger(self, self.big, unchokes=False) for _ in range(2)]
        other = Stranger(self, self.big, answer_alone, pace=0.01, unchokes=False)
        self.start(self.big, *bad, other)
        viewer = self.viewer()
        for peer in (*bad, other):
            self.assertTrue(peer.met.wait(10))
        self.meet(good)
        self.read(viewer, 0, MIB, 15)
        self.assertGreaterEqual(self.mt.handle.status().total_failed_bytes, 4 * MIB)
        self.assertEqual(good.requests().count((0, 63)), 4)
        self.assertIn((0, 10), other.requests())
        self.assertEqual(good.meetings, 1)
        self.assertIn(good.address, self.connected())

    def test_blocks_nobody_asked_for_do_not_spoil_the_film(self):
        good = [Stranger(self, self.big, pace=0.004) for _ in range(2)]
        pusher = Stranger(self, self.big, unchokes=False)
        stop = threading.Event()
        self.addCleanup(stop.set)

        def push():
            while not stop.wait(0.01):
                for piece in range(4):
                    pusher.give(piece, 7, garbage=True)

        self.start(self.big, *good, pusher)
        viewer = self.viewer()
        self.assertTrue(pusher.met.wait(10))
        threading.Thread(target=push, daemon=True).start()
        self.read(viewer, 0, 4 * MIB, 20)
        self.assertLessEqual({peer.address for peer in good}, self.connected())
        # Two tries of each piece at most. Then it was thrown out.
        self.assertLessEqual(self.mt.handle.status().total_failed_bytes, 8 * MIB)

    # ---- What others get from us

    def test_an_upload_limit_holds_while_we_ask_for_much(self):
        # This peer lacks the first two pieces and takes them from us, again and again. Some 50 KiB wait for it at a
        # time, and the bytes of three thousand requests are as many.
        huge = Film(self.root, 'huge', {'huge.mkv': random.Random(3).randbytes(96 * MIB)}, MIB)
        partner = Stranger(self, huge, pace=0.0005, has=set(range(2, 96)))
        self.start(huge, Stranger(self, huge, has={0, 1}), partner, limits=True, upload_rate_limit=64 * KIB)
        viewer = self.viewer()
        self.read(viewer, 0, 2 * MIB, 10)
        partner.say(INTERESTED)
        self.assertTrue(partner.open.wait(20))
        partner.wants = itertools.cycle((piece, block) for piece in range(2) for block in range(64))
        began, most = time.monotonic(), 0.0
        for _ in range(64):
            partner.ask(*next(partner.wants))
        for start in range(2 * MIB, 90 * MIB, MIB):
            self.read(viewer, start, MIB, 10)
            most = max(most, partner.got / (time.monotonic() - began + 1))
        self.assertGreater(len(partner.requests()), 5000)
        self.assertGreater(partner.got, 64 * KIB)
        self.assertLess(most, 1.3 * 64 * KIB)

    # ---- The end of a film, and of an audience

    def test_the_order_ends_with_the_film(self):
        self.start(self.duo, Stranger(self, self.duo, pace=0.001))
        self.read(self.viewer(), 0, 3 * MIB, 20)
        self.until(lambda: self.mt.targets[0].complete, 10)
        self.until(lambda: self.orders[-1][0] == [], 3, 'the scheduler still has an order')
        self.nothing_left()
        # The viewer is still there and now wants the subtitles, which the engine does not count as a film.
        self.engine.file_prio(self.hash, [1], 4)
        self.until(lambda: self.mt.handle.status().is_seeding, 10, 'the subtitles never came')

    def test_everybody_is_asked_again_when_the_viewer_leaves(self):
        for film, last in ((self.long, self.long.count), (self.pack, 150)):
            with self.subTest(film.files[0]):
                # The second peer has only what no viewer has asked for yet, so it has nothing to do while one reads.
                near = Stranger(self, film, pace=0.02)
                late = Stranger(self, film, pace=0.002, has=set(range(110, last)))
                self.start(film, near, late)
                viewer = self.viewer()
                self.read(viewer, 0, 256 * KIB, 10)
                self.assertTrue(late.met.wait(10))
                self.assertFalse(late.requests())
                viewer.close()
                self.until(late.requests, 4, 'nobody asks the second peer for anything')

    def test_a_film_is_completed_after_the_viewer_has_left(self):
        for film in (self.duo, self.pack):
            with self.subTest(film.files[0]):
                self.start(film, *(Stranger(self, film, pace=0.002) for _ in range(2)))
                viewer = self.viewer()
                self.read(viewer, MIB, 512 * KIB, 10)
                viewer.close()
                self.until(lambda: self.mt.targets[0].complete, 25)
                self.assertEqual(self.orders[-1][0], [])
                self.nothing_left()

    def test_a_viewer_who_is_back_right_after_a_restart(self):
        # Half of the film is there. What was there is not asked for again, and what comes is told apart from it.
        there = set(range(8)) | {20, 21, 22}
        for verified in (True, False):
            with self.subTest(verified=verified):
                home, done = tempfile.TemporaryDirectory(dir=self.root), []
                self.addCleanup(home.cleanup)
                self.start(self.big, Stranger(self, self.big, pace=0.001, has=there), home=home.name)
                viewer = self.viewer(verified=verified)
                self.read(viewer, 0, 6 * MIB, 10)
                viewer.close()  # The rest comes without one.
                self.until(lambda: all(self.mt.handle.have_piece(piece) for piece in there), 10)
                self.engine.shutdown()
                peers = [Stranger(self, self.big, pace=0.004) for _ in range(2)]
                self.start(self.big, *peers, home=home.name, on_complete=lambda *args, **_: done.append(args[0]))
                viewer = self.viewer(verified=verified)
                self.read(viewer, 0, 2 * MIB, 5)
                self.read(viewer, 14 * MIB, 2 * MIB, 5)  # Lacks both pieces,
                self.read(viewer, 19 * MIB, 4 * MIB, 5)  # and here the first one.
                viewer.close()
                self.until(lambda: done, 25)
                self.assertEqual(done, [self.hash])
                self.assertFalse(there & {piece for peer in peers for piece, _ in peer.requests()})
                self.nothing_left()

    def test_a_viewer_who_leaves_in_the_middle_leaves_nothing(self):
        def answer(peer, piece, block):
            if len(peer.requests()) <= 8:
                peer.give(piece, block)

        silent = [Stranger(self, self.big, answer, pace=0.01, fast=fast) for fast in (True, False)]
        self.start(self.big, *silent)
        viewer, gone = self.viewer(), threading.Event()

        def wait():
            with contextlib.suppress(InterruptedError):
                viewer.read(0, 4 * MIB, cancelled=gone.is_set)

        waiting = threading.Thread(target=wait)
        waiting.start()
        self.until(lambda: self.native.look(self.mt.handle).get('ours', 0) > 3, 10)
        gone.set()
        waiting.join()
        viewer.close()
        self.until(lambda: self.orders[-1][0] == [], 5)
        time.sleep(0.2)
        # libtorrent does not know of them, and would ask somebody else for the same blocks.
        self.assertTrue(all(peer.cancels() for peer in silent))
        self.nothing_left()  # The second one cannot say that it has forgotten them.

    def nothing_left(self):
        """The module holds nothing of a film that nobody watches, and its clock has stopped."""
        def held():
            return {name: n for name, n in self.native.look(self.mt.handle).items() if n and name not in ('compared', 'checks')}

        with contextlib.suppress(AssertionError):
            self.until(lambda: not held(), 5)
        self.assertEqual(held(), {})

    def test_a_film_nobody_ever_watched_leaves_nothing(self):
        mute = Stranger(self, self.big, lambda *_: None, fast=False)
        self.start(self.big, mute)
        self.until(mute.requests, 10)
        self.mt.handle.clear_piece_deadlines()
        self.mt.handle.set_piece_deadline(31, 0)  # The first one: libtorrent cancels everything else.
        self.until(mute.cancels, 5)
        self.meet(Stranger(self, self.big, pace=0.0005))
        self.until(lambda: self.mt.targets[0].complete, 25)
        self.nothing_left()

    def test_a_piece_that_ends_after_the_viewer_has_left_it(self):
        # Its last block is on the way when the viewer jumps, and comes all the same. Then nothing is kept of the piece,
        # and nobody goes on looking at it.
        for wrong in (True, False):
            with self.subTest(wrong=wrong):
                def answer(peer, piece, block, wrong=wrong):
                    if (piece, block) != (5, 63):
                        peer.give(piece, block, garbage=wrong and (piece, block) == (5, 0))

                peer = Stranger(self, self.big, answer, pace=0.01)
                self.start(self.big, peer)
                self.native.read_order(self.mt.handle, [(5, 0, 64)], 1)
                self.until(lambda: (5, 63) in peer.requests(), 10)
                time.sleep(1)
                self.native.read_order(self.mt.handle, [(piece, 0, 64) for piece in range(20, 31)], 1)
                time.sleep(0.1)
                peer.give(5, 63)
                self.until(lambda: self.mt.handle.status().total_failed_bytes if wrong else self.mt.handle.have_piece(5), 5)
                before = self.native.look(self.mt.handle)
                time.sleep(2)
                after = self.native.look(self.mt.handle)
                self.assertFalse(self.mt.handle.have_piece(30))  # There is still something to look at.
                self.assertLess(after['compared'] - before['compared'], 5)
                self.assertEqual(after['spoilt'], 0)
                self.assertLessEqual(after['pieces'], 11)  # Those of the order.

    def test_nobody_is_left_snubbed_when_a_viewer_comes_and_goes(self):
        # libtorrent downloads by itself. A viewer comes and jumps, so requests of its own are cancelled.
        for deaf in (True, False):
            with self.subTest(deaf=deaf):
                peers = [Stranger(self, self.big, pace=0.01, deaf=deaf) for _ in range(3)]
                self.start(self.big, *peers)
                self.until(lambda: all(len(peer.requests()) > 20 for peer in peers), 10)
                viewer = self.viewer()
                self.read(viewer, 20 * MIB, MIB, 10)
                time.sleep(3.5)  # libtorrent's request timeout is three seconds.
                snubbed = [peer.ip for peer in self.mt.handle.get_peer_info() if peer.flags & lt.peer_info.snubbed]
                viewer.close()
                time.sleep(0.5)
                before, idle = [len(peer.requests()) for peer in peers], collections.Counter()
                for _ in range(100):
                    time.sleep(0.02)
                    idle.update(peer.number for peer in peers if not peer.owed)
                self.assertEqual(snubbed, [])
                self.assertTrue(all(len(peer.requests()) > n + 40 for peer, n in zip(peers, before)),
                                [len(peer.requests()) - n for peer, n in zip(peers, before)])
                self.assertLess(max(idle.values(), default=0), 20, idle)

    def test_nobody_gets_the_work_of_many_seconds_when_the_viewer_leaves(self):
        # libtorrent wants one more request under way for each block that comes, until a peer is no faster than in the second
        # before. Ours count too, and when nothing came in the second before it never finds out.
        peer = Stranger(self, self.big, pace=0.02, unchokes=False)
        self.start(self.big, peer)
        self.mt.handle.clear_piece_deadlines()
        self.assertTrue(peer.met.wait(10))
        for burst in range(5):
            self.native.read_order(self.mt.handle, [(burst, 0, 25)], 1)
            peer.say(UNCHOKE)
            self.until(lambda: peer.sent == 25 * (burst + 1), 10)
            peer.say(CHOKE)  # Nothing is under way, so it is not sent to rest.
            time.sleep(2.1)
        self.native.read_order(self.mt.handle, [], 0)
        before = len(peer.requests())
        peer.say(UNCHOKE)
        time.sleep(0.3)
        # It sends fifty in a second, and two more are asked for each that has come since.
        self.assertGreater(len(peer.requests()) - before, 30)
        self.assertLess(len(peer.requests()) - before, 110)

    def test_a_viewer_who_leaves_a_film_of_one_piece_does_not_finish_it(self):
        for fast in (True, False):
            with self.subTest(fast=fast):
                heard = self.tracker()
                film = Film(self.root, f'one {fast}', {'one.mkv': random.Random(4).randbytes(800_000)}, MIB, trackers=[heard])
                # The second one has nothing to do. So libtorrent has it back, and is woken for it, at once.
                self.start(film, Stranger(self, film, pace=0.05, fast=fast), idle := Stranger(self, film, unchokes=False))
                self.assertTrue(idle.met.wait(10))
                said = self.alerts()
                viewer = self.viewer(verified=False)
                self.read(viewer, 0, 64 * KIB, 10)
                viewer.close()
                self.until(lambda: self.orders[-1][0] == [], 5)
                time.sleep(0.5)
                self.assertFalse(self.mt.handle.have_piece(0))
                self.assertNotIn('completed', heard)
                # libtorrent goes on. Only then it says that it has finished, and the tracker hears of it, once.
                self.until(lambda: self.mt.handle.have_piece(0), 10)
                self.until(lambda: 'completed' in heard, 5, heard)
                self.until(lambda: 'state_changed_alert seeding' in said, 5)
                self.assertEqual([what for what in said if 'finished' in what and 'block' not in what and 'piece' not in what],
                                 ['state_changed_alert finished', 'torrent_finished_alert '])
                self.assertEqual(heard.count('completed'), 1)

    def test_only_a_public_film_asks_all_its_trackers_at_once(self):
        def film(name, **how):
            trackers = [self.tracker() for _ in range(3)]
            return Film(self.root, name, {'one.mkv': random.Random(name).randbytes(100_000)}, 64 * KIB, trackers=trackers, **how), trackers

        def all_asked(trackers):
            self.until(lambda: trackers == [['started']] * 3, 5, trackers)

        (public, first), (private, secret), (late, second), (last, third) = (
            film('public'), film('private', private=True), film('late'), film('last'))
        self.start(public)
        all_asked(first)
        # libtorrent has one switch for all torrents. It is off as long as the private one is there.
        kept = self.engine.claim(private.raw, file_index=0)['hash']
        self.engine.claim(late.raw, file_index=0)
        self.until(lambda: secret[0] and second[0], 5)
        time.sleep(1)
        self.assertEqual((secret, second), ([['started'], [], []],) * 2)
        self.engine.remove_torrent([kept])
        self.until(lambda: secret == [['started', 'stopped'], [], []], 5, secret)
        all_asked(second)  # Those that it has not asked yet.
        self.engine.claim(last.raw, file_index=0)
        all_asked(third)
        self.engine.shutdown()
        self.assertEqual((first, second, third), ([['started', 'stopped']] * 3,) * 3)

    def test_a_private_film_that_names_its_tracker_twice_asks_it_once(self):
        heard = self.tracker()
        film = Film(self.root, 'twice', {'one.mkv': random.Random(2).randbytes(100_000)}, 64 * KIB, trackers=[heard], private=True)
        torrent = lt.bdecode(film.raw)
        torrent[b'announce-list'] = [[heard.url.encode()]] * 2  # libtorrent itself writes no such file.
        film.raw = lt.bencode(torrent)
        self.start(film)
        self.until(lambda: heard, 5)
        time.sleep(1)
        self.assertEqual(heard, ['started'])

    def test_a_full_disk_does_not_keep_the_clock_busy(self):
        self.start(self.big, Stranger(self, self.big, pace=0.01))
        viewer = self.viewer()
        self.read(viewer, 0, MIB, 10)
        self.mt.handle.set_flags(lt.torrent_flags.upload_mode)
        time.sleep(0.3)
        before = self.native.look(self.mt.handle)['checks']
        time.sleep(3)
        self.assertLess(self.native.look(self.mt.handle)['checks'] - before, 8)
        self.mt.handle.unset_flags(lt.torrent_flags.upload_mode)
        self.read(viewer, 20 * MIB, MIB, 10)

    # ---- The module and the engine

    def test_a_module_that_fails_is_given_up(self):
        def broken(*_):
            raise RuntimeError('broken')

        peer = Stranger(self, self.big, pace=0.002)
        with self.assertLogs('spectre_lt.engine', 'WARNING') as logs:
            self.addCleanup(self.native.start_over)
            self.start(self.big, peer)
            engine._swarm.read_order = broken
            viewer = self.viewer()
            self.read(viewer, 0, 2 * MIB, 15)
            self.read(viewer, 12 * MIB, 2 * MIB, 15)
        self.assertFalse(self.engine.health()['native_scheduler'])
        self.assertEqual(len([line for line in logs.output if 'broken' in line]), 1, logs.output)

    def test_a_module_that_fails_in_libtorrents_thread_is_given_up(self):
        self.addCleanup(self.native.start_over)
        for why, said in (('broken', 'broken'), ('', 'no memory left to say why')):
            with self.subTest(why):
                self.native.start_over()
                self.start(self.big)
                viewer, came = self.viewer(), []
                waiting = threading.Thread(target=lambda: came.append(self.read(viewer, 12 * MIB, MIB, 15)))
                waiting.start()
                self.until(lambda: self.mt.last_order, 5)
                with self.assertLogs('spectre_lt.engine', 'WARNING') as logs:
                    self.native.give_up(why)  # As it does itself there. No order follows that would tell the engine.
                    self.until(lambda: not self.engine.direct, 3)
                self.assertEqual(len([line for line in logs.output if said in line]), 1, logs.output)
                self.meet(Stranger(self, self.big, pace=0.002))
                waiting.join()
                self.assertTrue(came)
                with self.assertRaisesRegex(RuntimeError, said):
                    self.native.attach(self.engine.session)  # Nor does the next engine of this process use it.
                self.engine.shutdown()

    def with_faults(self):
        """A module that fails when it is told to."""
        self.native = native_module('-DMEMORY_RUNS_OUT')
        self.addCleanup(self.native.start_over)
        self.addCleanup(self.native.fail_after, -1, 0)

    def test_what_libtorrent_asks_after_an_error_is_not_ours(self):
        self.with_faults()
        self.start(self.big, Stranger(self, self.big, pace=0.01))
        viewer, ours = self.viewer(), []
        reading = threading.Thread(target=self.read, args=(viewer, 12 * MIB, MIB, 20))
        reading.start()
        self.until(lambda: self.mt.last_order, 5)
        self.native.fail_next('request', 0)
        self.until(self.native.failure, 5)
        time.sleep(0.2)
        for _ in range(20):
            time.sleep(0.05)
            ours.append(self.native.look(self.mt.handle).get('ours', 0))
        self.assertEqual(sum(ours), 0, ours)
        reading.join()

    def test_nothing_is_asked_once_the_module_has_given_up(self):
        """It gives up over the cancel that lets a third peer take over a late block."""
        def answer(peer, piece, block):
            if block < 40:
                peer.give(piece, block)

        self.with_faults()
        first, second = Stranger(self, self.big, answer, pace=0.002, has={0}), Stranger(self, self.big, lambda *_: None, has={0})
        self.start(self.big, first)
        viewer = self.viewer()
        reading = threading.Thread(target=self.read, args=(viewer, 0, MIB, 25))
        reading.start()
        self.until(lambda: (0, 63) in first.requests(), 10)
        self.meet(second)
        self.until(lambda: (0, 40) in second.requests(), 10)
        self.native.fail_next('cancel', 0)
        third = Stranger(self, self.big, lambda *_: None, has={0})
        self.meet(third)
        self.until(self.native.failure, 10)
        time.sleep(0.2)
        self.assertEqual(third.cancels(), [])  # The clock would take it back a moment later.
        self.meet(Stranger(self, self.big, pace=0.002))
        reading.join()

    def test_nothing_is_asked_when_the_module_has_given_up_elsewhere(self):
        """At another torrent. The clock of this one looks every 50 ms, and meanwhile the blocks go on coming."""
        held = []

        def answer(peer, *block):
            if len(peer.requests()) <= 8:
                peer.give(*block)
            else:
                held.append(block)

        self.addCleanup(self.native.start_over)
        peer = Stranger(self, self.big, answer)
        self.start(self.big, peer)
        viewer = self.viewer()
        reading = threading.Thread(target=self.read, args=(viewer, 0, MIB, 20))
        reading.start()
        self.until(lambda: len(held) > 8 and self.native.look(self.mt.handle)['ours'] == len(held), 10)
        before = len(peer.heard)
        self.native.give_up('broken')
        peer.give(*held[0])
        self.until(lambda: len(peer.heard) > before, 5)
        self.assertEqual(peer.heard[before][1], CANCEL)  # It takes back what was under way, and has asked for no more.
        self.meet(Stranger(self, self.big, pace=0.002))
        reading.join()

    def test_no_plugin_is_made_once_the_module_has_given_up(self):
        self.addCleanup(self.native.start_over)
        self.start(self.long)
        self.native.give_up('broken')
        peer = Stranger(self, self.long)
        self.meet(peer)
        self.until(lambda: peer.address in self.connected(), 10)
        self.assertNotIn('ours', self.native.look(self.mt.handle))  # It is counted for every peer that has a plugin.
        other = self.engine.claim(self.duo.raw, file_index=0)['hash']
        self.assertEqual(self.native.look(self.engine._lookup_mt(other).handle), {})

    def test_memory_that_runs_out_at_any_moment(self):
        """Then the module gives up, and the film goes on. An exception that got out would cost a connection, the torrent
        or the whole session, and in the clock of the module the process."""
        self.with_faults()
        failed = 0
        # From when the torrent comes, and from when the viewer does.
        for early, moment in [*((True, moment) for moment in range(4)), *((False, moment) for moment in self.moments)]:
            with self.subTest(moment, early=early):
                self.native.start_over()
                self.start(self.big, before=lambda: self.native.fail_after(moment if early else -1, 0))
                if not early:
                    self.native.fail_after(moment, 0)
                viewer = self.viewer()
                self.meet(*(Stranger(self, self.big, pace=0.002) for _ in range(2)))
                self.read(viewer, 0, 2 * MIB, 20)
                self.read(viewer, 20 * MIB, MIB, 20)
                viewer.close()
                time.sleep(0.2)
                if self.native.left() < 0:
                    failed += 1
                    self.until(lambda: not self.engine.direct, 3)
                self.native.fail_after(-1, 0)
                self.assertFalse(self.engine.session.is_paused())
                self.engine.shutdown()
        self.assertGreater(failed, 4 + len(self.moments) / 2)

    def test_memory_that_runs_out_over_a_block_of_zeros(self):
        """Then such a block waits for its hash, as without the module."""
        self.with_faults()
        failed = 0
        for moment in (0, 3, 10, 25, 50, 100, 200, 300, 400, 600):
            with self.subTest(moment):
                self.native.start_over()
                self.start(self.blank)
                viewer = self.viewer(verified=False)
                self.native.fail_after(moment, 0)
                self.meet(*(Stranger(self, self.blank, pace=0.002) for _ in range(3)))
                self.read(viewer, 0, 2 * MIB, 20)
                failed += self.native.left() < 0
                self.native.fail_after(-1, 0)
                self.engine.shutdown()
        self.assertGreater(failed, 5)

    def test_a_module_that_fails_while_the_engine_ends(self):
        self.addCleanup(self.native.start_over)
        self.start(self.big)
        reached, go_on = threading.Event(), threading.Event()
        self.addCleanup(go_on.set)
        engine._swarm.give_up = lambda _: reached.set() or go_on.wait(10)
        failing = threading.Thread(target=self.engine._leave_native, args=('broken',))
        failing.start()
        self.assertTrue(reached.wait(5))
        self.engine.shutdown()  # It waits for the thread of the ordinary scheduler.
        go_on.set()
        failing.join()

    def test_no_dht_for_those_who_switched_it_off(self):
        lookups = []

        def look_up(host, *_):
            lookups.append(host)
            raise OSError

        with patch.object(engine.socket, 'getaddrinfo', look_up):
            self.start(self.big)
            viewer = self.viewer()
            began = time.monotonic()
            with self.assertRaises(InterruptedError):
                viewer.read(0, MIB, cancelled=lambda: time.monotonic() > began + 5)
            self.assertEqual(lookups, [])
            self.assertFalse(self.engine.session.is_dht_running())
            # Nor for those who have private torrents only.
            self.engine.shutdown()
            with tempfile.TemporaryDirectory(dir=self.root) as folder:
                config = Config(*(Path(folder) / name for name in ('state', 'data', 'tmp', 'sock')), private_only=True,
                                listen_interfaces='127.0.0.1:0', network_mode='ethernet', enable_dht=True)
                private = engine.LtEngine(config)
                self.assertFalse(private.session.is_dht_running())
                private.shutdown()
        self.assertEqual(lookups, [])

    def test_an_order_beyond_the_film_does_no_harm(self):
        self.start(self.big, Stranger(self, self.big))
        for wrong in ((-1, 0, 1), (0, -1, 0), (1 << 30, 0, 64), (0, 64, 1 << 30), (0, 5, 2), (31, 63, 64)):
            self.native.read_order(self.mt.handle, [wrong], 1)
            time.sleep(0.1)
            self.assertEqual(self.native.look(self.mt.handle)['order'], 0, wrong)
        self.native.read_order(self.mt.handle, [(-5, 0, 64), (2, -3, 1 << 20)], 9)
        self.until(lambda: self.mt.handle.have_piece(2), 10)
        self.assertTrue(self.engine.direct)  # Nor has it given up.

    def test_orders_while_the_engine_ends(self):
        for _ in range(4):
            self.start(self.big, *(Stranger(self, self.big, pace=0.002) for _ in range(3)))
            handle, stop = self.mt.handle, threading.Event()

            def give_orders():
                dice = random.Random()
                while not stop.wait(0.0001):
                    self.native.read_order(handle, [(dice.randrange(32), 0, 64)], 1)

            threads = [threading.Thread(target=give_orders) for _ in range(3)]
            for thread in threads:
                thread.start()
            time.sleep(0.5)
            self.engine.shutdown()  # The session goes with it.
            self.assertFalse(handle.is_valid())
            time.sleep(0.2)
            stop.set()
            for thread in threads:
                thread.join()

    def test_every_message_at_any_time(self):
        """Peers that say one thing over and over: while they choke us and while they do not, with and without a reader.

        Without the module the same ones are thrown out, and the good ones never."""
        length = struct.Struct('>III')

        def dictionary(number, text):
            return lambda peer: peer.say(EXTENDED, bytes([number]) + text)

        says = {
            'choke': lambda peer: peer.say(CHOKE),
            'unchoke': lambda peer: peer.say(UNCHOKE),
            'choke and unchoke': lambda peer: peer.together(CHOKE, UNCHOKE),
            'interested': lambda peer: peer.say(INTERESTED),
            'not interested': lambda peer: peer.say(NOT_INTERESTED),
            'have': lambda peer: peer.say(HAVE, struct.pack('>I', 3)),
            'bitfield': lambda peer: peer.say(BITFIELD, b'\xff' * 4),
            'nothing in its bitfield': lambda peer: peer.say(BITFIELD, bytes(4)),
            'request': lambda peer: peer.ask(0, 3),
            'a block nobody asked for': lambda peer: peer.give(9, 5),
            'cancel': lambda peer: peer.say(CANCEL, length.pack(0, 3 * BLOCK, BLOCK)),
            'port': lambda peer: peer.say(PORT, struct.pack('>H', 9)),
            'suggest': lambda peer: peer.say(SUGGEST, struct.pack('>I', 4)),
            'have all': lambda peer: peer.say(HAVE_ALL),
            'have none': lambda peer: peer.say(HAVE_NONE),
            'refuses what nobody asked for': lambda peer: peer.say(REJECT, length.pack(9, 5 * BLOCK, BLOCK)),
            'allowed fast': lambda peer: peer.say(ALLOWED_FAST, struct.pack('>I', 6)),
            'one request at a time': dictionary(0, b'd1:md11:lt_donthavei7ee4:reqqi1ee'),
            'very many requests': dictionary(0, b'd1:mde4:reqqi99999999999ee'),
            'no request at all': dictionary(0, b'd1:mde4:reqqi0ee'),
            'keep-alive': lambda peer: peer._put(bytes(4)),
            'has a piece no longer': dictionary(7, struct.pack('>I', 3)),  # The number libtorrent has given lt_donthave.
            'an unknown message': lambda peer: peer.say(99, b'what'),
            'an unknown extension': dictionary(77, b'de'),
        }

        def talkative(what, fast):
            peer = Stranger(self, self.big, pace=0.03, fast=fast, reqq=250)

            def talk():
                # Half a second choking us, half a second not.
                for n in itertools.count():
                    if stop.wait(0.05):
                        return
                    if peer.met.is_set():
                        if n % 10 == 0 and 'choke' not in what:
                            peer.say(UNCHOKE if n % 20 else CHOKE)
                        says[what](peer)

            threading.Thread(target=talk, daemon=True).start()
            return peer

        for fast in (True, False):
            left = []
            for native in (True, False):
                with self.subTest(fast=fast, native=native):
                    stop = threading.Event()
                    self.addCleanup(stop.set)
                    good = [Stranger(self, self.big, pace=0.004) for _ in range(2)]
                    peers = {what: talkative(what, fast) for what in says}
                    self.start(self.big, *good, *peers.values(), native=native)
                    # On a busy machine that takes a while, and who has just come has not been thrown out yet.
                    self.until(lambda: all(peer.met.is_set() for peer in (*good, *peers.values())), 20)
                    time.sleep(1.2)
                    viewer = self.viewer()
                    self.read(viewer, 8 * MIB, 2 * MIB, 20)
                    self.read(viewer, 24 * MIB, 2 * MIB, 20)
                    viewer.close()
                    time.sleep(1.2)
                    connected = self.connected()
                    self.assertLessEqual({peer.address for peer in good}, connected)
                    left.append({what for what, peer in peers.items() if peer.address in connected and peer.meetings == 1})
                    if native:
                        # Nobody is asked as fast as it can speak, or for more at once than it takes.
                        self.assertLess(max(len(peer.requests()) for peer in peers.values()), 1500,
                                        {what: len(peer.requests()) for what, peer in peers.items()})
                        self.assertLessEqual(peers['one request at a time'].most, 250)
                    stop.set()
                    if native:
                        self.assertTrue(self.engine.direct)
                        self.nothing_left()
            self.assertEqual(left[0], left[1])

    def test_a_film_with_padding_between_its_files(self):
        self.start(self.pads, Stranger(self, self.pads, pace=0.001))
        self.read(self.viewer(), 0, 3 * MIB + 12_345, 15)

    def test_two_viewers_of_a_pack(self):
        self.start(self.pack, *(Stranger(self, self.pack, pace=0.002) for _ in range(2)))
        self.engine.file_prio(self.hash, [1], 4)
        first, second = self.viewer(), self.viewer(file_index=1)
        errors = []

        def watch():
            try:
                self.read(second, 5 * MIB, MIB, 15)
            except BaseException as exc:
                errors.append(exc)

        other = threading.Thread(target=watch)
        other.start()
        self.read(first, 3 * MIB, MIB, 15)
        other.join()
        self.assertEqual(errors, [])


if __name__ == '__main__':
    unittest.main()
