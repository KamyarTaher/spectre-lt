#!/usr/bin/env python3
"""Unix-socket daemon owning the spectre-lt libtorrent 2.0 session."""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, wait as futures_wait
import ctypes
from dataclasses import replace
import fcntl
import json
import logging
import math
import os
from pathlib import Path
import platform
import signal
import socket
import threading
import time

from spectre_lt.config import PLAY_DL_LIMIT, Config
from spectre_lt import engine as lt_engine
from spectre_lt.ledger import MAX_BINARY_FRAME_BYTES, Ledger
from spectre_lt.torrent_id import MAX_TORRENT_BYTES

log = logging.getLogger('spectre_lt.daemon')
MAX_RPC_WORKERS = 32
MAX_RPC_REQUEST_BYTES = 16 * 1024 * 1024
RPC_READ_TIMEOUT = 15.0
MAX_EXTRA_PIECES = 256
MAX_SEEK_CUES = 100_000
MAX_FASTRESUME_BYTES = 4 * 1024 * 1024


def _decode_bounded_b64(value, *, max_bytes, label):
    if not isinstance(value, str):
        raise ValueError(f'{label} must be a base64 string')
    max_b64_len = ((max_bytes + 2) // 3) * 4 + 64
    if len(value) > max_b64_len:
        raise ValueError(f'{label} exceeds {max_bytes} byte limit')
    raw = base64.b64decode(value)
    if len(raw) > max_bytes:
        raise ValueError(f'{label} exceeds {max_bytes} byte limit')
    return raw


def _validate_finite_float(value, label):
    if isinstance(value, bool):
        raise ValueError(f'{label} must be a number')
    val = float(value)
    if not math.isfinite(val):
        raise ValueError(f'{label} must be finite')
    return val


def _clamp_metadata_timeout(value):
    val = _validate_finite_float(value, 'metadata_timeout')
    return max(1.0, min(120.0, val))


def _validate_extra_pieces(value):
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError('extra_pieces must be a list')
    if len(value) > MAX_EXTRA_PIECES:
        raise ValueError(f'extra_pieces exceeds maximum of {MAX_EXTRA_PIECES}')
    return value


def _validate_seek_cues(value):
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError('seek_cues must be a list')
    if len(value) > MAX_SEEK_CUES:
        raise ValueError(f'seek_cues exceeds maximum of {MAX_SEEK_CUES}')
    return value


def _require_list(value, field, *, allow_none=False):
    if value is None and allow_none:
        return None
    if not isinstance(value, list):
        raise ValueError(f'{field} must be a list')
    return value


class LtDaemon:
    """Newline-delimited JSON RPC daemon over AF_UNIX wrapping LtEngine."""

    def __init__(self, config=None, *, sock_path=None, port=None, engine_kwargs=None):
        self.config = config if config is not None else Config.from_env()
        self.sock_path = Path(sock_path) if sock_path is not None else self.config.sock_path
        self.port = int(self.config.port if port is None else port)
        self.engine_kwargs = dict(engine_kwargs or {})
        self.ledger = Ledger(self.config)
        self.lock_stream = None
        self.engine = None
        self.server_sock = None
        self.stop_ev = threading.Event()
        self._conn_lock = threading.Lock()
        self._inflight = set()
        self._pool = None
        self._handlers = {
            'health': self._cmd_health,
            'claim': self._cmd_claim,
            'select_file': self._cmd_select_file,
            'promote': self._cmd_promote,
            'attach': self._cmd_attach,
            'detach': self._cmd_detach,
            'seek_hint': self._cmd_seek_hint,
            'aim': self._cmd_aim,
            'set_playback_hints': self._cmd_set_playback_hints,
            'need_tail': self._cmd_need_tail,
            'release_tail': self._cmd_release_tail,
            'wait_piece': self._cmd_wait_piece,
            'status': self._cmd_status,
            'abandon': self._cmd_abandon,
            'set_throttle': self._cmd_set_throttle,
            'clear_kill_switch': self._cmd_clear_kill_switch,
            'list_torrents': self._cmd_list_torrents,
            'torrent_files': self._cmd_torrent_files,
            'torrent_trackers': self._cmd_torrent_trackers,
            'torrent_properties': self._cmd_torrent_properties,
            'remove_torrent': self._cmd_remove_torrent,
            'pause_torrent': self._cmd_pause_torrent,
            'resume_torrent': self._cmd_resume_torrent,
            'reannounce': self._cmd_reannounce,
            'file_prio': self._cmd_file_prio,
            'set_torrent_limit': self._cmd_set_torrent_limit,
            'transfer_stats': self._cmd_transfer_stats,
            'add_manual': self._cmd_add_manual,
            'import_torrent': self._cmd_import_torrent,
        }

    def start(self):
        lt_engine._require_lt()
        self.config.ensure_dirs()
        self.sock_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_stream = open(self.config.lock_path, 'a')
        try:
            fcntl.flock(self.lock_stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock_stream.close()
            self.lock_stream = None
            raise

        # Replay any crash-interrupted ledger rows before loading persistent torrents.
        rec = self.ledger.recover_ledger(engine_dead_lock=False)
        if rec.get('recovered') or rec.get('errors'):
            log.info('Startup ledger recovery: %s', rec)

        self.engine = lt_engine.LtEngine(
            config=self.config,
            ledger=self.ledger,
            port=self.port,
            **self.engine_kwargs,
        )
        self._pool = ThreadPoolExecutor(max_workers=MAX_RPC_WORKERS, thread_name_prefix='lt-rpc')

        if self.sock_path.exists():
            self.sock_path.unlink()
        self.server_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old_umask = os.umask(0o177)
        try:
            self.server_sock.bind(str(self.sock_path))
        finally:
            os.umask(old_umask)
        os.chmod(self.sock_path, 0o600)
        self.server_sock.listen(64)
        self.server_sock.settimeout(0.25)
        hinfo = self.engine.health()
        log.info(
            'spectre-lt listening on %s (libtorrent %s, port %d, dht=%s, torrents=%d)',
            self.sock_path,
            hinfo['libtorrent'],
            self.port,
            hinfo['dht_enabled'],
            hinfo['count'],
        )

    @staticmethod
    def _ok_or_missing(meta):
        return {'ok': True, **meta} if meta else {'ok': False, 'error': 'absent'}

    def _cmd_health(self, _req):
        return self.engine.health()

    def _cmd_claim(self, req):
        raw = (
            _decode_bounded_b64(req['torrent_b64'], max_bytes=MAX_TORRENT_BYTES, label='torrent_b64')
            if req.get('torrent_b64')
            else None
        )
        meta = self.engine.claim(
            raw,
            magnet=str(req.get('magnet') or ''),
            metadata_timeout=_clamp_metadata_timeout(req.get('metadata_timeout', 30.0)),
            file_index=None if req.get('file_index') is None else int(req['file_index']),
            file_name=str(req.get('file_name') or ''),
            intent=req.get('intent', 'play'),
            cap_bytes=int(req.get('cap_bytes', 0)),
            key=req.get('key') or (),
            meta=req.get('meta') or {},
            already_claimed=bool(req.get('already_claimed', False)),
        )
        return self._ok_or_missing(meta)  # Removed by somebody else at the same moment.

    def _cmd_select_file(self, req):
        meta = self.engine.select_file(
            req.get('hash', ''),
            file_index=None if req.get('file_index') is None else int(req['file_index']),
            file_name=str(req.get('file_name') or ''),
            intent=req.get('intent', 'play'),
            cap_bytes=int(req.get('cap_bytes', 0)),
            key=req.get('key') or (),
        )
        return self._ok_or_missing(meta)

    def _cmd_promote(self, req):
        meta = self.engine.promote(req.get('hash', ''), file_index=req.get('file_index'))
        return self._ok_or_missing(meta)

    def _cmd_attach(self, req):
        meta = self.engine.attach(req.get('hash', ''), req.get('reader_id', ''), file_index=req.get('file_index'),
                                  first_cuts_seconds=req.get('first_cuts_seconds', lt_engine.FIRST_CUTS_SECONDS))
        return self._ok_or_missing(meta)

    def _cmd_detach(self, req):
        return self.engine.detach(req.get('hash', ''), req.get('reader_id', ''))

    def _cmd_seek_hint(self, req):
        bps = req.get('playback_bps')
        if bps is not None:
            bps = _validate_finite_float(bps, 'playback_bps')
        return self.engine.seek_hint(
            req.get('hash', ''),
            req.get('reader_id', ''),
            int(req.get('byte_offset', 0)),
            file_index=req.get('file_index'),
            cursor_epoch=req.get('cursor_epoch'),
            playback_bps=bps,
            seek_cues=_validate_seek_cues(req.get('seek_cues')),
        )

    def _cmd_aim(self, req):
        return self.engine.aim(req.get('hash', ''), req.get('reader_id', ''), int(req.get('byte_offset', 0)),
                               file_index=req.get('file_index'))

    def _cmd_set_playback_hints(self, req):
        bps = req.get('playback_bps')
        if bps is not None:
            bps = _validate_finite_float(bps, 'playback_bps')
        return self.engine.set_playback_hints(
            req.get('hash', ''),
            file_index=req.get('file_index'),
            playback_bps=bps,
            duration=_validate_finite_float(req['duration'], 'duration') if req.get('duration') is not None else None,
            seek_cues=_validate_seek_cues(req.get('seek_cues')),
        )

    def _cmd_need_tail(self, req):
        return self.engine.need_tail(
            req.get('hash', ''),
            req.get('reader_id', ''),
            file_index=req.get('file_index'),
            urgent=bool(req.get('urgent', True)),
            cursor_epoch=req.get('cursor_epoch'),
            extra_pieces=_validate_extra_pieces(req.get('extra_pieces')),
            request_id=req.get('request_id'),
        )

    def _cmd_release_tail(self, req):
        return self.engine.release_tail(
            req.get('hash', ''),
            req.get('reader_id', ''),
            file_index=req.get('file_index'),
            request_id=req.get('request_id'),
        )

    def _cmd_wait_piece(self, req, *, raw_ram=False):
        wt = _validate_finite_float(req.get('wait_timeout', req.get('timeout', 0.5)), 'wait_timeout')
        return self.engine.wait_piece(
            req.get('hash', ''),
            req.get('reader_id', ''),
            int(req.get('piece_index', 0)),
            wt,
            file_index=req.get('file_index'),
            track_cursor=bool(req.get('track_cursor', True)),
            request_id=req.get('request_id'),
            seek_offset=req.get('seek_offset'),
            read_offset=req.get('read_offset'),
            read_size=req.get('read_size'),
            # Older clients interpret non-shared readiness as disk authorization.
            accept_ram=bool(req.get('accept_ram', False)),
            probe=bool(req.get('probe', False)),
            cursor_epoch=req.get('cursor_epoch'),
            raw_ram=raw_ram,
            verified=bool(req.get('verified', True)),
        )

    def _cmd_status(self, req):
        return self.engine.status(
            req.get('hash', ''),
            lead_from_byte=req.get('lead_from_byte'),
            file_index=req.get('file_index'),
            compact=bool(req.get('compact', False)),
        )

    def _cmd_abandon(self, req):
        return self.engine.abandon(req.get('hash', ''))

    def _cmd_set_throttle(self, req):
        active_hashes = _require_list(req.get('active_hashes'), 'active_hashes', allow_none=True)
        rate = req.get('download_bps', PLAY_DL_LIMIT)
        return self.engine.set_throttle(
            None if rate is None else int(rate),
            upload_bps=req.get('upload_bps'),
            active_hashes=active_hashes,
            bg_limit=req.get('bg_limit'),
        )

    def _cmd_clear_kill_switch(self, req):
        self.ledger.clear_kill_switch(host=req.get('host'))
        return {'ok': True}

    def _cmd_list_torrents(self, req):
        hashes = _require_list(req.get('hashes'), 'hashes', allow_none=True)
        rows = self.engine.list_torrents(hashes=hashes, filt=req.get('filter'))
        return {'ok': True, 'torrents': rows}

    def _cmd_torrent_files(self, req):
        indexes = _require_list(req.get('indexes'), 'indexes', allow_none=True)
        rows = self.engine.torrent_files(req.get('hash', ''), indexes=indexes)
        return {'ok': True, 'files': rows}

    def _cmd_torrent_trackers(self, req):
        rows = self.engine.torrent_trackers(req.get('hash', ''))
        return {'ok': True, 'trackers': rows}

    def _cmd_torrent_properties(self, req):
        props = self.engine.torrent_properties(req.get('hash', ''))
        if props is None:
            return {'ok': False, 'error': 'absent'}
        return {'ok': True, 'properties': props}

    def _cmd_remove_torrent(self, req):
        return self.engine.remove_torrent(
            _require_list(req.get('hashes'), 'hashes'),
            delete_files=bool(req.get('delete_files', False)),
        )

    def _cmd_pause_torrent(self, req):
        return self.engine.pause_torrent(_require_list(req.get('hashes'), 'hashes'))

    def _cmd_resume_torrent(self, req):
        return self.engine.resume_torrent(_require_list(req.get('hashes'), 'hashes'))

    def _cmd_reannounce(self, req):
        return self.engine.reannounce(_require_list(req.get('hashes'), 'hashes'))

    def _cmd_file_prio(self, req):
        return self.engine.file_prio(
            req.get('hash', ''),
            _require_list(req.get('ids'), 'ids'),
            int(req.get('priority', 1)),
        )

    def _cmd_set_torrent_limit(self, req):
        return self.engine.set_torrent_limit(_require_list(req.get('hashes'), 'hashes'), int(req.get('limit', 0)))

    def _cmd_transfer_stats(self, _req):
        return self.engine.transfer_stats()

    def _cmd_add_manual(self, req):
        raw = (
            _decode_bounded_b64(req['torrent_b64'], max_bytes=MAX_TORRENT_BYTES, label='torrent_b64')
            if req.get('torrent_b64')
            else None
        )
        return self.engine.add_manual(
            raw_torrent=raw,
            magnet=str(req.get('magnet') or ''),
            save_path=req.get('save_path'),
            paused=bool(req.get('paused', False)),
            key=req.get('key') or (),
            meta=req.get('meta') or {},
        )

    def _cmd_import_torrent(self, req):
        raw = _decode_bounded_b64(req.get('torrent_b64'), max_bytes=MAX_TORRENT_BYTES, label='torrent_b64')
        fr = _decode_bounded_b64(req.get('fastresume_b64'), max_bytes=MAX_FASTRESUME_BYTES, label='fastresume_b64')
        return self.engine.import_torrent(
            raw,
            fr,
            save_path=req['save_path'],
            state=req.get('state', 'LT_SEEDING'),
            paused=bool(req.get('paused', True)),
            key=req.get('key') or (),
            meta=req.get('meta') or {},
        )

    def dispatch(self, req):
        handler = self._handlers.get(req.get('cmd'))
        if handler is None:
            return {'ok': False, 'error': 'unknown_command'}
        return handler(req)

    def _handle_conn(self, conn):
        bin_payload = None
        try:
            deadline = time.monotonic() + RPC_READ_TIMEOUT
            buf = bytearray()
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError('RPC request read timed out')
                conn.settimeout(rem)
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > MAX_RPC_REQUEST_BYTES:
                    raise ValueError(f'RPC request exceeds {MAX_RPC_REQUEST_BYTES} byte limit')
                if b'\n' in chunk:
                    break
            if not buf:
                return
            req = json.loads(bytes(buf.split(b'\n', 1)[0]))
            if not isinstance(req, dict):
                raise ValueError('Invalid JSON RPC payload')
            if req.get('cmd') == 'wait_piece' and bool(req.get('binary_ram', False)):
                resp = self._cmd_wait_piece(req, raw_ram=True)
                if isinstance(resp, dict):
                    for field in ('ram_bytes', 'shared_bytes'):
                        if field in resp:
                            payload = resp.pop(field)
                            if payload is not None:
                                if not isinstance(payload, (bytes, bytearray, memoryview)):
                                    raise ValueError('Invalid binary RAM payload')
                                if len(payload) > MAX_BINARY_FRAME_BYTES:
                                    raise ValueError('Binary RAM payload exceeds 32 MiB limit')
                                resp.pop('ram_b64', None)
                                resp.pop('shared_b64', None)
                                resp['_bin_len'] = len(payload)
                                resp['_bin_field'] = field
                                bin_payload = payload
                            break
            else:
                resp = self.dispatch(req)
        except Exception as exc:
            log.warning('RPC error: %s: %s', type(exc).__name__, exc)
            resp = {'ok': False, 'error': str(exc)[:300]}
            bin_payload = None
        try:
            conn.settimeout(RPC_READ_TIMEOUT)
            conn.sendall(json.dumps(resp, separators=(',', ':')).encode() + b'\n')
            if bin_payload:
                conn.sendall(bin_payload)
        except OSError:
            pass
        finally:
            conn.close()

    def serve_forever(self):
        while not self.stop_ev.is_set():
            try:
                conn, _ = self.server_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                if self.stop_ev.is_set():
                    break
                continue
            pool = self._pool
            if pool is None:
                conn.close()
                break
            try:
                fut = pool.submit(self._handle_conn, conn)
            except RuntimeError:
                conn.close()
                break
            with self._conn_lock:
                self._inflight.add(fut)
            fut.add_done_callback(self._drop_inflight)

    def _drop_inflight(self, fut):
        with self._conn_lock:
            self._inflight.discard(fut)

    def stop(self):
        self.stop_ev.set()
        if self.server_sock is not None:
            try:
                self.server_sock.close()
            except OSError:
                pass
            self.server_sock = None
        if self.engine is not None:
            self.engine.wake_all()
        with self._conn_lock:
            inflight = list(self._inflight)
        if inflight:
            futures_wait(inflight, timeout=4.0)
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = None
        if self.sock_path.exists():
            try:
                self.sock_path.unlink()
            except OSError:
                pass
        if self.engine is not None:
            self.engine.shutdown()
            self.engine = None
        if self.lock_stream is not None:
            try:
                fcntl.flock(self.lock_stream, fcntl.LOCK_UN)
            finally:
                self.lock_stream.close()
                self.lock_stream = None


def _build_parser():
    p = argparse.ArgumentParser(
        prog='spectre-lt',
        description='libtorrent 2.0 instant-seek BitTorrent streaming daemon.',
    )
    p.add_argument('--state-dir', type=Path, help='SQLite ledger, lock, and fastresume directory')
    p.add_argument('--data-dir', type=Path, help='Permanent download storage directory')
    p.add_argument('--stream-tmp-dir', type=Path, help='Temporary prebuffer storage directory')
    p.add_argument('--sock', type=Path, help='Unix domain socket path')
    p.add_argument('--port', type=int, help='BitTorrent listen port')
    p.add_argument('--listen', dest='listen_interfaces', help='Explicit libtorrent listen_interfaces string')
    p.add_argument('--network-mode', choices=('auto', 'wifi', 'ethernet'), help='Network profile')
    dht_group = p.add_mutually_exclusive_group()
    dht_group.add_argument('--enable-dht', dest='enable_dht', action='store_true', default=None)
    dht_group.add_argument('--no-dht', dest='enable_dht', action='store_false', default=None)
    lsd_group = p.add_mutually_exclusive_group()
    lsd_group.add_argument('--enable-lsd', dest='enable_lsd', action='store_true', default=None)
    lsd_group.add_argument('--no-lsd', dest='enable_lsd', action='store_false', default=None)
    p.add_argument('--private-only', action='store_true', default=None, help='Reject torrents without private=1')
    p.add_argument('--log-level', default='INFO', choices=('DEBUG', 'INFO', 'WARNING', 'ERROR'))
    return p


def _config_from_args(args, env=None):
    src = os.environ if env is None else env
    base = Config.from_env(src)
    state_dir = args.state_dir or base.state_dir
    if args.stream_tmp_dir is not None:
        stream_tmp_dir = args.stream_tmp_dir
    elif args.state_dir is not None and not src.get('SPECTRE_LT_STREAM_TMP_DIR'):
        stream_tmp_dir = Path(state_dir) / 'stream-tmp'
    else:
        stream_tmp_dir = base.stream_tmp_dir
    if args.sock is not None:
        sock_path = args.sock
    elif args.state_dir is not None and not src.get('SPECTRE_LT_SOCK'):
        sock_path = Path(state_dir) / 'ctl.sock'
    else:
        sock_path = base.sock_path
    return replace(
        base,
        state_dir=state_dir,
        data_dir=args.data_dir or base.data_dir,
        stream_tmp_dir=stream_tmp_dir,
        sock_path=sock_path,
        port=base.port if args.port is None else args.port,
        listen_interfaces=args.listen_interfaces if args.listen_interfaces is not None else base.listen_interfaces,
        network_mode=args.network_mode or base.network_mode,
        enable_dht=base.enable_dht if args.enable_dht is None else args.enable_dht,
        enable_lsd=base.enable_lsd if args.enable_lsd is None else args.enable_lsd,
        private_only=base.private_only if args.private_only is None else args.private_only,
    )


def _give_memory_back():
    """Keep glibc's limits for memory that is free and stays with the process, 1 MiB at the end of each of its heaps.

    Left alone it raises them with each larger block that is freed, up to 64 MiB. After one large read, what a burst in
    libtorrent's threads has used never goes back. What the environment sets for them stays. Other C libraries have no
    such limits.
    """
    if platform.libc_ver()[0] != 'glibc':
        return
    mallopt = ctypes.CDLL(None).mallopt
    for limit, name in (-1, 'MALLOC_TRIM_THRESHOLD_'), (-3, 'MALLOC_MMAP_THRESHOLD_'):
        if name not in os.environ:
            mallopt(limit, 1024 * 1024)


def main(argv=None):
    args = _build_parser().parse_args(argv)
    _give_memory_back()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format='%(asctime)s %(levelname)s %(name)s: %(message)s',
    )
    cfg = _config_from_args(args)
    daemon = LtDaemon(config=cfg)
    try:
        daemon.start()
    except BlockingIOError:
        raise SystemExit(f'Another spectre-lt daemon is already running (lock held: {cfg.lock_path})')
    except RuntimeError as exc:
        if 'libtorrent' in str(exc).lower():
            raise SystemExit(str(exc))
        raise

    def handle_signal(*_):
        daemon.stop_ev.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    try:
        daemon.serve_forever()
    finally:
        daemon.stop()


if __name__ == '__main__':
    main()
