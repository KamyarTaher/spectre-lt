"""Direct libtorrent 2.0 instant-seek BitTorrent and streaming engine.

Engineering highlights:
- Instant random-seek streaming via staggered set_piece_deadline windows, multi-piece
  landing_window seek focus, and whole_pieces_threshold=0 (eliminates frontier stranding).
- Early EOF warming and verified Matroska SeekHead lookup, plus urgent tail focus
  for MKV Cues and MP4 moov atoms.
- Flat RAM profile under libtorrent 2.0: 64 GiB mmap_file_size_cutoff + always_pwrite +
  disk_io_write_mode=enable_os_cache + POSIX_FADV_DONTNEED after idle verification.
- Priority verification queue placing active playback frontier pieces ahead of background work.
- TCP-first transport, adaptive Wi-Fi/Ethernet limits, and automatic background-torrent yield
  during active streaming.
- Permanent ownership with parallel atomic fastresume persistence across restarts.
"""
import base64
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
import contextlib
from dataclasses import dataclass, field
import errno
import functools
import hashlib
import ipaddress
import itertools
import logging
import os
from pathlib import Path
import queue
import socket
import struct
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

try:
    import libtorrent as lt
except ImportError:  # pragma: no cover - guarded for environments without python3-libtorrent
    lt = None


def _libraries():
    """The files of libtorrent's library that this process has loaded, by device and number. None if the system does not say."""
    try:
        with open('/proc/self/maps', 'rb') as maps:  # As bytes: a name may be in any encoding.
            # By the name of the file: Homebrew keeps Python's part in a folder called libtorrent-rasterbar.
            return {tuple(line.split()[3:5]) for line in maps if line.rpartition(b'/')[2].startswith(b'libtorrent-rasterbar.so')}
    except OSError:
        return None


_of_python = _libraries()  # Before the module below, which would load the one it was built for.

try:
    import spectre_lt._swarm as _swarm  # In this form a missing file is a ModuleNotFoundError.
except Exception as exc:  # Not built, or built for another libtorrent or Python. See build_native.py.
    _swarm, _swarm_missing = None, exc

from spectre_lt import _matroska
from spectre_lt._ram import VerifiedRAM, WaitingSlice
from spectre_lt.config import (
    DEFAULT_PORT,
    IDLE_UPLOAD_RATE_LIMIT,
    PLAY_BUFFER_DL_LIMIT,
    PLAY_DL_LIMIT,
    PLAY_UPLOAD_RATE_LIMIT,
    Config,
    compute_stream_dl_limit,
    tail_start,
)
from spectre_lt.ledger import (
    PERSISTENT_STATES,
    Ledger,
    is_client_rejection,
    tracker_host,
)
from spectre_lt import torrent_id

log = logging.getLogger('spectre_lt.engine')

STOP_ANNOUNCE_TIMEOUT = 8.0
PREBUFFER_STALE_SECONDS = 120.0
OPENING_WATCHDOG_SECONDS = 12.0
RESUME_SAVE_INTERVAL = 300.0
IDLE_SEED_RESUME_INTERVAL = 3600.0
SEED_STATUS_INTERVAL = 15.0
DISK_RETRY_SECONDS = 30.0
DEADLINE_WINDOW = 4
DEADLINE_STEP_MS = 1000
FIRST_CUTS_BYTES = 6 * 1024**2  # reserve the landing across clusters, even on a slow line
FIRST_CUTS_SECONDS = 1  # Default minimum for a blocked reader, within that reservation.
MIN_READ_AHEAD = 1024**2
READ_AHEAD_SECONDS = 0.2
FAST_RATE = 2 * MIN_READ_AHEAD / READ_AHEAD_SECONDS
NEXT_DEADLINE_MS = 1500
PICTURE_BYTES = 1024**2         # what a player reads from the keyframe on before it shows a picture, at least
ORDER_STEP = 256 * 1024         # how far a reader moves within a piece before the order of blocks follows
INDEX_BYTES = 1024**2           # of an index whose size is not known yet
AIM_SECONDS = 2.5               # how long an aimed position stays wanted without a new sign
TRACKER_SECONDS = 3.0           # the trackers of a magnet link have that long before the DHT is asked
ALONE_SECONDS = 2.0             # without a single peer before uTP is tried as well
MAGNET_SECONDS = 60.0           # a magnet link without an answer may do so that long while somebody else reads
# Where the DHT is entered. libtorrent itself knows only the last one, which tells whoever asks again three nodes.
DHT_SERVERS = 'router.bittorrent.com:6881,router.utorrent.com:6881,dht.transmissionbt.com:6881,dht.libtorrent.org:25401'
DHT_LOOKUP_SECONDS = 0.5
DHT_AGAIN_SECONDS = 30.0        # a film that gets something now and then does not ask the servers more often
ANNOUNCE_SKIPPED = 180           # libtorrent: this address has no way to the tracker
# As many peers as a film may have, at once. Only with the native scheduler, which chooses among them: libtorrent's
# picker gives a block to the first peer with room, and with more peers that is more often a slow one.
MANY_PEERS = {
    # libtorrent tries 30 addresses when the first ones come in and ten more a second later. Most of those from the
    # DHT are dead, and each held the place of another peer for 15 seconds.
    'torrent_connect_boost': 100,
    'connection_speed': 100,
    'peer_connect_timeout': 4,
    'dht_search_branching': 16,  # Questions under way per search. A few dead nodes keep a search with 5 waiting.
}
OPENING_SLOTS = 120             # connections for a film that opens, tries at dead addresses included
OPENING_SECONDS = 5.0           # a dead one takes up to 4 seconds to be known as such
UTP_SOCKET = 1 << 17            # libtorrent's peer_info::utp_socket, absent from the Python binding
SEED = 1 << 10                  # peer_info::seed
IDLE_PEER = 1 << 3 | 1 << 9 | 1 << 12  # peer_info::remote_choked, on_parole, snubbed: gets no urgent block
TAIL_WARM_DEADLINE_MS = 350
TAIL_GUARD_SECONDS = 0.050
SHORT_SLICE = 256 * 1024
BLOCK = 16 * 1024               # what libtorrent asks a peer for, and writes, at once
OPINION_SECONDS = 0.5           # how long one request for a block of zeros waits for a second peer to say the same
BLOCK_LINGER = 2.0              # block alerts stay on this long after the last unverified wait
BLOCK_ALERT_QUEUE = 20_000      # libtorrent drops alerts, piece_finished included, beyond its default 2,000
LATE_POLL_SECONDS = 0.05        # how often a wait is checked for blocks held up by slow peers
LATE_SECONDS = 0.04             # held by slow peers alone that long, so two checks in a row: ask again
LATE_PATIENCE = 0.5             # on a slow line, where whatever arrives twice delays the reader
LATE_PAUSE = 0.1                # a torrent is left alone that long afterwards, twice as long each time
LATE_PAUSE_LIMIT = 1.0          # that a piece stays held, up to this
LATE_RTT_LIMIT = 0.2            # a peer that has sent nothing yet gets one round trip, up to this
LATE_MIN_RATE = 64 * 1024       # a peer slower than that is no help to anybody
VERIFY_RETRY_DELAYS = (0.0, 0.005, 0.010, 0.020, 0.040, 0.080, 0.150)
MAX_CONNS_DOWNLOAD = 48
MAX_CONNS_WIFI = 40
MAX_CONNS_SEED = 8
MAX_CONNS_BACKGROUND = 4
BACKGROUND_DL_LIMIT = 64 * 1024
SHARED_CACHE_MAX = 4  # Legacy export. VerifiedRAM enforces byte limits for all slices.


def _require_lt(lt_mod=None):
    mod = lt if lt_mod is None else lt_mod
    if mod is None:
        raise RuntimeError(
            'python3-libtorrent (>= 2.0) is required to run LtEngine. '
            'Install python3-libtorrent via your OS package manager or use the provided Dockerfile.'
        )
    return mod


def _deadline_count(piece_length, file_size):
    """Bound the prebuffer deadline pipeline by byte size (~4-16 MiB)."""
    target_bytes = min(16 * 1024**2, max(4 * 1024**2, int(file_size or 0) // 400))
    plen = max(1, int(piece_length or 0))
    return max(1, min(DEADLINE_WINDOW, (target_bytes + plen - 1) // plen))


def _encode_ranges(pieces):
    """Compact sorted piece indices into inclusive [lo, hi] runs."""
    if not pieces:
        return []
    seq = sorted(pieces)
    out = []
    lo = hi = seq[0]
    for p in seq[1:]:
        if p == hi + 1:
            hi = p
        else:
            out.append([lo, hi])
            lo = hi = p
    out.append([lo, hi])
    return out


def _main_file(fs):
    pad = getattr(getattr(lt, 'file_storage', None), 'flag_pad_file', 0)
    return torrent_id.main_file((fs.file_path(i), 0 if pad and fs.file_flags(i) & pad else fs.file_size(i)) for i in range(fs.num_files()))


def _resolve_file_index(ti, file_index=None, file_name=''):
    """The file with this name. Where the name does not settle it, because it occurs twice or libtorrent has
    changed it, the number does, if there is one. Without both it is the film."""
    if ti is None:
        raise ValueError('Torrent metadata not yet available')
    fs = ti.files()
    number = None if file_index is None else int(file_index)
    if file_name:
        norm_want = file_name.replace('\\', '/').strip('/')
        if not norm_want:
            raise ValueError(f'Invalid file_name: {file_name!r}')
        exact = []
        suffix = []
        for i in range(fs.num_files()):
            fp = fs.file_path(i).replace('\\', '/').lstrip('/')
            if fp == norm_want:
                exact.append((i, fp))
            elif fp.endswith('/' + norm_want):
                suffix.append((i, fp))
        found = exact or suffix
        if len(found) == 1:
            return found[0][0]
        if found and number not in {i for i, _ in found}:
            matches = ', '.join(fp for _, fp in found[:5])
            raise ValueError(f'Ambiguous file_name {file_name!r}; matched: {matches}')
        if number is None:
            raise ValueError(f'File not found in torrent: {file_name!r}')
    resolved = _main_file(fs) if number is None else number
    if not 0 <= resolved < fs.num_files():
        raise ValueError(f'File index out of range: {resolved}')
    return resolved


def _tracker_url(alert):
    try:
        return str(alert.tracker_url())
    except Exception:
        return str(getattr(alert, 'url', '') or '')


def _discovery_mask():
    """Keep a private torrent off discovery, and a magnet link until it is known what it leads to. See _ask_the_dht."""
    return (getattr(lt.torrent_flags, 'disable_dht', 0) | getattr(lt.torrent_flags, 'disable_lsd', 0)
            | getattr(lt.torrent_flags, 'disable_pex', 0))


def _asks_all(params):
    """Whether a torrent may ask all its trackers at once: when it is public. A magnet link does not tell. None if it has but one.

    One that a torrent file names twice counts twice: libtorrent would ask it twice. What the resume data say again it leaves out.
    """
    ti = getattr(params, 'ti', None)
    named = [t.url for t in ti.trackers()] if ti is not None else []
    named += {*(getattr(params, 'trackers', None) or ())}.difference(named)
    return None if len(named) < 2 else ti is not None and not ti.priv()


def _every_tracker(at_once):
    """All trackers of a torrent, or one after the other. Up to 2.0.12 libtorrent has the names of the two exchanged."""
    return {'announce_to_all_tiers': at_once, 'announce_to_all_trackers': at_once}


def _broken_off(data, size, width, pieces):
    """Where the first of these blocks begins that its peer has broken off, or None.

    Some peers lose the rest of a block and go on with the next one. Whoever counts the bytes takes that for more of this one, so
    the header of the next stands in the middle: the length of the message, its number 7, a piece, and where the block begins
    in it.
    """
    header = struct.pack('>IB', 9 + size, 7)
    at = data.find(header)
    while at >= 0:
        block = at // size * size
        rest = data[at + len(header):block + size]
        if len(rest) < 8:  # The end of the block cuts it off.
            return block
        piece, begin = struct.unpack_from('>II', rest)
        if piece < pieces and begin < width and not begin % size:
            return block
        at = data.find(header, at + 1)
    return None


def _network_settings(wireless, config=None):
    wifi_conns = int(getattr(config, 'wifi_connections', 180) or 180)
    return {
        'connections_limit': wifi_conns if wireless else 240,
        'recv_socket_buffer_size': 256 * 1024 if wireless else 0,
        # 768 KiB asked from one peer is twice what 8 MB/s needs at 40 ms. With longer queues the
        # last blocks of an urgent piece wait behind everything else its slowest peer was asked.
        'max_out_request_queue': 48 if wireless else 500,
    }


def build_settings(
    config=None,
    *,
    port=None,
    listen_interfaces=None,
    download_rate_limit=None,
    upload_rate_limit=None,
    extra=None,
    lt_module=None,
):
    """Build tuned libtorrent 2.0 session settings for low-latency instant-seek streaming.

    DHT and LSD follow Config.enable_dht / Config.enable_lsd for public torrents;
    libtorrent automatically disables DHT, LSD, and PEX per-torrent whenever a torrent
    has private=1 (BEP 27).
    """
    mod = _require_lt(lt_module)
    cfg_obj = config if config is not None else Config.from_env()
    cat = mod.alert.category_t

    use_port = int(cfg_obj.port if port is None else port)
    if listen_interfaces is None:
        if cfg_obj.listen_interfaces:
            listen_interfaces = cfg_obj.listen_interfaces
        else:
            # IPv4-only by default: hosts without a global IPv6 default route otherwise emit
            # immediate "skipping tracker announce (unreachable)" alerts on [::] endpoints.
            listen_interfaces = f'0.0.0.0:{use_port}'

    wireless = cfg_obj.is_wireless()
    up_limit = int(cfg_obj.idle_upload_limit if upload_rate_limit is None else upload_rate_limit)
    if download_rate_limit is None:
        dl_limit = cfg_obj.effective_idle_dl_limit(wireless=wireless)
    else:
        dl_limit = max(0, int(download_rate_limit))

    settings = {
        'whole_pieces_threshold': 0,
        'close_redundant_connections': False,
        'min_reconnect_time': 1,
        # Nobody would ever ask it for a private torrent, but its servers would hear of us.
        'enable_dht': bool(cfg_obj.enable_dht and not cfg_obj.private_only),
        'dht_bootstrap_nodes': DHT_SERVERS,
        'enable_lsd': bool(cfg_obj.enable_lsd and not cfg_obj.private_only),
        'enable_upnp': False,
        'enable_natpmp': False,
        # TCP first. A peer without uTP (rTorrent has none) costs 0.4 s to find out, and a uTP peer slowed down
        # by a throttled playback needs seconds to speed up again at the next seek. See _allow_utp.
        'enable_outgoing_utp': False,
        'enable_incoming_utp': True,
        'mixed_mode_algorithm': 0,  # prefer_tcp: an incoming uTP peer must not hold the others back
        'utp_connect_timeout': 400,
        'utp_syn_resends': 1,
        'tick_interval': 25,
        'strict_end_game_mode': False,
        **_network_settings(wireless, cfg_obj),
        'listen_interfaces': listen_interfaces,
        'stop_tracker_timeout': int(STOP_ANNOUNCE_TIMEOUT),
        **_every_tracker(not cfg_obj.private_only),  # Only for public torrents, see _add_torrent.
        'tracker_completion_timeout': 12,
        'tracker_receive_timeout': 8,
        'piece_timeout': 3,
        'request_timeout': 3,
        'connection_speed': 40,
        'request_queue_time': 1,
        'max_queued_disk_bytes': 16 * 1024 * 1024,
        # Keep block writes off the synchronous flush path. The independent SHA-1
        # verifier can pread hot pages before the verifier or reader drops them.
        'disk_io_write_mode': int(mod.io_buffer_mode_t.enable_os_cache),
        'peer_turnover': 15,
        'peer_turnover_cutoff': 60,
        'peer_turnover_interval': 30,
        'max_peerlist_size': 500,
        'aio_threads': 4,
        'hashing_threads': 1,
        'upload_rate_limit': up_limit,
        # Charging TCP/IP overhead against a small playback upload allowance
        # can throttle incoming data even when no payload is being uploaded.
        'rate_limit_ip_overhead': False,
        'download_rate_limit': dl_limit,
        'alert_queue_size': 100_000,  # A large restart can overflow the queue even before block reads begin.
        'alert_mask': (
            cat.status_notification
            | cat.error_notification
            | cat.tracker_notification
            | cat.piece_progress_notification
            | cat.storage_notification
            | cat.performance_warning
        ),
    }
    # Guard libtorrent 2.0-specific memory/disk/socket knobs against default_settings().
    defaults = mod.default_settings()
    if 'recv_socket_buffer_size' not in defaults:
        settings.pop('recv_socket_buffer_size')
    optional = {
        # 64 GiB (in 16 KiB blocks): disables mmap so RSS stays flat and POSIX_FADV_DONTNEED works.
        'mmap_file_size_cutoff': 4 * 1024 * 1024,
        'disk_write_mode': 0,  # always_pwrite
        'send_socket_buffer_size': 128 * 1024,
    }
    for k, v in optional.items():
        if k in defaults:
            settings[k] = v
    if extra:
        settings.update(extra)
    return settings


def open_session(settings):
    """A session of libtorrent that writes each block as it comes.

    2.1 by default keeps the blocks of a piece in memory until it has all of them. A reader who does not wait for the hash
    would get none before. The way of 2.0 is still there.
    """
    if not hasattr(getattr(lt, 'session_params', None), 'disk_io_constructor'):
        return lt.session(settings)
    params = lt.session_params()
    params.settings = settings
    # As 2.0 chooses. Both write at once. A name that it does not know, libtorrent takes for its default without a word.
    params.disk_io_constructor = f"{'mmap' if sys.maxsize > 2 ** 32 else 'posix'}_disk_io_constructor"
    return lt.session(params)


def _trackers(handle):
    """What libtorrent knows of each tracker of a torrent.

    Each address of ours asks for itself, and one without a way to the tracker fails. So this is how it goes for the one that fares
    best. 2.0 also tells it for the first, whatever that one says.
    """
    def fares(state):
        # A torrent of which some files are not wanted says "paused" and never "started". Then the counts tell of an answer.
        answered = state.get('start_sent') or state.get('scrape_complete', -1) >= 0
        failed = state.get('fails') or (state.get('last_error') or {}).get('value')
        return 4 if answered and not failed else 3 if state.get('updating') else 2 if failed else 1

    def says(state):
        # Without a way libtorrent does not even ask. Then an address that had no need to ask yet says more.
        without_a_way = (state.get('last_error') or {}).get('value') == ANNOUNCE_SKIPPED and not state.get('updating')
        return 0 if without_a_way else fares(state)

    def best(tracker):
        return max((max(address.get('info_hashes') or ({},), key=fares) for address in tracker.get('endpoints') or ()), key=says, default={})

    return [{**t, **best(t)} for t in handle.trackers() if isinstance(t, dict)]


def _with_sources(ti, handle):
    """The torrent with the trackers and web seeds of its magnet link. 2.1 makes a new one from the metadata, which has none."""
    trackers = [(t['url'], int(t.get('tier') or 0)) for t in handle.trackers() if isinstance(t, dict) and t.get('url')]
    seeds = [str(url) for url in handle.url_seeds()]
    known, web = {t.url for t in ti.trackers()}, {w['url'] for w in ti.web_seeds()}
    if known.issuperset(url for url, _ in trackers) and web.issuperset(seeds):
        return ti
    ti = lt.torrent_info(ti)  # The other one is libtorrent's own.
    for url, tier in trackers:
        if url not in known:
            ti.add_tracker(url, tier)
    for url in seeds:
        if url not in web:
            ti.add_url_seed(url)
    return ti


def _seeding_time(st):
    if hasattr(st, 'finished_duration') and not hasattr(st, 'finished_time'):  # libtorrent 2.1
        return int(max(st.finished_duration, st.seeding_duration).total_seconds())
    return max(int(getattr(st, 'finished_time', 0) or 0), int(getattr(st, 'seeding_time', 0) or 0))


_looking_up = set()  # Servers whose lookup is still running. A resolver that hangs is not asked again meanwhile.
_looking_up_lock = threading.Lock()
_dht_found = {}  # (server, family) -> its last addresses. They still count when a lookup fails or takes too long.


def _dht_addresses(servers, family=socket.AF_INET, seconds=DHT_LOOKUP_SECONDS, stopped=lambda: False):
    """The addresses of these servers as far as they are known in time, or all of them by name.

    libtorrent looks up one name after the other and starts its DHT after the last one. A torrent that is added
    before that waits a quarter of an hour until the DHT is asked for its peers.
    """
    done = queue.SimpleQueue()

    def look_up(server):
        host, _, port = server.rpartition(':')
        try:
            _dht_found[server, family] = {f'[{a[0]}]:{port}' for *_, a in socket.getaddrinfo(host, port, family, socket.SOCK_DGRAM)}
        except OSError:
            pass
        finally:
            with _looking_up_lock:
                _looking_up.discard(server)
            done.put(server)

    with _looking_up_lock:
        names = [name for name in servers.split(',') if name not in _looking_up]
        _looking_up.update(names)
    limit = time.monotonic() + seconds
    for name in names:
        threading.Thread(target=look_up, args=(name,), name='lt-dht-lookup', daemon=True).start()
    waiting = len(names)
    while waiting and (left := limit - time.monotonic()) > 0 and not stopped():
        with contextlib.suppress(queue.Empty):
            done.get(timeout=min(left, 0.05))
            waiting -= 1
    return ','.join(sorted(set().union(*(_dht_found.get((name, family), ()) for name in servers.split(','))))) or servers


def _ipv4(address):
    """None for a name, for an address of IPv6, and for the short forms that other functions would take."""
    try:
        return ipaddress.IPv4Address(address)
    except ValueError:
        return None


def _own_addresses(settings):
    """Where the engine may ask servers of the DHT by itself: out by the way that libtorrent takes, or not at all.

    Only for an engine that listens everywhere, or on this machine alone. The address of one card may be that of a tunnel, as
    may its name. libtorrent then stays on that card, but a socket bound to its address leaves by the default route. And
    nothing goes past a proxy.
    """
    if any(settings.get(name) for name in ('proxy_type', 'i2p_hostname', 'anonymous_mode', 'outgoing_interfaces')):
        return []
    addresses = [interface.strip().rpartition(':')[0] for interface in settings['listen_interfaces'].split(',')]
    return [address for address in addresses if (ip := _ipv4(address)) and (ip.is_unspecified or ip.is_loopback)]


def _nodes_near(hashes, servers, addresses, seconds=DHT_LOOKUP_SECONDS, stopped=lambda: False):
    """The nodes that these servers of the DHT name next to these torrents, those of each answer as soon as it is there.

    libtorrent asks its servers for a torrent only while it knows fewer than three nodes. Otherwise it begins with the eight
    nearest it knows, and ends when those have answered. There are nodes that name nobody but each other, and dead ones.
    This is for IPv4 only, a machine that has nothing but IPv6 is not helped yet.
    """
    numeric = [server for server in servers if _ipv4(server[0])]  # sendto would wait for the resolver, which hangs.
    for address in addresses:
        with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind((address, 0))
            limit, asked = time.monotonic() + seconds, {}
            for info_hash, server in itertools.product(hashes, numeric):
                number = os.urandom(4)
                question = {b't': number, b'y': b'q', b'q': b'get_peers', b'ro': 1, b'a': {b'id': os.urandom(20), b'info_hash': info_hash}}
                with contextlib.suppress(OSError):
                    sock.sendto(lt.bencode(question), server)
                    asked[number] = server
            if not asked:
                continue  # Nobody can be reached from here, as from 127.0.0.1.
            while asked and (left := limit - time.monotonic()) > 0 and not stopped():
                sock.settimeout(min(left, 0.05))
                try:
                    data, sender = sock.recvfrom(4096)
                    answer = lt.bdecode(data)
                    if answer[b'y'] != b'r' or asked[answer[b't']] != sender:
                        continue
                    del asked[answer[b't']]
                    nodes = [*struct.iter_unpack('>20x4sH', answer[b'r'][b'nodes'])]
                except Exception:  # Nothing yet, or nothing that helps.
                    continue
                # A server on the internet does not send us to somebody's own network, nor to many places at once.
                anywhere = not _ipv4(sender[0]).is_global
                for ip, port in dict.fromkeys(nodes[:16]):
                    ip = ipaddress.IPv4Address(ip)
                    if port and (anywhere or ip.is_global and not ip.is_multicast):
                        yield str(ip), port
            return


def _validate_target_path(save_path, rel_path):
    if not isinstance(rel_path, str) or not rel_path:
        raise ValueError('Invalid relative file path in torrent metainfo')
    if '\x00' in rel_path or '\\' in rel_path or rel_path.startswith('/'):
        raise ValueError('Invalid relative file path in torrent metainfo')
    parts = rel_path.split('/')
    if any(part in ('', '.', '..') for part in parts):
        raise ValueError('Invalid relative file path in torrent metainfo')
    rp = Path(*parts)
    if rp.is_absolute() or '..' in rp.parts:
        raise ValueError('Invalid relative file path in torrent metainfo')
    sp = Path(save_path).resolve()
    full = (sp / rp).resolve()
    if sp not in full.parents:
        raise ValueError('Resolved target file escapes save_path')
    return full


def _validate_torrent_info(ti, save_path, *, private_only=False, lt_module=None):
    """Validate privacy, v1 piece hashes, absence of BEP 47 symlinks, and all file paths."""
    if ti is None:
        raise ValueError('Torrent metadata not yet available')
    if private_only and not ti.priv():
        raise ValueError('Non-private torrent rejected (SPECTRE_LT_PRIVATE_ONLY=true)')
    if hasattr(ti, 'info_hashes'):
        ih = ti.info_hashes()
        if hasattr(ih, 'has_v1') and not ih.has_v1():
            raise ValueError('Pure BitTorrent v2 torrents without v1 piece hashes are not supported')
    mod = lt if lt_module is None else lt_module
    flag_symlink = getattr(getattr(mod, 'file_storage', None), 'flag_symlink', None)
    fs = ti.files()
    for i in range(fs.num_files()):
        if flag_symlink is not None and hasattr(fs, 'file_flags'):
            if int(fs.file_flags(i)) & int(flag_symlink):
                raise ValueError('Torrents containing BEP 47 symlink entries are not allowed')
        _validate_target_path(save_path, fs.file_path(i))


class FileTarget:
    """Per-file streaming view inside a ManagedTorrent (1 target for single files, 1..N for packs)."""

    def __init__(self, ti, save_path, file_index, *, intent='play', cap_bytes=0):
        self.file_index = int(file_index)
        self.intent = intent  # 'play', 'prebuffer', 'prefetch', or 'manual'
        self.cap_bytes = max(0, int(cap_bytes or 0))
        self.save_path = Path(save_path)

        fs = ti.files()
        if not 0 <= self.file_index < fs.num_files():
            raise ValueError(f'File index out of range: {self.file_index}')
        self.file_name = fs.file_path(self.file_index)
        self.file_path = _validate_target_path(self.save_path, self.file_name)
        self.file_size = int(fs.file_size(self.file_index))
        self.file_offset = int(fs.file_offset(self.file_index))
        self.total_size = int(ti.total_size())
        self.piece_length = int(ti.piece_length())
        self.num_pieces = int(ti.num_pieces())
        if self.file_size <= 0 or self.piece_length <= 0:
            raise ValueError('Invalid torrent file or piece size')

        self.first_piece = self.file_offset // self.piece_length
        self.last_piece = (self.file_offset + self.file_size - 1) // self.piece_length
        self.shared_pieces = set()
        if self.file_offset % self.piece_length != 0:
            self.shared_pieces.add(self.first_piece)
        end_byte = self.file_offset + self.file_size
        if end_byte < self.total_size and end_byte % self.piece_length != 0:
            self.shared_pieces.add(self.last_piece)
        # Boundary pieces shared with neighbouring files or hybrid pad files.
        for idx in range(fs.num_files()):
            if idx == self.file_index:
                continue
            off = int(fs.file_offset(idx))
            sz = int(fs.file_size(idx))
            if sz <= 0:
                continue
            p_start = off // self.piece_length
            p_end = (off + sz - 1) // self.piece_length
            if p_start <= self.first_piece <= p_end:
                self.shared_pieces.add(self.first_piece)
            if p_start <= self.last_piece <= p_end:
                self.shared_pieces.add(self.last_piece)

        self.verified = set()
        # Progress (including resume bits) is never authorization to pread.
        self.disk_verified = set()
        self.ram_verified = VerifiedRAM()
        self.wait_buffers = {}  # piece -> active response slots, including oversized shared slices
        self.cache_enabled = intent == 'play'
        self.cues_offset = None
        self.cues_end = None
        self.cues_hint = None  # the same from a start of the file without a hash yet: good for an order of blocks only
        self._cues_header = b''
        self._opening = b''
        self.prefix = 0
        self.complete = False
        self.capped = False
        self.readers = set()
        self.reader_cursors = {}
        self.reader_offsets = {}
        self.reader_epochs = {}
        self.reader_seconds = {}
        self.secondary_waits = {}  # Background reads want a piece without moving the playback cursor.
        self.tail_wait_pieces = {}  # (reader, request) -> exact blocked piece(s)
        self.tail_requests = {}  # (reader, request) -> (urgent, explicit pieces)
        self.landing_windows = {}  # reader -> tuple of pieces needed for first cuts after a seek
        self.aims = {}  # reader -> (byte, expiry): where the viewer points before deciding to seek
        self.early_pieces = set()  # handed to an unverified reader and not verified yet
        self.early_readers = set()  # those that take blocks before the hash of their piece
        self.tail_blocks = {}  # (reader, request) -> the bytes of the index it waits for, for such readers
        self.ordered_at = {}  # reader -> its position in the last order of blocks
        self.landings = {}  # reader -> (piece, time, session bytes): a wait to report once it is over
        self.playback_bps = 0.0
        self.container_bps = 0
        self.seek_cues = None  # optional sorted list of (time_seconds, byte_offset) tuples
        self.expand_after = 0.0
        self.created_at = time.monotonic()
        self.transfer_started_at = None
        self._rate_samples = []
        self.observed_rate = 0.0

    def update_save_path(self, new_save_path):
        self.save_path = Path(new_save_path)
        self.file_path = _validate_target_path(self.save_path, self.file_name)

    def seed_verified_from_bits(self, bits):
        """Populate verified set, prefix, and completion state from libtorrent's have-bitfield."""
        if not bits:
            return
        hi = min(len(bits) - 1, self.last_piece)
        for p in range(self.first_piece, hi + 1):
            if bits[p]:
                self.verified.add(p)
        cur = self.first_piece
        while self.prefix < self.file_size and cur in self.verified:
            self.prefix = self.span(cur)[1]
            cur += 1
        needed = self.last_piece - self.first_piece + 1
        if len(self.verified) >= needed:
            self.complete = True
            self.prefix = self.file_size
            self.clear_cache()
        if self.intent == 'prebuffer':
            head, tail = self.prebuffer_plan()
            self.capped = all(p in self.verified for p in itertools.chain(head, tail))

    def available(self, idx):
        return idx in self.verified or idx in self.ram_verified

    def learn_container(self, a, data):
        """Consume only bytes from a successfully hashed piece, in file coordinates."""
        if (self.cues_offset is None or not self.container_bps) and a <= len(self._opening) < _matroska.OPENING_LIMIT:
            if not a and bytes(data[:4]) != b'\x1aE\xdf\xa3'[:len(data)]:
                return
            self._opening += bytes(data[len(self._opening) - a:_matroska.OPENING_LIMIT - a])
            if self.cues_offset is None:
                self.cues_offset = _matroska.cues_offset(self._opening, self.file_size)
            if not self.container_bps:
                self.container_bps = _matroska.byte_rate(self._opening, self.file_size)
            if ((self.cues_offset is not None and self.container_bps)
                    or len(self._opening) >= min(self.file_size, _matroska.OPENING_LIMIT)):
                self._opening = b''
        if self.cues_offset is not None and self.cues_end is None:
            pos = self.cues_offset + len(self._cues_header)
            if a <= pos < a + len(data):
                self._cues_header += bytes(data[pos - a:pos - a + 12 - len(self._cues_header)])
                size = _matroska.cues_size(self._cues_header, self.file_size - self.cues_offset)
                if size is not None:
                    self.cues_end = self.cues_offset + size
                    self._cues_header = b''

    def clear_cache(self):
        self.ram_verified.clear()
        self._opening = self._cues_header = b''

    def piece_at(self, file_byte):
        clamped = max(0, min(self.file_size - 1, int(file_byte)))
        return (self.file_offset + clamped) // self.piece_length

    def span(self, piece_idx):
        lo = max(0, piece_idx * self.piece_length - self.file_offset)
        hi = min(self.file_size, (piece_idx + 1) * self.piece_length - self.file_offset)
        return lo, hi

    @property
    def frontier_piece(self):
        if self.prefix >= self.file_size:
            return self.last_piece + 1
        return self.piece_at(self.prefix)

    def tail_pieces(self, *, include_waits=True):
        """Warm only the Cues extent, or the final piece until SeekHead is known."""
        if self.cues_offset is None:
            pieces = [self.last_piece]
        else:
            start = self.piece_at(self.cues_offset)
            # Until the size VINT arrives, fetch only the start and any split header.
            end = self.cues_end or self.cues_offset + min(12, max(5, len(self._cues_header) + 1))
            # Bound work for a malformed or exceptionally large declared index.
            last = min(self.piece_at(end - 1), start + 63)
            pieces = list(range(start, last + 1))
        if include_waits:
            for waits in self.tail_wait_pieces.values():
                pieces.extend(p for p in waits if p not in pieces)
        return pieces

    def drop_tail(self, rid, token=None, *, all_requests=False):
        for mapping in (self.tail_requests, self.tail_wait_pieces, self.tail_blocks):
            for key in list(mapping):
                if key == (rid, token) or (all_requests and key[0] == rid):
                    del mapping[key]

    def prebuffer_plan(self):
        """Reserve actual piece slots for EOF Cues so the prefix cannot spend the tail budget."""
        slots = max(1, self.cap_bytes // self.piece_length)
        tail = self.tail_pieces(include_waits=False)
        tail_budget_ok = (
            self.cap_bytes >= 8 * 1024**2
            and (2 + len(tail)) * self.piece_length <= self.cap_bytes
            and self.last_piece - self.first_piece + 1 > slots
        )
        if not tail_budget_ok:
            tail = []
        head = range(self.first_piece, min(self.last_piece + 1, self.first_piece + slots - len(tail)))
        if tail and len(self.verified.union(head, tail)) * self.piece_length > self.cap_bytes:
            tail = []
        return head, tail

    def tail_runway_ready(self):
        return len(self.verified) >= 2 or (self.playback_bps > 0 and self.prefix >= 20 * self.playback_bps)

    def stale_reader(self, rid, epoch):
        return epoch is not None and (rid not in self.readers or int(epoch) < self.reader_epochs.get(rid, 0))

    def set_playback_hints(self, *, playback_bps=None, duration=None, seek_cues=None):
        """Use the selected file's duration in seconds when no explicit byte rate is available."""
        if playback_bps is not None:
            bps = float(playback_bps)
            if bps >= 0:
                self.playback_bps = bps
        elif duration is not None and not self.playback_bps and 0 < float(duration) <= 86400:
            self.playback_bps = self.file_size / float(duration)
        if seek_cues is not None:
            normalized = sorted((float(t), int(off)) for t, off in seek_cues)
            self.seek_cues = normalized or None

    def first_cuts_end(self, byte_offset):
        """Upper bound for the first few cuts, at the bitrate of the media."""
        # An average from file size is a floor for the first second. Only an
        # explicit playback hint should extend the whole eight-second reservation.
        media = 8 * self.playback_bps if self.playback_bps else self.container_bps
        size = int(min(16 * 1024**2, max(FIRST_CUTS_BYTES, media)))
        return min(self.file_size, byte_offset + size) - 1

    def landing_window(self, byte_offset):
        """Reserve the first cuts after a seek, including VBR clusters that outgrow bitrate estimate."""
        p = self.piece_at(byte_offset)
        end = self.first_cuts_end(byte_offset)
        cues = self.seek_cues
        if cues:
            i = max(0, bisect_right(cues, byte_offset, key=lambda c: c[1]) - 1)
            j = bisect_right(cues, cues[i][0] + 6, key=lambda c: c[0]) - 1
            end = max(end, cues[j][1])
        end = min(end, byte_offset + 16 * 1024**2 - 1)
        # An unaligned 16 MiB span can touch three 8 MiB pieces. Keep the
        # two-piece cap for large pieces, and at most four for smaller ones,
        # unless four of them do not even hold the first cuts.
        count = 2 if self.piece_length >= 8 * 1024**2 else max(
            DEADLINE_WINDOW, self.piece_at(self.first_cuts_end(byte_offset)) - p + 1)
        last = min(self.piece_at(end), p + count - 1, self.last_piece)
        return tuple(range(p, last + 1))

    def aim_locked(self, rid, now):
        """(piece, byte) still missing where this reader aims, None when there is nothing to fetch."""
        byte, until = self.aims.get(rid, (0, 0.0))
        if now >= until:
            return None
        missing = next((p for p in self.landing_window(byte) if not self.available(p)), None)
        if missing is None:
            return None
        return missing, byte if missing == self.piece_at(byte) else None

    def reset_rate_locked(self, now):
        self.transfer_started_at = now
        self._rate_samples = []
        self.observed_rate = 0.0

    def record_verified_locked(self, piece_idx, now):
        if piece_idx < self.first_piece or piece_idx > self.last_piece:
            return False
        if piece_idx in self.verified:
            return False
        self.verified.add(piece_idx)
        self.early_pieces.discard(piece_idx)
        for rid, window in list(self.landing_windows.items()):
            if all(p in self.verified for p in window):
                del self.landing_windows[rid]
        cur = self.frontier_piece
        while self.prefix < self.file_size and cur in self.verified:
            self.prefix = self.span(cur)[1]
            cur += 1
        cur_bytes = len(self.verified) * self.piece_length
        if self.transfer_started_at is None:
            self.transfer_started_at = max(self.created_at, now - 1.5)
        if not self._rate_samples:
            self._rate_samples.append((self.transfer_started_at, max(0, cur_bytes - self.piece_length)))
        self._rate_samples.append((now, cur_bytes))
        cutoff = now - 4.0
        while len(self._rate_samples) > 2 and self._rate_samples[1][0] < cutoff:
            self._rate_samples.pop(0)
        t0, b0 = self._rate_samples[0]
        dt = now - t0
        if dt >= 0.15 and cur_bytes > b0:
            self.observed_rate = (cur_bytes - b0) / dt
        needed_count = self.last_piece - self.first_piece + 1
        if len(self.verified) >= needed_count:
            self.complete = True
            self.prefix = self.file_size
            self.clear_cache()
        if self.intent == 'prebuffer':
            head, tail = self.prebuffer_plan()
            self.capped = all(p in self.verified for p in itertools.chain(head, tail))
        return True

    def verified_lead_bytes_locked(self, start_byte):
        if start_byte < 0 or start_byte >= self.file_size:
            return 0
        p = self.piece_at(start_byte)
        if not self.available(p):
            return 0
        if start_byte < self.prefix:
            return self.prefix - start_byte
        end = self.span(p)[1]
        p += 1
        while p <= self.last_piece and self.available(p):
            end = self.span(p)[1]
            p += 1
        return max(0, end - start_byte)

    def metadata_dict(self, mt, *, compact=False):
        data = {
            'hash': mt.hash,
            'file_index': self.file_index,
            'file_path': str(self.file_path),
            'save_path': str(self.save_path),
            'file_name': self.file_name,
            'file_size': self.file_size,
            'file_offset': self.file_offset,
            'piece_length': self.piece_length,
            'first_piece': self.first_piece,
            'last_piece': self.last_piece,
            'shared_pieces': sorted(self.shared_pieces),
            'disk_ranges': _encode_ranges(self.disk_verified),
            'cues_offset': self.cues_offset,
            'cues_end': self.cues_end,
            'intent': self.intent,
            'cap_bytes': self.cap_bytes,
            'prefix': self.prefix,
            'complete': self.complete,
            'capped': self.capped,
            'dl': dict(mt.dl),
            'observed_rate': self.observed_rate,
            'error': mt.error,
            'is_pack': mt.is_pack,
        }
        if compact:
            data['verified_ranges'] = _encode_ranges(self.verified)
        else:
            data['verified'] = sorted(self.verified)
        return data


class ManagedTorrent:
    """In-memory state for one libtorrent handle and its active FileTargets."""

    def __init__(
        self,
        infohash,
        ids,
        handle,
        ti,
        save_path,
        file_index=0,
        *,
        intent='play',
        cap_bytes=0,
        key=(),
        meta=None,
        adopted=False,
        seeding=False,
        name='',
    ):
        self.hash = infohash
        self.ids = list(ids)
        self.handle = handle
        self.ti = ti  # May be None briefly for magnet links awaiting metadata_received_alert.
        self.save_path = Path(save_path)
        self.intent = intent
        self.cap_bytes = max(0, int(cap_bytes or 0))
        self.key = list(key)
        self.meta = dict(meta or {})
        self.adopted = bool(adopted)
        self.checked = False  # libtorrent has reported all that a loaded torrent had already
        self.seeding = bool(seeding)
        self.name = name or (ti.name() if ti is not None else infohash[:12])

        self.targets = {}
        self.primary_file_index = int(file_index or 0)
        self.reader_file = {}
        self.requested_file_name = ''
        self.requested_file_index = None
        self.num_files = 0
        self.num_pieces = 0
        self.piece_length = 0
        self.total_size = 0
        self.is_pack = False
        self.web_seeded = False
        self.private = False
        self.on_dht = None  # a magnet link: whether it may ask the DHT, None until that is decided
        self.tracker_urls = []

        if ti is not None:
            self._init_from_ti(ti, file_index, intent=intent, cap_bytes=cap_bytes)

        self.cond = threading.Condition()
        self.window_lock = threading.Lock()
        self.verified_all = set()
        self.error = ''
        self.tracker_ok = bool(adopted or seeding)
        self.failed_trackers = {}
        self.tracker_err_counts = {}
        self.read_piece_retries = {}
        self.active_deadlines = set()
        self.urgent = set()  # the pieces among them that a reader needs at once
        self.line_rate = 0.0
        self.rate_until = 0.0
        self.deadline_due = {}
        self.armed_pieces = set()
        self.pending_reads = set()
        self.pending_ram = set()
        self.pending_disk = set()
        self.disk_failed = set()
        self.blocks = None  # piece -> indices of its written blocks, None while nobody follows them
        self.waits = {}  # waiter -> (piece, block) a reader is stopped at, block None when it needs them all
        self.quiet_waits = {}  # Wake these readers too, but never cancel peer requests on their behalf.
        self.proof_only = set()  # failed a hash or left half done by an earlier run: never served unverified
        self.hash_failed = set()  # those of them that are in the log
        self.guard_timer = None
        self.last_prios = None
        self.last_order = None
        self.play_baseline = None
        self.window_dirty = False
        self.stopping = False
        self.removed = False
        self.moving_to = None
        self.last_resume_save = time.monotonic()
        self.last_status_poll = 0.0
        self.last_reannounce_at = 0.0
        self.seed_shrink_at = 0.0
        self.disk_retry_at = 0.0
        self.resume_dirty = False
        self.user_dl_limit = 0
        self.applied_limits = (None, None)
        self.paused = False
        self.starting = False
        self.stopped_reply = threading.Event()
        self.removal = threading.Lock()  # two clients may ask for it at the same moment
        self.flushed = threading.Event()
        self.created_at = time.monotonic()
        self.advanced_at = self.created_at
        self.alone_at = self.created_at  # last time a reader had at least one peer here
        self.dry_looks = 0  # so many looks in a row at which somebody waited and nothing came
        self.asks_servers = False  # those of the DHT, in this row of looks
        self.asked_servers_at = float('-inf')
        self.called_at = self.created_at  # last time a file was wanted after nothing was
        self.active_waiters = 0
        self.dl = {
            'speed': 0,
            'seeders': 0,
            'progress': 1.0 if seeding else 0.0,
            'state': 'seeding' if seeding else 'downloading',
            'eta': 0,
        }

    def _init_from_ti(self, ti, file_index=0, *, intent='play', cap_bytes=0):
        self.ti = ti
        self.name = ti.name() or self.name
        fs = ti.files()
        self.num_files = int(fs.num_files())
        self.num_pieces = int(ti.num_pieces())
        self.piece_length = int(ti.piece_length())
        self.total_size = int(ti.total_size())
        video_count = sum(1 for i in range(self.num_files) if torrent_id.is_video_name(fs.file_path(i)))
        self.web_seeded = bool(getattr(ti, 'web_seeds', list)())
        self.private = bool(getattr(ti, 'priv', bool)())
        self.is_pack = video_count > 1
        self.tracker_urls = [t.url for t in ti.trackers() if getattr(t, 'url', '')]
        fidx = int(file_index or 0)
        if self.num_files > 0:
            if not 0 <= fidx < self.num_files or int(fs.file_size(fidx)) <= 0:
                fidx = next((i for i in range(self.num_files) if int(fs.file_size(i)) > 0), 0)
            self.primary_file_index = fidx
            if int(fs.file_size(fidx)) > 0:
                self.targets[fidx] = FileTarget(ti, self.save_path, fidx, intent=intent, cap_bytes=cap_bytes)

    def seed_from_have_bits_locked(self, bits):
        if not bits or self.ti is None:
            return
        for p, has in enumerate(bits):
            if has:
                self.verified_all.add(p)
        for t in self.targets.values():
            t.seed_verified_from_bits(bits)

    @property
    def primary(self):
        return self.targets[self.primary_file_index]

    @property
    def all_readers(self):
        out = set()
        for t in tuple(self.targets.values()):
            out |= t.readers
        return out

    def all_targets_complete(self):
        active_targets = [t for t in self.targets.values() if t.intent in ('play', 'manual', 'prefetch')]
        return bool(active_targets) and all(t.complete for t in active_targets)

    def target_for(self, file_index=None, reader_id=None):
        if file_index is not None:
            return self.targets.get(int(file_index))
        if reader_id is not None:
            fidx = self.reader_file.get(str(reader_id))
            if fidx is not None and fidx in self.targets:
                return self.targets[fidx]
        if self.primary_file_index in self.targets:
            return self.targets[self.primary_file_index]
        return next(iter(self.targets.values()), None)

    def resolve_file_index(self, file_index=None, file_name=''):
        return _resolve_file_index(self.ti, file_index, file_name)

    def file_priorities_list(self, existing_prios=None):
        if existing_prios and len(existing_prios) == self.num_files:
            prios = [int(p) for p in existing_prios]
        else:
            prios = [0] * self.num_files
        for fidx in self.targets:
            if 0 <= fidx < self.num_files and prios[fidx] == 0:
                prios[fidx] = 1
        if not any(prios) and prios:
            prios[self.primary_file_index] = 1
        return prios

    def ensure_target_locked(self, file_index, *, intent='play', cap_bytes=0, replace_prebuffer=False):
        fidx = int(file_index)
        now = time.monotonic()
        if replace_prebuffer and self.intent == 'prebuffer' and intent == 'play':
            for old_idx in list(self.targets):
                if (
                    old_idx != fidx
                    and self.targets[old_idx].intent == 'prebuffer'
                    and not self.targets[old_idx].readers
                ):
                    self.targets.pop(old_idx).clear_cache()
        if fidx in self.targets:
            t = self.targets[fidx]
            if intent == 'play' and t.intent != 'play':
                t.intent = 'play'
                t.cap_bytes = 0
                t.capped = False
                t.cache_enabled = True
                t.reset_rate_locked(now)
            elif intent == 'prebuffer' and t.intent == 'prefetch':
                t.intent = 'prebuffer'
                t.cap_bytes = max(0, int(cap_bytes or 0))
            if intent == 'play':
                self.primary_file_index = fidx
                self.intent = 'play'
                self.cap_bytes = 0
            return t, False
        t = FileTarget(self.ti, self.save_path, fidx, intent=intent, cap_bytes=cap_bytes)
        if self.verified_all:
            bits = [i in self.verified_all for i in range(self.num_pieces)]
            t.seed_verified_from_bits(bits)
        self.targets[fidx] = t
        if intent == 'play':
            self.primary_file_index = fidx
            self.intent = 'play'
            self.cap_bytes = 0
        return t, True

    def expire_aims_locked(self, now):
        """Forget positions nobody aims at any more. True when the window must follow."""
        gone = [(t, rid) for t in self.targets.values() for rid, (_, until) in t.aims.items() if until <= now]
        for t, rid in gone:
            del t.aims[rid]
        return bool(gone)

    def written_end_locked(self, target, piece_idx, pos, stop):
        """File offset up to which the blocks from pos on are written, pos itself when its own is not."""
        done = (self.blocks or {}).get(piece_idx, ())
        if piece_idx in self.proof_only or piece_idx in self.disk_failed or piece_idx in target.shared_pieces:
            return pos
        size = min(BLOCK, self.piece_length)
        base = piece_idx * self.piece_length - target.file_offset
        end = pos
        while end < stop and (end - base) // size in done:
            end = base + ((end - base) // size + 1) * size
        return min(end, stop)

    def targets_covering_piece_locked(self, piece_idx):
        return [t for t in self.targets.values() if t.first_piece <= piece_idx <= t.last_piece]

    def record_verified_locked(self, piece_idx, now, target=None):
        targets = [target] if target is not None else self.targets_covering_piece_locked(piece_idx)
        changed = False
        for t in targets:
            if t.record_verified_locked(piece_idx, now):
                changed = True
        if changed:
            self.verified_all.add(piece_idx)
            if self.blocks:
                self.blocks.pop(piece_idx, None)
            self.tracker_ok = True
            self.error = ''
            self.advanced_at = now
            self.resume_dirty = True
            self.cond.notify_all()
        return changed

    def metadata_dict(self, file_index=None, *, compact=False):
        return self.target_for(file_index=file_index).metadata_dict(self, compact=compact)


def _is_paused(st, mod=None):
    """libtorrent 2.1 has no status.paused any more. The flag says the same in both."""
    if hasattr(st, 'flags'):
        return bool(st.flags and st.flags & (mod or lt).torrent_flags.paused)
    return bool(getattr(st, 'paused', False))


def _torrent_state(st, total_wanted=None, *, lt_module=None):
    """Map libtorrent torrent_status to a concise operational state string."""
    mod = _require_lt(lt_module)
    s = st.state
    states = mod.torrent_status.states
    paused = _is_paused(st, mod)
    wanted_done = (total_wanted == 0) or (
        total_wanted is not None and int(st.total_wanted_done) >= total_wanted
    )
    finished = bool(st.is_seeding or st.is_finished or wanted_done)
    if s in (states.checking_files, states.checking_resume_data):
        return 'checkingUP' if finished else 'checkingDL'
    if s == states.downloading_metadata:
        return 'metaDL'
    if paused:
        return 'stoppedUP' if finished else 'stoppedDL'
    if finished:
        return 'uploading' if int(st.upload_payload_rate) > 0 else 'stalledUP'
    return 'downloading' if int(st.download_payload_rate) > 0 else 'stalledDL'


def compute_window_locked(mt, file_prios=()):
    """Pure scheduling snapshot. No handle calls under the torrent condition."""
    prios = [0] * mt.num_pieces
    deadlines = {}
    if mt.stopping or mt.ti is None:
        return prios, deadlines

    def offer(p, priority, ms=None):
        prios[p] = max(prios[p], priority)
        if ms is not None:
            deadlines[p] = min(ms, deadlines.get(p, ms))

    play = [t for t in mt.targets.values() if t.intent in ('play', 'manual') and not t.complete]
    active = [t for t in play if t.readers]
    active_end = max((t.last_piece for t in active), default=-1)
    cold = [t for t in play if t.intent == 'play' and not t.available(t.first_piece)]
    if mt.is_pack and not active and not cold:
        fs = mt.ti.files()
        for i, fp in enumerate(file_prios):
            if fp > 0 and i not in mt.targets and fs.file_size(i) > 0:
                off = fs.file_offset(i)
                for p in range(off // mt.piece_length, (off + fs.file_size(i) - 1) // mt.piece_length + 1):
                    offer(p, 1)

    # Keep one missing piece wanted besides the urgent ones. With no wanted work libtorrent tells
    # every peer it is not interested: they choke, and some only reconsider ten seconds later.
    def ensure_keepalive(t, prefer_from):
        for p in itertools.chain(range(prefer_from, t.last_piece + 1),
                                 range(t.first_piece, min(prefer_from, t.last_piece + 1))):
            if prios[p] < 7 and not t.available(p):
                offer(p, 1)
                return

    now = time.monotonic()

    def focus(t, start, offset, *, blocked, rid=None):
        p = start
        while p <= t.last_piece and t.available(p):
            p += 1
        if p > t.last_piece:
            ensure_keepalive(t, t.frontier_piece)
            return
        offer(p, 7, 0)
        hi = p
        if p == start and offset is not None and t.span(p)[1] - offset < SHORT_SLICE and p < t.last_piece:
            hi = p + 1
            if not t.available(hi):
                offer(hi, 7, 0)
        if blocked:
            # Reserve enough pieces to stay at the landing, but don't queue that entire
            # reservation. A player can need only a MiB before it asks for the index or
            # jumps again. Allow 200 ms of traffic on a faster line to keep peers busy.
            pos = t.span(p)[0] if offset is None else offset
            needed = t.piece_at(t.first_cuts_end(pos))
            last = needed
            if now < mt.rate_until and mt.line_rate < FAST_RATE:
                seconds = t.reader_seconds.get(rid, FIRST_CUTS_SECONDS)
                budget = max(MIN_READ_AHEAD, seconds * int(t.playback_bps or t.container_bps),
                             int(mt.line_rate * READ_AHEAD_SECONDS))
                last = min(needed, t.piece_at(pos + budget - 1))
            ahead = max(1, last - hi)
        else:
            needed, ahead = hi + 6, 6
        follow = [q for q in range(hi + 1, min(hi + ahead, t.last_piece) + 1) if not t.available(q)]
        for q in follow:
            offer(q, 6 if q == hi + 1 and not blocked else 2)
        if follow and follow[0] <= needed:
            # libtorrent cancels everything in flight when an urgent piece enters an empty list.
            # A second one, due later, keeps the list filled from one piece to the next.
            offer(follow[0], 2, NEXT_DEADLINE_MS)
        elif not follow:
            ensure_keepalive(t, t.frontier_piece)

    # Background play targets (no readers AND piece 0 already verified) want the full file at
    # prio=1 so they finish to 100% seeding.
    if not active:
        for t in play:
            if t in cold:
                focus(t, t.first_piece, 0, blocked=True)
            elif not cold:
                prios[t.first_piece:t.last_piece + 1] = [1] * (t.last_piece - t.first_piece + 1)

    for t in active or play:
        if not active and t in cold:
            continue
        urgent = set()
        warming = set()
        for key, (immediate, extras) in t.tail_requests.items():
            if key not in t.tail_wait_pieces:
                pieces = sorted(extras) if extras else t.tail_pieces(include_waits=False)
                if immediate:
                    first = next((p for p in pieces if not t.available(p)), None)
                    if first is not None:
                        urgent.add(first)
                else:
                    warming.update(pieces)
        for waits in t.tail_wait_pieces.values():
            urgent.update(waits)
        urgent = {p for p in urgent if not t.available(p)}
        for p in urgent:
            offer(p, 7, 0)
        if len(t.readers) <= 1 and (urgent or now < t.expand_after):
            ensure_keepalive(t, t.frontier_piece)
            continue

        frontier = t.frontier_piece
        remote = False
        # A landing reservation controls how long to stay here, not how many
        # pieces race at priority 7. Other readers retain their own cursor.
        cursors = dict(t.reader_cursors)
        for rid in t.readers:
            if not any(key[0] == rid for key in t.tail_wait_pieces) and not any(
                key[0] == rid and demand[0] for key, demand in t.tail_requests.items()
            ):
                cursors.setdefault(rid, frontier)
        for rid, cursor in cursors.items() or [(None, frontier)]:
            # A reader served before the hash can leave a piece that still lacks its first blocks, or
            # that fails. Keep it wanted while the reader is near, or it would stay unverified.
            for q in t.early_pieces:
                if 0 < (cursor - q) * t.piece_length <= max(16 * 1024**2, t.piece_length) and not t.available(q):
                    offer(q, 2)
            if cursor > t.first_piece and not t.available(t.first_piece):
                offer(t.first_piece, 2)  # A jump can still need the header before its hash arrives.
            aim = t.aim_locked(rid, now)
            if aim is not None and (cursor > t.last_piece or t.available(cursor)):
                # The reader is safe for now, the position it aims at is not.
                focus(t, *aim, blocked=True, rid=rid)
                remote = True
                continue
            window = t.landing_windows.get(rid, ())
            landing = next((p for p in window if not t.available(p)), None)
            if landing is not None and cursor <= landing:
                p = landing
                remote = True
            elif cursor > frontier + 1 or landing is not None:
                p = cursor
                remote = True
            else:
                p = max(cursor, frontier)
            if p > t.last_piece:
                ensure_keepalive(t, frontier)
                continue
            blocked = not t.available(cursor) if cursor <= t.last_piece else False
            offset = t.reader_offsets.get(rid, t.span(p)[0]) if cursor == p else None
            focus(t, p, offset, blocked=blocked, rid=rid)
        for p in t.secondary_waits.values():
            if not t.available(p):
                offer(p, 2)
        # Warm exact Cues piece immediately once piece 0 is verified (and not remote-seeking)
        # so the very first timeline seek finds Cues hot in RAM or disk without stealing
        # priority-7/deadline-0 focus from the immediate playback frontier.
        if not remote and t.intent == 'play' and t.available(t.first_piece):
            warming.update(t.tail_pieces(include_waits=False))
        if not remote:
            for p in sorted(warming):
                if not t.available(p):
                    offer(p, 6, TAIL_WARM_DEADLINE_MS)
                    break

    if cold and not active:
        return prios, deadlines
    for t in mt.targets.values():
        if t.complete or t.intent not in ('prebuffer', 'prefetch'):
            continue
        if t.intent == 'prefetch' and not t.cap_bytes:
            head, tail = range(t.first_piece, t.last_piece + 1), []
        else:
            head, tail = t.prebuffer_plan()
        if t.intent == 'prebuffer' and not play and not t.available(t.first_piece):
            offer(t.first_piece, 7, 0)
            if len(head) > 1:
                offer(t.first_piece + 1, 1)
            continue
        k = 0
        for p in head:
            if p <= active_end:
                continue
            if t.intent == 'prebuffer' and not play:
                offer(p, 4)
                if not t.available(p) and k < _deadline_count(t.piece_length, t.file_size):
                    offer(p, 7 if k == 0 else 6, k * DEADLINE_STEP_MS)
                    k += 1
            else:
                offer(p, 1)
        if not play and t.tail_runway_ready():
            for p in tail:
                if not t.available(p):
                    offer(p, 6, TAIL_WARM_DEADLINE_MS)
    return prios, deadlines


def reading_order_locked(mt, prios):
    """(ranges, waited): the blocks of a torrent in the order its readers need them, for the native scheduler.

    A range is (piece, first block, end). The first `waited` ranges hold what a reader is stopped at and what
    a picture needs after it. Then come the rest of its piece and the other pieces of the window. The list is
    empty when nobody reads: libtorrent then downloads by itself.
    """
    size = min(BLOCK, mt.piece_length)
    width = mt.piece_length

    def end_of(p):
        return -(-min(width, mt.total_size - p * width) // size)

    def cut(t, start, stop):
        """The blocks that hold these bytes of a file."""
        a, b = t.file_offset + start, t.file_offset + stop
        return [(p, max(0, a - p * width) // size, min(end_of(p), -(-(b - p * width) // size)))
                for p in range(a // width, (b - 1) // width + 1)]

    def proven(t, ranges, whole=False):
        """The same, but all of a piece that nobody may read before its hash."""
        return [(p, 0, end_of(p)) if whole or p in mt.proof_only or p in t.shared_pieces else (p, first, end)
                for p, first, end in ranges]

    waited, index, rest = [], [], []
    if not mt.all_readers:
        return [], 0
    for t in mt.targets.values():
        if t.complete or t.intent not in ('play', 'manual'):
            continue
        # The first jump reads the index at the end of the file. It is small: fetch it behind the first picture.
        cues = t.cues_offset if t.cues_offset is not None else t.cues_hint
        if cues is not None and t.readers:
            index += proven(t, cut(t, cues, min(t.file_size, t.cues_end or cues + INDEX_BYTES)),
                            whole=t.readers - t.early_readers)
        for key, pieces in t.tail_wait_pieces.items():
            waited += (proven(t, cut(t, *t.tail_blocks[key])) if key in t.tail_blocks
                       else [(p, 0, end_of(p)) for p in pieces])
        for rid in t.readers:
            p = t.reader_cursors.get(rid, t.frontier_piece)
            if p > t.last_piece or t.available(p):
                t.ordered_at.pop(rid, None)
                continue
            # A player reads the index again at every jump. Its position can wait, but what is under way there goes on.
            first_of_all = rest if any(key[0] == rid for key in t.tail_wait_pieces) else waited
            offset = max(t.span(p)[0], t.reader_offsets.get(rid, 0))
            t.ordered_at[rid] = offset
            seconds = t.reader_seconds.get(rid, FIRST_CUTS_SECONDS)
            stop = min(t.file_size, offset + max(PICTURE_BYTES, seconds * int(t.playback_bps or t.container_bps)))
            for q, first, end in cut(t, offset, stop):
                if rid in t.early_readers and q not in mt.proof_only and q not in t.shared_pieces:
                    first_of_all.append((q, first, end))
                    rest += [(q, end, end_of(q)), (q, 0, end_of(q))]
                else:
                    first_of_all.append((q, 0, end_of(q)))
    # Pieces behind the reader, like the first one of the film, only need their hash. They come last.
    here = min((t.reader_cursors.get(rid, t.frontier_piece) for t in mt.targets.values() for rid in t.readers),
               default=0)
    ahead = [(p, 0, end_of(p)) for p in sorted((p for p, prio in enumerate(prios) if prio),
                                               key=lambda p: (prios[p] != 7, p < here, p))]
    ahead = [r for r in ahead if r[0] not in mt.verified_all and r not in waited][:64]
    # The whole of a large piece can take seconds. Then the next two pieces of the film go first.
    at = 0 if sum(end - first for _, first, end in index) * size <= 4 * 1024**2 else 2
    # Reads beside the picture, of subtitles for example, come right behind it.
    beside = [r for p, b in mt.quiet_waits.values() for r in ((p, b or 0, end_of(p)), (p, 0, b or 0))]
    # A block has one place, the first: a peer too slow for what is waited for must not find it again further on.
    order, taken, urgent = [], {}, 0
    for n, (p, first, end) in enumerate(waited + beside + ahead[:at] + index + rest + ahead[at:], 1):
        parts = [(first, end)] if first < end and p not in mt.verified_all else []
        for a, b in taken.get(p, ()):
            parts = [(x, y) for c, d in parts for x, y in ((c, min(d, a)), (max(c, b), d)) if x < y]
        order += [(p, *part) for part in parts]
        taken.setdefault(p, []).extend(parts)
        if n <= len(waited):
            urgent = len(order)
    return order, urgent


def can_send(peer, idx):
    flags = int(peer.flags)
    return not flags & IDLE_PEER and bool(flags & SEED or (idx < len(have := peer.pieces) and have[idx]))


def slow_holders(blocks, block, rates, available=lambda peer: True):
    """The peers that hold what a reader waits for, if all of them are slow, else nothing.

    That is one block, or all the missing ones when block is None. A faster peer only counts when it
    could send that piece now: asking again would change nothing otherwise, and would cancel what
    it is sending for other pieces.
    """
    missing, held = 0, []
    for i, b in enumerate(blocks):
        if b['state'] < 2 and block in (None, i):
            missing += 1
            if b['state'] == 1 and b['num_peers'] < 2:  # Two: another peer was asked for it already.
                held.append(tuple(b['peer']))
    if not held or len(held) < missing:
        return ()  # Written, on its way twice, or free for the next peer that has room.
    enough = max(LATE_MIN_RATE, 3 * max(rates.get(peer, 0) for peer in held))
    return tuple(set(held)) if any(rate > enough and available(peer) for peer, rate in rates.items()) else ()


@dataclass
class Stall:
    """What _late_loop remembers of a torrent from one check to the next."""
    seen: float
    paces: dict = field(default_factory=dict)  # peer -> (bytes, time, rate)
    since: dict = field(default_factory=dict)  # piece -> when only slow peers were first seen to hold it
    pieces: set = field(default_factory=set)  # asked again and still waited for
    tries: int = 0  # for these pieces
    asked_at: float = float('-inf')
    flowing_since: float | None = None

    def rested(self, now):
        """Requests need some time to bear fruit, and more each time they did not free the piece."""
        return now - self.asked_at >= min(LATE_PAUSE_LIMIT, LATE_PAUSE * 2 ** min(max(0, self.tries - 1), 10))

    def pace(self, peers, now):
        """libtorrent refreshes its own rates once a second, too late for a start."""
        fresh = now - self.seen < 1
        paces = {}
        for key, peer in peers.items():
            before, then, rate = self.paces.get(key, (peer.total_download, now, 0.0)) if fresh else (0, now, 0.0)
            if now > then:
                rate = (rate + (peer.total_download - before) / (now - then)) / 2
            paces[key] = peer.total_download, now, rate
        self.paces, self.seen = paces, now
        return {key: rate for key, (_, _, rate) in paces.items()}


class LtEngine:
    """Standalone libtorrent 2.0 streaming and seeding engine."""

    direct = False  # the native scheduler asks the peers for the blocks of the readers

    def __init__(
        self,
        config=None,
        *,
        ledger=None,
        port=None,
        listen_interfaces=None,
        stop_announce_timeout=STOP_ANNOUNCE_TIMEOUT,
        prebuffer_stale_seconds=PREBUFFER_STALE_SECONDS,
        opening_watchdog_seconds=OPENING_WATCHDOG_SECONDS,
        load_persistent=True,
        apply_loopback_rate_limit=False,
        extra_settings=None,
        on_complete=None,
        metadata_loader=None,
        abandon_fn=None,
    ):
        _require_lt()
        self.config = config if config is not None else Config.from_env()
        self.config.ensure_dirs()
        self.ledger = ledger if ledger is not None else Ledger(self.config)
        self.port = int(self.config.port if port is None else port)
        self.stop_announce_timeout = float(stop_announce_timeout)
        self.prebuffer_stale_seconds = float(prebuffer_stale_seconds)
        self.opening_watchdog_seconds = float(opening_watchdog_seconds)
        self.on_complete = on_complete
        self.metadata_loader = metadata_loader
        self.abandon_fn = abandon_fn or self.ledger.abandon_files

        self._wireless = self.config.is_wireless()
        self._plain = {}  # what the native scheduler has changed in the session settings
        self._utp_out = False
        self._failcount = 3     # libtorrent's own default
        cfg = build_settings(
            self.config,
            port=self.port,
            listen_interfaces=listen_interfaces,
            extra=extra_settings,
        )
        self._own_addresses = _own_addresses(cfg)
        self._dht_waiting = set()  # films for which the servers of the DHT are to be asked
        self._dht_worker = None  # the thread that does so
        self._dht_family = socket.AF_UNSPEC if '[' in cfg['listen_interfaces'] else socket.AF_INET
        if cfg['enable_dht']:
            cfg['dht_bootstrap_nodes'] = _dht_addresses(cfg['dht_bootstrap_nodes'], self._dht_family)
        self.session = open_session(cfg)
        if not self.config.native_scheduler:
            log.info('Native scheduler switched off')
        elif _swarm is None and isinstance(_swarm_missing, ModuleNotFoundError):
            log.info('No native scheduler, starts and jumps take longer. '
                     'To build it: python3 -m spectre_lt.build_native')
        else:
            try:
                if _swarm is None:
                    raise _swarm_missing
                if not hasattr(_swarm, 'agreed'):
                    raise RuntimeError('built for an older spectre-lt, run build_native again')
                # A module that was built for 2.0 brings that along when Python has 2.1, and only knows its own. So there has to
                # be one library, the same before and after the module came. There were two before when somebody else had
                # loaded the module, and none when Python's libtorrent has its library inside.
                if not _of_python or len(_of_python) != 1 or _libraries() != _of_python:
                    raise RuntimeError('built for another libtorrent, run build_native again')
                try:
                    _swarm.attach(self.session)
                except TypeError as exc:  # Python's libtorrent has its library inside, and Boost knows the session as a stranger.
                    raise RuntimeError('built for another libtorrent, run build_native again') from exc
                settings = self.session.get_settings()
                self._plain = {name: settings[name] for name in MANY_PEERS}
                self.session.apply_settings(MANY_PEERS)
                self.direct = True
                log.info('Native scheduler in use')
            except Exception as exc:  # Built for another libtorrent than the one Python has loaded.
                log.warning('Native scheduler not in use: %s', str(exc).partition('\n')[0])
        self._blocks_lock = threading.Lock()
        self._queue_lock = threading.Lock()
        self._blocks_until = 0.0  # block alerts are on until then, 0 while they are off
        self._alert_settings = {
            'alert_mask': cfg['alert_mask'],
            'alert_queue_size': cfg.get('alert_queue_size') or lt.default_settings()['alert_queue_size'],
        }
        self._pump_pass = 0
        if apply_loopback_rate_limit:
            ipf = lt.ip_filter()
            ipf.add_rule('0.0.0.0', '255.255.255.255', 1 << self.session.global_peer_class_id)
            self.session.set_peer_class_filter(ipf)

        self.lock = threading.RLock()
        self._limits_lock = threading.Lock()
        self._background_dl_limit = BACKGROUND_DL_LIMIT
        self._boost_until = 0.0
        self._explicit_rates = {key: int(value) for key, value in (extra_settings or {}).items()
                                if key in ('download_rate_limit', 'upload_rate_limit')}
        self.boot_id = f'{os.getpid()}:{time.monotonic_ns()}'
        self.torrents = {}    # primary hash -> ManagedTorrent
        self.handle_map = {}  # libtorrent str(info_hash) or alias -> ManagedTorrent
        self._claiming = []   # the hash of each claim, and of what is added, whose row may be there before its torrent is
        self._claiming_lock = threading.Lock()
        self._adding = []     # who is adding which hashes at this moment
        self._added = threading.Condition()
        self.verify_q = queue.PriorityQueue()
        self._verify_seq = itertools.count()
        # A stalled sparse-file retry must never delay alert-buffer hashing.
        self._ram_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix='lt-ram')
        self._ram_slots = threading.BoundedSemaphore(4)
        self._resume_writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix='lt-resume')
        self.lifecycle_q = queue.Queue()
        self.shutdown_ev = threading.Event()
        self._rpc_closing = threading.Event()
        self._bg_lock = threading.Lock()
        self._bg_threads = set()
        self._last_perf_warning = {}
        self._disk_queue = None
        self._dht = bool(cfg['enable_dht'])
        self._dht_nodes = None  # that it knows, at the last look while somebody reads
        self._last_ledger_retry = 0.0
        self.ledger_retry_interval = 10.0
        self._alerts_lost = False
        self._checked_early = set()  # handles whose check was over before anybody could find them by an alert
        self._refused_by = {refusal['host'] for refusal in self.ledger.kill_switches()}  # trackers
        self._turns = threading.Lock()
        self._in_turn = []  # handles of torrents whose trackers are asked one after the other,
        self._held_back = []  # and of public ones that so have asked only their first

        self._pump_thread = threading.Thread(target=self._pump_loop, name='lt-pump', daemon=True)
        self._verify_thread = threading.Thread(target=self._verify_loop, name='lt-verify', daemon=True)
        self._supervise_thread = threading.Thread(target=self._supervise_loop, name='lt-supervise', daemon=True)
        self._late_thread = threading.Thread(target=self._late_loop, name='lt-late', daemon=True)
        self._lifecycle_thread = threading.Thread(target=self._lifecycle_loop, name='lt-lifecycle', daemon=True)
        self._pump_thread.start()
        self._verify_thread.start()
        self._supervise_thread.start()
        if not self.direct:
            self._late_thread.start()
        self._lifecycle_thread.start()

        if load_persistent:
            self._load_persistent()

    def _lookup_mt(self, infohash):
        h = (infohash or '').lower()
        if not h:
            return None
        with self.lock:
            return self.torrents.get(h) or self.handle_map.get(h)

    def _lookup_any(self, ids):
        """A torrent of v1 and v2 has several hashes, and a link to it may name only one of them."""
        return next(filter(None, map(self._lookup_mt, ids)), None)

    def _iter_mts(self):
        with self.lock:
            return list(self.torrents.values())

    @property
    def _download_connections(self):
        if not self._wireless:
            return MAX_CONNS_DOWNLOAD
        cfg = getattr(self, 'config', None)
        return min(
            int(getattr(cfg, 'wifi_torrent_connections', MAX_CONNS_WIFI)),
            int(getattr(cfg, 'wifi_connections', 180)),
        )

    def _reconcile_download_limits(self, *, bg_limit=None):
        """Give incomplete files with live readers first use of the session budget.

        Call outside self.lock and mt.cond. Serializes snapshot through apply so
        a slow poll cannot overwrite a newer attach, detach, or user limit.
        """
        with self._limits_lock:
            if bg_limit is not None:
                cap = int(bg_limit)
                self._background_dl_limit = cap if 0 < cap < BACKGROUND_DL_LIMIT else BACKGROUND_DL_LIMIT
            live = set()
            downloads = []
            seeds = []
            for mt in self._iter_mts():
                with mt.cond:
                    if mt.stopping or mt.removed or mt.handle is None:
                        continue
                    entry = (mt, mt.handle, mt.user_dl_limit)
                    if mt.seeding:
                        seeds.append((*entry, bool(mt.seed_shrink_at)))
                    else:
                        if not mt.paused and any(t.readers for t in mt.targets.values() if not t.complete):
                            live.add(mt)
                        downloads.append((*entry, mt.paused))

            now = time.monotonic()
            normal = self._download_connections
            # Simultaneous streams share the Wi-Fi radio's active peer budget.
            active_slots = max(2, normal // len(live)) if self._wireless and live else normal
            reserved = 0
            for mt, handle, limit, paused in downloads:
                slots = normal
                if mt in live:
                    slots = active_slots
                elif live and not paused:
                    limit = min(limit or self._background_dl_limit, self._background_dl_limit)
                    slots = MAX_CONNS_BACKGROUND
                if not paused:
                    reserved += slots
                if self.direct and mt in live and not self._wireless and now - mt.called_at < OPENING_SECONDS:
                    slots = OPENING_SLOTS  # Not at the expense of the seeds. Afterwards the dead ones go first.
                self._apply_limits(mt, handle, limit, slots)

            # With many active seeds, eight slots each can exhaust the session limit
            # before a new reader connects. Reserve download slots first.
            seed_slots = MAX_CONNS_SEED
            if live and seeds:
                remaining = _network_settings(self._wireless, getattr(self, 'config', None))['connections_limit'] - reserved
                seed_slots = min(MAX_CONNS_SEED, max(2, remaining // len(seeds)))
            for mt, handle, limit, grace in seeds:
                # Preserve existing connections through the completion announce
                # grace period without reopening slots already yielded to a reader.
                slots = seed_slots
                if grace and not live:
                    slots = max(seed_slots, mt.applied_limits[1] or 0)
                self._apply_limits(mt, handle, limit, slots)

    @staticmethod
    def _apply_limits(mt, handle, limit, slots):
        last_limit, last_slots = mt.applied_limits
        try:
            if limit != last_limit:
                handle.set_download_limit(limit)
            if slots != last_slots:
                handle.set_max_connections(slots)
            mt.applied_limits = (limit, slots)
        except RuntimeError:
            mt.applied_limits = (None, None)

    def _refresh_network(self):
        """Retune connection and idle rate limits when the default route changes between Wi-Fi and Ethernet."""
        wireless = self.config.is_wireless()
        if wireless == self._wireless:
            return
        settings = _network_settings(wireless, self.config)
        with self.lock:
            self._boost_until = 0.0
            settings['download_rate_limit'] = self.config.effective_idle_dl_limit(wireless=wireless)
            settings['upload_rate_limit'] = self.config.idle_upload_limit
            settings.update(self._explicit_rates)
            self.session.apply_settings(settings)
            self._wireless = wireless
        self._reconcile_download_limits()

    def _allow_utp(self, needed):
        """TCP reaches any normal swarm. A file left without a single peer may also try uTP, and so may a magnet link that
        leads nowhere: Docker on a Mac, for one, lets hardly any connection by TCP through."""
        if needed != self._utp_out:
            self.session.apply_settings({'enable_outgoing_utp': needed})
            self._utp_out = needed

    def _call_peers(self, mt, handle):
        """A torrent with nothing left to fetch strikes every seed off its list, and libtorrent does not put them
        back when something is wanted again: the next file of a finished pack, or the rest of a prebuffered
        one, would wait for strangers. It only counts them again when this limit changes, and only
        looks at the result when the number of connections does."""
        try:
            self._failcount = 7 - self._failcount
            self.session.apply_settings({'max_failcount': self._failcount})
            if self.direct:
                mt.called_at = time.monotonic()
                self._reconcile_download_limits()
            slots = mt.applied_limits[1] or MAX_CONNS_SEED
            handle.set_max_connections(slots + 1)
            handle.set_max_connections(slots)
        except Exception as exc:
            log.debug('Peers not called for %s: %s', mt.hash[:8], type(exc).__name__)

    def _spawn_bg(self, target, *args, name='lt-bg'):
        def _run():
            try:
                target(*args)
            finally:
                with self._bg_lock:
                    self._bg_threads.discard(threading.current_thread())

        t = threading.Thread(target=_run, name=name, daemon=True)
        with self._bg_lock:
            self._bg_threads.add(t)
        t.start()
        return t

    def wake_all(self):
        """Unblock waiting RPC threads immediately before daemon shutdown."""
        self._rpc_closing.set()
        added = getattr(self, '_added', None)
        if added is not None:
            with added:
                added.notify_all()
        for mt in self._iter_mts():
            with mt.cond:
                mt.cond.notify_all()

    def _load_persistent(self):
        """Reload all permanent LT_ACTIVE/LT_SEEDING torrents from fastresume on startup."""
        rows = self.ledger.list_owners(PERSISTENT_STATES, include_torrent=True)
        rows.sort(key=lambda row: row['state'] == 'LT_SEEDING')  # Those that are not finished do not wait for the others.
        loaded = []
        for row in rows:
            h = row['hash']
            try:
                raw = bytes(row['torrent']) if row.get('torrent') else b''
                resume_bytes = self.ledger.read_resume(h)
                user_limit = 0
                params = None
                if resume_bytes:
                    try:
                        params = lt.read_resume_data(resume_bytes)
                    except Exception as exc:
                        log.warning('Damaged fastresume for %s: %s', h[:8], exc)
                if params is not None:
                    # Only apply a per-torrent download cap explicitly saved by set_torrent_limit.
                    if params.download_limit > 0 and lt.bdecode(resume_bytes).get(b'spectre-user-limit'):
                        user_limit = params.download_limit
                    if raw:
                        params.ti = lt.torrent_info(raw)
                    if row.get('save_path'):
                        params.save_path = row['save_path']
                elif raw:
                    ti = lt.torrent_info(raw)
                    params = lt.add_torrent_params()
                    params.ti = ti
                    params.save_path = row['save_path']
                    params.flags &= ~lt.torrent_flags.paused
                    if ti.priv():
                        params.flags |= _discovery_mask()
                    params.storage_mode = lt.storage_mode_t.storage_mode_sparse
                    if ti.files().num_files() > 1 and row.get('selected_files'):
                        fprios = [0] * ti.files().num_files()
                        for fidx in row['selected_files']:
                            if 0 <= fidx < len(fprios):
                                fprios[fidx] = 1
                        if any(fprios):
                            params.file_priorities = fprios
                else:
                    log.warning('Forgetting %s, there is neither its torrent nor its fastresume', h[:8])
                    self.ledger.delete_owner(h)  # Nobody could open it, nor claim it again.
                    continue
                if params.ti is None:  # A magnet link that still waits.
                    params.flags |= _discovery_mask()
                Path(params.save_path).mkdir(parents=True, exist_ok=True)
                paused = bool(params.flags & lt.torrent_flags.paused)
                # Paused until its alerts find it, like a new one.
                params.flags = ((params.flags | lt.torrent_flags.sequential_download | lt.torrent_flags.paused)
                                & ~lt.torrent_flags.auto_managed)
                params.download_limit = user_limit or -1
                params.max_connections = MAX_CONNS_SEED if row['state'] == 'LT_SEEDING' else self._download_connections
                handle = self._add_torrent(params)
                live_ti = handle.torrent_file() or params.ti
                st = handle.status(lt.torrent_handle.query_pieces)
                actual_save = st.save_path or params.save_path or row['save_path']
                is_seeding = (row['state'] == 'LT_SEEDING') or bool(st.is_seeding or st.is_finished)
                mt = ManagedTorrent(
                    h,
                    row.get('ids') or [h],
                    handle,
                    live_ti,
                    actual_save,
                    file_index=int(row.get('file_index') or 0),
                    intent=row.get('intent') or 'play',
                    cap_bytes=0,
                    key=row.get('key') or (),
                    meta=row.get('meta') or {},
                    adopted=True,
                    seeding=row['state'] == 'LT_SEEDING',
                )
                mt.user_dl_limit = user_limit
                mt.proof_only.update(params.unfinished_pieces)
                mt.paused = paused
                try:
                    live_trackers = [
                        str(tr['url']) for tr in handle.trackers() if isinstance(tr, dict) and tr.get('url')
                    ]
                    if live_trackers:
                        mt.tracker_urls = live_trackers
                except Exception:
                    pass
                jitter_frac = (int(h[:8], 16) % 1000) / 1000.0 if len(h) >= 8 else 0.0
                now_load = time.monotonic()
                mt.last_resume_save = now_load - jitter_frac * (
                    IDLE_SEED_RESUME_INTERVAL if is_seeding else RESUME_SAVE_INTERVAL
                )
                mt.last_status_poll = now_load - jitter_frac * SEED_STATUS_INTERVAL
                with mt.cond:
                    if live_ti is not None:
                        for fidx in row.get('selected_files') or ():
                            if (
                                0 <= fidx < mt.num_files
                                and fidx not in mt.targets
                                and int(live_ti.files().file_size(fidx)) > 0
                            ):
                                mt.targets[fidx] = FileTarget(live_ti, actual_save, fidx, intent=mt.intent)
                    mt.seed_from_have_bits_locked(list(st.pieces))
                    mt.dl = {
                        'speed': int(st.download_payload_rate),
                        'seeders': int(st.num_seeds),
                        'progress': float(st.progress),
                        'state': _torrent_state(st, int(st.total_wanted)),
                        'eta': 0,
                    }
                self._register(mt)
                if not paused:
                    handle.resume()
                loaded.append(mt)
            except Exception as exc:
                log.exception('Failed to load persistent torrent %s: %s', h[:8], exc)

        if loaded:
            chk_state = lt.torrent_status.states.checking_resume_data
            full_check = lt.torrent_status.states.checking_files
            deadline = time.monotonic() + 3.0
            pending = list(loaded)
            while pending and time.monotonic() < deadline:
                still = []
                for mt in pending:
                    if mt.checked:
                        continue
                    try:
                        st = mt.handle.status(lt.torrent_handle.query_pieces)
                    except Exception:
                        continue
                    # What is still coming in is counted when its alert says so. By now some of it may be new.
                    if st.state == chk_state or not mt.seeding and mt.ti is not None and st.state != full_check:
                        still.append(mt)
                        continue
                    self._take_stock(mt, st)
                pending = still
                if pending:
                    time.sleep(0.015)

            tmp_root = self.ledger.stream_tmp_root.resolve()
            for mt in loaded:
                with mt.cond:
                    try:
                        in_tmp = tmp_root in mt.save_path.resolve().parents
                    except OSError:
                        in_tmp = False
                    need_move = (
                        in_tmp
                        and mt.intent != 'prebuffer'
                        and not mt.removed
                        and not mt.stopping
                        and (mt.seeding or mt.all_targets_complete())
                    )
                if need_move:
                    self._on_permanent_complete(mt)
            self._reconcile_download_limits()
            log.info('Loaded %d persistent torrents from fastresume/ledger', len(loaded))

    def _find_by_alert(self, alert):
        handle = getattr(alert, 'handle', None)
        if handle is None:
            return None
        try:
            key = str(handle.info_hash()).lower()
        except Exception:
            return None
        with self.lock:
            mt = self.handle_map.get(key) or self.torrents.get(key)
            if mt:
                return mt
            for candidate in self.torrents.values():
                if candidate.handle == handle:
                    return candidate
        return None

    def _apply_window(self, mt, force=False):
        with mt.window_lock:
            self._apply_window_serialized(mt, force=force)
        self._report_landings(mt)

    @staticmethod
    def _payload(handle):
        try:
            return int(handle.status().total_payload_download)
        except Exception:
            return 0

    def _time_landing(self, mt, target, handle, rid, piece, began):
        before = self._payload(handle)
        with mt.cond:
            if target.reader_cursors.get(rid) == piece and not target.available(piece):
                target.landings[rid] = piece, began, before

    def _report_landings(self, mt):
        """One line per wait: how long it took, how much came in meanwhile and from how many peers."""
        now = time.monotonic()
        with mt.cond:
            done = [(t, rid, *wait, wait[0] in t.early_pieces)
                    for t in mt.targets.values() for rid, wait in t.landings.items()
                    if t.available(wait[0]) or wait[0] in t.early_pieces]
            for t, rid, *_ in done:
                del t.landings[rid]
            handle = mt.handle
        if handle is None:
            return  # Removed meanwhile.
        for t, _, piece, began, before, early in done:
            self._spawn_bg(self._log_landing, mt.hash, handle, t.file_index, piece, now - began, before,
                           mt.piece_length, early, name='lt-landed')

    def _log_landing(self, h, handle, file_index, piece, wait, before, width, early=False):
        got = max(0, self._payload(handle) - before) / 1024**2
        try:
            peers = handle.get_peer_info()
        except RuntimeError:
            return  # Removed meanwhile.
        log.info('LT landed %s f=%d p=%d wait=%.2fs got=%.1fMiB for=%.1fMiB peers=%d utp=%d sending=%d early=%d',
                 h[:8], file_index, piece, wait, got, width / 1024**2, len(peers),
                 sum(1 for q in peers if int(q.flags) & UTP_SOCKET),
                 sum(1 for q in peers if q.payload_down_speed > 64 * 1024), early)

    def _apply_window_serialized(self, mt, force=False, full=False):
        """force empties the deadline list first, full only sends every priority again."""
        with mt.cond:
            if mt.stopping or mt.removed or mt.ti is None or mt.intent == 'manual':
                return
            # All of them: a finished subtitle beside the film must not freeze the window of the film.
            done = (not mt.is_pack and mt.targets and all(t.complete for t in mt.targets.values())
                    or mt.adopted and not mt.all_readers and mt.seeding)
            if done and not mt.last_order:
                return
            handle = mt.handle
            need_files = mt.is_pack and not mt.all_readers
        try:
            file_prios = list(handle.get_file_priorities()) if need_files else ()
        except Exception:
            file_prios = ()
        if self.direct and self._apply_order(mt, handle, file_prios, force or full):
            return
        try:
            if not done:
                self._apply_ordinary_window(mt, handle, file_prios, force, full)
        finally:
            self._hand_back(mt, handle)

    def _apply_ordinary_window(self, mt, handle, file_prios, force, full):
        with mt.cond:
            if mt.stopping or mt.removed or mt.handle is not handle:
                return
            force = force or mt.window_dirty
            prios, deadlines = compute_window_locked(mt, file_prios)
            idle = not any(mt.last_prios or ()) and any(prios)
            stale = mt.active_deadlines - deadlines.keys()
            # A reader that jumps leaves requests behind, up to two seconds of them at the fastest peer,
            # and its new piece waits its turn there. libtorrent only cancels them when an urgent
            # piece enters an empty list: empty it when a deadline would stay, as the index often does.
            # Only for a piece that becomes urgent, not when a reader merely drops the index.
            urgent = {p for p, ms in deadlines.items() if ms == 0}
            force |= bool(urgent - mt.urgent) and len(stale) < len(mt.active_deadlines) and any(
                prios[p] < 2 and not any(t.available(p) for t in mt.targets_covering_piece_locked(p)) for p in stale)
            mt.urgent = urgent
            now = time.monotonic()
            due = {p: min(mt.deadline_due.get(p, float('inf')), now + ms / 1000)
                   for p, ms in deadlines.items()}
            full = full or force or mt.last_prios is None or len(mt.last_prios) != len(prios)
            changed = set()
            if not full and prios != mt.last_prios:
                changed = {p for p, (a, b) in enumerate(zip(mt.last_prios, prios)) if a != b}
            # reset_piece_deadline sets that piece back to priority 1.
            changed.update(p for p in stale if prios[p] != 1)
            full |= len(changed) > 64
            flag = getattr(getattr(lt, 'deadline_flags_t', None), 'alert_when_available', None)
            armed = {p for p, ms in deadlines.items() if flag is not None and
                     (ms == 0 or any(p in t.shared_pieces for t in mt.targets.values()))}
            to_set = [p for p in deadlines if force or p not in mt.active_deadlines
                      or due[p] < mt.deadline_due[p] or (p in armed) != (p in mt.armed_pieces)]
            # Publish before native calls, which can deliver alerts immediately.
            mt.armed_pieces = armed

        try:
            if force:
                handle.clear_piece_deadlines()
            else:
                for p in sorted(stale):
                    handle.reset_piece_deadline(p)
            if full:
                handle.prioritize_pieces(prios)
            else:
                # Enable newly selected pieces before filtering old selections.
                for p in sorted(changed, key=lambda i: -prios[i]):
                    handle.piece_priority(p, prios[p])
            for p in sorted(to_set, key=due.get):
                ms = max(0, round((due[p] - time.monotonic()) * 1000))
                if p in armed:
                    handle.set_piece_deadline(p, ms, flag)
                else:
                    handle.set_piece_deadline(p, ms)
                # libtorrent promotes every new time-critical piece to 7.
                if prios[p] != 7:
                    handle.piece_priority(p, prios[p])
        except Exception as exc:
            with mt.cond:
                mt.last_prios = None
                mt.armed_pieces.clear()
                mt.window_dirty = True
                mt.active_deadlines.update(to_set)
                mt.deadline_due.update(due)
            log.debug('Window apply skipped for %s: %s', mt.hash[:8], type(exc).__name__)
            return

        with mt.cond:
            mt.active_deadlines = set(deadlines)
            mt.deadline_due = due
            mt.last_prios = prios
            mt.window_dirty = False
        if idle:
            self._call_peers(mt, handle)

    def _leave_native(self, exc):
        """A module that has failed is not asked again. The ordinary scheduler takes over every torrent, for good."""
        with self.lock:
            if not self.direct:
                return
            self._late_thread.start()
            self.direct = False
        why = str(exc) or type(exc).__name__  # A MemoryError says nothing.
        log.warning('Native scheduler given up: %s', why.partition('\n')[0])
        with contextlib.suppress(Exception):
            _swarm.give_up(why)
        with contextlib.suppress(Exception):
            self.session.apply_settings(self._plain)
        for mt in self._iter_mts():
            with mt.cond:
                mt.last_order = mt.last_prios = None
                mt.window_dirty = True

    def _apply_order(self, mt, handle, file_prios, full):
        """The window for the native scheduler: the blocks its readers need, in order.

        libtorrent's picker rests while there is an order, so nothing needs a deadline, what a reader leaves
        behind is cancelled block by block, and priorities only say which peers are of use. Returns False when
        nobody waits for anything: then nothing differs from an engine without the native scheduler.
        """
        with mt.cond:
            if mt.stopping or mt.removed or mt.handle is not handle:
                return True
            if not mt.all_readers and not mt.last_order:
                return False  # Nobody reads, and there is nothing to hand back.
            prios, _ = compute_window_locked(mt, file_prios)
            order = reading_order_locked(mt, prios)
            if not order[0]:
                return False
            if mt.web_seeded:
                for p, *_ in order[0]:
                    prios[p] = prios[p] or 1
            else:
                # libtorrent tells a peer whenever it has nothing we want, and the peer chokes. With a window that
                # moves, that happens to everyone who lacks some pieces, again and again. So the whole file stays
                # wanted while somebody reads it. (Not with web seeds: they are asked by libtorrent's own picker.)
                for t in mt.targets.values():
                    if t.readers and not t.complete:
                        prios[t.first_piece:t.last_piece + 1] = [1] * (t.last_piece - t.first_piece + 1)
            last = mt.last_prios if len(mt.last_prios or ()) == len(prios) else None
            idle = not any(mt.last_prios or ()) and any(prios)
            changed = () if last is None else [p for p, (a, b) in enumerate(zip(last, prios)) if a != b]
            full = full or mt.window_dirty or last is None or len(changed) > 64
            deadlines = bool(mt.active_deadlines)
        try:
            if deadlines:  # From a time without a reader.
                handle.clear_piece_deadlines()
            if full or order != mt.last_order:
                try:
                    _swarm.read_order(handle, *order)
                except Exception as exc:
                    self._leave_native(exc)
                    return False
            if full:
                handle.prioritize_pieces(prios)
            else:
                # Enable newly selected pieces before filtering old selections.
                for p in sorted(changed, key=lambda i: -prios[i]):
                    handle.piece_priority(p, prios[p])
        except Exception as exc:
            with mt.cond:
                mt.last_prios = None
                mt.window_dirty = True
            log.debug('Window apply skipped for %s: %s', mt.hash[:8], type(exc).__name__)
            return True
        with mt.cond:
            mt.last_prios = prios
            mt.last_order = order
            mt.window_dirty = False
            if deadlines:
                mt.active_deadlines.clear()
                mt.deadline_due.clear()
                mt.armed_pieces.clear()
                mt.urgent.clear()
        if idle:
            self._call_peers(mt, handle)
        return True

    def _hand_back(self, mt, handle):
        """Nobody waits for anything any more, and libtorrent downloads by itself again. Only when it has been told what is
        wanted: with the first deadline it drops all it was about to ask for, and a peer without anything else would
        have nothing to do until the next second."""
        with mt.cond:
            if not (self.direct and mt.last_order):
                return
            mt.last_order = None
        try:
            _swarm.read_order(handle, [], 0)
        except Exception as exc:
            self._leave_native(exc)

    def _late_loop(self):
        """Take back the blocks a reader waits for once only slow peers hold them.

        libtorrent spreads an urgent piece over all peers, and asks for a late block again only after
        an average piece time, or never before a first piece is complete. Meanwhile the fast peers
        have nothing left to fetch in that piece and go on to the next one.
        """
        stalls, cost = {}, 0.0
        # The binding builds the block list with the GIL held, and it grows with every piece a seek left
        # unfinished: never spend more than a tenth of the time here.
        while not self.shutdown_ev.wait(max(LATE_POLL_SECONDS, 10 * cost)):
            now = time.monotonic()
            for mt in self._iter_mts():
                with mt.cond:
                    waits, handle = set(mt.waits.values()), mt.handle
                if not waits or handle is None:
                    continue
                stall = stalls.setdefault(mt.hash, Stall(now))
                try:
                    self._check_late(mt, handle, waits, stall, now)
                except Exception as exc:
                    log.debug('Late blocks not checked for %s: %s', mt.hash[:8], type(exc).__name__)
            stalls = {h: stall for h, stall in stalls.items() if now - stall.seen < 60}
            cost = time.monotonic() - now

    def _check_late(self, mt, handle, waits, stall, now):
        peers = {tuple(peer.ip): peer for peer in handle.get_peer_info()}
        if now - stall.seen >= 1:
            stall.flowing_since = None
        rates = stall.pace(peers, now)
        # Wait for a sustained sample before narrowing. A fast peer may take
        # several round trips to start, and verification counts straggler time.
        rate = sum(rates.values())
        if rate < LATE_MIN_RATE:
            stall.flowing_since = None
        elif stall.flowing_since is None:
            stall.flowing_since = now
        if rate >= FAST_RATE or (stall.flowing_since is not None and now - stall.flowing_since >= 0.15):
            with mt.cond:
                narrow = 0 < mt.line_rate < FAST_RATE
                expired = now >= mt.rate_until
                if expired or rate >= mt.line_rate:
                    mt.line_rate, mt.rate_until = rate, now + 4.0
                changed = narrow != (mt.line_rate < FAST_RATE) or (expired and narrow)
            if changed:
                self._apply_window(mt)
        stall.pieces &= {idx for idx, _ in waits}
        if not stall.pieces:
            stall.tries = 0
        if max(rates.values(), default=0) <= max(LATE_MIN_RATE, 3 * min(rates.values(), default=0)):
            stall.since = {}  # Nobody is much faster than the others.
            return
        partial = {p['piece_index']: p['blocks'] for p in self._partial_pieces(handle)}
        # Cancelled requests can arrive all the same. Real peers are irregular: with 0.04 s one byte in five came
        # twice. That costs nothing while the line has room, and an opening film gains more than it loses.
        slow_line = mt.verified_all and 0 < mt.line_rate < FAST_RATE  # As last measured, however long ago.
        patience = LATE_PATIENCE if slow_line else LATE_SECONDS
        late, since = set(), {}
        for idx, block in waits:
            holders = slow_holders(partial.get(idx, ()), block, rates, lambda key, idx=idx: can_send(peers[key], idx))
            if holders:
                # By piece: a slow peer can let a reader through one block at a time.
                since[idx] = stall.since.get(idx, now)
                silent = max((peers[key].rtt for key in holders if key in peers and not rates.get(key)), default=0)
                if now - since[idx] >= patience + min(LATE_RTT_LIMIT, silent / 1000):
                    late.add(idx)
        stall.since = since
        if late and stall.rested(now) and self._ask_again(mt, handle, late):
            stall.asked_at = now
            stall.tries += 1
            stall.pieces |= late
            stall.since = {}

    def _ask_again(self, mt, handle, late):
        """Cancel the requests of a torrent, then ask again for what its window wants."""
        with mt.window_lock:
            with mt.cond:
                waited = {idx for idx, _ in mt.waits.values()}
                if mt.handle is not handle or mt.stopping or mt.removed or not any(
                        idx in late and not any(t.available(idx) for t in mt.targets_covering_piece_locked(idx))
                        for idx in waited):
                    return False
                # The next piece, usually. Failing that, one that nobody wants yet, close to the late one.
                spare = min((p for p, prio in enumerate(mt.last_prios or ())
                             if prio and p not in waited and p not in mt.verified_all),
                            key=lambda p: (mt.deadline_due.get(p, float('inf')), p), default=None)
                if spare is None:
                    spare = min((p for t in mt.targets.values() for p in range(t.first_piece, t.last_piece + 1)
                                 if p not in waited and p not in mt.verified_all),
                                key=lambda p: abs(p - min(late)), default=None)
                if spare is None:
                    return False
                kept = spare in mt.deadline_due
                mt.window_dirty = True  # Until the window is back, whatever happens below.
            # A deadline that enters an empty list cancels the requests of all other pieces, a moment
            # later. The first round trip sees it posted, the second one sees it done.
            handle.clear_piece_deadlines()
            handle.set_piece_deadline(spare, NEXT_DEADLINE_MS)
            handle.have_piece(spare)
            handle.have_piece(spare)
            if kept:
                # The list holds that piece now. Emptying it once more would cancel its requests too.
                with mt.cond:
                    mt.active_deadlines = {spare}
                    mt.deadline_due = {spare: time.monotonic() + NEXT_DEADLINE_MS / 1000}
                    mt.armed_pieces = set()
                    mt.window_dirty = False
            self._apply_window_serialized(mt, force=not kept, full=True)
        log.info('LT asked again %s', mt.hash[:8])
        return True

    def _request_resume_save(self, mt, *, flush=False):
        try:
            flags = lt.save_resume_flags_t.save_info_dict
            if flush:
                flags |= lt.save_resume_flags_t.flush_disk_cache
            if mt.handle and not mt.removed:
                mt.handle.save_resume_data(flags)
                mt.last_resume_save = time.monotonic()
                mt.resume_dirty = False
        except Exception:
            pass

    def _on_permanent_complete(self, mt):
        """Transition completed torrent to LT_SEEDING, move out of stream-tmp if idle, and persist fastresume."""
        with mt.cond:
            if mt.removed or mt.stopping or mt.intent == 'prebuffer':
                return
            h = mt.hash
            name = mt.name
            is_pack = mt.is_pack
            has_readers = bool(mt.all_readers)
            try:
                tmp_root = self.ledger.stream_tmp_root.resolve()
                in_stream_tmp = tmp_root in mt.save_path.resolve().parents
            except OSError:
                in_stream_tmp = False
            play_targets = [t for t in mt.targets.values() if t.intent in ('play', 'manual')]
            all_done = mt.all_targets_complete() if mt.targets else True
            newly_complete = all_done and not mt.seeding and not mt.adopted and mt.intent == 'play'
            can_notify = all_done or (is_pack and any(t.complete for t in play_targets))
            handle = mt.handle
            if all_done:
                mt.seeding = True
                mt.seed_shrink_at = time.monotonic() + 60.0
                for t in mt.targets.values():
                    if not t.readers:
                        t.clear_cache()
        self._reconcile_download_limits()
        if newly_complete:
            self._check_completion_announce(mt, handle)
        if all_done:
            try:
                self.ledger.transition(h, ('CLAIMED', 'LT_ACTIVE', 'LT_SEEDING'), 'LT_SEEDING')
            except Exception:
                pass
        if in_stream_tmp and not has_readers and all_done:
            dest = self.ledger.safe_download_path(h)
            dest.mkdir(parents=True, exist_ok=True)
            with mt.cond:
                if mt.moving_to is None:
                    mt.moving_to = str(dest)
                    try:
                        handle.move_storage(str(dest))
                        log.info('Moving completed %s from stream-tmp to %s', h[:8], dest)
                        return  # Persist fastresume & notify on storage_moved_alert.
                    except Exception as exc:
                        mt.moving_to = None
                        log.warning('move_storage failed for %s: %s', h[:8], exc)
        self._request_resume_save(mt, flush=True)
        if not in_stream_tmp and can_notify and self.on_complete is not None:
            try:
                self.on_complete(h, name, is_pack=is_pack)
            except Exception as exc:
                log.debug('on_complete hook error for %s: %s', h[:8], exc)

    def _check_completion_announce(self, mt, handle):
        # With a changing seek window, libtorrent 2.0 can enter 'finished' before
        # the last piece flushes and miss the transition that announces completion.
        try:
            st = handle.status()
            if (
                st.state != lt.torrent_status.states.finished
                or not st.is_seeding
                or st.num_pieces != mt.num_pieces
            ):
                return
            trackers = _trackers(handle)
            if (
                any(t.get('start_sent') and not t.get('fails') for t in trackers)
                and not any(t.get('updating') or t.get('complete_sent') for t in trackers)
            ):
                self._maybe_reannounce(mt, handle)
        except RuntimeError:
            pass

    def _pump_loop(self):
        while not self.shutdown_ev.is_set():
            sess = self.session
            if sess is None:
                return
            self._pump_pass += 1
            try:
                alerts = sess.pop_alerts()
            except Exception:
                self.shutdown_ev.wait(0.05)
                continue
            if not alerts:
                # Avoid session.wait_for_alert() on libtorrent 2.0.12 + Python 3.14 where
                # Boost.Python's non-owning alert* return can SIGSEGV across pop_alerts()/GC.
                # Adaptive 2 ms active / 25 ms idle polling gives ~1 ms streaming wakeups at ~0% idle CPU.
                self.shutdown_ev.wait(0.002 if self._someone_waits() else 0.025)
                continue
            for alert in alerts:
                try:
                    self._handle_alert(alert)
                except Exception:
                    log.exception('Error handling libtorrent alert %s', type(alert).__name__)
            alert = None
            alerts = None

    def _someone_waits(self):
        fresh = time.monotonic() - 60
        return any(mt.active_waiters or (not mt.seeding and mt.created_at > fresh)
                   or any(t.readers and not t.complete for t in tuple(mt.targets.values()))
                   for mt in self._iter_mts())

    def _on_file_error(self, alert):
        mt = self._find_by_alert(alert)
        if mt:
            with mt.cond:
                mt.disk_retry_at = time.monotonic() + DISK_RETRY_SECONDS
            log.warning('Disk error on %s: %s', mt.hash[:8], alert.error.message())

    @staticmethod
    def _retry_disk(mt, handle, now):
        # After a write failure libtorrent puts a manually managed torrent in upload mode.
        # Clearing that flag leaves a deliberate pause alone.
        with mt.cond:
            if not mt.disk_retry_at or now < mt.disk_retry_at:
                return
            mt.disk_retry_at = 0.0
        handle.unset_flags(lt.torrent_flags.upload_mode)

    def _handle_alert(self, alert):
        if isinstance(alert, getattr(lt, 'file_error_alert', ())):
            return self._on_file_error(alert)
        if isinstance(alert, lt.block_finished_alert):
            return self._on_block_finished(alert)
        if isinstance(alert, lt.hash_failed_alert):
            return self._on_hash_failed(alert)
        if isinstance(alert, lt.alerts_dropped_alert):
            return self._on_alerts_dropped()
        if isinstance(alert, lt.performance_alert):
            code = int(alert.warning_code)
            now = time.monotonic()
            if now - self._last_perf_warning.get(code, -60) >= 60:
                self._last_perf_warning[code] = now
                log.warning('LT performance_alert code=%d (%s)', code, alert.warning_code)
            return
        if isinstance(alert, lt.session_stats_alert):
            self._disk_queue = alert.values.get('disk.queued_disk_jobs')
            self._dht_nodes = alert.values.get('dht.dht_nodes')
            return
        if isinstance(alert, lt.save_resume_data_alert):
            return self._on_save_resume_data(alert)
        if isinstance(alert, lt.save_resume_data_failed_alert):
            return self._on_save_resume_data_failed(alert)
        if isinstance(alert, lt.storage_moved_alert):
            return self._on_storage_moved(alert)
        if isinstance(alert, lt.storage_moved_failed_alert):
            return self._on_storage_moved_failed(alert)
        if isinstance(alert, lt.metadata_received_alert):
            return self._on_metadata_received(alert)
        if isinstance(alert, lt.torrent_checked_alert):
            return self._on_torrent_checked(alert)
        if isinstance(alert, lt.torrent_finished_alert):
            return self._on_torrent_finished(alert)
        if isinstance(alert, lt.piece_finished_alert):
            return self._on_piece_finished(alert)
        if isinstance(alert, lt.read_piece_alert):
            return self._on_read_piece(alert)
        if isinstance(alert, lt.tracker_reply_alert):
            return self._on_tracker_reply(alert)
        if isinstance(alert, lt.tracker_error_alert):
            return self._on_tracker_error(alert)
        if isinstance(alert, lt.cache_flushed_alert):
            return self._on_cache_flushed(alert)
        fprio_cls = getattr(lt, 'file_prio_alert', None)
        if fprio_cls is not None and isinstance(alert, fprio_cls):
            return self._on_file_prio(alert)

    def _resume_bytes(self, mt, params):
        # Never persist a temporary background yield cap as the user's explicit limit.
        with mt.cond:
            limit = mt.user_dl_limit
        params.download_limit = limit or -1
        if params.download_limit > 0:
            data = lt.write_resume_data(params)
            data[b'spectre-user-limit'] = 1
            buf = lt.bencode(data)
        else:
            buf = lt.write_resume_data_buf(params)
        return bytes(buf)

    def _on_save_resume_data(self, alert):
        mt = self._find_by_alert(alert)
        if not mt:
            return
        # Copy out of alert-owned storage before the next pop_alerts(). A
        # single writer preserves order across overlapping saves of one hash.
        self._resume_writer.submit(self._save_resume, mt, self._resume_bytes(mt, alert.params))

    def _save_resume(self, mt, buf):
        try:
            if not mt.removed and not mt.stopping:
                self.ledger.write_resume_atomic(mt.hash, buf)
        except Exception as exc:
            log.warning('Failed writing fastresume for %s: %s', mt.hash[:8], exc)

    def _on_save_resume_data_failed(self, alert):
        mt = self._find_by_alert(alert)
        if mt:
            log.debug('save_resume_data failed for %s: %s', mt.hash[:8], getattr(alert, 'message', lambda: '')())

    def _on_storage_moved(self, alert):
        mt = self._find_by_alert(alert)
        if not mt:
            return
        new_path = str(getattr(alert, 'storage_path', lambda: '')() or mt.moving_to or '')
        if not new_path:
            return
        with mt.cond:
            old_path = str(mt.save_path)
            mt.save_path = Path(new_path)
            mt.moving_to = None
            for t in mt.targets.values():
                t.update_save_path(new_path)
            h, name, is_pack = mt.hash, mt.name, mt.is_pack
            can_notify = mt.intent != 'prebuffer'
        try:
            self.ledger.update_save_path(h, new_path)
        except Exception:
            pass
        self.ledger.safe_rmtree_tmp(old_path)
        self._request_resume_save(mt, flush=True)
        if can_notify and self.on_complete is not None:
            try:
                self.on_complete(h, name, is_pack=is_pack)
            except Exception as exc:
                log.debug('on_complete hook error for %s: %s', h[:8], exc)
        log.info('Moved %s storage to %s', h[:8], new_path)

    def _on_storage_moved_failed(self, alert):
        mt = self._find_by_alert(alert)
        if mt:
            with mt.cond:
                mt.moving_to = None
            log.warning('storage_moved_failed for %s: %s', mt.hash[:8], alert.message())

    def _on_metadata_received(self, alert):
        mt = self._find_by_alert(alert)
        if mt:
            self._accept_metadata(mt)

    def _accept_metadata(self, mt):
        with mt.cond:
            if mt.ti is not None or mt.stopping or mt.removed:
                return
            save_path = mt.save_path
            handle = mt.handle
        try:
            live_ti = handle.torrent_file()
            if live_ti is None:
                return
            live_ti = _with_sources(live_ti, handle)
            _validate_torrent_info(live_ti, save_path, private_only=self.config.private_only)
            live_trackers = [t.url for t in live_ti.trackers() if getattr(t, 'url', '')]
            if live_trackers:
                self._check_trackers(live_trackers)
            ct = lt.create_torrent(live_ti)
            raw = bytes(lt.bencode(ct.generate()))
            new_ids = None
            if raw.startswith(b'd'):
                meta_info = torrent_id.inspect(raw)
                if meta_info['pure_v2']:
                    raise ValueError('Pure BitTorrent v2 torrents without v1 piece hashes are not supported')
                new_ids = meta_info['ids']
                raw_trackers = torrent_id.trackers(raw)
                if raw_trackers:
                    self._check_trackers(raw_trackers)
            if live_ti.priv():
                handle.set_flags(_discovery_mask())
            elif not self.config.private_only and _discovery_mask():
                handle.unset_flags(_discovery_mask())
                self._leave_turn(handle, public=True)
            if mt.intent != 'manual':
                # Validate file selection for both single-file and multi-file magnets before
                # accepting metadata or scheduling persistence.
                name = mt.requested_file_name
                number = mt.requested_file_index
                if mt.adopted and mt.primary_file_index >= 0:
                    number = mt.primary_file_index  # The last run was asked for it.
                idx = _resolve_file_index(live_ti, number, name)
                if live_ti.files().num_files() > 1:
                    selected = [0] * live_ti.files().num_files()
                    selected[idx] = 1
                    handle.prioritize_files(selected)
            else:
                idx = mt.primary_file_index
            files = live_ti.files()
            wanted = range(files.num_files()) if mt.intent == 'manual' else [idx]
            with mt.removal:
                if mt.ti is not None or mt.removed:
                    return
                self.ledger.update_torrent_blob(
                    mt.hash, raw, file_index=idx,
                    selected_sizes={i: int(files.file_size(i)) for i in wanted}, ids=new_ids,
                )
                self.ledger.delete_resume(mt.hash)  # That of the link. It does not know which file is wanted.
                if new_ids:
                    with self.lock:
                        if self.torrents.get(mt.hash) is mt:
                            mt.ids = list(dict.fromkeys([*mt.ids, *new_ids]))
                            for item_id in new_ids:
                                self.handle_map[item_id] = mt
                with mt.cond:
                    mt._init_from_ti(live_ti, idx, intent=mt.intent, cap_bytes=mt.cap_bytes)
                    mt.cond.notify_all()
            if not live_ti.priv() and not self.config.private_only and _discovery_mask():
                self._leave_turn(handle, public=True)
            self._request_resume_save(mt)
        except Exception as exc:
            log.warning('metadata_received rejected for %s: %s', mt.hash[:8], exc)
            with mt.removal:
                with mt.cond:
                    if mt.removed:
                        return
                    mt.stopping = True
                    h_ref = mt.handle
                try:
                    if h_ref is not None and self.session is not None:
                        del_flag = getattr(getattr(lt, 'session', None), 'delete_files', None)
                        if del_flag is not None:
                            self.session.remove_torrent(h_ref, del_flag)
                        else:
                            self.session.remove_torrent(h_ref)
                except Exception:
                    pass
                try:
                    self.ledger.delete_owner(mt.hash)
                except Exception:
                    pass
                mt.error = str(exc)
                self._unregister(mt)

    def _on_torrent_checked(self, alert):
        """Every piece that was there has been reported before this alert, and none of those that come after it was."""
        with self.lock:
            mt = self._find_by_alert(alert)
            if not mt:
                self._checked_early.add(alert.handle)
                return
        if mt.adopted and mt.handle == alert.handle:  # Or it is about one that was removed, and has come back since.
            mt.checked = True
            self._take_stock(mt)

    def _take_stock(self, mt, st=None):
        """What a loaded torrent has. One that the last run left complete without having said so is completed now."""
        try:
            st = st or mt.handle.status(lt.torrent_handle.query_pieces)
        except Exception:
            return
        with mt.cond:
            mt.seed_from_have_bits_locked(list(st.pieces))
            complete = (not mt.seeding and (st.is_seeding or st.is_finished) and mt.intent != 'prebuffer'
                        and (not mt.targets or mt.all_targets_complete()))
            mt.seeding |= complete
            mt.dl['progress'] = float(st.progress)
            mt.dl['state'] = _torrent_state(st, int(st.total_wanted))
        if complete:
            self._on_permanent_complete(mt)

    def _on_torrent_finished(self, alert):
        mt = self._find_by_alert(alert)
        if not mt:
            return
        with mt.cond:
            if mt.removed or mt.stopping or mt.intent == 'prebuffer' or mt.seeding:
                return
            handle = mt.handle
        try:
            st = handle.status(lt.torrent_handle.query_pieces)
            bits = list(st.pieces)
            with mt.cond:
                if mt.removed or mt.stopping or mt.intent == 'prebuffer' or mt.seeding:
                    return
                if mt.targets:
                    all_have = all(
                        0 <= p < len(bits) and bits[p]
                        for t in mt.targets.values()
                        for p in range(t.first_piece, t.last_piece + 1)
                    )
                    if not all_have or mt.all_readers or not mt.all_targets_complete():
                        return
        except Exception:
            return
        self._on_permanent_complete(mt)

    def _on_file_prio(self, alert):
        mt = self._find_by_alert(alert)
        if not mt:
            return
        with mt.cond:
            if mt.removed or mt.stopping:
                return
            mt.last_prios = None
        self._spawn_bg(self._apply_window, mt, True, name='lt-fprio')

    def _queue_disk_locked(self, mt, target, idx, *, blocking=False):
        if (mt.stopping or mt.removed or idx in mt.pending_disk or idx in target.disk_verified
                or idx in target.shared_pieces):
            return
        mt.pending_disk.add(idx)
        if blocking:
            prio = (0, 0)
        elif target.readers:
            distance = min((abs(idx - p) for p in target.reader_cursors.values()), default=0)
            prio = (0, distance)
        else:
            prio = (10, idx)
        self.verify_q.put((prio, next(self._verify_seq), mt, target.file_index, idx))

    def _request_piece(self, mt, idx):
        with mt.cond:
            if (mt.stopping or mt.removed or idx in mt.pending_reads or idx in mt.pending_ram
                    or idx in mt.armed_pieces):
                return
            handle = mt.handle
            mt.pending_reads.add(idx)
        try:
            handle.read_piece(idx)
        except Exception:
            with mt.cond:
                mt.pending_reads.discard(idx)

    def _partial_pieces(self, handle):
        """The unfinished pieces of a torrent, with the state of their blocks.

        libtorrent keeps the blocks in one buffer for the whole session, and its binding copies them
        after the call. A second call, for any torrent, would overwrite the first. The native scheduler makes
        such calls in libtorrent's thread, where no lock of ours holds it up: with it, the copy is made there.
        """
        with self._queue_lock:
            if self.direct:
                return [{'piece_index': piece, 'blocks': [{'state': state} for state in states]}
                        for piece, states in _swarm.partial_pieces(handle)]
            return handle.get_download_queue()

    def _watch_blocks(self, mt, seconds):
        """Follow the block writes of a torrent for as long as an unverified reader waits.

        One alert per block costs less than polling the download queue, which describes every block
        of every partial piece each time. A single snapshot covers the blocks written before the alerts.
        """
        with self._blocks_lock:
            if not self._blocks_until:
                self.session.apply_settings({
                    'alert_mask': self._alert_settings['alert_mask'] | lt.alert.category_t.block_progress_notification,
                    'alert_queue_size': max(BLOCK_ALERT_QUEUE, self._alert_settings['alert_queue_size']),
                })
            self._blocks_until = max(self._blocks_until, time.monotonic() + seconds + BLOCK_LINGER)
            with mt.cond:
                if mt.blocks is not None or mt.handle is None:
                    return
                blocks = mt.blocks = {}
                handle = mt.handle
        try:
            partial = self._partial_pieces(handle)
        except Exception:
            partial = None
        # A piece may have failed and be on its way again. Its hash_failed_alert is then older than the
        # snapshot: trust the snapshot only after a pass of the pump that started later.
        seen, deadline = self._pump_pass + 2, time.monotonic() + 0.25
        while self._pump_pass < seen and time.monotonic() < deadline and not self.shutdown_ev.wait(0.001):
            pass
        with mt.cond:
            if mt.blocks is not blocks:
                return
            if partial is None or self._pump_pass < seen:
                mt.blocks = None  # The readers that wait take another snapshot.
                mt.cond.notify_all()
                return
            finished = 3  # partial_piece_info's block_info::finished: written to disk
            for piece in partial:
                if piece['piece_index'] not in mt.proof_only:
                    blocks.setdefault(piece['piece_index'], set()).update(
                        i for i, block in enumerate(piece['blocks']) if block['state'] == finished)
            mt.cond.notify_all()

    def _unwatch_blocks(self):
        with self._blocks_lock:
            if not self._blocks_until or time.monotonic() < self._blocks_until:
                return
            self._blocks_until = 0.0
            self.session.apply_settings(self._alert_settings)
            for mt in self._iter_mts():
                with mt.cond:
                    mt.blocks = None

    def _on_block_finished(self, alert):
        """Posted once the write has completed: the block can be read from the file."""
        mt = self._find_by_alert(alert)
        if not mt:
            return
        idx, block = int(alert.piece_index), int(alert.block_index)
        with mt.cond:
            if mt.blocks is None:
                return
            mt.blocks.setdefault(idx, set()).add(block)
            if (idx, block) in mt.waits.values() or (idx, block) in mt.quiet_waits.values():
                mt.cond.notify_all()

    def _on_hash_failed(self, alert):
        mt = self._find_by_alert(alert)
        if mt:
            piece = int(alert.piece_index)
            with mt.cond:
                known = piece in mt.hash_failed
                mt.hash_failed.add(piece)
                mt.proof_only.add(piece)
            if not known:  # Once for each piece: a peer that sends bad data must not fill the log.
                log.info('LT hash failed %s p=%d', mt.hash[:8], piece)

    def _on_alerts_dropped(self):
        """A hash failure may be among them, for any piece: all of them wait for their hash from now on."""
        log.warning('LT dropped alerts, early reads are off for the torrents loaded now')
        self._alerts_lost = True
        for mt in self._iter_mts():
            with mt.cond:
                mt.proof_only.update(range(mt.num_pieces))

    def _read_blocks(self, mt, target, idx, start, stop):
        """Read blocks reported as written, or None if the file does not hold them after all.

        Only up to a block of nothing but zeros. Films have practically none, but a peer sends one when its own file
        lacks the block, and then the piece fails its hash. So another peer has to say the same, or the piece waits
        for its hash. It waits too when a peer has broken off a block of it.
        """
        size = min(BLOCK, mt.piece_length)
        with mt.cond:
            file_path, save_path = target.file_path, target.save_path
            begin, end = target.span(idx)
        # Whole blocks: a few zeros are nothing special.
        skip = (start - begin) % size
        first, last = start - skip, min(end, stop + -(stop - begin) % size)
        data, doubtful, whole = None, True, False  # as long as nothing else is known
        try:
            resolved = file_path.resolve(strict=True)
            if file_path.is_symlink() or save_path.resolve(strict=True) not in resolved.parents:
                raise OSError(errno.EACCES, 'Target file escapes save_path')
            fd = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                # A file whose priority was set to 0 meanwhile goes to the part file and leaves a hole here.
                try:
                    hole = os.lseek(fd, first, os.SEEK_HOLE) if hasattr(os, 'SEEK_HOLE') else last
                except OSError:
                    hole = first  # Nobody can tell, so this piece waits for its hash.
                if hole >= last:
                    data = os.pread(fd, last - first, first)
            finally:
                os.close(fd)
        except OSError as exc:
            log.debug('Blocks of %s piece %d not readable: %s', mt.hash[:8], idx, exc)
        if data is not None and len(data) != last - first:
            data = None
        if data is not None:
            broken = _broken_off(data, size, mt.piece_length, mt.num_pieces)
            doubtful = whole = broken is not None
            data = data[:broken]
            for at in range(0, len(data), size):
                if data[at:at + size].strip(b'\0'):
                    continue
                # What comes before it does not wait for the answer.
                agreed = self._agreed(mt, idx, (first - begin + at) // size, 0 if at else OPINION_SECONDS)
                if not agreed:
                    doubtful = whole = agreed is False
                    data = data[:at]
                    break
            data = data[skip:stop - first] or None
        with mt.cond:
            refused = data is None or idx in mt.proof_only
            if doubtful:
                mt.proof_only.add(idx)
            if not refused:
                target.early_pieces.add(idx)
            landed = not refused and bool(target.landings)
            hinted = not refused and not start and self.direct and target.cues_offset is None and target.cues_hint is None
            if hinted:
                target.cues_hint = _matroska.cues_offset(data[:_matroska.OPENING_LIMIT], target.file_size)
                hinted = target.cues_hint is not None
        if landed:
            self._report_landings(mt)
        if hinted or whole:
            self._apply_window(mt)  # For its hash the piece is needed whole.
        return None if refused else data

    def _agreed(self, mt, idx, block, seconds):
        """Whether another peer has sent the same zeros. None as long as there may still be an answer.

        Only the native scheduler asks one, and only where a reader is stopped: with some seconds to wait. When the piece
        passes its hash meanwhile, that decides: what was read before may be of an attempt that failed.
        """
        handle = mt.handle
        return self.direct and handle is not None and _swarm.agreed(handle, idx, block, seconds)

    def _on_piece_finished(self, alert):
        mt = self._find_by_alert(alert)
        if not mt:
            return
        idx = int(alert.piece_index)
        with mt.cond:
            if mt.removed or mt.stopping:
                return
            # libtorrent reports what a loaded torrent had already like what has just come. Reading all of it again would
            # take hours of disk time after each start. A reader has what it needs checked when it asks for it.
            if mt.adopted and not mt.checked and not any(idx == piece for piece, _ in mt.waits.values()):
                return
            matching = mt.targets_covering_piece_locked(idx)
            if not matching:
                mt.verified_all.add(idx)
                mt.tracker_ok = True
                mt.resume_dirty = True
                return
            if idx not in matching[0].shared_pieces:
                waited = idx in mt.armed_pieces or any(idx == piece for piece, _ in mt.waits.values())
                self._queue_disk_locked(mt, matching[0], idx, blocking=waited)
                return
            if all(idx in t.verified for t in matching):
                return
        self._request_piece(mt, idx)

    def _on_read_piece(self, alert):
        mt = self._find_by_alert(alert)
        if not mt:
            return
        idx = int(alert.piece)
        error_code = alert.error.value() if alert.error else 0
        if error_code == errno.ECANCELED:
            # A targeted deadline reset posts a cancelled read. A new seek
            # may have already rearmed the same index by the time it arrives.
            with mt.cond:
                mt.pending_reads.discard(idx)
            return
        failed = bool(error_code)
        with mt.cond:
            mt.pending_reads.discard(idx)
            if mt.removed or mt.stopping or idx in mt.pending_ram or not mt.targets_covering_piece_locked(idx):
                return
            if failed and idx not in mt.armed_pieces and not any(
                idx in t.wait_buffers or (idx in t.shared_pieces and idx not in t.verified)
                for t in mt.targets_covering_piece_locked(idx)
            ):
                return
            mt.armed_pieces.discard(idx)
            if all(idx in target.disk_verified for target in mt.targets_covering_piece_locked(idx)):
                return
            if not self._ram_slots.acquire(blocking=False):
                # Bounded outstanding native buffers. Disk verification can
                # proceed; a shared boundary still needs its own read.
                for target in mt.targets_covering_piece_locked(idx):
                    if idx in target.shared_pieces:
                        self._spawn_bg(self._retry_read, mt, idx, name='lt-retry-rp')
                        break
                    self._queue_disk_locked(mt, target, idx)
                return
            mt.pending_ram.add(idx)
        try:
            # Native alert memory expires at the next pop_alerts().
            data = None if failed else bytes(alert.buffer)
            self._ram_workers.submit(self._verify_read_piece, mt, idx, data)
        except Exception:
            self._finish_ram_job(mt, idx)
            raise

    def _finish_ram_job(self, mt, idx):
        with mt.cond:
            mt.pending_ram.discard(idx)
        self._ram_slots.release()

    def _retry_read(self, mt, idx):
        if not self.shutdown_ev.wait(0.05):
            self._request_piece(mt, idx)

    def _verify_read_piece(self, mt, idx, data):
        retry = changed = completed = False
        try:
            with mt.cond:
                if mt.removed or mt.stopping or mt.ti is None:
                    return
                ti = mt.ti
                length = min(mt.piece_length, mt.total_size - idx * mt.piece_length)
            valid = (data is not None and len(data) == length and length > 0
                     and hashlib.sha1(data).digest() == bytes(ti.hash_for_piece(idx)))
            with mt.cond:
                if mt.removed or mt.stopping or mt.ti is not ti:
                    return
                matching = mt.targets_covering_piece_locked(idx)
                if not valid:
                    tries = mt.read_piece_retries.get(idx, 0) + 1
                    mt.read_piece_retries[idx] = tries
                    retry = tries <= 3 and any(idx in t.shared_pieces or idx in t.wait_buffers for t in matching)
                    return
                mt.read_piece_retries.pop(idx, None)
                now = time.monotonic()
                for target in matching:
                    a, b = target.span(idx)
                    offset = target.file_offset + a - idx * mt.piece_length
                    view = memoryview(data)[offset:offset + b - a]
                    if target.cache_enabled or target.intent == 'prebuffer':
                        target.learn_container(a, view)
                    if idx in target.shared_pieces:
                        was_done = target.complete
                        changed |= mt.record_verified_locked(idx, now, target=target)
                        completed |= target.complete and not was_done
                    elif idx not in mt.disk_failed:
                        self._queue_disk_locked(mt, target, idx, blocking=True)
                    if idx not in target.disk_verified:
                        if target.cache_enabled and not target.complete:
                            target.ram_verified.put(idx, data if len(view) == len(data) else view)
                            changed |= idx in target.ram_verified
                        # Oversized shared pieces or a fully pinned cache can still
                        # supply immutable bytes directly to waiting responses.
                        for slot in target.wait_buffers.get(idx, {}).values():
                            if slot.data is None:
                                cached = target.ram_verified.acquire(idx)
                                slot.data = cached if cached is not None else view
                                slot.pinned = cached is not None
                        if target.complete:
                            target.clear_cache()
                        self._tail_ready_locked(mt, target, idx)
                mt.cond.notify_all()
        except Exception:
            log.exception('Read verification failed for %s piece %d', mt.hash[:8], idx)
        finally:
            self._finish_ram_job(mt, idx)
            if retry:
                self._spawn_bg(self._retry_read, mt, idx, name='lt-retry-rp')
        if changed:
            self._apply_window(mt)
        if completed:
            self._on_permanent_complete(mt)

    def _tail_ready_locked(self, mt, target, idx):
        blocked = any(idx in pieces for pieces in target.tail_wait_pieces.values())
        explicit = any(urgent and idx in (extras or target.tail_pieces(include_waits=False))
                       for urgent, extras in target.tail_requests.values())
        if not (blocked or explicit) or target.complete or len(target.readers) > 1:
            return
        target.expand_after = time.monotonic() + TAIL_GUARD_SECONDS
        if mt.guard_timer is None:
            self._schedule_expansion_locked(mt, TAIL_GUARD_SECONDS)

    @staticmethod
    def _cancel_expansion_locked(mt, target):
        target.expand_after = 0.0
        if mt.guard_timer and not any(t.expand_after for t in mt.targets.values()):
            mt.guard_timer.cancel()
            mt.guard_timer = None

    def _schedule_expansion_locked(self, mt, delay):
        def expand():
            with mt.cond:
                # Not by its name: a timer that refers to itself keeps the film until the garbage collector comes.
                if mt.guard_timer is not threading.current_thread():
                    return
                mt.guard_timer = None
                if mt.stopping or mt.removed or self.shutdown_ev.is_set():
                    return
                if not any(t.expand_after for t in mt.targets.values()):
                    return
                now = time.monotonic()
                pending = []
                for t in mt.targets.values():
                    if t.expand_after > now:
                        pending.append(t.expand_after - now)
                    else:
                        t.expand_after = 0.0
                if pending:
                    self._schedule_expansion_locked(mt, min(pending))
            self._apply_window(mt)

        mt.guard_timer = threading.Timer(delay, expand)
        mt.guard_timer.daemon = True
        mt.guard_timer.start()

    def _on_tracker_reply(self, alert):
        mt = self._find_by_alert(alert)
        if not mt:
            return
        first_ok = False
        with mt.cond:
            if mt.stopping:
                mt.stopped_reply.set()
            else:
                first_ok = not mt.tracker_ok
                mt.tracker_ok = True
                if mt.error:
                    mt.error = ''
                    mt.cond.notify_all()
        host = tracker_host(_tracker_url(alert))
        if host in self._refused_by:  # It takes this client again.
            self._refused_by.discard(host)
            self._spawn_bg(self.ledger.clear_kill_switch, host, name='lt-tracker-ok')
        if first_ok:
            peers = getattr(alert, 'num_peers', 0)
            log.info('Tracker accepted %s (peers=%s)', mt.hash[:8], peers)

    def _on_tracker_error(self, alert):
        mt = self._find_by_alert(alert)
        if not mt:
            return
        failure_reason = ''
        fn_fr = getattr(alert, 'failure_reason', None)
        if callable(fn_fr):
            try:
                failure_reason = str(fn_fr() or '').strip()
            except Exception:
                failure_reason = ''
        msg_parts = [failure_reason] if failure_reason else []
        fn_em = getattr(alert, 'error_message', None)
        if callable(fn_em):
            try:
                val = str(fn_em() or '').strip()
                if val:
                    msg_parts.append(val)
            except Exception:
                pass
        err = getattr(alert, 'error', None)
        if err and getattr(err, 'value', lambda: 0)():
            msg_parts.append(str(err.message()))
        full_msg = ' | '.join(dict.fromkeys(p for p in msg_parts if p)) or 'tracker error'
        low_msg = full_msg.lower()
        if 'skipping tracker announce (unreachable)' in low_msg or 'network is unreachable' in low_msg:
            log.debug('Ignoring unreachable local endpoint announce for %s: %s', mt.hash[:8], full_msg[:160])
            return
        url = _tracker_url(alert) or 'default'

        client_rej = bool(failure_reason) and is_client_rejection(failure_reason)
        if client_rej and mt.ti is not None and not mt.private and (self._dht or len(set(mt.tracker_urls)) > 1):
            log.info('Tracker %s refuses this client, %s goes on without it', tracker_host(url), mt.hash[:8])
            client_rej = False
        all_failed = False
        with mt.cond:
            if mt.stopping:
                mt.stopped_reply.set()
                return
            if not client_rej and (mt.tracker_ok or mt.adopted or mt.seeding or mt.verified_all):
                return
            if not client_rej:
                mt.tracker_err_counts[url] = mt.tracker_err_counts.get(url, 0) + 1
                times = mt.tracker_err_counts[url]
                if failure_reason or times >= 2:
                    mt.failed_trackers[url] = full_msg
                all_failed = (
                    not self.config.enable_dht
                    and len(mt.failed_trackers) >= max(1, len(set(mt.tracker_urls)))
                )

        if client_rej or all_failed:
            log.warning('Tracker rejected %s (%s): %s', mt.hash[:8], 'client' if client_rej else 'all', full_msg[:200])
            if client_rej:
                host = tracker_host(url)
                self.ledger.set_kill_switch(failure_reason, host=host)
                if getattr(getattr(self, 'config', None), 'kill_switch', True):
                    self._refused_by.add(host)
            if mt.intent == 'prebuffer':
                self._queue_abandon(mt)
            else:
                with mt.cond:
                    mt.error = 'Tracker rejected request: ' + full_msg[:160]
                    mt.cond.notify_all()

    def _on_cache_flushed(self, alert):
        mt = self._find_by_alert(alert)
        if mt:
            mt.flushed.set()

    def _verify_piece_disk(self, mt, target, idx):
        """Verify non-shared piece directly via pread + SHA-1, retrying transient disk flush lags."""
        with mt.cond:
            ti = mt.ti
        if ti is None or idx in target.shared_pieces or not (target.first_piece <= idx <= target.last_piece):
            return False
        expected = bytes(ti.hash_for_piece(idx))
        a, b = target.span(idx)
        length = b - a
        for delay in VERIFY_RETRY_DELAYS:
            if self.shutdown_ev.wait(delay):
                return False
            with mt.cond:
                if mt.removed or mt.stopping or idx in target.disk_verified:
                    return idx in target.disk_verified
                file_path = target.file_path
                save_path = target.save_path
            try:
                if file_path.is_symlink():
                    log.warning('Refusing symlink during disk verification for %s piece %d', mt.hash[:8], idx)
                    return False
                resolved_save = save_path.resolve(strict=True)
                resolved_file = file_path.resolve(strict=True)
                if resolved_save not in resolved_file.parents:
                    log.warning('Target file escapes save_path during verification for %s piece %d', mt.hash[:8], idx)
                    return False
                fd = os.open(resolved_file, os.O_RDONLY | os.O_NOFOLLOW)
            except OSError:
                continue
            try:
                st = os.fstat(fd)
                if st.st_size < b:
                    continue
                if delay != VERIFY_RETRY_DELAYS[-1] and hasattr(os, 'SEEK_HOLE'):
                    try:
                        if os.lseek(fd, a, os.SEEK_HOLE) < b:
                            continue
                    except OSError:
                        pass
                sha = hashlib.sha1()
                headers = []
                pos = a
                ok_read = True
                while pos < b:
                    chunk = os.pread(fd, min(1024 * 1024, b - pos), pos)
                    if not chunk:
                        ok_read = False
                        break
                    sha.update(chunk)
                    # Keep only header bytes from this same hash pass.
                    if pos < _matroska.OPENING_LIMIT:
                        headers.append((pos, chunk[:_matroska.OPENING_LIMIT - pos]))
                    cue = target.cues_offset
                    if cue is not None and pos <= cue + 11 and pos + len(chunk) > cue:
                        off = max(pos, cue)
                        headers.append((off, chunk[off - pos:cue + 12 - pos]))
                    pos += len(chunk)
                if ok_read and pos == b and sha.digest() == expected:
                    if headers:
                        with mt.cond:
                            if target.cache_enabled or target.intent == 'prebuffer':
                                for offset, data in headers:
                                    target.learn_container(offset, data)
                    if hasattr(os, 'posix_fadvise') and hasattr(os, 'POSIX_FADV_DONTNEED'):
                        with mt.cond:
                            no_readers = not mt.all_readers
                        if no_readers:
                            try:
                                os.posix_fadvise(fd, a, b - a, os.POSIX_FADV_DONTNEED)
                            except OSError:
                                pass
                    return True
            except OSError:
                continue
            finally:
                os.close(fd)
        log.warning('pread SHA-1 verification timed out for %s piece %d (len=%d)', mt.hash[:8], idx, length)
        return False

    def _verify_loop(self):
        while not self.shutdown_ev.is_set():
            try:
                _prio, _seq, mt, target_idx, idx = self.verify_q.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                with mt.cond:
                    target = mt.targets.get(target_idx)
                if target is None:
                    continue
                valid = self._verify_piece_disk(mt, target, idx)
                with mt.cond:
                    if mt.removed or mt.stopping or mt.targets.get(target_idx) is not target:
                        continue
                    if valid:
                        mt.disk_failed.discard(idx)
                        target.disk_verified.add(idx)
                        cached = idx in target.ram_verified
                        target.ram_verified.discard(idx)
                        was_done = target.complete
                        mt.record_verified_locked(idx, time.monotonic(), target=target)
                        if target.complete:
                            target.clear_cache()
                        if not cached:
                            self._tail_ready_locked(mt, target, idx)
                        mt.cond.notify_all()
                    else:
                        mt.disk_failed.add(idx)
                if valid:
                    self._apply_window(mt)
                    if target.complete and not was_done:
                        self._on_permanent_complete(mt)
                elif idx not in target.ram_verified:
                    self._request_piece(mt, idx)
            except Exception:
                log.exception('Verification error for %s piece %d', mt.hash[:8], idx)
            finally:
                with mt.cond:
                    mt.pending_disk.discard(idx)
                self.verify_q.task_done()

    def _queue_abandon(self, mt):
        with mt.cond:
            if mt.stopping or mt.removed:
                return
            mt.stopping = True
        self.lifecycle_q.put((mt, 'abandon'))

    def _lifecycle_loop(self):
        while True:
            item = self.lifecycle_q.get()
            if item is None:
                return
            mt, reason = item
            try:
                if reason == 'abandon':
                    self._execute_abandon(mt)
            except Exception:
                log.exception('Lifecycle transition failed for %s (%s)', mt.hash[:8], reason)

    def _add_torrent(self, params):
        """Every torrent enters the session here.

        A public one asks all the trackers it names at once. A private one asks the next only when the one before has failed,
        and so does a magnet link until it is known what it leads to. The session has a single switch for that, so it is off
        as long as there is one of those with several trackers.
        """
        asks_all = _asks_all(params)
        with self._turns:
            if asks_all is False:
                self.session.apply_settings(_every_tracker(False))
            try:
                handle = self.session.add_torrent(params)
                # libtorrent takes a torrent that it has already, and gives the same handle.
                if asks_all is False and handle not in self._in_turn:
                    self._in_turn.append(handle)
                elif asks_all and self._in_turn and handle not in self._held_back:
                    self._held_back.append(handle)
                return handle
            finally:
                if asks_all is False:
                    self._all_at_once()

    def _all_at_once(self):
        """With self._turns held. Nothing happens as long as somebody's trackers are asked one after the other."""
        if self._in_turn or self.config.private_only:
            return
        self.session.apply_settings(_every_tracker(True))
        for handle in self._held_back:
            with contextlib.suppress(RuntimeError):
                handle.force_reannounce(0, -1, 0)  # Not sooner than a tracker allows, and at once where it was not asked.
        self._held_back.clear()

    def _leave_turn(self, handle, public=False):
        """This torrent is gone, or it has turned out to be public."""
        with self._turns:
            if not public and handle in self._held_back:
                self._held_back.remove(handle)
            if handle in self._in_turn:
                self._in_turn.remove(handle)
                if public:
                    self._held_back.append(handle)
                self._all_at_once()

    def _register(self, mt):
        """From here on its alerts find it. Those before are lost, the end of its check would be missed."""
        key = str(mt.handle.info_hash()).lower()
        with self.lock:
            self.torrents[mt.hash] = mt
            for item_id in (key, *mt.ids):
                self.handle_map[item_id] = mt
            early = mt.handle in self._checked_early
            self._checked_early.discard(mt.handle)
        if early and mt.adopted:
            mt.checked = True
            self._take_stock(mt)

    def _unregister(self, mt):
        with self.lock:
            if self.torrents.get(mt.hash) is mt:
                del self.torrents[mt.hash]
            for k in list(self.handle_map):
                if self.handle_map[k] is mt:
                    del self.handle_map[k]
        if mt.handle is not None:
            self._leave_turn(mt.handle)
        with mt.cond:
            mt.removed = True
            mt.handle = None
            if mt.guard_timer:
                mt.guard_timer.cancel()
                mt.guard_timer = None
            for target in mt.targets.values():
                target.clear_cache()
            mt.cond.notify_all()
        mt.stopped_reply.set()  # Nobody has to wait for the trackers any more.

    def _is_closing(self):
        rpc_ev = getattr(self, '_rpc_closing', None)
        shut_ev = getattr(self, 'shutdown_ev', None)
        return bool((rpc_ev is not None and rpc_ev.is_set()) or (shut_ev is not None and shut_ev.is_set()))

    def _still_here(self, ids):
        """The torrent with these hashes. One that is just being removed is gone first, and does not count."""
        mt = self._lookup_any(ids)
        if mt is None:
            return None
        with mt.cond:
            mt.cond.wait_for(
                lambda: mt.removed or not mt.stopping or self._is_closing(),
                10,
            )
            if self._is_closing():
                raise RuntimeError('Engine is shutting down')
            if mt.removed:
                return None
            if mt.stopping:
                raise TimeoutError(f'Timed out waiting for removal of {mt.hash[:8]}')
            return mt

    def _execute_abandon(self, mt):
        with mt.removal:
            if mt.removed:  # By a client. The row may be that of a new claim by now.
                return
            try:
                row = self.ledger.transition(mt.hash, ('CLAIMED', 'LT_ACTIVE'), 'ABANDONING')
            except ValueError:
                row = None
            cur = row or self.ledger.get_owner(mt.hash)
            if cur is None:
                try:
                    self.session.remove_torrent(mt.handle)
                except Exception:
                    pass
                self._unregister(mt)
                return
        if row is None:
            if cur.get('intent') == 'play':
                with mt.cond:
                    mt.intent = 'play'
                    mt.cap_bytes = 0
                    mt.stopping = False
                    mt.cond.notify_all()
                    fidx = int(mt.primary_file_index if cur.get('file_index') is None else cur['file_index'])
                    if mt.ti is not None and 0 <= fidx < mt.num_files:
                        mt.ensure_target_locked(fidx, intent='play', cap_bytes=0)
                self._apply_window(mt)
                return
            with mt.cond:
                mt.stopping = False
                mt.cond.notify_all()
            return
        with contextlib.suppress(Exception):
            mt.handle.pause()
            mt.stopped_reply.wait(min(3.0, self.stop_announce_timeout))
        with mt.removal:
            if mt.removed:
                return
            try:
                self.session.remove_torrent(mt.handle, lt.session.delete_files)
            except Exception:
                try:
                    self.session.remove_torrent(mt.handle)
                except Exception:
                    pass
            try:
                self.abandon_fn(row)
            finally:
                self._unregister(mt)

    def _complain(self, what, exc):
        """At most once a minute for each kind of fault. This runs twice a second."""
        kind, now = (what.partition(' ')[0], type(exc).__name__, str(exc)[:100]), time.monotonic()
        said = self.__dict__.setdefault('_said', {})
        if now < said.get(kind, 0):
            return
        for old in [old for old, until in said.items() if until <= now]:
            del said[old]
        if len(said) < 100:
            said[kind] = now + 60
            log.warning('LT %s skipped: %s: %s', what, type(exc).__name__, exc)

    def _supervise_loop(self):
        while not self.shutdown_ev.wait(0.5):
            try:
                if self.direct and (why := _swarm.failure()):  # In libtorrent's thread, so no call has told us.
                    self._leave_native(why)
                self._refresh_network()
                self._expire_boost()
                self._unwatch_blocks()
            except Exception as exc:
                self._complain('network update', exc)
            now = time.monotonic()
            items = self._iter_mts()
            alone = reading = old_link = False
            if any(mt.reader_file for mt in items):
                try:
                    self.session.post_session_stats()
                except RuntimeError:
                    self._disk_queue = None
            for mt in items:
                try:
                    with mt.cond:
                        if mt.stopping or mt.removed or mt.handle is None:
                            continue
                        readers_live = bool(mt.all_readers) or mt.active_waiters > 0
                        if mt.seeding and not readers_live and (now - mt.last_status_poll) < SEED_STATUS_INTERVAL:
                            mt.alone_at = now
                            continue
                        handle = mt.handle
                        was_paused = mt.paused
                        was_starting = mt.starting
                    self._retry_disk(mt, handle, now)
                    st = handle.status()
                    if self._alerts_lost and mt.adopted and not mt.checked and st.state not in (
                            lt.torrent_status.states.checking_files, lt.torrent_status.states.checking_resume_data):
                        mt.checked = True  # Nobody else will say so.
                        self._take_stock(mt)
                    total_wanted = int(st.total_wanted)
                    dl = {
                        'speed': int(st.download_payload_rate),
                        'peers': int(st.num_peers),
                        'disk_queue': self._disk_queue,
                        'seeders': int(st.num_seeds),
                        'progress': float(st.progress),
                        'state': _torrent_state(st, total_wanted),
                        'eta': 0,
                    }
                    need_resume = False
                    with mt.cond:
                        mt.last_status_poll = now
                        if not was_starting and not mt.starting and mt.paused == was_paused:
                            mt.paused = _is_paused(st)
                        if mt.seeding or mt.paused or mt.ti is not None and (not readers_live or dl['peers']):
                            mt.alone_at = now
                        reading = reading or any(t.readers and not t.complete for t in mt.targets.values())
                        undecided = (mt.ti is None and mt.on_dht is None and not mt.paused
                                     and now - mt.alone_at >= (TRACKER_SECONDS if mt.tracker_urls else 0))
                        if now - mt.alone_at >= ALONE_SECONDS:
                            # A link may wait for days. Then it is not to slow down who reads something else.
                            if mt.ti is None and now - mt.alone_at >= MAGNET_SECONDS:
                                old_link = True
                            else:
                                alone = True
                        mt.dry_looks = mt.dry_looks + 1 if (mt.waits or mt.on_dht and mt.ti is None) and not mt.paused and not dl['speed'] else 0
                        dry = mt.dry_looks
                        need_window = mt.expire_aims_locked(now) or mt.window_dirty
                        if mt.seeding and mt.seed_shrink_at > 0 and not mt.all_readers and now >= mt.seed_shrink_at:
                            mt.seed_shrink_at = 0.0
                        if mt.intent == 'prebuffer' or any(not t.complete for t in mt.targets.values()):
                            if dl['progress'] >= 0.999:
                                dl['progress'] = 0.998
                            if dl['state'] in ('stalledUP', 'uploading'):
                                dl['state'] = 'downloading'
                            elif dl['state'] == 'stoppedUP':
                                dl['state'] = 'stoppedDL'
                        mt.dl = dl
                        if dl['speed'] > 0:
                            mt.advanced_at = now
                            for t in mt.targets.values():
                                if t.transfer_started_at is None:
                                    t.transfer_started_at = now
                        if mt.stopping or mt.removed:
                            continue
                        age = now - mt.created_at
                        stall_s = now - mt.advanced_at
                        readers_live = bool(mt.all_readers) or mt.active_waiters > 0
                        if (
                            self.opening_watchdog_seconds > 0
                            and not mt.adopted
                            and not mt.seeding
                            and not mt.verified_all
                            and dl['speed'] == 0
                            and stall_s >= self.opening_watchdog_seconds
                            and mt.intent == 'prebuffer'
                        ):
                            self._queue_abandon(mt)
                        if not mt.stopping:
                            if mt.intent == 'prebuffer' and not readers_live and age >= self.prebuffer_stale_seconds:
                                self._queue_abandon(mt)
                            elif mt.intent != 'prebuffer':
                                elapsed_resume = now - mt.last_resume_save
                                active_xfer = mt.resume_dirty or st.upload_payload_rate > 0 or st.download_payload_rate > 0
                                if active_xfer and elapsed_resume >= RESUME_SAVE_INTERVAL:
                                    need_resume = True
                                elif mt.seeding and elapsed_resume >= IDLE_SEED_RESUME_INTERVAL:
                                    need_resume = True
                    if undecided:
                        self._ask_the_dht(mt, handle)
                    if need_window:
                        self._apply_window(mt)
                    if need_resume:
                        self._request_resume_save(mt)
                    # By itself libtorrent asks the DHT when a torrent begins, four seconds later and then every
                    # quarter of an hour. This is after 1, 2, 4, 8 ... seconds, and half a second after the first look
                    # and with each question the DHT is entered again, next to this torrent. See _nodes_near.
                    if self._may_use_dht(mt) and dry and dry & (dry - 1) == 0:
                        mt.asks_servers = (dry > 1 and mt.asks_servers or mt.advanced_at == mt.created_at
                                           or now - mt.asked_servers_at >= DHT_AGAIN_SECONDS)
                        if self._own_addresses and mt.asks_servers or not self._own_addresses and dry > 1 and self._dht_nodes == 0:
                            mt.asked_servers_at = now
                            self._dht_waiting.add(mt)
                        if dry > 1:
                            handle.force_dht_announce()
                except Exception as exc:
                    # A torrent may go away meanwhile. Anything else would stop the care for all of them without a word.
                    if not mt.removed and not mt.stopping:
                        self._complain(f'look at {mt.hash[:8]}', exc)

            # One for all of them. Who comes while it is still out waits for the next look.
            if self._dht_waiting and not (self._dht_worker and self._dht_worker.is_alive()):
                films = [mt for mt in self._dht_waiting if mt.dry_looks and not mt.stopping and self._may_use_dht(mt)]
                self._dht_waiting.clear()
                if films:
                    self._dht_worker = self._spawn_bg(self._enter_dht, [i for mt in films for i in mt.ids], name='lt-dht-enter')
            self._allow_utp(alone or old_link and not reading)
            self._reconcile_download_limits()
            if now - self._last_ledger_retry >= self.ledger_retry_interval:
                self._last_ledger_retry = now
                with self.lock:
                    live_hashes = set(self.torrents.keys())
                try:
                    for row in self.ledger.list_owners(('ABANDONING',)):
                        if row['hash'] in live_hashes:
                            continue
                        try:
                            self.abandon_fn(row)
                        except Exception as exc:
                            log.warning('Retry ABANDONING failed for %s: %s', row['hash'][:8], exc)
                except Exception as exc:
                    self._complain('retry of removals', exc)

    def _ask_the_dht(self, mt, handle):
        """The trackers of this magnet link have not led to anybody, or it has none.

        Nobody can tell whether its torrent is private before the metadata is here. A private tracker that works has given it by now,
        and one that does not is known by the key of its user in the address. LSD and PEX wait for the metadata all the same.
        """
        with mt.cond:
            mt.on_dht = not (self.config.private_only or any(map(torrent_id.names_a_key, mt.tracker_urls)))
        if mt.on_dht:
            handle.unset_flags(lt.torrent_flags.disable_dht)
            handle.force_dht_announce()

    def _same_link_again(self, mt, trackers):
        """Another link to a torrent that still waits for its metadata. This one may hold a key."""
        with mt.cond:
            if mt.ti is not None or not any(map(torrent_id.names_a_key, trackers)):
                return
            mt.on_dht = False
            handle = mt.handle
        handle.set_flags(_discovery_mask())

    def _may_use_dht(self, mt):
        return self._dht and (mt.on_dht if mt.ti is None else not mt.private)

    def _enter_dht(self, ids):
        """Try the DHT's servers again, and take in whom they name next to these torrents. The next question begins with those.

        Without a network when the engine started, it knows nobody and stays so. With the wrong nodes it stays among them.
        """
        session, stopped = self.session, self.shutdown_ev.is_set
        servers = [(host.strip('[]'), int(port)) for host, _, port in
                   (server.rpartition(':') for server in _dht_addresses(DHT_SERVERS, self._dht_family, stopped=stopped).split(','))]
        hashes = [bytes.fromhex(i) for i in ids if len(i) == 40]  # The long one of v2 is there in its short form as well.
        for node in itertools.chain(servers, _nodes_near(hashes, servers, self._own_addresses, stopped=stopped)):
            if stopped():
                return
            session.add_dht_node(node)

    def _maybe_reannounce(self, mt, handle, *, cooldown=30.0):
        now = time.monotonic()
        with mt.cond:
            if now - mt.last_reannounce_at < cooldown:
                return False
            mt.last_reannounce_at = now
        try:
            handle.force_reannounce(0, -1, 1)
            return True
        except Exception:
            return False

    def _boost_throttle_if_idle(self):
        """Only Wi-Fi needs a temporary change to its idle rate profile."""
        if not self._wireless:
            return
        with self.lock:
            if not self._wireless or any(mt.all_readers for mt in self.torrents.values() if not mt.removed):
                return
            cap = compute_stream_dl_limit(wireless=True, streaming=True, opening=True)
            if self.config.idle_dl_limit:
                cap = min(cap, self.config.idle_dl_limit)
            settings = {'download_rate_limit': cap, 'upload_rate_limit': self.config.play_upload_limit}
            for name, limit in getattr(self, '_explicit_rates', {}).items():
                if limit > 0:
                    settings[name] = min(limit, settings[name])
            self.session.apply_settings(settings)
            self._boost_until = time.monotonic() + OPENING_WATCHDOG_SECONDS

    def _expire_boost(self):
        with self.lock:
            if not self._boost_until or time.monotonic() < self._boost_until:
                return
            self._boost_until = 0.0
            settings = {'download_rate_limit': self.config.effective_idle_dl_limit(wireless=self._wireless),
                        'upload_rate_limit': self.config.idle_upload_limit}
            if any(mt.all_readers for mt in self.torrents.values() if not mt.removed):
                settings['upload_rate_limit'] = self.config.play_upload_limit
            settings.update(self._explicit_rates)
            self.session.apply_settings(settings)

    def _check_trackers(self, urls):
        hosts = sorted({tracker_host(url) for url in urls} - {''})
        for host in (None, *hosts):
            if refusal := self.ledger.kill_switch(host=host):
                where = f' for {host}' if host else ''
                raise RuntimeError(f"Tracker rejection kill switch is active{where}: {refusal.get('reason')}")

    def _apply_metadata_loader(self, mt, target, *, cues=False):
        if self.metadata_loader is None:
            return
        try:
            hints = self.metadata_loader(mt.hash, target.file_index, target.file_size, target.file_name, cues=cues)
            if isinstance(hints, dict):
                with mt.cond:
                    target.set_playback_hints(
                        playback_bps=hints.get('playback_bps'),
                        duration=hints.get('duration'),
                        seek_cues=hints.get('seek_cues'),
                    )
        except Exception:
            log.debug('metadata_loader unavailable for %s', mt.hash[:8])

    # --- Public streaming control API ---

    def claim(
        self,
        raw_torrent=None,
        *,
        magnet='',
        metadata_timeout=30.0,
        file_index=None,
        file_name='',
        intent='play',
        cap_bytes=0,
        key=(),
        meta=None,
        already_claimed=False,
    ):
        """Claim a .torrent (or magnet URI) for instant-seek streaming."""
        if not raw_torrent and not magnet:
            raise ValueError('Either raw_torrent or magnet is required')
        if raw_torrent:
            self._check_trackers(torrent_id.trackers(raw_torrent))
            ids = torrent_id.inspect(raw_torrent)['ids']
            row_existing = (self.ledger.get_owner(ids[0]) or {}) if already_claimed else None
            claim = functools.partial(
                self._claim_torrent, raw_torrent, already_claimed=already_claimed, row_existing=row_existing,
            )
        else:
            ids = torrent_id.magnet_ids(magnet)
            claim = functools.partial(self._claim_magnet, magnet, metadata_timeout=metadata_timeout)
        # A link waits for its metadata, and others may ask for the same film meanwhile. It takes its turn by itself.
        with self._row_first(ids[0]), self._one_at_a_time(ids) if raw_torrent else contextlib.nullcontext():
            return claim(file_index=file_index, file_name=file_name, intent=intent, cap_bytes=cap_bytes, key=key, meta=meta)

    @contextlib.contextmanager
    def _one_at_a_time(self, ids):
        """Whoever adds a film waits for the one who is just adding the same, and then finds it. Not for ever: that takes moments."""
        mine = threading.get_ident(), frozenset(ids)

        def free():  # What is told that a film is complete may add it itself.
            return self._is_closing() or all(who == mine[0] or hashes.isdisjoint(mine[1]) for who, hashes in self._adding)

        with self._added:
            if not self._added.wait_for(free, 20):
                raise TimeoutError('Timed out waiting for concurrent torrent addition')
            if self._is_closing():
                raise RuntimeError('Engine is shutting down')
            self._adding.append(mine)
        try:
            yield
        finally:
            with self._added:
                self._adding.remove(mine)
                self._added.notify_all()

    @contextlib.contextmanager
    def _or_out_again(self, h, handle, *, keep_row=False):
        """A torrent that cannot be entered everywhere leaves again. It would run on, and nobody could find it."""
        with self.lock:
            owner = next((mt for mt in self.torrents.values() if mt.handle == handle), None)
        if owner is not None:
            if owner.ti is not None and not owner.private:
                self._leave_turn(handle, public=True)
            raise ValueError('Torrent is already owned by spectre-lt')
        known = True
        try:
            known = True if keep_row else (self.ledger.owner_state(h) is not None)
            yield
        except Exception:
            mt = self._lookup_mt(h)
            if mt is not None and mt.handle == handle:
                self._unregister(mt)
            self._leave_turn(handle)
            with contextlib.suppress(Exception):
                self.session.remove_torrent(handle)
            if not known:
                with contextlib.suppress(Exception):
                    self.ledger.delete_owner(h)
                with contextlib.suppress(Exception):
                    self.ledger.delete_resume(h)
            raise

    @contextlib.contextmanager
    def _row_first(self, h):
        """Meanwhile a removal leaves the row of this hash alone, although its torrent is not here yet."""
        with self._claiming_lock:
            self._claiming.append(h)
        try:
            yield
        finally:
            with self._claiming_lock:
                self._claiming.remove(h)

    def _claim_torrent(
        self,
        raw_torrent,
        *,
        file_index=None,
        file_name='',
        intent='play',
        cap_bytes=0,
        key=(),
        meta=None,
        already_claimed=False,
        row_existing=None,
    ):
        meta_info = torrent_id.inspect(raw_torrent)
        if meta_info['pure_v2']:
            raise ValueError('Pure BitTorrent v2 torrents without v1 piece hashes are not supported')
        self._check_trackers(torrent_id.trackers(raw_torrent))
        ids = meta_info['ids']
        h = ids[0]
        ti = lt.torrent_info(raw_torrent)
        if self.config.private_only and not ti.priv():
            raise ValueError('Non-private torrent rejected (SPECTRE_LT_PRIVATE_ONLY=true)')
        ti_trackers = [t.url for t in ti.trackers() if getattr(t, 'url', '')]
        if ti_trackers:
            self._check_trackers(ti_trackers)

        existing = self._still_here(ids)
        if existing:
            self._check_trackers(existing.tracker_urls)
            if existing.ti is None:
                _validate_torrent_info(ti, existing.save_path, private_only=self.config.private_only)
                with existing.cond:
                    h_ref = existing.handle
                if h_ref is not None and hasattr(h_ref, 'set_metadata'):
                    cur_trackers = {
                        str(t['url']) for t in (h_ref.trackers() if hasattr(h_ref, 'trackers') else ())
                        if isinstance(t, dict) and t.get('url')
                    }
                    new_trackers = [(t.url, int(getattr(t, 'tier', 0) or 0)) for t in ti.trackers() if getattr(t, 'url', '')]
                    if ti.priv() and len(cur_trackers | {u for u, _ in new_trackers}) >= 2:
                        with self._turns:
                            self.session.apply_settings(_every_tracker(False))
                            if h_ref not in self._in_turn:
                                self._in_turn.append(h_ref)
                        if self._lookup_mt(existing.hash) is not existing:
                            self._leave_turn(h_ref)
                    if hasattr(h_ref, 'add_tracker'):
                        for url, tier in new_trackers:
                            if url not in cur_trackers:
                                h_ref.add_tracker({'url': url, 'tier': tier})
                                cur_trackers.add(url)
                    if hasattr(h_ref, 'add_url_seed'):
                        cur_seeds = set(h_ref.url_seeds()) if hasattr(h_ref, 'url_seeds') else set()
                        for seed in ti.web_seeds():
                            url = seed.get('url') if isinstance(seed, dict) else getattr(seed, 'url', '')
                            if url and url not in cur_seeds:
                                h_ref.add_url_seed(url)
                                cur_seeds.add(url)
                    if ti_trackers:
                        self._same_link_again(existing, ti_trackers)
                    info_bytes = bytes(ti.info_section() if hasattr(ti, 'info_section') else ti.metadata())
                    try:
                        h_ref.set_metadata(info_bytes)
                    except Exception:
                        if not existing.removed and existing.ti is None:
                            raise
                    self._accept_metadata(existing)
            if self._still_here(ids) is existing:
                return self.select_file(
                    existing.hash,
                    file_index=file_index,
                    file_name=file_name,
                    intent=intent,
                    cap_bytes=cap_bytes,
                    key=key,
                )

        if intent != 'prebuffer':
            save_path = self.ledger.safe_download_path(h)
        else:
            save_path = self.ledger.safe_tmp_path(h)
        if already_claimed:
            if row_existing is None:
                row_existing = self.ledger.get_owner(h)
            if not row_existing or row_existing.get('state') != 'CLAIMED':
                raise RuntimeError('CLAIMED row missing before activation')
            if row_existing.get('save_path'):
                save_path = self.ledger.validate_save_path(row_existing['save_path'])

        _validate_torrent_info(ti, save_path, private_only=self.config.private_only)
        fs = ti.files()
        file_index = _resolve_file_index(ti, file_index, file_name)
        file_size = int(fs.file_size(file_index))
        video_count = sum(1 for i in range(fs.num_files()) if torrent_id.is_video_name(fs.file_path(i)))
        is_pack = video_count > 1

        save_path.mkdir(parents=True, exist_ok=True)

        params = lt.add_torrent_params()
        params.ti = ti
        params.save_path = str(save_path)
        params.storage_mode = lt.storage_mode_t.storage_mode_sparse
        # Add paused until mt is registered in self.torrents/handle_map so a fast loopback/LAN
        # piece_finished_alert can never fire before _find_by_alert can locate mt.
        params.flags = (
            (params.flags | lt.torrent_flags.sequential_download | lt.torrent_flags.paused)
            & ~lt.torrent_flags.auto_managed
        )
        if ti.priv():
            params.flags |= _discovery_mask()
        if fs.num_files() > 1:
            fprios = [0] * fs.num_files()
            fprios[file_index] = 1
            params.file_priorities = fprios
        mt = ManagedTorrent(h, ids, None, ti, save_path, file_index, intent=intent,
                            cap_bytes=cap_bytes, key=key, meta=meta)
        with mt.cond:
            init_prios, _ = compute_window_locked(mt)
        params.piece_priorities = init_prios

        owns_row = False
        try:
            if not already_claimed:
                self.ledger.claim(
                    h,
                    ids,
                    raw_torrent,
                    intent=intent,
                    file_index=file_index,
                    cap_bytes=cap_bytes,
                    file_size=file_size,
                    key=key,
                    meta=meta,
                    save_path=save_path,
                    is_pack=is_pack,
                )
                owns_row = True
            else:
                expected = (row_existing.get('save_path'), row_existing.get('intent'), row_existing.get('updated_at'))
                if not self.ledger.update_torrent_blob(
                    h, raw_torrent, file_index=file_index, selected_sizes={file_index: file_size},
                    expected_claimed=expected,
                ):
                    raise RuntimeError('CLAIMED row was replaced or removed before activation')

            if self.ledger.transition(h, ('CLAIMED',), 'LT_ACTIVE') is None:
                raise RuntimeError('Failed CLAIMED -> LT_ACTIVE ledger transition')
            owns_row = True

            if intent == 'play':
                self._boost_throttle_if_idle()
            handle = self._add_torrent(params)
            with self._or_out_again(h, handle, keep_row=True):
                mt.handle = handle
                mt.last_prios = init_prios
                self._register(mt)
        except Exception:
            if owns_row:
                with contextlib.suppress(Exception):
                    self.ledger.delete_owner(h, allowed_states=('CLAIMED', 'LT_ACTIVE'))
            raise

        self._reconcile_download_limits()
        self._apply_window(mt)
        try:
            handle.resume()
        except Exception:
            pass
        with mt.cond:
            return mt.metadata_dict(file_index=file_index)

    def _claim_magnet(
        self,
        magnet,
        *,
        metadata_timeout=30.0,
        file_index=None,
        file_name='',
        intent='play',
        cap_bytes=0,
        key=(),
        meta=None,
    ):
        ids = torrent_id.magnet_ids(magnet)
        self._check_trackers(parse_qs(urlsplit(magnet).query).get('tr', ()))
        h = ids[0]
        with self._one_at_a_time(ids):
            existing = self._still_here(ids)
            if existing:
                self._check_trackers(existing.tracker_urls)
                if existing.ti is not None:
                    return self.select_file(
                        existing.hash,
                        file_index=file_index,
                        file_name=file_name,
                        intent=intent,
                        cap_bytes=cap_bytes,
                        key=key,
                    )
                mt = existing
                self._same_link_again(mt, lt.parse_magnet_uri(magnet).trackers)
            else:
                params = lt.parse_magnet_uri(magnet)
                native_trackers = list(getattr(params, 'trackers', ()))
                if native_trackers:
                    self._check_trackers(native_trackers)
                save_path = self.ledger.safe_tmp_path(h) if intent == 'prebuffer' else self.ledger.safe_download_path(h)
                save_path.mkdir(parents=True, exist_ok=True)
                params.save_path = str(save_path)
                params.storage_mode = lt.storage_mode_t.storage_mode_sparse
                params.flags = ((params.flags | lt.torrent_flags.sequential_download | _discovery_mask())
                                & ~lt.torrent_flags.auto_managed & ~lt.torrent_flags.paused)
                self.ledger.claim(
                    h,
                    ids,
                    b'',
                    intent=intent,
                    file_index=-1 if file_index is None else file_index,  # Nobody has said which.
                    cap_bytes=cap_bytes,
                    file_size=0,
                    key=key,
                    meta=meta,
                    save_path=save_path,
                    is_pack=False,
                )
                wrote_resume = False
                try:
                    if self.ledger.transition(h, ('CLAIMED',), 'LT_ACTIVE') is None:  # Given up already.
                        raise RuntimeError('Failed CLAIMED -> LT_ACTIVE ledger transition')
                    # The link itself is only kept here. A daemon that is killed would wait for it no more.
                    self.ledger.write_resume_atomic(h, lt.write_resume_data_buf(params))
                    wrote_resume = True
                    if intent == 'play':
                        self._boost_throttle_if_idle()
                    handle = self._add_torrent(params)
                    with self._or_out_again(h, handle, keep_row=True):
                        mt = ManagedTorrent(
                            h,
                            ids,
                            handle,
                            None,
                            save_path,
                            file_index,
                            intent=intent,
                            cap_bytes=cap_bytes,
                            key=key,
                            meta=meta,
                            name=params.name or h[:12],
                        )
                        mt.requested_file_name = file_name
                        mt.requested_file_index = file_index
                        mt.tracker_urls = native_trackers
                        self._register(mt)
                except Exception:
                    with contextlib.suppress(Exception):
                        self.ledger.delete_owner(h, allowed_states=('CLAIMED', 'LT_ACTIVE'))
                    if wrote_resume:
                        with contextlib.suppress(Exception):
                            self.ledger.delete_resume(h)
                    raise
                self._reconcile_download_limits()
                # Metadata may win the race with registration for an unpaused add.
                if mt.ti is None:
                    self._accept_metadata(mt)

        deadline = time.monotonic() + max(0.5, float(metadata_timeout))
        with mt.cond:
            while mt.ti is None and not mt.removed and not mt.error and not self.shutdown_ev.is_set():
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                mt.cond.wait(min(rem, 0.5))  # Nobody calls when the daemon stops.
            has_ti = mt.ti is not None
            err = mt.error
        if not has_ti:
            if err:
                if 'kill switch' in err.lower():
                    raise RuntimeError(err)
                raise ValueError(err)
            raise TimeoutError(f'Timed out waiting for magnet metadata ({h[:8]})')
        self._check_trackers(mt.tracker_urls)
        if self.config.private_only and not mt.ti.priv():
            self.remove_torrent([mt.hash], delete_files=True)
            raise ValueError('Non-private torrent rejected (SPECTRE_LT_PRIVATE_ONLY=true)')
        return self.select_file(
            mt.hash,
            file_index=file_index,
            file_name=file_name,
            intent=intent,
            cap_bytes=cap_bytes,
            key=key,
        )

    def select_file(
        self,
        infohash,
        *,
        file_index=None,
        file_name='',
        intent='play',
        cap_bytes=0,
        key=(),
    ):
        """Select, promote, or prefetch a file inside an already-active torrent."""
        mt = self._lookup_mt(infohash)
        if not mt:
            return None
        h = mt.hash
        with mt.cond:
            if mt.stopping or mt.removed or mt.ti is None:
                return None
            resolved = mt.resolve_file_index(file_index, file_name)
            fsize = int(mt.ti.files().file_size(resolved))
            was_prebuffer = mt.intent == 'prebuffer'
            old_fidx = mt.primary_file_index
        replace_prebuf = bool(was_prebuffer and intent == 'play' and resolved != old_fidx)
        if intent in ('play', 'prefetch'):
            row = self.ledger.record_selected_file(
                h,
                resolved,
                intent='play' if intent == 'play' else 'prebuffer',
                file_size=fsize,
                key=key or None,
                replace_prebuffer=replace_prebuf,
            )
            if row is None:
                return None
        with mt.cond:
            if mt.stopping or mt.removed:
                return None
            was_seeding = mt.seeding
            target, added = mt.ensure_target_locked(
                resolved,
                intent=intent,
                cap_bytes=cap_bytes,
                replace_prebuffer=replace_prebuf,
            )
            if mt.is_pack and intent == 'play':
                for fidx, other in mt.targets.items():
                    if fidx != resolved and other.intent == 'play' and not other.complete and not other.readers:
                        other.intent = 'prefetch'
            if not target.complete:
                mt.seeding = False
                mt.seed_shrink_at = 0.0
            handle = mt.handle
        try:
            cur_fprios = list(handle.get_file_priorities()) if mt.num_files > 1 else None
        except Exception:
            cur_fprios = None
        with mt.cond:
            if mt.stopping or mt.removed or handle is not mt.handle:
                return None
            need_fprio = (
                added or replace_prebuf or (cur_fprios is not None and cur_fprios[resolved] == 0)
            ) and mt.num_files > 1
            fprios = mt.file_priorities_list(None if replace_prebuf else cur_fprios) if need_fprio else None
        if fprios is not None:
            try:
                handle.prioritize_files(fprios)
                with mt.cond:
                    mt.last_prios = None
            except Exception as exc:
                log.debug('prioritize_files skipped for %s: %s', h[:8], exc)
        if intent == 'play' and not target.complete:
            self._boost_throttle_if_idle()
        self._apply_window(mt)
        try:
            st = handle.status()
            if intent == 'play' and _is_paused(st):
                handle.resume()
                with mt.cond:
                    mt.paused = False
            if not target.complete and (was_seeding or need_fprio or int(st.num_seeds) == 0):
                self._maybe_reannounce(mt, handle)
            log.info(
                'LT select_file %s f=%d intent=%s complete=%s seeds=%d',
                h[:8],
                resolved,
                intent,
                target.complete,
                int(st.num_seeds),
            )
        except Exception:
            pass
        self._reconcile_download_limits()
        if intent == 'play':
            self._request_resume_save(mt)
        with mt.cond:
            return target.metadata_dict(mt)

    def promote(self, infohash, *, file_index=None):
        mt = self._lookup_mt(infohash)
        if not mt:
            return None
        h = mt.hash
        with mt.cond:
            if mt.stopping or mt.removed or mt.ti is None:
                return None
            fidx = int(file_index) if file_index is not None else mt.primary_file_index
            fsize = int(mt.ti.files().file_size(fidx)) if 0 <= fidx < mt.num_files else 0
            was_prebuffer = mt.intent == 'prebuffer'
            old_fidx = mt.primary_file_index
        replace_prebuf = bool(was_prebuffer and fidx != old_fidx)
        row = self.ledger.promote_to_play(
            h,
            file_index=fidx,
            file_size=fsize,
            replace_prebuffer=replace_prebuf,
        )
        if row is None:
            return None
        now = time.monotonic()
        with mt.cond:
            if mt.stopping or mt.removed:
                return None
            target, added = mt.ensure_target_locked(
                fidx,
                intent='play',
                cap_bytes=0,
                replace_prebuffer=replace_prebuf,
            )
            if added or target.observed_rate <= 0:
                target.reset_rate_locked(now)
            mt.intent = 'play'
            mt.cap_bytes = 0
            if not target.complete:
                mt.seeding = False
                mt.seed_shrink_at = 0.0
            handle = mt.handle
        try:
            cur_fprios = list(handle.get_file_priorities()) if mt.num_files > 1 else None
        except Exception:
            cur_fprios = None
        with mt.cond:
            if mt.stopping or mt.removed or handle is not mt.handle:
                return None
            need_fprio = (
                added or replace_prebuf or (cur_fprios is not None and cur_fprios[fidx] == 0)
            ) and mt.num_files > 1
            fprios = mt.file_priorities_list(None if replace_prebuf else cur_fprios) if need_fprio else None
        if fprios is not None:
            try:
                handle.prioritize_files(fprios)
                with mt.cond:
                    mt.last_prios = None
            except Exception:
                pass
        try:
            if _is_paused(handle.status()):
                handle.resume()
                with mt.cond:
                    mt.paused = False
        except Exception:
            pass
        self._reconcile_download_limits()
        self._apply_window(mt)
        self._request_resume_save(mt)
        with mt.cond:
            return target.metadata_dict(mt)

    def attach(self, infohash, reader_id, *, file_index=None, first_cuts_seconds=FIRST_CUTS_SECONDS):
        if type(first_cuts_seconds) is not int or first_cuts_seconds < 1:
            raise ValueError('first_cuts_seconds must be a positive integer')
        mt = self._lookup_mt(infohash)
        if not mt:
            return None
        h = mt.hash
        rid = str(reader_id)
        with mt.cond:
            if mt.stopping or mt.removed or mt.ti is None:
                return None
            t_idx = int(file_index) if file_index is not None else mt.primary_file_index
            if t_idx not in mt.targets and 0 <= t_idx < mt.num_files:
                mt.ensure_target_locked(t_idx, intent='play', cap_bytes=0)
            target = mt.target_for(file_index=t_idx)
            if target is None:
                return None
            target.readers.add(rid)
            target.reader_seconds[rid] = first_cuts_seconds
            target.cache_enabled = True
            mt.reader_file[rid] = target.file_index
            need_promote = mt.intent == 'prebuffer' or target.intent != 'play'
            t_idx = target.file_index
        self._reconcile_download_limits()
        self._apply_metadata_loader(mt, target, cues=False)
        if need_promote:
            self.promote(h, file_index=t_idx)
        elif not target.complete:
            self._apply_window(mt)
        with mt.cond:
            target = mt.target_for(file_index=t_idx)
            return target.metadata_dict(mt) if target is not None else None

    def detach(self, infohash, reader_id):
        mt = self._lookup_mt(infohash)
        if not mt:
            return {'ok': True}
        rid = str(reader_id)
        need_perm_finish = False
        with mt.cond:
            fidx = mt.reader_file.pop(rid, None)
            mt.cond.notify_all()
            targets = [mt.targets[fidx]] if fidx in mt.targets else list(mt.targets.values())
            for t in targets:
                t.readers.discard(rid)
                t.reader_cursors.pop(rid, None)
                t.reader_epochs.pop(rid, None)
                t.reader_seconds.pop(rid, None)
                t.landing_windows.pop(rid, None)
                t.reader_offsets.pop(rid, None)
                t.ordered_at.pop(rid, None)
                t.early_readers.discard(rid)
                t.aims.pop(rid, None)
                t.landings.pop(rid, None)
                t.drop_tail(rid, all_requests=True)
                self._cancel_expansion_locked(mt, t)
                if not t.readers:
                    t.cache_enabled = False
                    t.clear_cache()
                    t.early_pieces.clear()
                    if mt.is_pack and t.intent == 'play' and not t.complete:
                        t.intent = 'prefetch'
            if not mt.all_readers and mt.intent == 'play' and not mt.stopping:
                if mt.all_targets_complete():
                    need_perm_finish = True
        self._reconcile_download_limits()
        self._apply_window(mt)
        if need_perm_finish:
            self._on_permanent_complete(mt)
        return {'ok': True}

    def set_playback_hints(self, infohash, *, file_index=None, playback_bps=None, duration=None, seek_cues=None):
        """Supply media bitrate and optional MKV Cues [(time_s, byte_offset), ...] for landing_window sizing."""
        mt = self._lookup_mt(infohash)
        if not mt:
            return {'ok': False, 'error': 'absent'}
        with mt.cond:
            target = mt.target_for(file_index=file_index)
            if target is None:
                return {'ok': False, 'error': 'absent'}
            target.set_playback_hints(playback_bps=playback_bps, duration=duration, seek_cues=seek_cues)
        self._apply_window(mt)
        return {'ok': True}

    def seek_hint(
        self,
        infohash,
        reader_id,
        byte_offset,
        *,
        file_index=None,
        cursor_epoch=None,
        playback_bps=None,
        seek_cues=None,
    ):
        h = (infohash or '').lower()
        mt = self._lookup_mt(h)
        if not mt:
            return {'ok': False, 'error': 'absent'}
        rid = str(reader_id)
        with mt.cond:
            target = mt.target_for(file_index=file_index, reader_id=rid)
        if target is not None and target.piece_at(byte_offset) > target.frontier_piece + 1:
            self._apply_metadata_loader(mt, target, cues=True)
        with mt.cond:
            if mt.removed:
                return {'ok': False, 'error': mt.error or 'removed'}
            target = mt.target_for(file_index=file_index, reader_id=rid)
            if target is None:
                return {'ok': False, 'error': 'absent'}
            if playback_bps is not None or seek_cues is not None:
                target.set_playback_hints(playback_bps=playback_bps, seek_cues=seek_cues)
            if cursor_epoch is not None:
                ep = int(cursor_epoch)
                if target.stale_reader(rid, ep):
                    return {'ok': True, 'piece': target.reader_cursors.get(rid, target.frontier_piece), 'stale': True}
                target.reader_epochs[rid] = ep
            p = target.piece_at(byte_offset)
            target.reader_cursors[rid] = p
            target.reader_offsets[rid] = int(byte_offset)
            target.aims.pop(rid, None)
            target.landings.pop(rid, None)
            missing = not target.available(p)
            if missing:
                self._cancel_expansion_locked(mt, target)
            target.drop_tail(rid, all_requests=True)
            frontier = target.frontier_piece
            target.landing_windows.pop(rid, None)
            if p > frontier + 1:
                window = target.landing_window(byte_offset)
                if any(i not in target.verified for i in window):
                    target.landing_windows[rid] = window
            mt.cond.notify_all()
            fidx = target.file_index
            handle = mt.handle
        self._apply_window(mt)
        if missing:
            self._spawn_bg(self._time_landing, mt, target, handle, rid, p, time.monotonic(), name='lt-landing')
        log.info('LT seek_hint %s f=%d p=%d frontier=%d', h[:8], fidx, p, frontier)
        return {'ok': True, 'piece': p}

    def aim(self, infohash, reader_id, byte_offset, *, file_index=None):
        """The viewer is choosing where to seek: fetch that position before they confirm it.

        The reading position does not move, and a reader that itself lacks a piece keeps priority.
        An aim lapses after AIM_SECONDS, on the next seek_hint, or when the reader detaches.
        """
        mt = self._lookup_mt(infohash)
        if not mt:
            return {'ok': False, 'error': 'absent'}
        rid = str(reader_id)
        with mt.cond:
            target = mt.target_for(file_index=file_index, reader_id=rid)
        if target is not None:
            self._apply_metadata_loader(mt, target, cues=True)
        with mt.cond:
            if target is None or mt.removed or mt.stopping or target.complete or rid not in target.readers:
                return {'ok': False, 'error': 'absent'}
            target.aims[rid] = int(byte_offset), time.monotonic() + AIM_SECONDS
        self._apply_window(mt)
        return {'ok': True, 'piece': target.piece_at(byte_offset)}

    def need_tail(self, infohash, reader_id, *, file_index=None, urgent=True, cursor_epoch=None,
                  extra_pieces=None, request_id=None):
        mt = self._lookup_mt(infohash)
        if not mt:
            return {'ok': False}
        rid = str(reader_id)
        with mt.cond:
            target = mt.target_for(file_index=file_index, reader_id=rid)
            if mt.removed or target is None:
                return {'ok': False}
            if urgent and cursor_epoch is not None:
                if target.stale_reader(rid, cursor_epoch):
                    return {'ok': True, 'stale': True}
                target.reader_epochs[rid] = int(cursor_epoch)
                mt.cond.notify_all()
            extras = {int(p) for p in extra_pieces or () if target.first_piece <= int(p) <= target.last_piece}
            token = str(request_id) if request_id is not None else None
            target.tail_requests[rid, token] = (urgent, extras)
            if urgent:
                self._cancel_expansion_locked(mt, target)
        self._apply_window(mt)
        return {'ok': True}

    def release_tail(self, infohash, reader_id, *, file_index=None, request_id=None):
        mt = self._lookup_mt(infohash)
        if not mt:
            return {'ok': True}
        rid = str(reader_id)
        with mt.cond:
            target = mt.target_for(file_index=file_index, reader_id=rid)
            if target is not None:
                target.drop_tail(rid, str(request_id) if request_id is not None else None)
                mt.cond.notify_all()
        self._apply_window(mt)
        return {'ok': True}

    def wait_piece(
        self, infohash, reader_id, piece_index, timeout=0.5, *, file_index=None,
        track_cursor=True, cursor_epoch=None, request_id=None, seek_offset=None,
        read_offset=None, read_size=None, accept_ram=True, probe=False,
        raw_ram=False, verified=True,
    ):
        """Wait for a piece, by default until its SHA-1 has been checked.

        With verified=False the reply may instead hold the blocks already written from read_offset on,
        marked 'unverified' and possibly shorter than read_size. Shared pieces, and pieces that
        failed a hash or were left half done by an earlier run, still wait for their hash.
        """
        mt = self._lookup_mt(infohash)
        if not mt:
            return {'ok': False, 'error': 'absent'}
        idx, rid = int(piece_index), str(reader_id)
        key = rid, str(request_id) if request_id is not None else None
        stale = {'ok': True, 'stale': True, 'ready': False}
        if track_cursor and not probe:
            with mt.cond:
                target = mt.target_for(file_index=file_index, reader_id=rid)
                if target is not None:
                    (target.early_readers.discard if verified else target.early_readers.add)(rid)
        if seek_offset is not None and track_cursor:
            hint = self.seek_hint(infohash, rid, int(seek_offset), file_index=file_index, cursor_epoch=cursor_epoch)
            if hint.get('stale') or not hint.get('ok'):
                return stale if hint.get('stale') else hint
        with mt.cond:
            target = mt.target_for(file_index=file_index, reader_id=rid)
            if target is None or mt.removed or mt.stopping:
                return {'ok': False, 'error': 'absent'}
            if not target.first_piece <= idx <= target.last_piece:
                return {'ok': False, 'error': 'out_of_range'}
            if target.stale_reader(rid, cursor_epoch) or (request_id is not None and rid not in target.readers):
                return stale
            a, b = target.span(idx)
            pos = a if read_offset is None else int(read_offset)
            stop = b if read_size is None else min(b, pos + int(read_size))
            if not a <= pos < stop <= b:
                return {'ok': False, 'error': 'out_of_range'}
            shared = idx in target.shared_pieces
            early = not verified and not shared and not probe
            disk = idx in target.disk_verified and not shared
            buf = target.ram_verified.acquire(idx) if (shared or accept_ram) and not disk else None
            missing = not disk and buf is None
            is_tail = not probe and not track_cursor and (
                request_id is not None or key in target.tail_requests
                or b > tail_start(target.file_size, target.piece_length)
                or idx in target.tail_pieces(include_waits=False)
            )
            reapply = bool(target.expand_after and not probe and missing and not target.available(idx))
            if reapply:
                self._cancel_expansion_locked(mt, target)
            if track_cursor and key in target.tail_requests and idx in target.tail_pieces(include_waits=False):
                track_cursor = False  # Older callers omit track_cursor on explicit index reads.
                is_tail = not probe
            if track_cursor:
                reapply |= target.reader_cursors.get(rid) != idx
                target.reader_cursors[rid] = idx
                if read_offset is not None or not a <= target.reader_offsets.get(rid, -1) < b:
                    last = target.reader_offsets.get(rid, a)
                    reapply |= (b - last < SHORT_SLICE) != (b - pos < SHORT_SLICE)
                    reapply |= self.direct and early and missing and (
                        not 0 <= pos - target.ordered_at.get(rid, -ORDER_STEP) < ORDER_STEP)
                    target.reader_offsets[rid] = pos
            elif is_tail and missing:
                reapply |= target.tail_wait_pieces.get(key) != {idx}
                target.tail_wait_pieces[key] = {idx}
                if not early or idx in mt.proof_only:
                    reapply |= target.tail_blocks.pop(key, None) is not None
                elif not 0 <= pos - target.tail_blocks.get(key, (-ORDER_STEP, 0))[0] < ORDER_STEP:
                    # An index can be long, and spread over pieces: that of an MP4 often takes several MiB.
                    target.tail_blocks[key] = pos, min(target.file_size, pos + INDEX_BYTES)
                    reapply = True
            handle = mt.handle
            known = idx in target.verified
            if not shared and not disk and buf is not None and idx in mt.disk_failed:
                # Long flush delays may outlast the first retry budget. Recheck
                # on demand without delaying a verified response or busy-looping.
                self._queue_disk_locked(mt, target, idx, blocking=True)
            waiter = object()
            block = (pos - idx * mt.piece_length + target.file_offset) // min(BLOCK, mt.piece_length)
            wait = idx, block if early and idx not in mt.proof_only else None
            secondary = not track_cursor and not is_tail and not probe and missing and not target.available(idx)
            if secondary:
                target.secondary_waits[waiter] = idx
                mt.quiet_waits[waiter] = wait
                reapply = True
            slot = WaitingSlice(buf, pinned=buf is not None)
            if missing and (shared or accept_ram):
                target.wait_buffers.setdefault(idx, {})[waiter] = slot
            mt.active_waiters += 1
        try:
            if reapply:
                self._apply_window(mt)
            if missing and handle is not None:
                try:
                    have = known or handle.have_piece(idx)
                except Exception:
                    have = False
                if have:
                    if shared:
                        if slot.data is None:
                            self._request_piece(mt, idx)
                    else:
                        with mt.cond:
                            self._queue_disk_locked(mt, target, idx, blocking=True)
            timeout = max(0.01, min(5.0, float(timeout)))
            deadline = time.monotonic() + timeout
            if missing and early:
                self._watch_blocks(mt, timeout)
            with mt.cond:
                if missing and not probe and not secondary:
                    mt.waits[waiter] = wait
                while True:
                    if target.stale_reader(rid, cursor_epoch) or (
                        is_tail and missing and key not in target.tail_wait_pieces
                    ):
                        return stale
                    disk = idx in target.disk_verified and not shared
                    buf = slot.data
                    ready = disk or buf is not None
                    written = mt.written_end_locked(target, idx, pos, stop) if early and not ready else pos
                    rem = deadline - time.monotonic()
                    if (ready or written > pos or mt.error or mt.removed or mt.stopping or self._rpc_closing.is_set()
                            or self.shutdown_ev.is_set() or rem <= 0):
                        break
                    if missing and early and mt.blocks is None and mt.handle is not None:
                        # The snapshot failed, and block alerts mean nothing without one.
                        mt.cond.release()
                        try:
                            self._watch_blocks(mt, rem)
                        finally:
                            mt.cond.acquire()
                        continue
                    mt.cond.wait(rem)
                result = {
                    'ok': True, 'ready': ready, 'piece': idx, 'disk_verified': disk,
                    'prefix': target.prefix, 'complete': target.complete, 'dl': dict(mt.dl),
                    'observed_rate': target.observed_rate, 'error': mt.error, 'removed': mt.removed,
                    'shared_b64': None, 'cues_offset': target.cues_offset, 'cues_end': target.cues_end,
                    'verified_lead': max(b - a, target.verified_lead_bytes_locked(a)) if ready else 0,
                }
            if written > pos:
                buf = self._read_blocks(mt, target, idx, pos, written)
                if buf is None:
                    return result
                a, stop = pos, pos + len(buf)
                result.update(ready=True, unverified=True)
            if not disk and buf is not None:
                # Serialize only the requested slice. Encoding runs without mt.cond.
                data = memoryview(buf)[pos - a:stop - a]
                if len(data) != stop - pos:
                    return {'ok': False, 'error': 'short verified slice'}
                result['data_offset'] = pos
                if raw_ram:
                    result.pop('shared_b64', None)
                    slice_bytes = buf if (isinstance(buf, bytes) and pos == a and stop == b) else bytes(data)
                    result['shared_bytes' if shared else 'ram_bytes'] = slice_bytes
                else:
                    result['shared_b64' if shared else 'ram_b64'] = base64.b64encode(data).decode('ascii')
            return result
        finally:
            with mt.cond:
                if slot.pinned:
                    target.ram_verified.release(idx)
                mt.waits.pop(waiter, None)
                if secondary:
                    mt.quiet_waits.pop(waiter, None)
                    target.secondary_waits.pop(waiter, None)
                slots = target.wait_buffers.get(idx)
                if slots is not None:
                    slots.pop(waiter, None)
                    if not slots:
                        del target.wait_buffers[idx]
                mt.active_waiters -= 1
            if secondary:
                self._apply_window(mt)

    def status(self, infohash, *, lead_from_byte=None, file_index=None, compact=False):
        h = (infohash or '').lower()
        mt = self._lookup_mt(h)
        if not mt:
            return {'ok': False, 'error': 'absent'}
        with mt.cond:
            target = mt.target_for(file_index=file_index)
            if target is None:
                return {'ok': False, 'error': 'absent'}
            res = {'ok': True, 'removed': mt.removed, **target.metadata_dict(mt, compact=compact)}
            if lead_from_byte is not None:
                res['lead_bytes'] = target.verified_lead_bytes_locked(int(lead_from_byte))
            return res

    def abandon(self, infohash):
        h = (infohash or '').lower()
        mt = self._lookup_mt(h)
        if not mt:
            row = self.ledger.get_owner(h)
            if row and row['intent'] == 'prebuffer' and row['state'] in ('CLAIMED', 'ABANDONING'):
                self.abandon_fn(row)
                return {'ok': True, 'abandoned': True}
            return {'ok': True, 'abandoned': False}
        with mt.cond:
            if mt.intent != 'prebuffer' or mt.stopping or mt.removed:
                return {'ok': True, 'abandoned': False}
            mt.stopping = True
        self.lifecycle_q.put((mt, 'abandon'))
        return {'ok': True, 'abandoned': True}

    def set_throttle(self, download_bps, *, upload_bps=None, active_hashes=None, bg_limit=None):
        """Pace the session for a player. None gives both rates back to the configuration."""
        if download_bps is None:
            with self.lock:
                self._explicit_rates.clear()
                settings = {'download_rate_limit': self.config.effective_idle_dl_limit(wireless=self._wireless),
                            'upload_rate_limit': self.config.idle_upload_limit}
                self.session.apply_settings(settings)
            self._reconcile_download_limits(bg_limit=bg_limit or BACKGROUND_DL_LIMIT)
            return {'ok': True, **settings}
        dl = max(0, int(download_bps))
        idle_cap = self.config.effective_idle_dl_limit(wireless=self._wireless)
        if 0 < dl < 256 * 1024 and dl != idle_cap:
            # Keep the playback floor without silently raising an explicitly configured idle cap.
            dl = 256 * 1024
        settings = {'download_rate_limit': dl}
        if upload_bps is not None:
            settings['upload_rate_limit'] = max(0, int(upload_bps))
        with self.lock:
            self._explicit_rates.update(settings)
            self.session.apply_settings(settings)

        if active_hashes is not None or bg_limit is not None:
            self._reconcile_download_limits(bg_limit=bg_limit or BACKGROUND_DL_LIMIT)
        return {
            'ok': True,
            'download_rate_limit': dl,
            **({'upload_rate_limit': settings['upload_rate_limit']} if 'upload_rate_limit' in settings else {}),
        }

    # --- Management API ---

    def _torrent_row(self, mt):
        handle = mt.handle
        st = handle.status()
        save_path = st.save_path or str(mt.save_path)
        ti = mt.ti or handle.torrent_file()
        total_size = int(ti.total_size()) if ti is not None else int(st.total_wanted)
        total_wanted = int(st.total_wanted)
        total_wanted_done = int(st.total_wanted_done)
        total_done = int(st.total_done)
        if ti is not None:
            fs = ti.files()
            try:
                fprios = list(handle.get_file_priorities())
            except Exception:
                fprios = []
            if len(fprios) == fs.num_files():
                wanted_sum = sum(int(fs.file_size(i)) for i, p in enumerate(fprios) if p > 0)
                if wanted_sum > 0:
                    total_wanted = wanted_sum
                    try:
                        fprog = list(handle.file_progress())
                        total_wanted_done = sum(
                            int(fprog[i]) for i, p in enumerate(fprios) if p > 0 and i < len(fprog)
                        )
                    except Exception:
                        pass
            elif mt.targets:
                wanted_sum = sum(t.file_size for t in mt.targets.values())
                if wanted_sum > 0:
                    total_wanted = max(total_wanted, wanted_sum)
        with mt.cond:
            is_prebuffer = mt.intent == 'prebuffer'
            has_incomplete_target = any(not t.complete for t in mt.targets.values())
        incomplete_guard = is_prebuffer or has_incomplete_target
        state = _torrent_state(st, total_wanted)
        if incomplete_guard:
            if state == 'stoppedUP':
                state = 'stoppedDL'
            elif state == 'checkingUP':
                state = 'checkingDL'
            elif state in ('stalledUP', 'uploading'):
                state = 'downloading'
        if total_wanted == 0:
            progress = 0.0
            amount_left = 0
        elif not incomplete_guard and total_wanted_done >= total_wanted:
            progress = 1.0
            amount_left = 0
        else:
            cap_prog = 0.998 if incomplete_guard else 0.9999
            progress = max(0.0, min(cap_prog, float(total_wanted_done) / float(total_wanted)))
            amount_left = max(1 if incomplete_guard else 0, total_wanted - total_wanted_done)
        content_path = save_path
        if ti is not None:
            fs = ti.files()
            if fs.num_files() == 1:
                content_path = str(Path(save_path) / fs.file_path(0))
            elif fs.num_files() > 1:
                content_path = str(Path(save_path) / ti.name())
        uploaded = int(st.all_time_upload)
        downloaded = int(st.all_time_download)
        ratio = (
            round(uploaded / downloaded, 4)
            if downloaded > 0
            else (round(uploaded / total_size, 4) if total_size > 0 else 0.0)
        )
        seeding_time = _seeding_time(st)
        dlspeed = int(st.download_payload_rate)
        eta = int(amount_left / dlspeed) if (amount_left > 0 and dlspeed > 0) else 8640000
        dl_lim = int(handle.download_limit())
        up_lim = int(handle.upload_limit())
        return {
            'hash': mt.hash,
            'name': mt.name,
            'size': total_wanted,
            'total_size': total_size,
            'progress': progress,
            'completed': total_done,
            'amount_left': amount_left,
            'state': state,
            'dlspeed': dlspeed,
            'upspeed': int(st.upload_payload_rate),
            'num_seeds': int(st.num_seeds),
            'num_complete': max(0, int(st.num_complete)),
            'num_leechs': max(0, int(st.num_peers) - int(st.num_seeds)),
            'num_incomplete': max(0, int(st.num_incomplete)),
            'ratio': ratio,
            'seeding_time': seeding_time,
            'added_on': int(st.added_time),
            'completion_on': int(st.completed_time),
            'uploaded': uploaded,
            'downloaded': downloaded,
            'save_path': save_path,
            'content_path': content_path,
            'dl_limit': 0 if dl_lim < 0 else dl_lim,
            'up_limit': 0 if up_lim < 0 else up_lim,
            'eta': eta,
            'intent': mt.intent,
        }

    def list_torrents(self, *, hashes=None, filt=None):
        want = {str(x).lower() for x in (hashes or ()) if x}
        out = []
        for mt in self._iter_mts():
            if mt.removed or mt.handle is None:
                continue
            if want and not (want & ({mt.hash} | set(mt.ids))):
                continue
            try:
                row = self._torrent_row(mt)
            except Exception:
                continue
            if filt == 'downloading' and row['progress'] >= 1.0:
                continue
            if filt == 'seeding' and row['progress'] < 1.0:
                continue
            out.append(row)
        return out

    def torrent_files(self, infohash, *, indexes=None):
        mt = self._lookup_mt(infohash)
        if not mt or mt.removed or mt.handle is None:
            return []
        ti = mt.ti or mt.handle.torrent_file()
        if ti is None:
            return []
        fs = ti.files()
        prog_bytes = list(mt.handle.file_progress())
        prios = list(mt.handle.get_file_priorities())
        want_idx = {int(i) for i in indexes} if indexes is not None else None
        plen = int(ti.piece_length())
        out = []
        for i in range(fs.num_files()):
            if want_idx is not None and i not in want_idx:
                continue
            sz = int(fs.file_size(i))
            done = int(prog_bytes[i]) if i < len(prog_bytes) else 0
            off = int(fs.file_offset(i))
            p0 = off // plen if plen > 0 else 0
            p1 = (off + max(0, sz - 1)) // plen if plen > 0 else 0
            out.append({
                'index': i,
                'name': fs.file_path(i),
                'size': sz,
                'progress': 1.0 if (sz <= 0 or done >= sz) else round(done / sz, 6),
                'priority': int(prios[i]) if i < len(prios) else 1,
                'piece_range': [p0, p1],
            })
        return out

    def torrent_trackers(self, infohash):
        mt = self._lookup_mt(infohash)
        if not mt or mt.removed or mt.handle is None:
            return []
        out = []
        for tr in _trackers(mt.handle):
            err_val = int((tr.get('last_error') or {}).get('value') or 0)
            msg = str(tr.get('message') or '')
            if tr.get('verified') and err_val == 0 and int(tr.get('fails') or 0) == 0:
                status = 2  # working
            elif tr.get('updating'):
                status = 3  # updating
            elif err_val != 0 or int(tr.get('fails') or 0) > 0 or msg:
                status = 4  # error
            else:
                status = 1  # not contacted yet
            out.append({
                'url': str(tr.get('url') or ''),
                'status': status,
                'msg': msg,
                'num_peers': 0,
                'num_seeds': max(0, int(tr.get('scrape_complete') or 0)),
            })
        return out

    def torrent_properties(self, infohash):
        mt = self._lookup_mt(infohash)
        if not mt or mt.removed or mt.handle is None:
            return None
        row = self._torrent_row(mt)
        ti = mt.ti or mt.handle.torrent_file()
        return {
            'piece_size': int(ti.piece_length()) if ti is not None else 0,
            'total_size': row['total_size'],
            'save_path': row['save_path'],
            'seeding_time': row['seeding_time'],
            'addition_date': row['added_on'],
            'completion_date': row['completion_on'],
            'dl_limit': row['dl_limit'],
            'up_limit': row['up_limit'],
        }

    def remove_torrent(self, hashes, *, delete_files=False):
        targets = []
        seen = set()
        for raw_h in hashes:
            h = str(raw_h or '').lower()
            if not h:
                continue
            mt = self._lookup_mt(h)
            if mt is None:
                with self._claiming_lock:
                    if h not in self._claiming and self._lookup_mt(h) is None:  # It may have come just now.
                        self.ledger.delete_owner(h)
                continue
            if mt.hash in seen:
                continue
            seen.add(mt.hash)
            with mt.cond:
                handle = mt.handle
                if mt.removed or handle is None:
                    continue
                leaving, mt.stopping = mt.stopping, True
                save_path = mt.save_path
            already_paused = False
            if not leaving:  # Otherwise another one has told the trackers already, and both wait for them.
                try:
                    st = handle.status()
                    already_paused = _is_paused(st)
                except Exception:
                    pass
                if not already_paused:
                    mt.stopped_reply.clear()
                    try:
                        handle.pause()
                    except Exception as exc:
                        log.warning('remove_torrent pause warning for %s: %s', mt.hash[:8], exc)
                        already_paused = True
            targets.append((mt, handle, save_path, already_paused))

        self._reconcile_download_limits()
        deadline = time.monotonic() + min(3.0, self.stop_announce_timeout)
        for mt, _handle, _save_path, already_paused in targets:
            if already_paused:
                continue
            rem = deadline - time.monotonic()
            if rem > 0:
                mt.stopped_reply.wait(rem)

        removed = []
        dl_root = self.ledger.downloads_root.resolve()
        tmp_root = self.ledger.stream_tmp_root.resolve()
        for mt, handle, save_path, _already_paused in targets:
            with mt.removal:
                if mt.removed:  # By another client, while this one waited. Its row may be that of a new claim by now.
                    removed.append(mt.hash)
                    continue
                try:
                    if delete_files:
                        self.session.remove_torrent(handle, lt.session.delete_files)
                    else:
                        self.session.remove_torrent(handle)
                except Exception as exc:
                    log.warning('remove_torrent warning for %s: %s', mt.hash[:8], exc)
                try:
                    self.ledger.delete_owner(mt.hash)
                    # After that, so that libtorrent has had a moment for the files. It makes the folder of a new claim again.
                    if delete_files and save_path:
                        with contextlib.suppress(OSError):
                            sp = Path(save_path).resolve()
                            if (sp.parent == dl_root or sp.parent == tmp_root) and sp.name.lower() == mt.hash and sp.is_dir():
                                sp.rmdir()
                finally:
                    self._unregister(mt)
            removed.append(mt.hash)
        return {'ok': True, 'removed': removed}

    def pause_torrent(self, hashes):
        for raw_h in hashes:
            mt = self._lookup_mt(raw_h)
            if mt and not mt.removed and mt.handle is not None:
                try:
                    with mt.cond:
                        if mt.removed or mt.handle is None:
                            continue
                        mt.paused = True
                        mt.starting = False
                        mt.handle.pause()
                    self._request_resume_save(mt)
                except Exception:
                    pass
        self._reconcile_download_limits()
        return {'ok': True}

    def resume_torrent(self, hashes):
        for raw_h in hashes:
            mt = self._lookup_mt(raw_h)
            if mt and not mt.removed and mt.handle is not None:
                try:
                    with mt.cond:
                        if mt.removed or mt.handle is None:
                            continue
                        mt.paused = False
                        mt.starting = False
                        mt.handle.resume()
                    self._request_resume_save(mt)
                except Exception:
                    pass
        self._reconcile_download_limits()
        return {'ok': True}

    def reannounce(self, hashes):
        for raw_h in hashes:
            mt = self._lookup_mt(raw_h)
            if mt and not mt.removed and mt.handle is not None:
                try:
                    mt.handle.force_reannounce(0, -1, 1)
                except Exception:
                    pass
        return {'ok': True}

    def set_torrent_limit(self, hashes, limit):
        lim = max(0, min(int(limit), 2**31 - 1))
        for raw_h in hashes:
            mt = self._lookup_mt(raw_h)
            if mt and not mt.removed and mt.handle is not None:
                with mt.cond:
                    mt.user_dl_limit = lim
                self._request_resume_save(mt)
        self._reconcile_download_limits()
        return {'ok': True}

    def file_prio(self, infohash, ids, priority):
        prio = max(0, min(7, int(priority)))
        mt = self._lookup_mt(infohash)
        if not mt or mt.removed or mt.handle is None:
            return {'ok': False, 'error': 'absent'}
        ti = mt.ti or mt.handle.torrent_file()
        if ti is None:
            return {'ok': False, 'error': 'metadata_missing'}
        fs = ti.files()
        prios = list(mt.handle.get_file_priorities())
        if len(prios) != fs.num_files():
            prios = [1] * fs.num_files()
        for raw_i in ids:
            i = int(raw_i)
            if 0 <= i < len(prios):
                prios[i] = prio
        mt.handle.prioritize_files(prios)
        sel = [i for i, p in enumerate(prios) if p > 0]
        sel_sizes = {i: int(fs.file_size(i)) for i in sel}
        with mt.cond:
            was_seeding = mt.seeding
            mt.last_prios = None
            if prio == 0:
                for raw_i in ids:
                    i = int(raw_i)
                    t = mt.targets.get(i)
                    if t is not None and not t.readers:
                        mt.targets.pop(i).clear_cache()
                if mt.primary_file_index not in mt.targets and mt.targets:
                    mt.primary_file_index = next(iter(mt.targets))
                if mt.targets and mt.all_targets_complete():
                    mt.seeding = True
                    mt.seed_shrink_at = time.monotonic() + 60.0
            else:
                mt.seeding = False
                mt.seed_shrink_at = 0.0
        self.ledger.set_selected_files(mt.hash, sel, selected_sizes=sel_sizes)
        self._reconcile_download_limits()
        if prio > 0:
            try:
                self.ledger.transition(mt.hash, ('LT_SEEDING', 'LT_ACTIVE'), 'LT_ACTIVE')
                if was_seeding:
                    self._maybe_reannounce(mt, mt.handle)
            except Exception:
                pass
        self._request_resume_save(mt)
        return {'ok': True}

    def transfer_stats(self):
        dl_tot = ul_tot = dl_spd = ul_spd = 0
        for mt in self._iter_mts():
            if mt.removed or mt.handle is None:
                continue
            try:
                st = mt.handle.status()
                dl_tot += int(st.all_time_download)
                ul_tot += int(st.all_time_upload)
                dl_spd += int(st.download_payload_rate)
                ul_spd += int(st.upload_payload_rate)
            except Exception:
                continue
        return {
            'ok': True,
            'server_state': {
                'alltime_dl': dl_tot,
                'alltime_ul': ul_tot,
                'dl_info_speed': dl_spd,
                'up_info_speed': ul_spd,
            },
        }

    def add_manual(self, *, raw_torrent=None, magnet='', save_path=None, paused=False, key=(), meta=None):
        """Add a .torrent or magnet link permanently to the engine."""
        sp = Path(save_path) if save_path else self.ledger.downloads_root
        sp = self.ledger.validate_save_path(sp)
        if raw_torrent:
            meta_info = torrent_id.inspect(raw_torrent)
            if meta_info['pure_v2']:
                raise ValueError('Pure BitTorrent v2 torrents without v1 piece hashes are not supported')
            self._check_trackers(torrent_id.trackers(raw_torrent))
            ids = meta_info['ids']
        elif magnet:
            ids = torrent_id.magnet_ids(magnet)
            self._check_trackers(parse_qs(urlsplit(magnet).query).get('tr', ()))
        else:
            raise ValueError('Either raw_torrent or magnet is required')
        with self._one_at_a_time(ids):
            return self._add_manual(ids, sp, raw_torrent=raw_torrent, magnet=magnet, paused=paused, key=key, meta=meta)

    def _add_manual(self, ids, sp, *, raw_torrent, magnet, paused, key, meta):
        h = ids[0]
        if raw_torrent:
            existing = self._still_here(ids)
            if existing:
                return {'ok': True, 'hash': existing.hash, 'duplicate': True}
            ti = lt.torrent_info(raw_torrent)
            _validate_torrent_info(ti, sp, private_only=self.config.private_only)
            ti_trackers = [t.url for t in ti.trackers() if getattr(t, 'url', '')]
            if ti_trackers:
                self._check_trackers(ti_trackers)
            sp.mkdir(parents=True, exist_ok=True)
            fs = ti.files()
            params = lt.add_torrent_params()
            params.ti = ti
            params.save_path = str(sp)
            params.storage_mode = lt.storage_mode_t.storage_mode_sparse
            flags = (params.flags | lt.torrent_flags.sequential_download | lt.torrent_flags.paused) & ~lt.torrent_flags.auto_managed
            if ti.priv():
                flags |= _discovery_mask()
            params.flags = flags
            video_count = sum(1 for i in range(fs.num_files()) if torrent_id.is_video_name(fs.file_path(i)))
            native_trackers, name = None, ''
            row = {'selected_files': list(range(fs.num_files())), 'file_size': int(ti.total_size()), 'is_pack': video_count > 1}
        else:
            params = lt.parse_magnet_uri(magnet)
            existing = self._still_here(ids)
            if existing:
                self._same_link_again(existing, params.trackers)
                return {'ok': True, 'hash': existing.hash, 'duplicate': True}
            native_trackers = list(getattr(params, 'trackers', ()))
            if native_trackers:
                self._check_trackers(native_trackers)
            sp.mkdir(parents=True, exist_ok=True)
            params.flags |= _discovery_mask()
            params.save_path = str(sp)
            params.storage_mode = lt.storage_mode_t.storage_mode_sparse
            flags = (params.flags | lt.torrent_flags.sequential_download | lt.torrent_flags.paused) & ~lt.torrent_flags.auto_managed
            params.flags = flags
            ti, name = None, params.name or h[:12]
            row = {'selected_files': [0], 'file_size': 0, 'is_pack': False}
        handle = self._add_torrent(params)
        with self._row_first(h), self._or_out_again(h, handle):
            self.ledger.register_permanent(
                h,
                ids,
                raw_torrent or b'',
                save_path=str(sp),
                state='LT_ACTIVE',
                intent='manual',
                file_index=0,
                key=key,
                meta=meta,
                **row,
            )
            mt = ManagedTorrent(h, ids, handle, ti, sp, 0, intent='manual', key=key, meta=meta, name=name)
            if native_trackers is not None:
                mt.tracker_urls = native_trackers
            mt.paused = bool(paused)
            mt.starting = not paused
            self._register(mt)
        if not paused:
            with mt.cond:
                resume = mt.starting and not mt.paused and not mt.removed and not mt.stopping
                mt.starting = False
                if resume:
                    with contextlib.suppress(Exception):
                        handle.resume()
        if mt.ti is None:  # It may have come before anybody listened.
            self._accept_metadata(mt)
        self._reconcile_download_limits()
        self._request_resume_save(mt)
        return {'ok': True, 'hash': h, 'duplicate': False}

    def import_torrent(
        self,
        raw_torrent,
        fastresume_bytes,
        *,
        save_path,
        state='LT_SEEDING',
        paused=True,
        key=(),
        meta=None,
    ):
        """Import an existing libtorrent .torrent + .fastresume pair with zero recheck or re-download."""
        meta_info = torrent_id.inspect(raw_torrent)
        if meta_info['pure_v2']:
            raise ValueError('Pure BitTorrent v2 torrents without v1 piece hashes are not supported')
        self._check_trackers(torrent_id.trackers(raw_torrent))
        sp = self.ledger.validate_save_path(save_path)
        if not isinstance(fastresume_bytes, (bytes, bytearray)) or len(fastresume_bytes) > 4 * 1024 * 1024:
            raise ValueError('Fastresume payload is invalid or exceeds 4 MiB limit')
        with self._one_at_a_time(meta_info['ids']):
            return self._import_torrent(meta_info['ids'], sp, raw_torrent, fastresume_bytes,
                                        state=state, paused=paused, key=key, meta=meta)

    def _import_torrent(self, ids, sp, raw_torrent, fastresume_bytes, *, state, paused, key, meta):
        h = ids[0]
        existing = self._still_here(ids)
        if existing:
            row = self._torrent_row(existing)
            return {'ok': True, 'hash': existing.hash, 'already_loaded': True, 'progress': row['progress'], 'state': row['state']}
        ti = lt.torrent_info(raw_torrent)
        _validate_torrent_info(ti, sp, private_only=self.config.private_only)
        ti_trackers = [t.url for t in ti.trackers() if getattr(t, 'url', '')]
        if ti_trackers:
            self._check_trackers(ti_trackers)
        if hasattr(lt, 'bdecode'):
            try:
                fr_dict = lt.bdecode(bytes(fastresume_bytes))
            except Exception as exc:
                raise ValueError('Malformed fastresume payload') from exc
            if isinstance(fr_dict, dict) and fr_dict.get(b'mapped_files'):
                raise ValueError('Fastresume mapped_files are not allowed')
        params = lt.read_resume_data(fastresume_bytes)
        if getattr(params, 'renamed_files', None):
            raise ValueError('Fastresume renamed_files are not allowed')
        if hasattr(params, 'renamed_files'):
            try:
                params.renamed_files = {}
            except Exception:
                pass
        resume_trackers = list(getattr(params, 'trackers', ()))
        if resume_trackers:
            self._check_trackers(resume_trackers)
        params.ti = ti
        params.save_path = str(sp)
        flags = (params.flags | lt.torrent_flags.sequential_download) & ~lt.torrent_flags.auto_managed
        if ti.priv():
            flags |= _discovery_mask()
        params.flags = flags | lt.torrent_flags.paused  # Until its alerts find it, like a new one.
        params.download_limit = -1
        params.max_connections = MAX_CONNS_SEED if state == 'LT_SEEDING' else self._download_connections
        handle = self._add_torrent(params)
        with self._row_first(h), self._or_out_again(h, handle):
            chk_state = lt.torrent_status.states.checking_resume_data
            st = handle.status(lt.torrent_handle.query_pieces)
            chk_deadline = time.monotonic() + 3.0
            while st.state == chk_state and time.monotonic() < chk_deadline:
                time.sleep(0.015)
                st = handle.status(lt.torrent_handle.query_pieces)
            live_ti = handle.torrent_file() or ti
            fs = live_ti.files()
            fprios = list(handle.get_file_priorities())
            sel = [i for i, p in enumerate(fprios) if p > 0] if len(fprios) == fs.num_files() else list(range(fs.num_files()))
            if not sel and fs.num_files() > 0:
                sel = [0]
            sel_sizes = {i: int(fs.file_size(i)) for i in sel}
            video_count = sum(1 for i in range(fs.num_files()) if torrent_id.is_video_name(fs.file_path(i)))
            is_seeding = (state == 'LT_SEEDING') or bool(st.is_seeding or st.is_finished)
            self.ledger.write_resume_atomic(h, fastresume_bytes)
            self.ledger.register_permanent(
                h,
                ids,
                raw_torrent,
                save_path=str(sp),
                state='LT_SEEDING' if is_seeding else 'LT_ACTIVE',
                intent='play',
                file_index=sel[0] if sel else 0,
                selected_files=sel,
                selected_sizes=sel_sizes,
                file_size=sum(sel_sizes.values()),
                is_pack=video_count > 1,
                key=key,
                meta=meta,
            )
            mt = ManagedTorrent(
                h,
                ids,
                handle,
                live_ti,
                sp,
                sel[0] if sel else 0,
                intent='play',
                key=key,
                meta=meta,
                adopted=True,
                seeding=is_seeding,
            )
            mt.proof_only.update(params.unfinished_pieces)
            mt.paused = bool(paused)
            mt.starting = not paused
            try:
                live_trackers = [str(tr['url']) for tr in handle.trackers() if isinstance(tr, dict) and tr.get('url')]
                if live_trackers:
                    mt.tracker_urls = live_trackers
            except Exception:
                pass
            jitter_frac = (int(h[:8], 16) % 1000) / 1000.0 if len(h) >= 8 else 0.0
            now_imp = time.monotonic()
            mt.last_resume_save = now_imp - jitter_frac * (
                IDLE_SEED_RESUME_INTERVAL if is_seeding else RESUME_SAVE_INTERVAL
            )
            mt.last_status_poll = now_imp - jitter_frac * SEED_STATUS_INTERVAL
            with mt.cond:
                mt.seed_from_have_bits_locked(list(st.pieces))
            self._register(mt)
        if not paused:
            with mt.cond:
                resume = mt.starting and not mt.paused and not mt.removed and not mt.stopping
                mt.starting = False
                if resume:
                    with contextlib.suppress(Exception):
                        handle.resume()
        self._reconcile_download_limits()
        self._request_resume_save(mt)
        row = self._torrent_row(mt)
        return {
            'ok': True,
            'hash': h,
            'progress': row['progress'],
            'state': row['state'],
            'seeding_time': row['seeding_time'],
            'selected_files': sel,
        }

    def health(self):
        with self.lock:
            hashes = list(self.torrents.keys())
            active_play = [
                h
                for h, mt in self.torrents.items()
                if mt.intent in ('play', 'manual') and not mt.seeding and not mt.removed
            ]
            seeding = [h for h, mt in self.torrents.items() if mt.seeding and not mt.removed]
        bound_port = self.port
        if self.session is not None:
            try:
                lp = int(self.session.listen_port())
                if lp > 0:
                    bound_port = lp
            except Exception:
                pass
        return {
            'ok': True,
            'active': bool(hashes),
            'count': len(hashes),
            'hashes': hashes,
            'active_play': active_play,
            'seeding_count': len(seeding),
            'port': bound_port,
            'wireless': self._wireless,
            'dht_enabled': self._dht,
            'boot_id': self.boot_id,
            'native_scheduler': self.direct,
            'kill_switch': next(iter(self.ledger.kill_switches()), None),
            'libtorrent': lt.__version__,
        }

    def _join_bg_threads(self):
        with self._bg_lock:
            bg = list(self._bg_threads)
        for t in bg:
            if t.is_alive() and t is not threading.current_thread():
                t.join(timeout=2.0)

    def shutdown(self):
        """Gracefully shut down: abandon prebuffers, pause session, and save all fastresumes in parallel."""
        self.wake_all()
        items = self._iter_mts()
        for mt in items:
            if mt.intent == 'prebuffer' and not mt.removed:
                self._queue_abandon(mt)
        self.lifecycle_q.put(None)
        self._lifecycle_thread.join(timeout=4.0)

        self.shutdown_ev.set()
        self._pump_thread.join(timeout=2.0)
        self._verify_thread.join(timeout=2.0)
        self._supervise_thread.join(timeout=2.0)
        if self._late_thread.is_alive():
            self._late_thread.join(timeout=2.0)
        self._ram_workers.shutdown(wait=True)
        self._resume_writer.shutdown(wait=True)
        self._join_bg_threads()
        for mt in items:
            with mt.cond:
                if mt.guard_timer:
                    mt.guard_timer.cancel()
                    mt.guard_timer = None
                for target in mt.targets.values():
                    target.clear_cache()
        while True:
            try:
                self.verify_q.get_nowait()
            except queue.Empty:
                break

        sess = self.session
        if sess is not None:
            pending_saves = set()
            try:
                sess.pause()
            except Exception:
                pass
            for mt in items:
                if mt.removed or mt.handle is None or mt.intent == 'prebuffer':
                    continue
                try:
                    mt.handle.save_resume_data(
                        lt.save_resume_flags_t.flush_disk_cache | lt.save_resume_flags_t.save_info_dict
                    )
                    pending_saves.add(mt.hash)
                except Exception:
                    pass
            deadline = time.monotonic() + min(8.0, self.stop_announce_timeout)
            while pending_saves and time.monotonic() < deadline:
                try:
                    alerts = sess.pop_alerts()
                except Exception:
                    break
                if not alerts:
                    time.sleep(0.02)
                    continue
                for a in alerts:
                    if isinstance(a, lt.save_resume_data_alert):
                        mt = self._find_by_alert(a)
                        if mt:
                            try:
                                self.ledger.write_resume_atomic(mt.hash, self._resume_bytes(mt, a.params))
                            except Exception:
                                pass
                            pending_saves.discard(mt.hash)
                    elif isinstance(a, lt.save_resume_data_failed_alert):
                        mt = self._find_by_alert(a)
                        if mt:
                            pending_saves.discard(mt.hash)
            if pending_saves:
                log.warning('Shutdown timed out waiting for %d fastresume saves', len(pending_saves))

        items.clear()
        del items
        with self.lock:
            for mt in self.torrents.values():
                mt.handle = None
            self.torrents.clear()
            self.handle_map.clear()
        self.session = None
        if sess is not None:
            del sess


__all__ = [
    'BACKGROUND_DL_LIMIT',
    'DEADLINE_STEP_MS',
    'DEADLINE_WINDOW',
    'DEFAULT_PORT',
    'FileTarget',
    'IDLE_SEED_RESUME_INTERVAL',
    'IDLE_UPLOAD_RATE_LIMIT',
    'LtEngine',
    'MAX_CONNS_BACKGROUND',
    'MAX_CONNS_DOWNLOAD',
    'MAX_CONNS_SEED',
    'MAX_CONNS_WIFI',
    'ManagedTorrent',
    'OPENING_WATCHDOG_SECONDS',
    'PLAY_BUFFER_DL_LIMIT',
    'PLAY_DL_LIMIT',
    'PLAY_UPLOAD_RATE_LIMIT',
    'PREBUFFER_STALE_SECONDS',
    'RESUME_SAVE_INTERVAL',
    'SHARED_CACHE_MAX',
    'STOP_ANNOUNCE_TIMEOUT',
    'TAIL_WARM_DEADLINE_MS',
    'VERIFY_RETRY_DELAYS',
    'build_settings',
    'compute_window_locked',
]
