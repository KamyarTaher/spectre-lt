#!/usr/bin/env python3
"""Seekable verified byte stream (LtPieceFile) and localhost HTTP Range bridge.

Requires only the Python standard library (zero libtorrent dependency).
"""
import argparse
import base64
from concurrent.futures import Future
import contextlib
import errno
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import secrets
import selectors
import signal
import socket
import sys
import threading
import time
from urllib.parse import unquote, urlsplit

from spectre_lt.config import Config, tail_start
from spectre_lt.ledger import RpcClient

log = logging.getLogger('spectre_lt.stream')

ENGINE_PATIENCE = 20.0
VERIFIED_ONLY_SECONDS = 600.0
_verified_only = {}
_verified_lock = threading.Lock()

_RANGE_RE = re.compile(r'^bytes=(\d*)-(\d*)$')
_STREAM_PATH_RE = re.compile(r'^/stream/([a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?)(?:/(\d+))?$')
_LOOPBACK_HOSTS = frozenset({'127.0.0.1', 'localhost', '::1'})
_DEFAULT_HTTP_TIMEOUT = 30.0
_HEAD_PATIENCE = 0.1  # a request that starts in what is already there and waits longer than that is no header read
_DEFAULT_MAX_CONCURRENT = 32
_OVERLOAD_BODY = b'{"ok":false,"error":"server_busy"}'
_OVERLOAD_RESPONSE = (
    b'HTTP/1.1 503 Service Unavailable\r\n'
    b'Content-Type: application/json\r\n'
    b'X-Content-Type-Options: nosniff\r\n'
    b"Content-Security-Policy: default-src 'none'; sandbox\r\n"
    + f'Content-Length: {len(_OVERLOAD_BODY)}\r\n'.encode('ascii')
    + b'Connection: close\r\n\r\n'
    + _OVERLOAD_BODY
)


def _normalize_host(value):
    h = str(value or '').strip().lower()
    if h.startswith('[') and h.endswith(']'):
        h = h[1:-1]
    return h


def _is_loopback_host(host):
    h = _normalize_host(host)
    if h in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _parse_allowed_hosts(raw):
    if raw is None:
        return set()
    items = raw.split(',') if isinstance(raw, str) else raw
    out = set()
    for item in items:
        h = _normalize_host(item)
        if h:
            out.add(h)
    return out


def _extract_host_header(raw_host):
    """Extract normalized hostname (without port) from an HTTP Host header, or None if invalid."""
    if not isinstance(raw_host, str):
        return None
    h = raw_host.strip()
    if not h or any(c in h for c in (' ', '\t', '\r', '\n', '/', '\\', '@')):
        return None
    if h.startswith('['):
        end = h.find(']')
        if end <= 1:
            return None
        host_part = h[1:end]
        rest = h[end + 1:]
        if rest:
            if not rest.startswith(':') or not rest[1:].isdigit():
                return None
        return host_part.lower()
    if h.count(':') > 1:
        return None
    if ':' in h:
        host_part, port_part = h.split(':', 1)
        if not port_part.isdigit():
            return None
        h = host_part
    return h.lower() or None


_SAFE_MEDIA_MIME = {
    '.mkv': 'video/x-matroska',
    '.mp4': 'video/mp4',
    '.m4v': 'video/mp4',
    '.webm': 'video/webm',
    '.mov': 'video/quicktime',
    '.avi': 'video/x-msvideo',
    '.ts': 'video/mp2t',
    '.m2ts': 'video/mp2t',
    '.mp3': 'audio/mpeg',
    '.aac': 'audio/aac',
    '.m4a': 'audio/mp4',
    '.flac': 'audio/flac',
    '.ogg': 'audio/ogg',
    '.opus': 'audio/opus',
    '.wav': 'audio/wav',
}


def _safe_stream_content_type(filename):
    """Allow only video/* or audio/* MIME types on /stream responses; fall back to octet-stream."""
    ext = Path(filename or '').suffix.lower()
    if ext in _SAFE_MEDIA_MIME:
        return _SAFE_MEDIA_MIME[ext]
    ctype, _ = mimetypes.guess_type(filename or '')
    if ctype:
        low = ctype.lower()
        if (low.startswith('video/') or low.startswith('audio/')) and 'xml' not in low and 'html' not in low:
            return ctype
    return 'application/octet-stream'


def parse_byte_range(header, total_size):
    """Parse a single RFC 9110 HTTP byte Range header into inclusive (start, end).

    Returns None if no Range header was provided. Raises ValueError for malformed
    or unsatisfiable ranges (HTTP 416).
    """
    if not header:
        return None
    if total_size <= 0:
        raise ValueError('Empty resource cannot satisfy byte range')
    spec = header.strip()
    if ',' in spec:
        raise ValueError('Multi-range requests are not supported')
    m = _RANGE_RE.match(spec)
    if not m:
        raise ValueError(f'Invalid Range header: {header!r}')
    raw_start, raw_end = m.groups()
    if not raw_start and not raw_end:
        raise ValueError('Empty byte range')
    if not raw_start:
        suffix = int(raw_end)
        if suffix <= 0:
            raise ValueError('Suffix length must be positive')
        start = max(0, total_size - suffix)
        end = total_size - 1
    else:
        start = int(raw_start)
        end = total_size - 1 if not raw_end else min(int(raw_end), total_size - 1)
        if start >= total_size or start > end:
            raise ValueError('Range start out of bounds')
    return start, end


class LtPieceFile:
    """Seekable verified byte reader backed by a running spectre-lt daemon over Unix-socket RPC.

    Exposes only SHA-1-verified piece bytes, prioritizes random seeks via seek_hint +
    cursor epochs, hydrates shared multi-file boundary slices from daemon memory, and
    evicts read pages 32 MiB behind the cursor via POSIX_FADV_DONTNEED on Linux.

    verified=False trades that guarantee for shorter waits. chunks() and read() then also return blocks
    that are written but whose piece is not complete, hence not hashed: a peer can feed them wrong
    bytes. The engine downloads a piece that fails again and serves it verified from then on, but what
    was already returned is not called back. read_verified() keeps its guarantee.
    """

    random_seek = True

    def __init__(
        self,
        infohash,
        *,
        file_index=None,
        meta=None,
        reader_id=None,
        sock_path=None,
        rpc_client=None,
        verified=True,
        first_cuts_seconds=1,
    ):
        self.h = str(infohash or '').lower()
        self.verified = bool(verified)
        self.first_cuts_seconds = first_cuts_seconds
        self.reader_id = reader_id or secrets.token_hex(8)
        self.rpc_client = rpc_client if rpc_client is not None else RpcClient(sock_path=sock_path)
        init_meta = dict(meta or {})
        number = init_meta.get('file_index', file_index)
        self.file_index = None if number is None else int(number)  # None: the one that was claimed.
        self.file_name = str(init_meta.get('file_name') or '')
        self.file_path = Path(init_meta['file_path']) if init_meta.get('file_path') else Path()
        self.save_path = Path(init_meta['save_path']) if init_meta.get('save_path') else None
        self.size = int(init_meta.get('file_size') or 0)
        self.offset = int(init_meta.get('file_offset') or 0)
        self.width = int(init_meta.get('piece_length') or 0)
        self.first = int(init_meta.get('first_piece') or 0)
        self.last = int(init_meta.get('last_piece') or 0)
        self.shared = set(init_meta.get('shared_pieces') or ())
        self.fd = None
        self.ready = set(init_meta.get('verified') or ())
        self.disk_verified = set()
        self._combined_wait = 'disk_ranges' in init_meta
        self.cues_offset = init_meta.get('cues_offset')
        self.cues_end = init_meta.get('cues_end')
        self.changed = threading.Condition()
        self.done = threading.Event()
        self.error = str(init_meta.get('error') or '')
        self.complete = bool(init_meta.get('complete'))
        self.dl = dict(
            init_meta.get('dl')
            or {'speed': 0, 'seeders': 0, 'progress': 0.0, 'state': 'downloading', 'eta': 0}
        )
        self.prefix = 0
        self.created = self.advanced = time.monotonic()
        self.observed_rate = float(init_meta.get('observed_rate') or 0.0)
        self.last_read_byte = 0
        self._last_hint_piece = -1
        self._last_hint = None
        self._early = -1, 0  # piece last served before its hash, and the end of what was served of it
        self._head = 0  # end of what was served without a gap from the first byte on, hashed or not
        self.early = False
        self.handed = (0, 0)
        self._cursor_epoch = 0
        self._resume_after_tail = False
        self._evict_cursor = 0
        self.tail_waiting = False
        self._urgent_tail_waiting = False
        self.playing = threading.Event()
        self.thread = None
        self._attached = False
        self._lost = False
        self._attach_lock = threading.Lock()
        with self.changed:
            self._apply_meta_locked(init_meta)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def _rpc(self, cmd, **kwargs):
        """A restarted daemon has no readers. Register once even if status and playback both retry.

        While the daemon is away, verified pieces are still read from the open file. What may be read is
        replaced when it answers again.
        """
        if self._lost:
            with self._attach_lock:
                if self._lost and not self.done.is_set():
                    res = self._attach(timeout=2.0)
                    if not res.get('ok'):
                        with self.changed:
                            self.disk_verified.clear()
                            if self.fd is not None:
                                os.close(self.fd)
                                self.fd = None
                        raise OSError('cannot reattach reader')
                    with self.changed:
                        if not self.done.is_set():
                            self.disk_verified.clear()
                            if self.fd is not None:
                                os.close(self.fd)
                                self.fd = None
                            self._apply_meta_locked(res)
                            self._attached = True
                            self._lost = False
                    if self.done.is_set():
                        self.rpc_client.call('detach', timeout=2.0, hash=self.h, reader_id=self.reader_id)
                        raise InterruptedError()
        if self.done.is_set():
            raise InterruptedError()
        try:
            return self.rpc_client.call(cmd, hash=self.h, file_index=self.file_index, **kwargs)
        except Exception:
            self._lost = True
            raise

    def _failed_lately(self):
        with _verified_lock:
            return _verified_only.get((self.h, self.file_index), 0) > time.monotonic()

    def blocks_allowed(self):
        """Whether a player can opt into early blocks for this file. Plain reads stay verified."""
        return not self._failed_lately()

    def distrust(self):
        """After a failed early read, require verified bytes for this file for ten minutes."""
        with self.changed, _verified_lock:
            if not self.early:
                return False
            key = self.h, self.file_index
            _verified_only.pop(key, None)
            _verified_only[key] = time.monotonic() + VERIFIED_ONLY_SECONDS
            if len(_verified_only) > 64:
                del _verified_only[next(iter(_verified_only))]
            self.early = False
            return True

    def piece(self, byte):
        clamped = max(0, min(self.size - 1, int(byte)))
        return (self.offset + clamped) // self.width

    def span(self, i):
        return max(0, i * self.width - self.offset), min(self.size, (i + 1) * self.width - self.offset)

    def _apply_meta_locked(self, data):
        if self.file_index is None and data.get('file_index') is not None:
            self.file_index = int(data['file_index'])
        if data.get('file_name'):
            self.file_name = str(data['file_name'])
        if data.get('file_path'):
            self.file_path = Path(data['file_path'])
        if data.get('save_path'):
            self.save_path = Path(data['save_path'])
        if data.get('file_size'):
            self.size = int(data['file_size'])
        if 'file_offset' in data and data['file_offset'] is not None:
            self.offset = int(data['file_offset'])
        if data.get('piece_length'):
            self.width = int(data['piece_length'])
        if 'first_piece' in data and data['first_piece'] is not None:
            self.first = int(data['first_piece'])
        if 'last_piece' in data and data['last_piece'] is not None:
            self.last = int(data['last_piece'])
        if data.get('shared_pieces') is not None:
            self.shared = set(data['shared_pieces'])
        if 'disk_ranges' in data:
            self._combined_wait = True
            for lo, hi in data['disk_ranges']:
                self.disk_verified.update(range(max(self.first, lo), min(self.last, hi) + 1))
        if data.get('cues_offset') is not None:
            self.cues_offset = int(data['cues_offset'])
            self.cues_end = data.get('cues_end')
        if data.get('verified_ranges') is not None:
            old_len = len(self.ready)
            for rng in data['verified_ranges']:
                if isinstance(rng, (list, tuple)) and len(rng) == 2:
                    self.ready.update(range(int(rng[0]), int(rng[1]) + 1))
            if len(self.ready) > old_len:
                self.advanced = time.monotonic()
        elif data.get('verified') is not None:
            old_len = len(self.ready)
            self.ready.update(data['verified'])
            if len(self.ready) > old_len:
                self.advanced = time.monotonic()
        if data.get('prefix') is not None:
            new_prefix = int(data['prefix'])
            if new_prefix > self.prefix:
                self.advanced = time.monotonic()
            if self.width and new_prefix > 0:
                first = self.piece(self.prefix) if self.prefix else self.first
                self.ready.update(range(first, self.piece(new_prefix - 1) + 1))
            self.prefix = max(self.prefix, new_prefix)
        if data.get('complete'):
            self.complete = True
            self.prefix = self.size
        if isinstance(data.get('dl'), dict):
            self.dl = dict(data['dl'])
        if data.get('observed_rate') is not None:
            self.observed_rate = float(data['observed_rate'])
        if data.get('error'):
            self.error = str(data['error'])
        self.changed.notify_all()

    def _ensure_fd_locked(self):
        if self.fd is not None or not str(self.file_path):
            return
        if not self.file_path.exists() and not self.file_path.is_symlink():
            return
        if self.file_path.is_symlink():
            raise OSError(errno.ELOOP, 'Refusing to open symlinked media file', str(self.file_path))
        target = self.file_path
        if self.save_path is not None and str(self.save_path):
            resolved_save = self.save_path.resolve(strict=True)
            resolved_file = self.file_path.resolve(strict=True)
            if resolved_save not in resolved_file.parents:
                raise OSError(errno.EACCES, 'Media file escapes save_path', str(self.file_path))
            target = resolved_file
        if target.is_file():
            self.fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)

    def _attach(self, timeout):
        options = {} if self.first_cuts_seconds == 1 else {'first_cuts_seconds': self.first_cuts_seconds}
        return self.rpc_client.call('attach', timeout=timeout, hash=self.h, reader_id=self.reader_id,
                                    file_index=self.file_index, **options)

    def start(self):
        """Attach to the spectre-lt daemon and start background status polling."""
        try:
            res = self._attach(timeout=5.0)
        except Exception as exc:
            with self.changed:
                self.error = f'spectre-lt unavailable: {exc}'
                self.changed.notify_all()
            log.warning('spectre-lt attach unavailable for %s: %s', self.h[:8], type(exc).__name__)
            return False
        if not res.get('ok'):
            with self.changed:
                self.error = str(res.get('error') or 'download unavailable')
                self.changed.notify_all()
            return False
        open_err = None
        with self.changed:
            self._attached = True
            # Discard any disk permissions from pre-attach metadata. The
            # daemon may have restarted or moved storage in the meantime.
            self.disk_verified.clear()
            self._apply_meta_locked(res)
            try:
                self._ensure_fd_locked()
            except OSError as exc:
                open_err = exc
                self._attached = False
                self.error = f'cannot open media file: {exc}'
                self.changed.notify_all()
        if open_err is not None:
            try:
                self.rpc_client.call('detach', timeout=2.0, hash=self.h, reader_id=self.reader_id)
            except Exception:
                pass
            log.warning('Failed to open media file for %s: %s', self.h[:8], open_err)
            return False
        self.thread = threading.Thread(target=self.run, name=f'lt-reader-{self.h[:8]}', daemon=True)
        self.thread.start()
        return True

    def run(self):
        failures = 0
        while not self.done.is_set():
            try:
                res = self._rpc('status', timeout=2.0, compact=True)
                failures = 0
            except Exception:
                now = time.monotonic()
                if not failures:
                    lost_at = now
                failures += 1
                if now - lost_at >= ENGINE_PATIENCE:
                    with self.changed:
                        if not self.complete and not self.error:
                            self.error = 'download unavailable'
                        self.changed.notify_all()
                    return
                self.done.wait(min(0.5, 0.25 * failures))
                continue
            with self.changed:
                if self.done.is_set():
                    return
                if not res.get('ok'):
                    if not self.complete:
                        if not self.error:
                            self.error = str(res.get('error') or 'download unavailable')
                        self.changed.notify_all()
                    return
                self._apply_meta_locked(res)
                try:
                    self._ensure_fd_locked()
                except OSError as exc:
                    if not self.error:
                        self.error = f'cannot open media file: {exc}'
                    self.changed.notify_all()
                    return
                if self.error or self.complete:
                    return
            self.done.wait(0.5 if self.playing.is_set() else 0.15)

    def verified_lead_bytes(self, start_byte):
        """Return contiguous verified byte runway starting at start_byte."""
        with self.changed:
            if not self.size or not self.width:
                return 0
            if self.complete:
                return max(0, self.size - max(0, int(start_byte)))
            pos = max(0, int(start_byte))
            if pos >= self.size:
                return 0
            p = self.piece(pos)
            if p not in self.ready:
                return 0
            end = self.span(p)[1]
            p += 1
            while p <= self.last and p in self.ready:
                end = self.span(p)[1]
                p += 1
            return max(0, end - pos)

    def jumps(self):
        """A new value invalidates work started beside an earlier playback position."""
        return self._cursor_epoch

    def handed_bytes(self, start_byte):
        """Contiguous bytes already consumed by the picture reader, including early blocks."""
        with self.changed:
            a, b = self.handed
            return max(0, b - int(start_byte)) if a <= start_byte else 0

    def begin_selection(self):
        """Advance the cursor epoch so in-flight waits from an older seek terminate immediately."""
        with self.changed:
            self._cursor_epoch += 1
            self._last_hint = None
            self._last_hint_piece = -1
            self._early = -1, 0
            self.early, self.handed = False, (0, 0)
            self.last_read_byte = 0
            self.changed.notify_all()

    def set_playback_hints(self, *, duration=None, playback_bps=None, seek_cues=None):
        """Send the selected file's verified duration, byte rate or index without moving the cursor."""
        if self.done.is_set() or self.complete:
            return False
        try:
            res = self._rpc('set_playback_hints', timeout=2.0, duration=duration,
                            playback_bps=playback_bps, seek_cues=seek_cues)
            return bool(res.get('ok'))
        except OSError:
            return False

    def seek_hint(self, byte_offset, *, expected_epoch=None, playback_bps=None, seek_cues=None):
        """Advise the daemon that the reader is jumping to byte_offset."""
        if self.done.is_set() or self.complete:
            return None
        off = max(0, int(byte_offset))
        with self.changed:
            if expected_epoch is not None and expected_epoch != self._cursor_epoch:
                raise InterruptedError()
            if self._last_hint == (self._cursor_epoch, off):
                return self._cursor_epoch
            self._cursor_epoch += 1
            epoch = self._cursor_epoch
            self._last_hint = (epoch, off)
            self._early = -1, 0
            self._resume_after_tail = False
            self._urgent_tail_waiting = False
            if self.size > 0 and self.width > 0:
                self._last_hint_piece = self.piece(off)
        kwargs = {
            'hash': self.h,
            'reader_id': self.reader_id,
            'file_index': self.file_index,
            'byte_offset': off,
            'cursor_epoch': epoch,
        }
        if playback_bps is not None:
            kwargs['playback_bps'] = playback_bps
        if seek_cues is not None:
            kwargs['seek_cues'] = seek_cues
        try:
            res = self.rpc_client.call('seek_hint', timeout=2.0, **kwargs)
        except Exception:
            res = None
        if not res or not res.get('ok') or res.get('stale'):
            with self.changed:
                if self._last_hint == (epoch, off):
                    self._last_hint = None
        return epoch

    def aim(self, byte_offset):
        """Fetch a position before the seek is decided, e.g. while a pointer rests on the timeline."""
        if self.done.is_set() or self.complete:
            return
        try:
            self.rpc_client.call('aim', timeout=1.0, hash=self.h, reader_id=self.reader_id,
                                 file_index=self.file_index, byte_offset=max(0, int(byte_offset)))
        except Exception:
            pass  # Only a head start.

    def need_tail(self, *, urgent=True, extra_pieces=None, request_id=None):
        """Prioritize EOF tail/metadata pieces (e.g. MKV Cues or MP4 moov)."""
        if self.done.is_set() or self.complete:
            return None
        self.tail_waiting = True
        epoch = None
        if urgent:
            with self.changed:
                self._cursor_epoch += 1
                epoch = self._cursor_epoch
                self._urgent_tail_waiting = True
        kwargs = {
            'hash': self.h,
            'reader_id': self.reader_id,
            'file_index': self.file_index,
            'urgent': bool(urgent),
            'request_id': request_id,
        }
        if epoch is not None:
            kwargs['cursor_epoch'] = epoch
        if extra_pieces:
            kwargs['extra_pieces'] = [int(p) for p in extra_pieces]
        try:
            self.rpc_client.call('need_tail', timeout=2.0, **kwargs)
        except Exception:
            pass
        return epoch

    def release_tail(self, request_id=None):
        """Clear tail urgency after EOF container metadata has been parsed."""
        with self.changed:
            self._resume_after_tail = True
            if request_id is None:
                self.tail_waiting = False
                self._urgent_tail_waiting = False
        if self.done.is_set():
            return
        try:
            self.rpc_client.call(
                'release_tail',
                request_id=request_id,
                timeout=2.0,
                hash=self.h,
                reader_id=self.reader_id,
                file_index=self.file_index,
            )
        except Exception:
            pass

    def _is_tail(self, pos):
        if pos >= tail_start(self.size, self.width):
            return True
        return (self.cues_offset is not None and self.cues_offset <= pos
                and pos < (self.cues_end or self.span(self.piece(self.cues_offset))[1]))

    def read_verified(self, a, n):
        """Read known verified slices only. A cached readiness hint never authorizes pread."""
        a, n = int(a), int(n)
        if a < 0 or n < 0 or a + n > self.size or (n and self.width <= 0):
            raise ValueError('unverified span')
        if not n:
            return b''
        with self.changed:
            if self.done.is_set() or any(i not in self.ready for i in range(self.piece(a), self.piece(a + n - 1) + 1)):
                raise ValueError('unverified span')
        result = bytearray()
        for idx in range(self.piece(a), self.piece(a + n - 1) + 1):
            pa, pb = self.span(idx)
            lo, hi = max(a, pa), min(a + n, pb)
            try:
                view = self._wait_piece(idx, lambda: False, lo, hi, track_cursor=False, probe=True)
                if view is not None:
                    result.extend(view)
                    continue
                with self.changed:
                    if self.done.is_set() or idx not in self.disk_verified or self.fd is None or idx in self.shared:
                        raise ValueError('unverified span')
                    fd = os.dup(self.fd)
                try:
                    chunk = os.pread(fd, hi - lo, lo)
                    if len(chunk) != hi - lo:
                        raise ValueError('short read')
                    result.extend(chunk)
                finally:
                    os.close(fd)
            except OSError as exc:
                raise ValueError('unverified span') from exc
        return bytes(result)

    def _wait_piece(self, idx, cancelled, start, stop, *, track_cursor=True, cursor_epoch=None,
                    request_id=None, seek_offset=None, probe=False, verified=None, once=False):
        """Return an owned verified slice, or None for an independently verified disk piece.

        An unverified reader may get a slice shorter than asked, holding the blocks written so far.
        With once=True the answer is False when nothing has come within _HEAD_PATIENCE.
        """
        rpc_failures = 0
        verified = probe or (self.verified if verified is None else verified)
        a, b = self.span(idx)
        while not self.done.is_set() and not cancelled():
            with self.changed:
                if cursor_epoch is not None and cursor_epoch != self._cursor_epoch:
                    raise InterruptedError()
                if self.error:
                    raise InterruptedError(self.error)
                # The first forward read after EOF cancels the engine's speculative
                # guard only when waiting on an unverified piece, never on already
                # verified header restores (e.g. FFmpeg restoring offset after Cues).
                resume = self._resume_after_tail and not probe and request_id is None and idx not in self.disk_verified
                if resume:
                    self._resume_after_tail = False
                if idx in self.disk_verified and idx not in self.shared and seek_offset is None and not resume:
                    try:
                        self._ensure_fd_locked()
                    except OSError as exc:
                        if not probe:
                            self.error = f'cannot open media file: {exc}'
                            raise InterruptedError(self.error) from exc
                        raise ValueError('unverified span') from exc
                    if self.fd is not None:
                        return None
            try:
                wait_kwargs = {
                    'reader_id': self.reader_id, 'piece_index': idx,
                    'wait_timeout': (0.35 if probe else _HEAD_PATIENCE if once
                                     else 0.08 if request_id is not None else 0.4),
                    'track_cursor': bool(track_cursor), 'cursor_epoch': cursor_epoch, 'request_id': request_id,
                    'seek_offset': seek_offset, 'read_offset': start, 'read_size': stop - start,
                    'accept_ram': True, 'probe': probe,
                }
                if getattr(self.rpc_client, 'supports_binary_ram', False):
                    wait_kwargs['binary_ram'] = True
                if not verified and self.blocks_allowed():
                    wait_kwargs['verified'] = False
                res = self._rpc('wait_piece', timeout=2.0, **wait_kwargs)
                seek_offset = None
                rpc_failures = 0
            except Exception as exc:
                if probe:
                    raise ValueError('unverified span') from exc
                now = time.monotonic()
                if not rpc_failures:
                    lost_at = now
                rpc_failures += 1
                if now - lost_at >= ENGINE_PATIENCE:
                    with self.changed:
                        self.error = 'download unavailable'
                        self.changed.notify_all()
                    raise InterruptedError(self.error) from exc
                self.done.wait(min(0.5, 0.15 * rpc_failures))
                continue
            with self.changed:
                if self.done.is_set() or cancelled() or res.get('stale') or (
                    cursor_epoch is not None and cursor_epoch != self._cursor_epoch
                ):
                    raise InterruptedError()
                if not res.get('ok') or res.get('error') or res.get('removed'):
                    if not probe:
                        self.error = str(res.get('error') or 'download unavailable')
                        self.changed.notify_all()
                    raise InterruptedError(self.error)
                self._apply_meta_locked(res)
                if not res.get('ready'):
                    if probe:
                        raise ValueError('unverified span')
                    if once:
                        return False
                    continue
                if res.get('piece', idx) != idx:
                    raise InterruptedError('wrong verified piece')
                early = bool(res.get('unverified'))
                if early and (wait_kwargs.get('verified', True) or not self.blocks_allowed() or idx in self.shared):
                    raise InterruptedError('unverified bytes')
                if not early:
                    self.ready.add(idx)
                    lead = min(self.size - a, max(0, int(res.get('verified_lead', 0))))
                    if lead:
                        self.ready.update(range(idx, self.piece(a + lead - 1) + 1))
                self.advanced = time.monotonic()
                raw_bin = res.get('ram_bytes')
                if raw_bin is None:
                    raw_bin = res.get('shared_bytes')
                raw_b64 = None if raw_bin is not None else (res.get('ram_b64') or res.get('shared_b64'))
                if raw_bin is None and raw_b64 is None:
                    if early or idx in self.shared or not res.get('disk_verified'):
                        raise InterruptedError('missing verified bytes')
                    self.disk_verified.add(idx)
                    try:
                        self._ensure_fd_locked()
                    except OSError as exc:
                        if not probe:
                            self.error = f'cannot open media file: {exc}'
                            raise InterruptedError(self.error) from exc
                        raise ValueError('unverified span') from exc
                    if self.fd is not None:
                        return None
                    raise InterruptedError('verified file unavailable')
            # Never put response bytes in a second, unaccounted client cache.
            if raw_bin is not None:
                if not isinstance(raw_bin, (bytes, bytearray, memoryview)):
                    raise InterruptedError('invalid verified bytes')
                buf = raw_bin
            else:
                try:
                    buf = base64.b64decode(raw_b64, validate=True)
                except ValueError as exc:
                    raise InterruptedError('invalid verified bytes') from exc
            if 'data_offset' in res:
                if res['data_offset'] != start or not (1 if early else stop - start) <= len(buf) <= stop - start:
                    raise InterruptedError('invalid verified slice')
                if early:
                    with self.changed:
                        if cursor_epoch is None or cursor_epoch == self._cursor_epoch:
                            self.early = True
                            if track_cursor:
                                self._early = idx, max(start + len(buf), self._early[1] if self._early[0] == idx else 0)
                return memoryview(buf)
            if early or len(buf) != b - a:
                raise InterruptedError('short verified piece')
            return memoryview(buf)[start - a:stop - a]
        raise InterruptedError(self.error)

    def _jump_locked(self, start, epoch):
        """The epoch to read under after a jump to start, and the offset to announce with the first wait."""
        if self._combined_wait:
            self._cursor_epoch += 1
            epoch = self._cursor_epoch
            self._last_hint = epoch, start
            self._early = -1, 0
            self._last_hint_piece = self.piece(start)
            self._urgent_tail_waiting = False
        return epoch, start

    def chunks(self, start, end, cancelled=lambda: False, *, track_cursor=True, verified=None):
        """Yield verified (memoryview_or_fd, a, b) chunks covering [start, end), unless verified=False."""
        if not 0 <= start <= end <= self.size or not self.width:
            raise ValueError('invalid span')
        verified = self.verified if verified is None else verified
        head_only = False
        seek_offset = None
        request_id = None
        with self.changed:
            epoch = self._cursor_epoch
            if track_cursor and start < end and not self.complete and not self._is_tail(start):
                first_i = self.piece(start)
                # Players read the header again at every jump. That must not move the window.
                head_only = ((start < self.prefix and first_i in self.ready or start < self._head)
                             and (self._last_hint_piece > first_i + 1 or self._urgent_tail_waiting))
                if not head_only:
                    self.last_read_byte = start
                    # Reading on in a piece served before its hash is no jump either.
                    known = first_i in self.ready or (first_i == self._early[0] and start <= self._early[1])
                    if not known and self._last_hint != (epoch, start):
                        if cancelled():
                            raise InterruptedError()
                        epoch, seek_offset = self._jump_locked(start, epoch)
        if seek_offset is not None and not self._combined_wait:
            epoch = self.seek_hint(start, expected_epoch=epoch)
            seek_offset = None

        try:
            while start < end:
                if self.done.is_set() or self.error or cancelled():
                    raise InterruptedError(self.error)
                i = self.piece(start)
                with self.changed:
                    tail = self._is_tail(start)
                    if not tail and epoch != self._cursor_epoch:
                        raise InterruptedError()
                    current = track_cursor and not head_only and not tail
                    if current:
                        self.last_read_byte = start
                    if tail and request_id is None and (i in self.shared or i not in self.disk_verified):
                        request_id = secrets.token_hex(8)
                    stop = min(start + 1024**2, end, self.span(i)[1])
                # EOF probes belong to their own request. They never advance
                # or inherit the pooled playback reader's seek epoch.
                view = self._wait_piece(
                    i, cancelled, start, stop, track_cursor=current, cursor_epoch=None if tail else epoch,
                    request_id=request_id if tail else None, seek_offset=seek_offset, verified=verified,
                    once=head_only and not tail,
                )
                seek_offset = None
                retry_disk = False
                with self.changed:
                    if self.done.is_set() or self.error or cancelled() or (not tail and epoch != self._cursor_epoch):
                        raise InterruptedError(self.error)
                    if view is False:
                        # The connection is still there and wants more: the viewer went back.
                        head_only = False
                        epoch, seek_offset = self._jump_locked(start, epoch)
                    elif view is None:
                        if self.fd is None or i in self.shared or i not in self.disk_verified:
                            retry_disk = True
                        else:
                            limit = min(start + (256 * 1024 if head_only else 4 * 1024**2), end)
                            stop = min(limit, self.span(i)[1])
                            while stop < limit:
                                nxt = self.piece(stop)
                                if nxt not in self.disk_verified or nxt in self.shared:
                                    break
                                stop = min(limit, self.span(nxt)[1])
                            fd = os.dup(self.fd)
                if retry_disk:
                    continue
                if view is False:
                    if not self._combined_wait:
                        epoch = self.seek_hint(start, expected_epoch=epoch)
                        seek_offset = None
                    continue
                with self.changed:
                    if start <= self._head:
                        self._head = max(self._head, stop if view is None else start + len(view))
                if view is not None:
                    stop = start + len(view)
                    yield view, start, stop
                else:
                    try:
                        yield fd, start, stop
                        if (current and stop < tail_start(self.size, self.width)
                                and hasattr(os, 'posix_fadvise') and hasattr(os, 'POSIX_FADV_DONTNEED')):
                            if stop < self._evict_cursor:
                                self._evict_cursor = max(0, stop - 32 * 1024**2)
                            evict_end = stop - 32 * 1024**2
                            evict_start = max(1024**2, self._evict_cursor)
                            if evict_end - evict_start >= 32 * 1024**2:
                                try:
                                    os.posix_fadvise(fd, evict_start, evict_end - evict_start, os.POSIX_FADV_DONTNEED)
                                except OSError:
                                    pass
                                self._evict_cursor = evict_end
                    finally:
                        os.close(fd)
                if current and not verified:
                    # Reaching here means the consumer asked for more and has accepted the last slice.
                    with self.changed:
                        if epoch == self._cursor_epoch:
                            a, b = self.handed
                            self.handed = (a, max(b, stop)) if a <= start <= b else (start, stop)
                start = stop
        finally:
            if request_id is not None:
                self.release_tail(request_id)

    def read(self, start, size, *, cancelled=lambda: False, track_cursor=True, verified=None):
        """Read up to size bytes from byte offset start, all of them verified unless verified=False."""
        result = bytearray()
        end = min(self.size, int(start) + max(0, int(size)))
        with contextlib.closing(
            self.chunks(int(start), end, cancelled=cancelled, track_cursor=track_cursor, verified=verified)
        ) as stream:
            for src, a, b in stream:
                if isinstance(src, (bytes, bytearray, memoryview)):
                    result.extend(src)
                    continue
                data = os.pread(src, b - a, a)
                if len(data) != b - a:
                    raise OSError('Short read from verified piece file')
                result.extend(data)
        return bytes(result)

    def close(self):
        """Detach from the daemon and close the underlying file descriptor."""
        with self.changed:
            self.done.set()
            attached = self._attached
            self._attached = False
            self.disk_verified.clear()
            self.ready.clear()
            self.changed.notify_all()
            if self.fd is not None:
                os.close(self.fd)
                self.fd = None
        if attached:
            try:
                self.rpc_client.call('detach', timeout=2.0, hash=self.h, reader_id=self.reader_id)
            except Exception:
                pass
        t = self.thread
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)


class _ReaderPool:
    """Pools active LtPieceFile instances per (infohash, file_index) for HTTP Range players."""

    def __init__(self, rpc_client, *, idle_ttl=60.0, piece_file_factory=None, verified=True):
        self.rpc_client = rpc_client
        self.idle_ttl = float(idle_ttl)
        self.piece_file_factory = piece_file_factory or (
            lambda h, fidx: LtPieceFile(h, file_index=fidx, rpc_client=self.rpc_client, verified=verified)
        )
        self._lock = threading.Lock()
        self._creating = {}
        self._closed = False
        self._entries = {}  # (hash, file_index) -> {'pf': LtPieceFile, 'refs': int, 'last_used': float}

    def acquire(self, infohash, file_index):
        key = (infohash.lower(), None if file_index is None else int(file_index))
        with self._lock:
            if self._closed:
                raise FileNotFoundError('reader pool closed')
            entry = self._entries.get(key)
            if entry is not None and not entry['pf'].done.is_set() and not entry['pf'].error:
                entry['refs'] += 1
                entry['last_used'] = time.monotonic()
                return entry['pf']
            flight = self._creating.get(key)
            if flight is None:
                flight = self._creating[key] = {'future': Future(), 'refs': 1}
                old = self._entries.pop(key, None)
                creator = True
            else:
                flight['refs'] += 1
                creator = False
        if not creator:
            return flight['future'].result()

        pf = None
        try:
            if old is not None:
                old['pf'].close()
            pf = self.piece_file_factory(*key)
            if not pf.start() or pf.size <= 0:
                raise FileNotFoundError(pf.error or 'absent')
            with self._lock:
                if self._closed:
                    raise FileNotFoundError('reader pool closed')
                self._entries[key] = {'pf': pf, 'refs': flight['refs'], 'last_used': time.monotonic()}
                del self._creating[key]
            flight['future'].set_result(pf)
            return pf
        except BaseException as exc:
            with self._lock:
                self._creating.pop(key, None)
            flight['future'].set_exception(exc)
            if pf is not None:
                pf.close()
            raise

    def release(self, infohash, file_index, pf=None):
        key = (infohash.lower(), None if file_index is None else int(file_index))
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and (pf is None or entry['pf'] is pf):
                entry['refs'] = max(0, entry['refs'] - 1)
                entry['last_used'] = time.monotonic()

    def reap_idle(self):
        now = time.monotonic()
        stale = []
        with self._lock:
            for key, entry in list(self._entries.items()):
                if entry['refs'] == 0 and (now - entry['last_used']) >= self.idle_ttl:
                    stale.append(entry['pf'])
                    del self._entries[key]
        for pf in stale:
            pf.close()

    def close_all(self):
        with self._lock:
            self._closed = True
            pfs = [entry['pf'] for entry in self._entries.values()]
            self._entries.clear()
        for pf in pfs:
            pf.close()


class HttpRangeBridge:
    """Lightweight localhost-only HTTP Range bridge for streaming into mpv, VLC, or ffmpeg."""

    def __init__(
        self,
        *,
        host='127.0.0.1',
        port=8765,
        sock_path=None,
        rpc_client=None,
        idle_ttl=60.0,
        piece_file_factory=None,
        request_timeout=_DEFAULT_HTTP_TIMEOUT,
        max_concurrent=_DEFAULT_MAX_CONCURRENT,
        allowed_hosts=None,
        verified=True,
    ):
        self.host = str(host)
        self.port = int(port)
        self.request_timeout = float(request_timeout)
        self._conn_sem = threading.BoundedSemaphore(max(1, int(max_concurrent)))
        self._loopback_bind = _is_loopback_host(self.host)
        extra_allowed = _parse_allowed_hosts(
            os.environ.get('SPECTRE_LT_ALLOWED_HOSTS', '') if allowed_hosts is None else allowed_hosts
        )
        self._allowed_hosts = (_LOOPBACK_HOSTS | extra_allowed) if self._loopback_bind else None
        self.rpc_client = rpc_client if rpc_client is not None else RpcClient(sock_path=sock_path)
        self.pool = _ReaderPool(
            self.rpc_client,
            idle_ttl=idle_ttl,
            piece_file_factory=piece_file_factory,
            verified=verified,
        )
        self._stop_ev = threading.Event()
        self._server = self._build_server()
        self._reaper = threading.Thread(target=self._reap_loop, name='lt-http-reaper', daemon=True)

    @property
    def server_address(self):
        return self._server.server_address

    def _build_server(self):
        bridge = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            disable_nagle_algorithm = True
            timeout = bridge.request_timeout

            def log_message(self, fmt, *args):
                log.info('%s - %s', self.address_string(), fmt % args)

            def _send_security_headers(self):
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('Content-Security-Policy', "default-src 'none'; sandbox")

            def _send_json(self, status, obj):
                body = json.dumps(obj, separators=(',', ':')).encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self._send_security_headers()
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Connection', 'close')
                self.end_headers()
                if self.command != 'HEAD':
                    self.wfile.write(body)

            def do_HEAD(self):
                self._dispatch(head_only=True)

            def do_GET(self):
                self._dispatch(head_only=False)

            def _dispatch(self, *, head_only):
                if bridge._allowed_hosts is not None:
                    host_headers = self.headers.get_all('Host') or []
                    host_name = _extract_host_header(host_headers[0]) if len(host_headers) == 1 else None
                    if host_name not in bridge._allowed_hosts:
                        self._send_json(HTTPStatus.FORBIDDEN, {'ok': False, 'error': 'forbidden_host'})
                        return

                path = unquote(urlsplit(self.path).path)
                if path == '/health':
                    try:
                        h = bridge.rpc_client.call('health', timeout=2.0)
                    except Exception as exc:
                        self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {'ok': False, 'error': str(exc)})
                        return
                    self._send_json(HTTPStatus.OK, {'ok': True, 'daemon': h})
                    return
                if path == '/torrents':
                    try:
                        res = bridge.rpc_client.call('list_torrents', timeout=5.0)
                    except Exception as exc:
                        self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {'ok': False, 'error': str(exc)})
                        return
                    self._send_json(HTTPStatus.OK, res)
                    return

                m = _STREAM_PATH_RE.match(path)
                if not m:
                    self._send_json(HTTPStatus.NOT_FOUND, {'ok': False, 'error': 'not_found'})
                    return
                infohash = m.group(1).lower()
                file_index = m.group(2) and int(m.group(2))
                self._serve_stream(infohash, file_index, head_only=head_only)

            def _serve_stream(self, infohash, file_index, *, head_only):
                try:
                    pf = bridge.pool.acquire(infohash, file_index)
                except FileNotFoundError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {'ok': False, 'error': str(exc)})
                    return
                try:
                    total = pf.size
                    range_hdr = self.headers.get('Range')
                    try:
                        parsed = parse_byte_range(range_hdr, total)
                    except ValueError as exc:
                        self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                        self._send_security_headers()
                        self.send_header('Content-Range', f'bytes */{total}')
                        self.send_header('Content-Length', '0')
                        self.send_header('Connection', 'close')
                        self.end_headers()
                        log.debug('416 Range error on %s: %s', infohash[:8], exc)
                        return

                    if parsed is None:
                        start, end = 0, total - 1
                        status = HTTPStatus.OK
                    else:
                        start, end = parsed
                        status = HTTPStatus.PARTIAL_CONTENT

                    content_len = end - start + 1
                    ctype = _safe_stream_content_type(pf.file_name or str(pf.file_path))

                    self.send_response(status)
                    self.send_header('Content-Type', ctype)
                    self._send_security_headers()
                    self.send_header('Accept-Ranges', 'bytes')
                    self.send_header('Content-Length', str(content_len))
                    if status == HTTPStatus.PARTIAL_CONTENT:
                        self.send_header('Content-Range', f'bytes {start}-{end}/{total}')
                    self.send_header('Cache-Control', 'no-store')
                    self.send_header('Connection', 'close')
                    self.end_headers()
                    if head_only:
                        return

                    with selectors.DefaultSelector() as sel:
                        sel.register(self.connection, selectors.EVENT_READ)

                        def is_cancelled():
                            if bridge._stop_ev.is_set():
                                return True
                            # A player may close before any bytes are writable.
                            try:
                                if sel.select(0):
                                    return not self.connection.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
                            except (BlockingIOError, TimeoutError):
                                return False
                            except OSError:
                                return True
                            return False

                        try:
                            with contextlib.closing(
                                pf.chunks(start, end + 1, cancelled=is_cancelled)
                            ) as stream:
                                for src, a, b in stream:
                                    if is_cancelled():
                                        break
                                    if isinstance(src, (bytes, bytearray, memoryview)):
                                        self.wfile.write(src)
                                    else:
                                        pos = a
                                        while pos < b:
                                            buf = os.pread(src, min(256 * 1024, b - pos), pos)
                                            if not buf:
                                                raise OSError('Short read on verified piece')
                                            self.wfile.write(buf)
                                            pos += len(buf)
                                self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError, InterruptedError, TimeoutError):
                            return
                finally:
                    bridge.pool.release(infohash, file_index, pf)

        bind_host = self.host.strip('[]')

        class _Server(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True
            address_family = socket.AF_INET6 if ':' in bind_host else socket.AF_INET

            def process_request(self, request, client_address):
                if not bridge._conn_sem.acquire(blocking=False):
                    try:
                        request.settimeout(1.0)
                        request.sendall(_OVERLOAD_RESPONSE)
                    except OSError:
                        pass
                    finally:
                        self.shutdown_request(request)
                    return
                try:
                    super().process_request(request, client_address)
                except BaseException:
                    bridge._conn_sem.release()
                    raise

            def process_request_thread(self, request, client_address):
                try:
                    super().process_request_thread(request, client_address)
                finally:
                    bridge._conn_sem.release()

        return _Server((bind_host, self.port), _Handler)

    def _reap_loop(self):
        while not self._stop_ev.wait(5.0):
            self.pool.reap_idle()

    def serve_forever(self):
        self._reaper.start()
        try:
            self._server.serve_forever(poll_interval=0.25)
        finally:
            self.close()

    def shutdown(self):
        self._stop_ev.set()
        self._server.shutdown()

    def close(self):
        self._stop_ev.set()
        self.pool.close_all()
        self._server.server_close()


def _build_parser():
    p = argparse.ArgumentParser(
        prog='spectre-lt-http',
        description='Localhost (127.0.0.1) HTTP Range streaming bridge for spectre-lt.',
    )
    p.add_argument('--host', default='127.0.0.1', help='Bind address (default: 127.0.0.1)')
    p.add_argument('--port', type=int, default=8765, help='HTTP listen port (default: 8765)')
    p.add_argument('--sock', type=Path, help='spectre-lt daemon Unix socket path')
    src = p.add_mutually_exclusive_group()
    src.add_argument('--torrent', type=Path, help='Optional .torrent file to claim immediately on startup')
    src.add_argument('--magnet', help='Optional magnet URI to claim immediately on startup')
    p.add_argument('--file-index', type=int, help='Target file index when claiming on startup')
    p.add_argument('--file-name', default='', help='Optional file name match when claiming on startup')
    p.add_argument('--unverified', action='store_true',
                   help='Serve blocks as soon as they are written, before the SHA-1 check of their piece: '
                        'shorter waits after a seek, but a peer can send wrong bytes that reach the player')
    p.add_argument('--log-level', default='INFO', choices=('DEBUG', 'INFO', 'WARNING', 'ERROR'))
    return p


def _format_url_host(host):
    h = str(host)
    if ':' in h and not h.startswith('['):
        return f'[{h}]'
    return h


def main(argv=None):
    args = _build_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format='%(asctime)s %(levelname)s %(name)s: %(message)s',
    )
    sock = args.sock or Config.from_env().sock_path
    client = RpcClient(sock_path=sock)

    claimed = None
    if args.torrent or args.magnet:
        claim_kwargs = {
            'file_index': args.file_index,
            'file_name': args.file_name,
            'intent': 'play',
        }
        if args.torrent:
            raw = args.torrent.read_bytes()
            claim_kwargs['torrent_b64'] = base64.b64encode(raw).decode('ascii')
        else:
            claim_kwargs['magnet'] = args.magnet
        res = client.call('claim', timeout=45.0, **claim_kwargs)
        if not res.get('ok'):
            raise SystemExit(f"Failed to claim torrent: {res.get('error')}")
        claimed = (res['hash'], int(res.get('file_index', args.file_index or 0)), res.get('file_name', ''))

    bridge = HttpRangeBridge(host=args.host, port=args.port, rpc_client=client, verified=not args.unverified)
    actual_host, actual_port = bridge.server_address[:2]
    url_host = _format_url_host(actual_host)
    if not _is_loopback_host(args.host):
        warn_msg = (
            f'WARNING: spectre-lt-http is bound to non-loopback address {actual_host}; '
            'HTTP streaming and control endpoints have no built-in authentication. '
            'Place behind an authenticated reverse proxy.'
        )
        log.warning('%s', warn_msg)
        if not log.isEnabledFor(logging.WARNING):
            print(warn_msg, file=sys.stderr)
    log.info('spectre-lt-http listening on http://%s:%d (socket=%s)', url_host, actual_port, sock)
    if claimed is not None:
        h, fidx, fname = claimed
        log.info('Stream ready: http://%s:%d/stream/%s/%d (%s)', url_host, actual_port, h, fidx, fname)

    def handle_signal(*_):
        threading.Thread(target=bridge.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    bridge.serve_forever()


if __name__ == '__main__':
    main()
