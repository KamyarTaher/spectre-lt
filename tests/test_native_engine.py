"""The native scheduler in the real engine: a viewer reads a film, and the peers do what the test tells them.

Skipped without libtorrent, its headers or a compiler.
"""
import contextlib
import itertools
from pathlib import Path
import queue
import random
import socket
import struct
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

from spectre_lt import engine
from spectre_lt.config import Config
from spectre_lt.stream import LtPieceFile
from tests.test_native import headers, native_module
from tests.test_streaming_paths import LocalRPC

KIB, MIB = 1 << 10, 1 << 20
BLOCK = 16 * KIB
CHOKE, UNCHOKE, INTERESTED, HAVE, BITFIELD, REQUEST, PIECE, CANCEL = 0, 1, 2, 4, 5, 6, 7, 8
HAVE_ALL, REJECT, EXTENDED = 14, 16, 20


class Film:
    """A torrent with all its bytes."""

    def __init__(self, root, name, files, width, *, hybrid=False):
        alone = len(files) == 1
        folder = root / name
        folder.mkdir()
        storage = lt.file_storage()
        for path, data in files.items():
            (folder / path).write_bytes(data)
            storage.add_file(path if alone else f'{name}/{path}', len(data))
        v1_only = 1 << 6  # Missing in the Python binding. Without it, padding goes between the files.
        torrent = lt.create_torrent(storage, width, 0 if hybrid else v1_only)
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
    after the one before. `heard` is what it was told: seconds, message, piece, block.
    """
    count = itertools.count(1)

    def __init__(self, test, film, answer=None, *, pace=0.0, has=None, unchokes=True, reqq=None):
        self.film, self.pace, self.has, self.unchokes, self.reqq = film, pace, has, unchokes, reqq
        self.answer = answer or Stranger.give
        self.heard, self.got, self.meetings = [], 0, 0
        self.open = threading.Event()  # The engine has unchoked it.
        self.wants = None  # Blocks it asks the engine for, each time one has come.
        self.met = threading.Event()
        self.number = next(self.count)
        self.replies, self.free = queue.Queue(), 0.0
        self.server = socket.socket()
        test.addCleanup(self.server.close)
        self.server.bind((f'127.0.{2 + self.number // 250}.{1 + self.number % 250}', 0))
        self.server.listen(8)
        self.address = self.server.getsockname()
        threading.Thread(target=self._accept, daemon=True).start()

    def visit(self, port):
        """Connects to the engine, instead of waiting for it."""
        connection = socket.create_connection(('127.0.0.1', port), source_address=(self.address[0], 0))
        connection.sendall(self._hello())
        threading.Thread(target=self._serve, args=(connection, True), daemon=True).start()

    def _hello(self):
        return (b'\x13BitTorrent protocol' + bytes(5) + (b'\x10' if self.reqq else b'\0') + b'\0\x04'
                + bytes.fromhex(str(self.film.info.info_hash())) + b'-TS0001-%012d' % self.number)

    def say(self, message, payload=b'', at=0.0):
        self.replies.put((at, struct.pack('>IB', 1 + len(payload), message) + payload))

    def give(self, piece, block, *, garbage=False):
        data = self.film.block(piece, block)
        self.free = max(self.free, time.monotonic()) + self.pace
        self.say(PIECE, struct.pack('>II', piece, block * BLOCK) + (bytes(len(data)) if garbage else data), self.free)

    def refuse(self, piece, block):
        self.say(REJECT, struct.pack('>III', piece, block * BLOCK, len(self.film.block(piece, block))))

    def ask(self, piece, block):
        self.say(REQUEST, struct.pack('>III', piece, block * BLOCK, len(self.film.block(piece, block))))

    def requests(self):
        return [(piece, block) for _, what, piece, block in self.heard if what == REQUEST]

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

    @staticmethod
    def _send(connection, replies):
        with contextlib.suppress(OSError):
            while (reply := replies.get()) is not None:
                time.sleep(max(0, reply[0] - time.monotonic()))
                connection.sendall(reply[1])

    def _serve(self, connection, visiting=False):
        with connection, contextlib.suppress(OSError):
            if self._read(connection, 20) != b'\x13BitTorrent protocol':
                return  # An encrypted hello. libtorrent comes back without.
            self._read(connection, 48)
            replies = self.replies = queue.Queue()
            if not visiting:
                replies.put((0, self._hello()))
            if self.reqq:
                self.say(EXTENDED, b'\0d1:mde4:reqqi%dee' % self.reqq)
            if self.has is None:
                self.say(HAVE_ALL)
            else:
                bits = ''.join('01'[piece in self.has] for piece in range(self.film.count))
                bits += '0' * (-len(bits) % 8)
                self.say(BITFIELD, int(bits, 2).to_bytes(len(bits) // 8, 'big'))
            if self.unchokes:
                self.say(UNCHOKE)
            threading.Thread(target=self._send, args=(connection, replies), daemon=True).start()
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
                        self.heard.append((time.monotonic(), what, piece, start // BLOCK))
                        if what == REQUEST:
                            self.answer(self, piece, start // BLOCK)
                    elif what == PIECE:
                        self.got += size - 9
                        if self.wants:
                            self.ask(*next(self.wants))
                    elif what in (CHOKE, UNCHOKE):
                        (self.open.set if what == UNCHOKE else self.open.clear)()
            finally:
                replies.put(None)


@unittest.skipUnless(headers(), 'needs libtorrent with its headers, Boost.Python and a C++ compiler')
class NativeEngineTests(unittest.TestCase):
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

    def start(self, film, *peers, file_index=0, limits=False, **settings):
        """An engine that has claimed the film and knows these peers."""
        folder = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(folder.cleanup)
        config = Config(*(Path(folder.name) / name for name in ('state', 'data', 'tmp', 'sock')),
                        listen_interfaces='127.0.0.1:0', network_mode='ethernet', enable_dht=False, enable_lsd=False)
        self.orders = []

        def read_order(handle, ranges, waited):
            self.orders.append((list(ranges), waited))
            self.native.read_order(handle, ranges, waited)

        module = patch.object(engine, '_swarm', SimpleNamespace(
            attach=self.native.attach, read_order=read_order, failure=self.native.failure, give_up=self.native.give_up))
        module.start()
        self.addCleanup(module.stop)
        self.engine = engine.LtEngine(config, apply_loopback_rate_limit=limits, extra_settings={
            'out_enc_policy': 2, 'allow_multiple_connections_per_ip': True, **settings})
        self.addCleanup(self.engine.shutdown)
        self.assertTrue(self.engine.direct)
        self.film = film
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
        return reader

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
        def answer(peer, piece, block):
            (peer.give if len(peer.requests()) <= 8 else peer.refuse)(piece, block)

        rude, honest = Stranger(self, self.big, answer), Stranger(self, self.big, pace=0.004)
        self.start(self.big, rude)
        viewer = self.viewer()
        self.until(lambda: len(rude.requests()) > 8, 10)
        self.meet(honest)
        self.read(viewer, 0, 3 * MIB, 8)
        # It kept the network thread busy with nothing else: a request, a refusal, the same request.
        self.assertLess(len(rude.requests()), 60)

    def test_a_swarm_that_refuses_for_a_while_is_asked_again(self):
        def answer(peer, piece, block):
            (peer.give if time.monotonic() > began + 1.5 else peer.refuse)(piece, block)

        began = time.monotonic()
        self.start(self.big, *(Stranger(self, self.big, answer) for _ in range(2)))
        self.read(self.viewer(), 0, MIB, 10)

    def test_a_request_that_gets_lost_does_not_hold_the_reader(self):
        # It answers everything after it, so it does not look like a peer that has gone silent.
        lost = []

        def answer(peer, piece, block):
            if (piece, block) == (0, 20) and not lost:
                lost.append(time.monotonic())
            else:
                peer.give(piece, block)

        careless, honest = Stranger(self, self.big, answer, pace=0.03), Stranger(self, self.big, pace=0.01)
        self.start(self.big, careless)
        viewer = self.viewer()
        self.until(lambda: lost, 10)
        self.meet(honest)
        self.assertLess(self.read(viewer, 0, MIB, 15), 5)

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

    def test_a_peer_that_takes_two_requests_gets_no_more(self):
        most, held = [0], set()

        def give(peer, piece, block):
            held.discard((piece, block))
            peer.give(piece, block)

        def answer(peer, piece, block):
            held.add((piece, block))
            most[0] = max(most[0], len(held))
            threading.Timer(0.02, give, (peer, piece, block)).start()

        self.start(self.big, Stranger(self, self.big, answer, reqq=2))
        viewer = self.viewer()
        for start in (0, 9, 3, 20, 14):
            self.read(viewer, start * MIB, MIB, 10)
            time.sleep(0.2)  # It reads ahead. A jump cancels that, but the peer still has it.
        self.assertLessEqual(most[0], 2)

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
        for number in (2, 1):
            with self.subTest(good=number):
                self.convicted(self.spoiler(lambda _: None), [Stranger(self, self.big, pace=0.006) for _ in range(number)])

    def test_a_bad_peer_that_spoils_one_block_of_each_piece(self):
        for pace, what in ((0.012, 'slower than the good ones'), (0.001, 'faster than the good ones')):
            for number in (1, 2):
                with self.subTest(what, good=number):
                    chosen = {}

                    def answer(peer, piece, block):
                        peer.give(piece, block, garbage=chosen.setdefault(piece, block) == block)

                    self.convicted(Stranger(self, self.big, answer, pace=pace),
                                   [Stranger(self, self.big, pace=0.004) for _ in range(number)])

    def test_a_good_peer_that_is_late_with_a_second_try_stays(self):
        def spoil(peer, piece, block):
            peer.give(piece, block, garbage=True)
            peer.say(CHOKE)

        def answer(peer, piece, block):
            if piece or (piece, block) not in peer.requests()[:-1]:
                peer.give(piece, block)
                return
            # The second try, which it gets alone. It falls silent for longer than cancelled blocks are expected.
            held.append((piece, block))
            if len(held) == 1:
                threading.Timer(4, lambda: [peer.give(*block) for block in held]).start()

        held = []
        bad = Stranger(self, self.big, spoil, has={0})
        good, slow = Stranger(self, self.big, answer, pace=0.002), Stranger(self, self.big, pace=0.15, has={0})
        self.start(self.big, bad)
        viewer = self.viewer()
        self.until(bad.requests, 10)
        self.meet(good, slow)
        self.assertLess(self.read(viewer, 0, MIB, 15), 8)
        self.assertTrue(held)
        self.assertEqual(good.meetings, 1)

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

    def test_a_viewer_who_leaves_in_the_middle_leaves_nothing(self):
        def answer(peer, piece, block):
            if len(peer.requests()) <= 8:
                peer.give(piece, block)

        silent = [Stranger(self, self.big, answer, pace=0.01) for _ in range(2)]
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
        self.assertTrue(all(any(what == CANCEL for _, what, *_ in peer.heard) for peer in silent))
        self.nothing_left()

    def nothing_left(self):
        """The module holds nothing of a film that nobody watches, and its clock has stopped."""
        time.sleep(0.2)
        held = self.native.look(self.mt.handle)
        held.pop('compared')
        self.assertEqual({name: count for name, count in held.items() if count}, {})

    def test_a_film_nobody_ever_watched_leaves_nothing(self):
        mute = Stranger(self, self.big, lambda *_: None)
        self.start(self.big, mute)
        self.until(mute.requests, 10)
        self.mt.handle.clear_piece_deadlines()
        self.mt.handle.set_piece_deadline(31, 0)  # The first one: libtorrent cancels everything else.
        self.until(lambda: any(what == CANCEL for _, what, *_ in mute.heard), 5)
        self.meet(Stranger(self, self.big, pace=0.0005))
        self.until(lambda: self.mt.targets[0].complete, 25)
        self.nothing_left()

    def test_a_piece_that_fails_after_the_viewer_has_left_it(self):
        # Its first block is wrong. The last one is on the way when the viewer jumps, and comes all the same.
        def answer(peer, piece, block):
            if (piece, block) != (5, 63):
                peer.give(piece, block, garbage=(piece, block) == (5, 0))

        peer = Stranger(self, self.big, answer, pace=0.01)
        self.start(self.big, peer)
        self.native.read_order(self.mt.handle, [(5, 0, 64)], 1)
        self.until(lambda: (5, 63) in peer.requests(), 10)
        time.sleep(1)
        self.native.read_order(self.mt.handle, [(piece, 0, 64) for piece in range(20, 31)], 1)
        time.sleep(0.1)
        peer.give(5, 63)
        self.until(lambda: self.mt.handle.status().total_failed_bytes, 5)
        before = self.native.look(self.mt.handle)
        time.sleep(2)
        after = self.native.look(self.mt.handle)
        self.assertFalse(self.mt.handle.have_piece(30))  # There is still something to look at.
        self.assertLess(after['compared'] - before['compared'], 5)
        self.assertEqual(after['spoilt'], 0)

    def test_nobody_is_left_snubbed_when_a_viewer_comes_and_goes(self):
        # libtorrent downloads by itself. A viewer comes and jumps, so requests of its own are cancelled.
        peers = [Stranger(self, self.big, pace=0.01) for _ in range(3)]
        self.start(self.big, *peers)
        self.until(lambda: all(len(peer.requests()) > 20 for peer in peers), 10)
        viewer = self.viewer()
        self.read(viewer, 20 * MIB, MIB, 10)
        time.sleep(3.5)  # libtorrent's request timeout is three seconds.
        snubbed = [peer.ip for peer in self.mt.handle.get_peer_info() if peer.flags & lt.peer_info.snubbed]
        viewer.close()
        time.sleep(0.5)
        before = [len(peer.requests()) for peer in peers]
        time.sleep(2)
        self.assertEqual(snubbed, [])
        self.assertTrue(all(len(peer.requests()) > n + 40 for peer, n in zip(peers, before)),
                        [len(peer.requests()) - n for peer, n in zip(peers, before)])

    # ---- The module and the engine

    def test_a_module_that_fails_is_given_up(self):
        def broken(*_):
            raise RuntimeError('broken')

        peer = Stranger(self, self.big, pace=0.002)
        with self.assertLogs('spectre_lt.engine', 'WARNING') as logs:
            self.addCleanup(self.native.give_up, '')
            self.start(self.big, peer)
            engine._swarm.read_order = broken
            viewer = self.viewer()
            self.read(viewer, 0, 2 * MIB, 15)
            self.read(viewer, 12 * MIB, 2 * MIB, 15)
        self.assertFalse(self.engine.health()['native_scheduler'])
        self.assertEqual(len([line for line in logs.output if 'broken' in line]), 1, logs.output)

    def test_a_module_that_fails_in_libtorrents_thread_is_given_up(self):
        self.addCleanup(self.native.give_up, '')
        self.start(self.big)
        viewer, came = self.viewer(), []
        waiting = threading.Thread(target=lambda: came.append(self.read(viewer, 12 * MIB, MIB, 15)))
        waiting.start()
        self.until(lambda: self.mt.last_order, 5)
        with self.assertLogs('spectre_lt.engine', 'WARNING') as logs:
            self.native.give_up('broken')  # As it does itself there. No order follows that would tell the engine.
            self.until(lambda: not self.engine.direct, 3)
        self.assertEqual(len([line for line in logs.output if 'broken' in line]), 1, logs.output)
        self.meet(Stranger(self, self.big, pace=0.002))
        waiting.join()
        self.assertTrue(came)
        with self.assertRaisesRegex(RuntimeError, 'broken'):
            self.native.attach(self.engine.session)  # Nor does the next engine of this process use it.

    def test_a_module_that_fails_while_the_engine_ends(self):
        self.addCleanup(self.native.give_up, '')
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
