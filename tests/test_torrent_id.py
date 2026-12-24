"""Unit tests for spectre_lt.torrent_id bencode parsing and infohash extraction."""
import base64
import contextlib
import gc
import hashlib
import sys
import unittest

from spectre_lt import torrent_id


def bencode(obj):
    if isinstance(obj, int):
        return f'i{obj}e'.encode('ascii')
    if isinstance(obj, bytes):
        return f'{len(obj)}:'.encode('ascii') + obj
    if isinstance(obj, str):
        raw = obj.encode('utf-8')
        return f'{len(raw)}:'.encode('ascii') + raw
    if isinstance(obj, list):
        return b'l' + b''.join(bencode(x) for x in obj) + b'e'
    if isinstance(obj, dict):
        items = sorted(
            ((k.encode('utf-8') if isinstance(k, str) else k, v) for k, v in obj.items()),
            key=lambda kv: kv[0],
        )
        return b'd' + b''.join(bencode(k) + bencode(v) for k, v in items) + b'e'
    raise TypeError(type(obj))


def make_v1_single_torrent(*, name=b'BigBuckBunny_1080p.mkv', length=1024 * 1024, piece_length=256 * 1024,
                           private=False, announce=b'https://tracker.example.org/announce'):
    num_pieces = (length + piece_length - 1) // piece_length
    info = {
        b'name': name,
        b'length': length,
        b'piece length': piece_length,
        b'pieces': b'\xab' * (20 * num_pieces),
    }
    if private:
        info[b'private'] = 1
    root = {b'announce': announce, b'info': info}
    return bencode(root), hashlib.sha1(bencode(info)).hexdigest()


class TorrentIdTests(unittest.TestCase):
    def test_which_trackers_hold_a_key(self):
        for tracker in ('udp://tracker.opentrackr.org:1337/announce', 'udp://explodie.org:6969', 'http://bttracker.debian.org:6969/announce',
                        'https://tracker.example.org/announce.php', 'wss://tracker.example.org', 'http://[2001:db8::1]:80/announce/'):
            self.assertFalse(torrent_id.names_a_key(tracker), tracker)
        for tracker in ('https://tracker.example.org/0123456789abcdef/announce', 'https://tracker.example.org/announce?passkey=1',
                        'https://tracker.example.org/announce.php?passkey=1', 'https://tracker.example.org/announce/abc', 'https://me:1@tracker.example.org/announce',
                        'https://0123456789abcdef0123456789abcdef.example.org/announce', 'http://[broken/announce'):
            self.assertTrue(torrent_id.names_a_key(tracker), tracker)

    def test_the_file_that_somebody_wants_who_names_none(self):
        for number, files in (
            (2, [('Sintel/Sintel.de.srt', 1), ('Sintel/poster.jpg', 9), ('Sintel/Sintel.mp4', 100)]),
            (1, [('trailer.mkv', 10), ('film.mkv', 100), ('sample-film.mkv', 90)]),
            (1, [('notes.nfo', 1), ('S01E01.mkv', 80), ('S01E02.mkv', 100)]),
            (1, [('empty.mkv', 0), ('film.mkv', 5)]),
            (1, [('readme.txt', 1), ('image.iso', 100)]),
            (0, [('image.iso', 100)]),
            (0, []),
        ):
            self.assertEqual(torrent_id.main_file(files), number, files)

    def test_v1_single_file_inspect_and_identities(self):
        raw, expected_sha1 = make_v1_single_torrent(private=True)
        meta = torrent_id.inspect(raw)
        self.assertEqual(meta['ids'], [expected_sha1])
        self.assertFalse(meta['pure_v2'])
        self.assertTrue(meta['private'])
        self.assertEqual(meta['piece_length'], 256 * 1024)
        self.assertEqual(meta['video_count'], 1)
        self.assertEqual(meta['name'], 'BigBuckBunny_1080p.mkv')
        self.assertEqual(meta['files'], [{'name': 'BigBuckBunny_1080p.mkv', 'size': 1024 * 1024}])
        self.assertEqual(torrent_id.identities(raw), [expected_sha1])
        self.assertFalse(torrent_id.is_pure_v2(raw))

    def test_v1_multi_file_pack_and_sample_exclusion(self):
        info = {
            b'name': b'BlenderOpenMovies',
            b'piece length': 512 * 1024,
            b'pieces': b'\x01' * 40,
            b'files': [
                {b'path': [b'Sintel_2010.mkv'], b'length': 400 * 1024},
                {b'path': [b'TearsOfSteel_2012.mkv'], b'length': 400 * 1024},
                {b'path': [b'Sintel_sample_clip.mkv'], b'length': 50 * 1024},
                {b'path': [b'README.txt'], b'length': 1024},
                # Traversal attempts must be silently dropped by metainfo_files.
                {b'path': [b'..', b'escape.mkv'], b'length': 1000},
                {b'path': [b'sub/slash.mkv'], b'length': 1000},
            ],
        }
        raw = bencode({b'info': info})
        meta = torrent_id.inspect(raw)
        names = [f['name'] for f in meta['files']]
        self.assertEqual(names, ['Sintel_2010.mkv', 'TearsOfSteel_2012.mkv', 'Sintel_sample_clip.mkv', 'README.txt'])
        self.assertEqual(meta['video_count'], 2)

    def test_hybrid_and_pure_v2_identities(self):
        file_tree = {
            b'ElephantsDream': {
                b'ElephantsDream_1080p.mkv': {
                    b'': {b'length': 2 * 1024 * 1024, b'pieces root': b'\x22' * 32},
                }
            }
        }
        hybrid_info = {
            b'name': b'ElephantsDream',
            b'meta version': 2,
            b'piece length': 512 * 1024,
            b'pieces': b'\x33' * 80,
            b'file tree': file_tree,
        }
        hybrid_raw = bencode({b'info': hybrid_info})
        info_bytes = bencode(hybrid_info)
        sha1 = hashlib.sha1(info_bytes).hexdigest()
        sha256 = hashlib.sha256(info_bytes).hexdigest()
        meta = torrent_id.inspect(hybrid_raw)
        self.assertEqual(meta['ids'], [sha256[:40], sha1, sha256])
        self.assertFalse(meta['pure_v2'])
        self.assertEqual(meta['files'], [{'name': 'ElephantsDream/ElephantsDream_1080p.mkv', 'size': 2 * 1024 * 1024}])

        # Nor does this leave anything for the garbage collector.
        self.addCleanup(gc.enable)
        gc.disable()
        gc.collect()
        torrent_id.inspect(hybrid_raw)
        self.assertEqual(gc.collect(), 0)

        pure_v2_info = dict(hybrid_info)
        del pure_v2_info[b'pieces']
        pure_v2_raw = bencode({b'info': pure_v2_info})
        self.assertTrue(torrent_id.is_pure_v2(pure_v2_raw))

    def test_trackers_deduplication_and_filtering(self):
        raw = bencode({
            b'announce': b'https://tracker-a.example.org/announce',
            b'announce-list': [
                [b'https://tracker-a.example.org/announce', b'udp://tracker-b.example.org:6969'],
                [b'ftp://ignored.example.org/announce', b'http://tracker-c.example.org/announce'],
            ],
            b'info': {b'name': b'test.bin', b'length': 1024, b'piece length': 1024, b'pieces': b'\x00' * 20},
        })
        self.assertEqual(
            torrent_id.trackers(raw),
            [
                'https://tracker-a.example.org/announce',
                'udp://tracker-b.example.org:6969',
                'http://tracker-c.example.org/announce',
            ],
        )

    def test_magnet_ids_hex_base32_and_v2(self):
        v1_hex = 'a' * 40
        v1_b32 = base64.b32encode(bytes.fromhex(v1_hex)).decode('ascii')
        v2_hex = 'b' * 64
        self.assertEqual(torrent_id.magnet_ids(f'magnet:?xt=urn:btih:{v1_hex.upper()}'), [v1_hex])
        self.assertEqual(torrent_id.magnet_ids(f'magnet:?xt=urn:btih:{v1_b32}'), [v1_hex])
        self.assertEqual(
            torrent_id.magnet_ids(f'magnet:?xt=urn:btmh:1220{v2_hex}&xt=urn:btih:{v1_hex}'),
            [v2_hex[:40], v2_hex, v1_hex],
        )
        with self.assertRaises(ValueError):
            torrent_id.magnet_ids('https://example.org/not-a-magnet')
        with self.assertRaises(ValueError):
            torrent_id.magnet_ids('magnet:?dn=BigBuckBunny')

    def test_a_torrent_that_has_been_read_does_not_wait_for_the_garbage_collector(self):
        self.addCleanup(gc.enable)
        gc.disable()
        good, *_ = make_v1_single_torrent()
        for raw in (good, good + b'e'):
            before = sys.getrefcount(raw)
            with contextlib.suppress(ValueError):
                torrent_id.inspect(raw)
            self.assertEqual(sys.getrefcount(raw), before)

    def test_malformed_bencode_rejected(self):
        bad_payloads = [
            b'',
            b'not-bencode',
            b'd4:infoi01ee',  # leading-zero integer
            b'd4:infod1:ai1e1:ai2eee',  # duplicate dict key
            b'd4:infod4:name4:testeeextra',  # trailing garbage
            b'd3:foo3:bare',  # missing info dict
            b'l' * 60 + b'e' * 60,  # excessive depth
        ]
        for payload in bad_payloads:
            with self.assertRaises(ValueError, msg=f'Should reject {payload!r}'):
                torrent_id.inspect(payload)


if __name__ == '__main__':
    unittest.main()
