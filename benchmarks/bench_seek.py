#!/usr/bin/env python3
"""Reproducible P2P random-seek streaming benchmark on a controlled loopback swarm.

Compares BitTorrent streaming engines from 0.0% downloaded on the same media file
and the same local 127.0.0.1 swarm (fast seeder + optional slow straggler seeder):
  1. spectre-lt (piece deadlines, Matroska SeekHead/Cues auto-tail, landing window)
  2. Sequential download (libtorrent 2.0 sequential_download + first/last piece priority)
  3. Optional TorrServer (--torrserver-bin) for 3-way/4-way comparison

Supports either real FFmpeg video frame decoding (default, generating a synthetic
1080p MKV or using --media) or pure-Python HTTP Range probing against a deterministic
Matroska-framed synthetic blob with valid EBML SeekHead -> Cues (--no-ffmpeg).
"""
import argparse
import base64
from functools import partial
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

# Allow direct execution from a fresh git clone without editable install.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

try:
    import libtorrent as lt
except ImportError:
    lt = None

from spectre_lt import _matroska


def _ebml_vint_size(val: int, width: int) -> bytes:
    """Encode an unsigned integer as a fixed-width EBML VINT data size."""
    if width not in (1, 2, 4, 8):
        raise ValueError(f'Unsupported VINT width: {width}')
    max_val = (1 << (7 * width)) - 2
    if not (0 <= val <= max_val):
        raise ValueError(f'Value {val} out of range for {width}-byte VINT')
    marker = 1 << (7 * width)
    return (marker | val).to_bytes(width, 'big')


def _deterministic_block(block_index: int, size: int) -> bytes:
    """Generate a deterministic, incompressible byte block for synthetic Matroska fixtures."""
    out = bytearray()
    counter = 0
    while len(out) < size:
        seed = block_index.to_bytes(8, 'big') + counter.to_bytes(4, 'big')
        out.extend(hashlib.blake2b(seed, digest_size=64).digest())
        counter += 1
    return bytes(out[:size])


def build_synthetic_mkv(out_path: Path, size_bytes: int = 16 * 1024 * 1024, cues_bytes: int = 16 * 1024) -> dict:
    """Write a deterministic Matroska-framed blob with valid EBML SeekHead -> Cues at EOF.

    The resulting file is parsed cleanly by spectre_lt._matroska.cues_offset() and
    cues_size() without requiring FFmpeg.
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    size_bytes = int(size_bytes)
    cues_bytes = int(cues_bytes)
    if size_bytes < 128 * 1024:
        raise ValueError('size_bytes must be at least 128 KiB')
    cues_payload_len = max(64, min(cues_bytes, size_bytes // 8) - 8)
    cues_elem_len = 8 + cues_payload_len

    ebml_body = (
        b'\x42\x86\x81\x01'  # EBMLVersion = 1
        b'\x42\xf7\x81\x01'  # EBMLReadVersion = 1
        b'\x42\xf2\x81\x04'  # EBMLMaxIDLength = 4
        b'\x42\xf3\x81\x08'  # EBMLMaxSizeLength = 8
        b'\x42\x82\x88matroska'  # DocType = "matroska"
        b'\x42\x87\x81\x04'  # DocTypeVersion = 4
        b'\x42\x85\x81\x02'  # DocTypeReadVersion = 2
    )
    ebml_elem = b'\x1a\x45\xdf\xa3' + _ebml_vint_size(len(ebml_body), 1) + ebml_body

    seg_header_len = 4 + 8  # Segment ID (4B) + 8-byte VINT size
    seg_base = len(ebml_elem) + seg_header_len
    seg_payload_len = size_bytes - seg_base

    # Seek entry: SeekID (7B) + SeekPosition (11B) = 18B; Seek element = 21B; SeekHead = 26B.
    seek_head_len = 26
    void_elem_len = seg_payload_len - seek_head_len - cues_elem_len
    void_payload_len = void_elem_len - 9  # Void ID (1B) + 8-byte VINT size
    if void_payload_len <= 0:
        raise ValueError('size_bytes too small for Matroska header and Cues element')

    rel_cues_pos = seek_head_len + void_elem_len
    abs_cues_offset = seg_base + rel_cues_pos

    seek_body = (
        b'\x53\xab\x84\x1c\x53\xbb\x6b'  # SeekID = Cues (0x1C53BB6B)
        + b'\x53\xac\x88'
        + rel_cues_pos.to_bytes(8, 'big')  # SeekPosition (segment-relative)
    )
    seek_elem = b'\x4d\xbb' + _ebml_vint_size(len(seek_body), 1) + seek_body
    seek_head = b'\x11\x4d\x9b\x74' + _ebml_vint_size(len(seek_elem), 1) + seek_elem
    assert len(seek_head) == seek_head_len

    seg_header = b'\x18\x53\x80\x67' + _ebml_vint_size(seg_payload_len, 8)
    void_header = b'\xec' + _ebml_vint_size(void_payload_len, 8)
    cues_header = b'\x1c\x53\xbb\x6b' + _ebml_vint_size(cues_payload_len, 4)

    tmp = out_path.with_suffix(out_path.suffix + '.tmp')
    chunk_size = 64 * 1024
    block_idx = 0
    try:
        with open(tmp, 'wb') as f:
            f.write(ebml_elem)
            f.write(seg_header)
            f.write(seek_head)
            f.write(void_header)
            rem = void_payload_len
            while rem > 0:
                n = min(chunk_size, rem)
                f.write(_deterministic_block(block_idx, n))
                block_idx += 1
                rem -= n
            f.write(cues_header)
            rem = cues_payload_len
            while rem > 0:
                n = min(chunk_size, rem)
                f.write(_deterministic_block(10_000_000 + block_idx, n))
                block_idx += 1
                rem -= n
        tmp.replace(out_path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)

    return {
        'path': str(out_path),
        'size': size_bytes,
        'cues_offset': abs_cues_offset,
        'cues_size': cues_elem_len,
    }


def _pick_port(bind_ip: str = '127.0.0.1') -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((bind_ip, 0))
        return int(s.getsockname()[1])


def _find_ffmpeg() -> tuple[str | None, str | None]:
    return shutil.which('ffmpeg'), shutil.which('ffprobe')


def _probe_duration_s(media_path: Path, ffprobe_bin: str | None) -> float | None:
    if not ffprobe_bin:
        return None
    cmd = [
        ffprobe_bin, '-v', 'error',
        '-show_entries', 'format=duration',
        '-of', 'default=noprint_wrappers=1:nokey=1',
        str(media_path),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15.0, check=True)
        val = float(res.stdout.strip())
        return val if math.isfinite(val) and val > 0 else None
    except Exception:
        return None


def generate_ffmpeg_mkv(out_path: Path, duration_s: int, ffmpeg_bin: str, ffprobe_bin: str | None = None) -> tuple[Path, str]:
    """Generate a realistic 1080p synthetic MKV (~8 Mbps, 4s GOPs, real Cues) using FFmpeg.

    Reuses an existing file in --work-dir only when its probed duration matches duration_s.
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.exists() and out_path.stat().st_size > 10 * 1024 * 1024:
        existing_dur = _probe_duration_s(out_path, ffprobe_bin) if ffprobe_bin else None
        if existing_dur is not None and abs(existing_dur - float(duration_s)) <= 2.0:
            return out_path, 'cached'
        out_path.unlink(missing_ok=True)
    tmp = out_path.with_suffix('.tmp.mkv')
    if tmp.exists():
        tmp.unlink()
    use_vaapi = os.path.exists('/dev/dri/renderD128') and os.access('/dev/dri/renderD128', os.R_OK | os.W_OK)
    encoder = 'hevc_vaapi' if use_vaapi else 'libx264'
    if use_vaapi:
        cmd = [
            ffmpeg_bin, '-hide_banner', '-loglevel', 'error', '-y',
            '-vaapi_device', '/dev/dri/renderD128',
            '-f', 'lavfi', '-i', 'testsrc2=size=1920x1080:rate=24,noise=alls=6:allf=t+u:all_seed=42',
            '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000',
            '-t', str(duration_s),
            '-map', '0:v:0', '-map', '1:a:0',
            '-vf', 'format=nv12,hwupload',
            '-c:v', 'hevc_vaapi', '-b:v', '8000k', '-maxrate', '9500k', '-bufsize', '16000k',
            '-g', '96', '-keyint_min', '96',
            '-c:a', 'aac', '-b:a', '192k', '-ac', '2',
            '-f', 'matroska', str(tmp),
        ]
    else:
        cmd = [
            ffmpeg_bin, '-hide_banner', '-loglevel', 'error', '-y',
            '-f', 'lavfi', '-i', 'testsrc2=size=1920x1080:rate=24,noise=alls=6:allf=t+u:all_seed=42',
            '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000',
            '-t', str(duration_s),
            '-map', '0:v:0', '-map', '1:a:0',
            '-c:v', 'libx264', '-preset', 'ultrafast', '-b:v', '8000k', '-g', '96',
            '-c:a', 'aac', '-b:a', '192k', '-ac', '2',
            '-f', 'matroska', str(tmp),
        ]
    t0 = time.monotonic()
    subprocess.run(cmd, check=True)
    tmp.replace(out_path)
    dt = time.monotonic() - t0
    print(f'Generated {out_path.name} ({out_path.stat().st_size / 1024**2:.1f} MiB) in {dt:.1f}s (encoder={encoder})', flush=True)
    return out_path, encoder


def make_torrent(media_path: Path, tracker_url: str, piece_size: int) -> tuple[bytes, str]:
    fs = lt.file_storage()
    lt.add_files(fs, str(media_path))
    ct = lt.create_torrent(fs, piece_size=piece_size, flags=lt.create_torrent.v1_only)
    ct.add_tracker(tracker_url)
    # private=1: zero external DHT/PEX noise, strictly controlled loopback swarm. But some of the other programs take magnet links only,
    # and nobody gives metadata for a private torrent.
    ct.set_priv(not os.environ.get('OTHERS'))
    ct.set_creator('spectre-lt-benchmark')
    lt.set_piece_hashes(ct, str(media_path.parent))
    raw = bytes(lt.bencode(ct.generate()))
    ti = lt.torrent_info(raw)
    return raw, str(ti.info_hash()).lower()


class LocalTracker:
    """Serve a fixed peer list on loopback or inside an isolated network namespace."""

    def __init__(self, bind_ip: str, peers: list[tuple[str, int]], *, port: int = 0, partial=0):
        self.bind_ip = bind_ip
        self.port = port or _pick_port(bind_ip)
        self.peers = list(peers)
        self.partial = partial
        self.url = f'http://{bind_ip}:{self.port}/announce'
        self._srv = None
        self._thread = None

    def start(self):
        peers_ref, partial = self.peers, self.partial

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                compact = b''.join(
                    socket.inet_aton(ip) + int(port).to_bytes(2, 'big')
                    for ip, port in peers_ref
                )
                body = lt.bencode({
                    b'interval': 30,
                    b'min interval': 5,
                    b'complete': len(peers_ref) - partial,
                    b'incomplete': 1 + partial,
                    b'peers': compact,
                })
                self.send_response(200)
                self.send_header('Content-Type', 'text/plain')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._srv = ThreadingHTTPServer((self.bind_ip, self.port), Handler)
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    def stop(self):
        if self._srv:
            self._srv.shutdown()
            self._srv.server_close()


def _limit_loopback_too(session):
    """libtorrent by default does not limit peers of this machine."""
    everyone = lt.ip_filter()
    everyone.add_rule('0.0.0.0', '255.255.255.255', 1 << session.global_peer_class_id)
    session.set_peer_class_filter(everyone)


class LocalSeeder:
    """Real libtorrent 2.0 loopback seeder capped to an exact upload rate."""

    def __init__(self, bind_ip: str, raw_torrent: bytes, media_dir: Path, upload_bps: int, name: str):
        self.bind_ip = bind_ip
        self.port = _pick_port(bind_ip)
        self.upload_bps = int(upload_bps)
        self.name = name
        defaults = lt.default_settings()
        cfg = {
            'listen_interfaces': f'{bind_ip}:{self.port}',
            'enable_dht': False,
            'enable_lsd': False,
            'enable_upnp': False,
            'enable_natpmp': False,
            'allow_multiple_connections_per_ip': True,
            'ssrf_mitigation': False,
            'upload_rate_limit': self.upload_bps,
            # libtorrent hands out a limited rate twice a second. A seed that had sent nothing yet kept the first engine waiting that
            # long for each message, and the next engine then found some rate left over.
            'tick_interval': 10,
            'rate_limit_ip_overhead': False,
            'mixed_mode_algorithm': 0,
            'enable_incoming_utp': True,
            'enable_outgoing_utp': True,
            'enable_incoming_tcp': True,
            'enable_outgoing_tcp': True,
            'unchoke_slots_limit': 32,
            'send_buffer_watermark': 4 * 1024 * 1024,
            'send_buffer_low_watermark': 1 * 1024 * 1024,
            'send_buffer_watermark_factor': 150,
        }
        if 'rate_limit_utp' in defaults:
            cfg['rate_limit_utp'] = True
        if 'local_upload_rate_limit' in defaults:
            cfg['local_upload_rate_limit'] = self.upload_bps
        self.sess = lt.session(cfg)
        _limit_loopback_too(self.sess)
        ti = lt.torrent_info(raw_torrent)
        params = lt.add_torrent_params()
        params.ti = ti
        params.save_path = str(media_dir)
        params.flags = (params.flags | lt.torrent_flags.seed_mode) & ~(
            lt.torrent_flags.auto_managed | lt.torrent_flags.paused
        )
        self.handle = self.sess.add_torrent(params)
        self.handle.set_upload_limit(self.upload_bps)
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if self.handle.status().is_seeding:
                break
            time.sleep(0.05)
        if not self.handle.status().is_seeding:
            raise RuntimeError(f'Seeder {name} failed to enter seed_mode')

    def close(self):
        try:
            self.sess.pause()
        except Exception:
            pass


def _read_expected_slice(src_path: Path, start: int, length: int) -> bytes:
    with open(src_path, 'rb') as f:
        f.seek(start)
        data = f.read(length)
    if len(data) != length:
        raise OSError(f'Short reference read ({len(data)}/{length})')
    return data


def _http_range_fetch(url: str, start: int, end: int, timeout_s: float) -> bytes:
    req = urllib.request.Request(url, headers={'Range': f'bytes={start}-{end}'})
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        if resp.status not in (200, 206):
            raise OSError(f'Unexpected HTTP status {resp.status}')
        return resp.read()


def probe_synthetic_open(url: str, src_path: Path, file_size: int, timeout_s: float) -> tuple[float, bool, str]:
    """Simulate a Matroska player open: HEAD -> SeekHead (64 KiB) -> Cues at EOF -> opening window."""
    t0 = time.monotonic()
    try:
        head_req = urllib.request.Request(url, method='HEAD')
        with urllib.request.urlopen(head_req, timeout=timeout_s) as resp:
            cl = int(resp.headers.get('Content-Length') or 0)
            if cl != file_size:
                return time.monotonic() - t0, False, f'size mismatch {cl} != {file_size}'

        hdr_end = min(file_size - 1, _matroska.OPENING_LIMIT - 1)
        hdr = _http_range_fetch(url, 0, hdr_end, max(0.5, timeout_s - (time.monotonic() - t0)))
        if hdr != _read_expected_slice(src_path, 0, len(hdr)):
            return time.monotonic() - t0, False, 'header digest mismatch'

        cues_off = _matroska.cues_offset(hdr, file_size)
        if cues_off is not None:
            cues = _http_range_fetch(url, cues_off, file_size - 1, max(0.5, timeout_s - (time.monotonic() - t0)))
            if cues != _read_expected_slice(src_path, cues_off, len(cues)):
                return time.monotonic() - t0, False, 'cues digest mismatch'

        open_len = min(512 * 1024, file_size)
        if open_len > len(hdr):
            tail_open = _http_range_fetch(url, len(hdr), open_len - 1, max(0.5, timeout_s - (time.monotonic() - t0)))
            if tail_open != _read_expected_slice(src_path, len(hdr), len(tail_open)):
                return time.monotonic() - t0, False, 'opening digest mismatch'
        return time.monotonic() - t0, True, ''
    except Exception as exc:
        return time.monotonic() - t0, False, str(exc)[:200]


def probe_synthetic_range(
    url: str,
    src_path: Path,
    start: int,
    length: int,
    timeout_s: float,
) -> tuple[float, bool, str]:
    """Measure wall-clock seconds to fetch and verify a byte range over HTTP 206."""
    t0 = time.monotonic()
    try:
        data = _http_range_fetch(url, start, start + length - 1, timeout_s)
        expected = _read_expected_slice(src_path, start, length)
        if hashlib.sha256(data).digest() != hashlib.sha256(expected).digest():
            return time.monotonic() - t0, False, 'range digest mismatch'
        return time.monotonic() - t0, True, ''
    except Exception as exc:
        return time.monotonic() - t0, False, str(exc)[:200]


def ffmpeg_decode_frame(
    ffmpeg_bin: str,
    url: str,
    seek_s: float | None = None,
    timeout_s: float = 45.0,
    *,
    references=None,
    capture=None,
) -> tuple[float, bool, str]:
    """Measure exact wall-clock seconds to decode 1 real video frame from HTTP Range URL.

    Verifies non-empty raw frame output (256 bytes = 16x16 gray frame) so exit 0 with
    zero decoded frames never counts as success.
    """
    cmd = [ffmpeg_bin, '-hide_banner', '-loglevel', 'error', '-nostdin']
    if seek_s is not None:
        cmd += ['-ss', f'{seek_s:.3f}']
    if capture is None:
        cmd += ['-reconnect', '1', '-reconnect_streamed', '1']
    cmd += [
        '-i', url,
        '-map', '0:v:0', '-frames:v', '1',
        '-vf', 'scale=16:16,format=gray',
        '-f', 'rawvideo', '-pix_fmt', 'gray', 'pipe:1',
    ]
    t0 = time.monotonic()
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout_s)
        dt = time.monotonic() - t0
        if proc.returncode != 0:
            err = proc.stderr.decode('utf-8', 'replace').strip()[:200]
            return dt, False, err or f'exit={proc.returncode}'
        if len(proc.stdout) != 256:
            return dt, False, f'no_decoded_frame(bytes={len(proc.stdout)})'
        key = 'start' if seek_s is None else f'{seek_s:.3f}'
        digest = hashlib.sha256(proc.stdout).hexdigest()
        if capture is not None:
            capture[key] = digest
        if references is not None and references.get(key) != digest:
            return dt, False, f'wrong decoded frame at {key}'
        return dt, True, ''
    except subprocess.TimeoutExpired:
        return timeout_s, False, f'timeout>{timeout_s}s'


def reference_frames(ffmpeg_bin, path, targets):
    """Collect reference thumbnails once, before any engine or playback timer starts."""
    hashes = {}
    for seconds in [None, *targets]:
        _, ok, err = ffmpeg_decode_frame(ffmpeg_bin, str(path), seconds, capture=hashes)
        if not ok:
            raise RuntimeError(f'Cannot decode reference frame at {seconds}: {err}')
    return hashes


def _parse_ffmpeg_progress(text: str) -> tuple[int, float]:
    """Extract (frame_count, out_time_seconds) from FFmpeg -progress pipe:1 output."""
    frames = 0
    out_s = 0.0
    for line in text.splitlines():
        k, sep, v = line.partition('=')
        if not sep:
            continue
        k = k.strip()
        v = v.strip()
        if k == 'frame' and v.isdigit():
            frames = max(frames, int(v))
        elif k in ('out_time_us', 'out_time_ms'):
            try:
                us = int(v)
                if us >= 0:
                    out_s = max(out_s, us / 1_000_000.0)
            except ValueError:
                pass
    return frames, out_s


def ffmpeg_continuous_decode(
    ffmpeg_bin: str,
    url: str,
    seek_s: float,
    dur_s: float = 10.0,
    timeout_s: float = 45.0,
) -> tuple[float, bool, str]:
    """Measure wall-clock seconds to decode dur_s of continuous video right after seeking.

    Verifies that FFmpeg actually decoded video frames covering at least 90% of dur_s.
    """
    cmd = [
        ffmpeg_bin, '-hide_banner', '-loglevel', 'error', '-nostdin',
        '-progress', 'pipe:1',
        '-ss', f'{seek_s:.3f}',
        '-i', url,
        '-t', f'{dur_s:.3f}',
        '-map', '0:v:0', '-f', 'null', '-',
    ]
    t0 = time.monotonic()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
        dt = time.monotonic() - t0
        if proc.returncode != 0:
            return dt, False, (proc.stderr or f'exit={proc.returncode}').strip()[:200]
        frames, decoded_s = _parse_ffmpeg_progress(proc.stdout or '')
        min_required = max(0.5, float(dur_s) * 0.90)
        if frames <= 0 or decoded_s < min_required:
            return dt, False, f'short_decode(frames={frames},decoded_s={decoded_s:.2f},expected_s={dur_s:.2f})'
        return dt, True, ''
    except subprocess.TimeoutExpired:
        return timeout_s, False, f'timeout>{timeout_s}s'


def _measure_url(
    url: str,
    *,
    started: float,
    use_ffmpeg: bool,
    ffmpeg_bin: str | None,
    src_path: Path,
    ffmpeg_decode_frame,
    file_size: int,
    seek_targets_s: list[float],
    timeout_s: float,
) -> dict:
    add_s = time.monotonic() - started
    remaining = max(0.0, timeout_s - add_s)
    if not remaining:
        dt0, ok0, err0 = 0.0, False, 'add exceeded start deadline'
    elif use_ffmpeg:
        dt0, ok0, err0 = ffmpeg_decode_frame(ffmpeg_bin, url, seek_s=None, timeout_s=remaining)
    else:
        dt0, ok0, err0 = probe_synthetic_open(url, src_path, file_size, remaining)
    duration = time.monotonic() - started
    if duration >= timeout_s:
        ok0, err0 = False, f'timeout>{timeout_s}s'
    res = dict(add_s=round(add_s, 6), after_add_s=round(dt0, 6) if ok0 else None,
               start_s=round(duration, 3) if ok0 else None, start_err=err0)
    if use_ffmpeg:
        for idx, t_s in enumerate(seek_targets_s):
            dt, ok, err = ffmpeg_decode_frame(ffmpeg_bin, url, seek_s=t_s, timeout_s=timeout_s)
            res[f'seek_{idx}_s'] = round(dt, 3) if ok else None
            res[f'seek_{idx}_err'] = err
        dt_c, ok_c, err_c = ffmpeg_continuous_decode(
            ffmpeg_bin, url, seek_s=seek_targets_s[-1], dur_s=10.0, timeout_s=timeout_s
        )
        res['cont_s'] = round(dt_c, 3) if ok_c else None
        res['cont_err'] = err_c
    else:
        seek_len = min(512 * 1024, max(64 * 1024, file_size // 32))
        offsets = [int(file_size * 0.50), int(file_size * 0.75)]
        for idx, off in enumerate(offsets):
            n = min(seek_len, file_size - off)
            dt, ok, err = probe_synthetic_range(url, src_path, off, n, timeout_s)
            res[f'seek_{idx}_s'] = round(dt, 3) if ok else None
            res[f'seek_{idx}_err'] = err
        cont_off = offsets[-1]
        cont_len = min(2 * 1024 * 1024, file_size - cont_off)
        dt_c, ok_c, err_c = probe_synthetic_range(url, src_path, cont_off, cont_len, timeout_s)
        res['cont_s'] = round(dt_c, 3) if ok_c else None
        res['cont_err'] = err_c
    return res


class SequentialBaselineServer:
    """Baseline sequential libtorrent 2.0 + HTTP Range bridge (first/last piece priority, no deadlines)."""

    def __init__(self, raw_torrent: bytes, tmp_dir: Path, bind_ip: str = '127.0.0.1', *, peer_ip: str = '127.0.0.1'):
        self.tmp_dir = tmp_dir
        self.ti = lt.torrent_info(raw_torrent)
        self.piece_len = self.ti.piece_length()
        self.total_size = self.ti.total_size()
        self.file_path = tmp_dir / self.ti.files().file_path(0)
        self.port = _pick_port(bind_ip)
        self.stop_ev = threading.Event()
        self.sess = lt.session({
            'listen_interfaces': f'{peer_ip}:{_pick_port(peer_ip)}',
            'enable_dht': False,
            'enable_lsd': False,
            'enable_upnp': False,
            'enable_natpmp': False,
            'allow_multiple_connections_per_ip': True,
            'ssrf_mitigation': False,
            'mixed_mode_algorithm': 0,
        })
        _limit_loopback_too(self.sess)
        params = lt.add_torrent_params()
        params.ti = self.ti
        params.save_path = str(tmp_dir)
        params.storage_mode = lt.storage_mode_t.storage_mode_sparse
        params.flags = (params.flags | lt.torrent_flags.sequential_download) & ~(
            lt.torrent_flags.auto_managed | lt.torrent_flags.paused
        )
        self.handle = self.sess.add_torrent(params)
        np = self.ti.num_pieces()
        prios = [4] * np
        prios[0] = 7
        prios[-1] = 7
        self.handle.prioritize_pieces(prios)

        srv_self = self

        class RangeHandler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, fmt, *args):
                return

            def _wait_range(self, start: int, end: int) -> bool:
                p0 = start // srv_self.piece_len
                p1 = min(srv_self.ti.num_pieces() - 1, end // srv_self.piece_len)
                while not srv_self.stop_ev.is_set():
                    if all(srv_self.handle.have_piece(p) for p in range(p0, p1 + 1)):
                        if srv_self.file_path.exists():
                            return True
                    time.sleep(0.02)
                return False

            def do_HEAD(self):
                self.send_response(200)
                self.send_header('Accept-Ranges', 'bytes')
                self.send_header('Content-Type', 'video/x-matroska')
                self.send_header('Content-Length', str(srv_self.total_size))
                self.send_header('Connection', 'close')
                self.end_headers()

            def do_GET(self):
                rng = self.headers.get('Range')
                start, end = 0, srv_self.total_size - 1
                code = 200
                if rng and rng.startswith('bytes='):
                    a, _, b = rng[6:].split(',')[0].partition('-')
                    start = int(a) if a else 0
                    end = int(b) if b else srv_self.total_size - 1
                    end = min(end, srv_self.total_size - 1)
                    code = 206
                length = end - start + 1
                self.send_response(code)
                self.send_header('Accept-Ranges', 'bytes')
                self.send_header('Content-Type', 'video/x-matroska')
                self.send_header('Content-Length', str(length))
                if code == 206:
                    self.send_header('Content-Range', f'bytes {start}-{end}/{srv_self.total_size}')
                self.send_header('Connection', 'close')
                self.end_headers()
                pos = start
                chunk = 256 * 1024
                try:
                    while pos <= end and not srv_self.stop_ev.is_set():
                        c_end = min(end, pos + chunk - 1)
                        if not self._wait_range(pos, c_end):
                            break
                        with open(srv_self.file_path, 'rb') as f:
                            f.seek(pos)
                            data = f.read(c_end - pos + 1)
                        if not data:
                            break
                        self.wfile.write(data)
                        pos += len(data)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

        self._srv = ThreadingHTTPServer((bind_ip, self.port), RangeHandler)
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        self.url = f'http://{bind_ip}:{self.port}/video.mkv'

    def close(self):
        self.stop_ev.set()
        try:
            self._srv.shutdown()
            self._srv.server_close()
        except Exception:
            pass
        try:
            self.sess.pause()
        except Exception:
            pass


def run_spectre_lt_trial(
    raw_torrent: bytes,
    infohash: str,
    tmp_dir: Path,
    *,
    verified: bool = True,
    measure_kwargs: dict,
) -> dict:
    from spectre_lt.config import Config
    from spectre_lt.daemon import LtDaemon
    from spectre_lt.ledger import RpcClient
    from spectre_lt.stream import HttpRangeBridge

    p = _pick_port('127.0.0.1')
    cfg = Config(
        state_dir=tmp_dir / 'state',
        data_dir=tmp_dir / 'data',
        stream_tmp_dir=tmp_dir / 'stream-tmp',
        sock_path=tmp_dir / 'ctl.sock',
        port=p,
        listen_interfaces=f'127.0.0.1:{p}',
        network_mode='ethernet',
        enable_dht=False,
        enable_lsd=False,
    )
    daemon = LtDaemon(
        config=cfg,
        engine_kwargs={
            'extra_settings': {
                'allow_multiple_connections_per_ip': True,
                'ssrf_mitigation': False,
            },
            'load_persistent': False,
            'apply_loopback_rate_limit': True,
        },
    )
    daemon.start()
    daemon_thread = threading.Thread(target=daemon.serve_forever, daemon=True)
    daemon_thread.start()
    bridge = None
    bridge_thread = None
    try:
        rpc = RpcClient(sock_path=cfg.sock_path)
        bridge = HttpRangeBridge(host='127.0.0.1', port=0, rpc_client=rpc, verified=verified)
        http_port = bridge.server_address[1]
        bridge_thread = threading.Thread(target=bridge.serve_forever, daemon=True)
        bridge_thread.start()
        started = time.monotonic()
        claim_res = rpc.call(
            'claim',
            torrent_b64=base64.b64encode(raw_torrent).decode('ascii'),
            file_index=0,
            intent='play',
        )
        if not claim_res.get('ok'):
            raise RuntimeError(f'spectre-lt claim failed: {claim_res}')
        url = f'http://127.0.0.1:{http_port}/stream/{infohash}/0'
        return _measure_url(url, started=started, **measure_kwargs)
    finally:
        if bridge:
            try:
                bridge.shutdown()
            except Exception:
                pass
        if bridge_thread:
            bridge_thread.join(timeout=3.0)
        daemon.stop()
        daemon_thread.join(timeout=5.0)


def run_sequential_trial(raw_torrent: bytes, tmp_dir: Path, *, measure_kwargs: dict) -> dict:
    started = time.monotonic()
    srv = SequentialBaselineServer(raw_torrent, tmp_dir)
    try:
        return _measure_url(srv.url, started=started, **measure_kwargs)
    finally:
        srv.close()


def run_torrserver_trial(
    torrserver_bin: Path,
    raw_torrent: bytes,
    infohash: str,
    tmp_dir: Path,
    *,
    responsive_mode: bool,
    measure_kwargs: dict,
) -> dict:
    port = _pick_port('127.0.0.1')
    bt_port = _pick_port('127.0.0.1')
    ts_dir = tmp_dir / 'ts-data'
    ts_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [
            str(torrserver_bin),
            '--ip', '127.0.0.1',
            '--port', str(port),
            '--torrentaddr', f'127.0.0.1:{bt_port}',
            '--path', str(ts_dir),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f'http://127.0.0.1:{port}'
    try:
        ready = False
        for _ in range(40):
            try:
                with urllib.request.urlopen(base + '/echo', timeout=2) as r:
                    if r.status == 200:
                        ready = True
                        break
            except Exception:
                time.sleep(0.2)
        if not ready:
            raise RuntimeError('TorrServer did not become ready on loopback')
        req_get = urllib.request.Request(
            base + '/settings',
            data=b'{"action":"get"}',
            headers={'Content-Type': 'application/json'},
        )
        with urllib.request.urlopen(req_get, timeout=5) as r:
            st = json.loads(r.read().decode())
        st['RetrackersMode'] = 0
        st['DisableDHT'] = True
        st['DisablePEX'] = True
        st['DisableUPNP'] = True
        st['ResponsiveMode'] = bool(responsive_mode)
        payload = json.dumps({'action': 'set', 'sets': st}).encode()
        req_set = urllib.request.Request(
            base + '/settings',
            data=payload,
            headers={'Content-Type': 'application/json'},
        )
        urllib.request.urlopen(req_set, timeout=5).read()
        with urllib.request.urlopen(req_get, timeout=5) as r:
            if json.load(r).get('ResponsiveMode') is not bool(responsive_mode):
                raise RuntimeError('TorrServer read mode did not take effect')

        boundary = '----SpectreBenchBoundary7MA4YWxkTrZu0gW'
        body = (
            f'--{boundary}\r\n'
            f'Content-Disposition: form-data; name="save"\r\n\r\ntrue\r\n'
            f'--{boundary}\r\n'
            f'Content-Disposition: form-data; name="file"; filename="sample.torrent"\r\n'
            f'Content-Type: application/x-bittorrent\r\n\r\n'
        ).encode() + raw_torrent + f'\r\n--{boundary}--\r\n'.encode()
        up_req = urllib.request.Request(
            base + '/torrent/upload',
            data=body,
            headers={'Content-Type': f'multipart/form-data; boundary={boundary}'},
        )
        started = time.monotonic()
        with urllib.request.urlopen(up_req, timeout=15) as r:
            up_resp = json.loads(r.read().decode())
        h = up_resp.get('hash') or infohash
        url = f'{base}/stream/sample.mkv?link={h}&index=1&play'
        return _measure_url(url, started=started, **measure_kwargs)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


def fail_closed_median(vals: list[float | None]) -> float | None:
    """Order-statistic median treating None/timeouts as infinity (never silently dropped)."""
    if not vals:
        return None
    ordered = sorted(float('inf') if v is None else float(v) for v in vals)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        m = ordered[mid]
    else:
        m = (ordered[mid - 1] + ordered[mid]) / 2.0
    if math.isinf(m):
        return None
    return round(m, 3)


def _fmt_sec(val: float | None, timeout_s: float) -> str:
    return f'>{timeout_s:.0f}s' if val is None else f'{val:.3f}s'


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog='bench_seek.py',
        description='Reproducible loopback P2P random-seek benchmark for spectre-lt.',
    )
    ap.add_argument('--media', type=Path, help='Existing MKV/media file to benchmark')
    ap.add_argument(
        '--no-ffmpeg',
        action='store_true',
        help='Use deterministic synthetic Matroska fixture and pure-Python HTTP Range probes (no FFmpeg required)',
    )
    ap.add_argument('--size-mib', type=float, default=32.0, help='Synthetic fixture size in MiB for --no-ffmpeg (default: 32)')
    ap.add_argument('--duration-s', type=int, default=300, help='Generated MKV duration in seconds when using FFmpeg (default: 300)')
    ap.add_argument('--piece-kib', type=int, default=2048, help='BitTorrent piece length in KiB (default: 2048)')
    ap.add_argument('--fast-mibps', type=float, default=8.0, help='Fast loopback seeder upload cap in MiB/s (default: 8.0)')
    ap.add_argument('--slow-kibps', type=float, default=150.0, help='Slow straggler seeder cap in KiB/s; 0 disables (default: 150.0)')
    ap.add_argument(
        '--slow-ip', default='127.0.0.2',
        help='Loopback address of the slow seeder (default: 127.0.0.2). With both seeders on one address, '
             'TorrServer keeps only the last one until the next announce a minute later',
    )
    ap.add_argument('--runs', type=int, default=3, help='Alternating runs per engine (default: 3)')
    ap.add_argument('--timeout-s', type=float, default=45.0, help='Per-operation timeout in seconds (default: 45.0)')
    ap.add_argument('--torrserver-bin', type=Path, help='Optional path to TorrServer binary for 3-way/4-way comparison')
    ap.add_argument('--engines', help='Optional comma-separated subset of engines to run')
    ap.add_argument('--work-dir', type=Path, help='Optional working directory (default: temporary directory)')
    ap.add_argument('--out-json', type=Path, help='Optional output path for JSON benchmark report')
    return ap


def main(argv=None):
    args = _build_parser().parse_args(argv)
    if lt is None:
        print(
            'error: python3-libtorrent (>= 2.0) is required to run benchmarks/bench_seek.py. '
            'Install python3-libtorrent or run inside the provided Dockerfile.',
            file=sys.stderr,
        )
        raise SystemExit(2)

    if args.runs < 1:
        raise SystemExit('--runs must be >= 1')
    if args.piece_kib < 16:
        raise SystemExit('--piece-kib must be >= 16')
    if args.fast_mibps <= 0:
        raise SystemExit('--fast-mibps must be > 0')
    if args.torrserver_bin is not None and not args.torrserver_bin.is_file():
        raise SystemExit(f'--torrserver-bin not found: {args.torrserver_bin}')

    ffmpeg_bin, ffprobe_bin = _find_ffmpeg()
    use_ffmpeg = not args.no_ffmpeg
    if use_ffmpeg and not ffmpeg_bin:
        print(
            'error: ffmpeg not found in PATH. Install ffmpeg or pass --no-ffmpeg for synthetic Matroska mode.',
            file=sys.stderr,
        )
        raise SystemExit(2)

    if args.engines:
        engines = [e.strip() for e in args.engines.split(',') if e.strip()]
    else:
        engines = ['spectre-lt', 'Sequential download']
        if args.torrserver_bin is not None:
            engines.extend(['TorrServer (SHA-1 verified)', 'TorrServer (Responsive)'])

    temp_ctx = None
    if args.work_dir is not None:
        work = args.work_dir.resolve()
        work.mkdir(parents=True, exist_ok=True)
    else:
        temp_ctx = tempfile.TemporaryDirectory(prefix='spectre-bench-')
        work = Path(temp_ctx.name)

    try:
        if args.media is not None:
            media_path = args.media.resolve()
            if not media_path.is_file():
                raise SystemExit(f'--media file not found: {media_path}')
            media_dir = media_path.parent
            encoder = 'user_media'
            duration_s = _probe_duration_s(media_path, ffprobe_bin) or float(args.duration_s)
        else:
            media_dir = work / 'seed-media'
            if use_ffmpeg:
                media_path, encoder = generate_ffmpeg_mkv(
                    media_dir / 'benchmark_1080p.mkv',
                    duration_s=args.duration_s,
                    ffmpeg_bin=ffmpeg_bin,
                    ffprobe_bin=ffprobe_bin,
                )
                duration_s = _probe_duration_s(media_path, ffprobe_bin) or float(args.duration_s)
            else:
                media_path = media_dir / 'benchmark_synthetic.mkv'
                size_bytes = int(args.size_mib * 1024 * 1024)
                build_synthetic_mkv(media_path, size_bytes=size_bytes)
                encoder = 'synthetic_ebml'
                duration_s = 0.0

        file_size = media_path.stat().st_size
        piece_size = args.piece_kib * 1024
        seek_targets_s = [round(duration_s * 0.50, 3), round(duration_s * 0.75, 3)] if duration_s > 0 else []

        hashes = reference_frames(ffmpeg_bin, media_path, seek_targets_s) if use_ffmpeg else None
        bind_ip = '127.0.0.1'
        tracker = LocalTracker(bind_ip, [])
        tracker.start()
        raw_torrent, infohash = make_torrent(media_path, tracker.url, piece_size=piece_size)

        seeders = []
        try:
            fast_seeder = LocalSeeder(
                bind_ip, raw_torrent, media_dir, int(args.fast_mibps * 1024 * 1024), 'fast'
            )
            seeders.append(fast_seeder)
            tracker.peers.append((bind_ip, fast_seeder.port))

            slow_seeder = None
            if args.slow_kibps > 0:
                slow_seeder = LocalSeeder(
                    args.slow_ip, raw_torrent, media_dir, int(args.slow_kibps * 1024), 'slow'
                )
                seeders.append(slow_seeder)
                tracker.peers.append((args.slow_ip, slow_seeder.port))

            print(
                f'Swarm ready: mode={"ffmpeg" if use_ffmpeg else "synthetic"} '
                f'infohash={infohash[:12]} size={file_size / 1024**2:.1f} MiB '
                f'piece={args.piece_kib} KiB fast={args.fast_mibps} MiB/s '
                f'slow={f"{args.slow_kibps} KiB/s" if slow_seeder else "disabled"}',
                flush=True,
            )

            measure_kwargs = {
                'use_ffmpeg': use_ffmpeg,
                'ffmpeg_bin': ffmpeg_bin,
                'ffmpeg_decode_frame': partial(ffmpeg_decode_frame, references=hashes),
                'src_path': media_path,
                'file_size': file_size,
                'seek_targets_s': seek_targets_s,
                'timeout_s': args.timeout_s,
            }
            results = {e: [] for e in engines}

            for run in range(1, args.runs + 1):
                order = engines if run % 2 == 1 else list(reversed(engines))
                for eng in order:
                    print(f'Run {run}/{args.runs}  {eng} ...', flush=True)
                    run_tmp = Path(tempfile.mkdtemp(prefix='p2p-run-', dir=str(work)))
                    up_before = sum(s.handle.status().total_payload_upload for s in seeders)
                    try:
                        if eng in ('spectre-lt', 'spectre-lt (unverified)'):
                            row = run_spectre_lt_trial(
                                raw_torrent, infohash, run_tmp, verified=eng == 'spectre-lt',
                                measure_kwargs=measure_kwargs,
                            )
                        elif eng == 'Sequential download':
                            row = run_sequential_trial(
                                raw_torrent, run_tmp, measure_kwargs=measure_kwargs
                            )
                        elif eng == 'TorrServer (SHA-1 verified)':
                            if args.torrserver_bin is None:
                                raise SystemExit('--torrserver-bin is required for TorrServer engines')
                            row = run_torrserver_trial(
                                args.torrserver_bin,
                                raw_torrent,
                                infohash,
                                run_tmp,
                                responsive_mode=False,
                                measure_kwargs=measure_kwargs,
                            )
                        elif eng in ('TorrServer (Responsive)', 'TorrServer'):
                            if args.torrserver_bin is None:
                                raise SystemExit('--torrserver-bin is required for TorrServer engines')
                            row = run_torrserver_trial(
                                args.torrserver_bin,
                                raw_torrent,
                                infohash,
                                run_tmp,
                                responsive_mode=True,
                                measure_kwargs=measure_kwargs,
                            )
                        else:
                            raise SystemExit(f'Unknown engine: {eng!r}')
                        up_after = sum(s.handle.status().total_payload_upload for s in seeders)
                        row['seeded_mib'] = round((up_after - up_before) / 1024**2, 2)
                        print(f'  -> {row}', flush=True)
                        results[eng].append(row)
                    finally:
                        shutil.rmtree(run_tmp, ignore_errors=True)
        finally:
            for s in seeders:
                s.close()
            tracker.stop()

        summary = {}
        for eng, rows in results.items():
            summary[eng] = {
                'cold_start_0pct_s': fail_closed_median([r['start_s'] for r in rows]),
                'cold_start_ok': f"{sum(1 for r in rows if r['start_s'] is not None)}/{len(rows)}",
                'seek_50pct_s': fail_closed_median([r['seek_0_s'] for r in rows]),
                'seek_50pct_ok': f"{sum(1 for r in rows if r['seek_0_s'] is not None)}/{len(rows)}",
                'seek_75pct_s': fail_closed_median([r['seek_1_s'] for r in rows]),
                'seek_75pct_ok': f"{sum(1 for r in rows if r['seek_1_s'] is not None)}/{len(rows)}",
                'post_seek_cont_s': fail_closed_median([r['cont_s'] for r in rows]),
                'seeded_mib_med': fail_closed_median([r.get('seeded_mib') for r in rows]),
                'runs': rows,
            }

        print(f'\n=== SUMMARY (median of {args.runs} runs, lower is better) ===')
        hdr = f"{'Engine':30s} | {'Start @0%':14s} | {'Seek @50%':14s} | {'Seek @75%':14s} | {'Post-Seek':10s} | {'Seeded':10s}"
        print(hdr)
        print('-' * len(hdr))
        for eng, s in summary.items():
            print(
                f"{eng:30s} | "
                f"{_fmt_sec(s['cold_start_0pct_s'], args.timeout_s):>7s} ({s['cold_start_ok']:>3s}) | "
                f"{_fmt_sec(s['seek_50pct_s'], args.timeout_s):>7s} ({s['seek_50pct_ok']:>3s}) | "
                f"{_fmt_sec(s['seek_75pct_s'], args.timeout_s):>7s} ({s['seek_75pct_ok']:>3s}) | "
                f"{_fmt_sec(s['post_seek_cont_s'], args.timeout_s):>10s} | "
                f"{s['seeded_mib_med']:>6.2f} MiB"
            )

        if args.out_json is not None:
            report = {
                'mode': 'ffmpeg' if use_ffmpeg else 'synthetic',
                'versions': {
                    'python': sys.version.split()[0],
                    'libtorrent': getattr(lt, '__version__', 'unknown'),
                },
                'methodology_notes': (
                    'Start includes claim, upload or sequential server creation, then first decode or open. '
                    'add_s and after_add_s expose both phases. Each seek reopens the URL. '
                    'SequentialBaselineServer polls have_piece() at 20 ms intervals.'
                ),
                'media': {
                    'file': media_path.name,
                    'size_mib': round(file_size / 1024**2, 2),
                    'duration_s': round(float(duration_s), 3),
                    'encoder': encoder,
                    'reference_thumbnails': hashes,
                    'piece_kib': args.piece_kib,
                    'infohash': infohash,
                },
                'swarm': {
                    'fast_seeder_mibps': args.fast_mibps,
                    'slow_seeder_kibps': args.slow_kibps,
                    'runs': args.runs,
                },
                'summary': summary,
            }
            args.out_json.parent.mkdir(parents=True, exist_ok=True)
            args.out_json.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
            print(f'\nWrote JSON report to {args.out_json}')

        # Fail closed if any spectre-lt run failed any required measurement.
        sl_rows = results.get('spectre-lt', [])
        if sl_rows:
            required_keys = ('start_s', 'seek_0_s', 'seek_1_s', 'cont_s')
            bad = [
                (i + 1, k, r.get(k.replace('_s', '_err'), 'failed'))
                for i, r in enumerate(sl_rows)
                for k in required_keys
                if r.get(k) is None
            ]
            if bad:
                print(f'ERROR: spectre-lt failed required benchmark steps: {bad}', file=sys.stderr)
                raise SystemExit(1)
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()


if __name__ == '__main__':
    main()
