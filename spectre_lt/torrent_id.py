"""Bounded bencode validation and BitTorrent infohash extraction from raw info bytes."""
import base64
import hashlib
import os
import re
from urllib.parse import parse_qs, urlsplit

HASH_RE = re.compile(r'^[a-f0-9]{40}(?:[a-f0-9]{24})?$')
_VIDEO_EXTS = frozenset({'.mkv', '.mp4', '.avi', '.m4v', '.webm', '.ts', '.mov'})
_SAMPLE_RE = re.compile(r'(?i)(?:^|[ /._-])sample[ /._-]')
MAX_TORRENT_BYTES = 4 * 1024 * 1024
MAX_BENCODE_DEPTH = 50


def is_valid_hash(value):
    """Return True for a valid lowercase 40-char (v1/truncated v2) or 64-char (v2) hex infohash."""
    return isinstance(value, str) and bool(HASH_RE.fullmatch(value.lower()))


def names_a_key(tracker):
    """Whether the address of a tracker holds more than the tracker, as that of a private one does: a key of the user."""
    try:
        parts = urlsplit(tracker)
        return bool(parts.query or parts.fragment or parts.username or parts.password
                    or parts.path.rstrip('/') not in ('', '/announce', '/announce.php')
                    or any(len(label) >= 20 for label in (parts.hostname or '').split('.')))
    except ValueError:
        return True


def main_file(files):
    """The number of the file that somebody wants who names none. files: (name, size) of each.

    The first video that is at least half as large as the largest, so the film and not its trailer, and the first episode of a
    season. Without a video the first such file of any kind.
    """
    files = [(number, name, size) for number, (name, size) in enumerate(files) if size > 0]
    files = [file for file in files if is_video_name(file[1])] or files
    largest = max((size for *_, size in files), default=0)
    return next((number for number, _, size in files if 2 * size >= largest), 0)


def is_video_name(name):
    """Return True when filename looks like a primary video file (excluding sample clips)."""
    return os.path.splitext(name)[1].lower() in _VIDEO_EXTS and not _SAMPLE_RE.search(name)


def _decode(raw):
    """Decode bencoded metainfo while preserving the exact raw bytes of the info dictionary."""
    if not raw or len(raw) > MAX_TORRENT_BYTES:
        raise ValueError('Torrent file is empty or exceeds 4 MiB limit')
    info = None

    def read(i, depth=0):
        nonlocal info
        if depth > MAX_BENCODE_DEPTH or i >= len(raw):
            raise ValueError('Malformed bencoded torrent')
        ch = raw[i:i + 1]
        if ch == b'i':
            end = raw.find(b'e', i)
            if end < 0:
                raise ValueError('Malformed bencoded integer')
            v = raw[i + 1:end]
            if not re.fullmatch(rb'-?(0|[1-9][0-9]*)', v) or len(v) > 20:
                raise ValueError('Invalid bencoded integer')
            return int(v), end + 1
        if ch in (b'd', b'l'):
            obj = {} if ch == b'd' else []
            i += 1
            while i < len(raw) and raw[i:i + 1] != b'e':
                key, i = read(i, depth + 1)
                if ch == b'd':
                    if not isinstance(key, bytes) or key in obj:
                        raise ValueError('Invalid bencoded dictionary')
                    begin = i
                    value, i = read(i, depth + 1)
                    obj[key] = value
                    if depth == 0 and key == b'info':
                        info = raw[begin:i]
                else:
                    obj.append(key)
            if i >= len(raw):
                raise ValueError('Truncated bencoded container')
            return obj, i + 1
        colon = raw.find(b':', i)
        if colon < 0:
            raise ValueError('Malformed bencoded byte string')
        length = raw[i:colon]
        if not re.fullmatch(rb'0|[1-9][0-9]*', length) or len(length) > 8:
            raise ValueError('Invalid bencoded byte string length')
        end = colon + 1 + int(length)
        if end > len(raw):
            raise ValueError('Truncated bencoded byte string')
        return raw[colon + 1:end], end

    try:
        obj, end = read(0)
        if end != len(raw) or not isinstance(obj, dict) or not isinstance(obj.get(b'info'), dict) or not info:
            raise ValueError('Missing info dictionary in torrent metainfo')
        return obj, info
    except (IndexError, KeyError, OverflowError) as exc:
        raise ValueError('Malformed bencoded torrent') from exc
    finally:
        read = None  # It refers to itself, and with it the torrent would stay until the garbage collector comes.


def _reject_symlink_entry(attrs):
    if not isinstance(attrs, dict):
        return
    if b'symlink path' in attrs:
        raise ValueError('Torrents containing BEP 47 symlink entries are not allowed')
    attr = attrs.get(b'attr')
    if isinstance(attr, bytes) and b'l' in attr:
        raise ValueError('Torrents containing BEP 47 symlink entries are not allowed')


def _tree_files(tree, parts=()):
    """Every file of a BEP 52 file tree: the parts of its path, and its attributes."""
    for name, child in tree.items():
        if isinstance(child, dict):
            if name:
                yield from _tree_files(child, (*parts, name))
            else:
                yield list(parts), child


def _check_no_symlinks(info):
    _reject_symlink_entry(info)
    files = info.get(b'files')
    if isinstance(files, list):
        for entry in files:
            _reject_symlink_entry(entry)
    file_tree = info.get(b'file tree')
    if isinstance(file_tree, dict):
        for _, attrs in _tree_files(file_tree):
            _reject_symlink_entry(attrs)


def metainfo_files(info):
    """Yield sanitized file entries ({name, size}) from v1, hybrid, or BEP 52 file-tree info dicts."""
    def entry(parts, attrs):
        _reject_symlink_entry(attrs)
        size = attrs.get(b'length')
        if (
            not parts
            or not all(
                isinstance(p, bytes) and p not in (b'', b'.', b'..') and b'/' not in p and b'\\' not in p
                for p in parts
            )
            or type(size) is not int
            or size <= 0
        ):
            return
        yield {'name': b'/'.join(parts).decode('utf-8', 'replace'), 'size': size}

    if isinstance(info.get(b'files'), list):
        for f in info[b'files']:
            if isinstance(f, dict):
                parts = f.get(b'path.utf-8') or f.get(b'path')
                if isinstance(parts, list):
                    yield from entry(parts, f)
    elif isinstance(info.get(b'file tree'), dict):
        for parts, attrs in _tree_files(info[b'file tree']):
            yield from entry(parts, attrs)
    else:
        yield from entry([info.get(b'name.utf-8') or info.get(b'name')], info)


def inspect(raw):
    """Single-pass bencode decode returning parsed metainfo and normalized torrent metadata."""
    obj, info_bytes = _decode(raw)
    info = obj[b'info']
    _check_no_symlinks(info)
    sha1 = hashlib.sha1(info_bytes).hexdigest()
    meta_v2 = info.get(b'meta version') == 2
    if meta_v2:
        sha256 = hashlib.sha256(info_bytes).hexdigest()
        # libtorrent 2.0 info_hash_t.get_best() prefers the truncated v2 hash first.
        ids = [sha256[:40], sha1, sha256]
    else:
        ids = [sha1]
    pure_v2 = meta_v2 and not isinstance(info.get(b'pieces'), bytes)
    private = info.get(b'private') == 1
    pl = info.get(b'piece length')
    piece_length = pl if type(pl) is int and pl > 0 else 0
    files = list(metainfo_files(info))
    video_count = sum(1 for f in files if is_video_name(f['name']))
    raw_name = info.get(b'name.utf-8') or info.get(b'name') or b''
    name = raw_name.decode('utf-8', 'replace') if isinstance(raw_name, bytes) else ''
    return {
        'obj': obj,
        'info': info,
        'ids': ids,
        'pure_v2': pure_v2,
        'private': private,
        'piece_length': piece_length,
        'files': files,
        'video_count': video_count,
        'name': name,
    }


def identities(raw):
    """Return ordered infohash identities for a raw bencoded .torrent payload."""
    return inspect(raw)['ids']


def is_pure_v2(raw):
    """Return True for BitTorrent v2-only metainfo lacking v1 SHA-1 piece hashes."""
    return inspect(raw)['pure_v2']


def trackers(raw):
    """Extract unique HTTP(S)/UDP tracker announce URLs from a bencoded torrent."""
    obj, _ = _decode(raw)
    urls = []

    def add(val):
        if isinstance(val, bytes):
            s = val.decode('utf-8', 'ignore').strip()
            if s.startswith(('http://', 'https://', 'udp://')) and s not in urls:
                urls.append(s)

    add(obj.get(b'announce'))
    ann_list = obj.get(b'announce-list')
    if isinstance(ann_list, list):
        for tier in ann_list:
            if isinstance(tier, list):
                for item in tier:
                    add(item)
            else:
                add(tier)
    return urls


def magnet_ids(value):
    """Extract normalized v1/v2 infohashes from a magnet URI."""
    if not isinstance(value, str):
        raise ValueError('Magnet URI must be a string')
    u = urlsplit(value)
    if u.scheme.lower() != 'magnet' or len(value) > 16384:
        raise ValueError('Expected a valid magnet URI')
    out = []
    for xt in parse_qs(u.query).get('xt', []):
        low = xt.lower()
        if low.startswith('urn:btih:'):
            h = xt[9:]
            if re.fullmatch('[A-Fa-f0-9]{40}', h):
                out.append(h.lower())
            elif re.fullmatch('[A-Za-z2-7]{32}', h):
                out.append(base64.b32decode(h.upper()).hex())
        elif re.fullmatch(r'urn:btmh:1220[a-f0-9]{64}', low):
            out += [low[13:53], low[13:]]
    if not out:
        raise ValueError('Magnet URI does not contain a valid BitTorrent infohash')
    return list(dict.fromkeys(out))
