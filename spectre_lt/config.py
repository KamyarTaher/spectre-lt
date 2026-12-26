"""Configuration and adaptive network/bandwidth helpers for spectre-lt."""
from dataclasses import dataclass
from functools import lru_cache
import math
import os
from pathlib import Path
import time

DEFAULT_PORT = 6881
PLAY_DL_LIMIT = 5 * 1024**2
PLAY_CONCURRENT_BUFFER_DL_LIMIT = 8 * 1024**2
PLAY_BUFFER_DL_LIMIT = 30 * 1024**2
WIFI_IDLE_DL_LIMIT = 6 * 1024**2
PLAY_UPLOAD_RATE_LIMIT = 256 * 1024
IDLE_UPLOAD_RATE_LIMIT = 10 * 1024**2


def tail_start(size, width):
    """First byte in the EOF probe region, excluding the opening piece on short files."""
    if width <= 0:
        return size
    cutoff = size - max(2 * width, 2 * 1024**2)
    return cutoff if cutoff > 0 else max(min(width, size), size - 2 * width)


VALID_NETWORK_MODES = frozenset({'auto', 'wifi', 'ethernet'})


def _parse_bool(raw, default):
    if raw is None or str(raw).strip() == '':
        return bool(default)
    low = str(raw).strip().lower()
    if low in ('1', 'true', 'yes', 'on'):
        return True
    if low in ('0', 'false', 'no', 'off'):
        return False
    raise ValueError(f'Invalid boolean value: {raw!r}')


def _parse_int(raw, default, *, minimum=0, maximum=2**31 - 1):
    if raw is None or str(raw).strip() == '':
        return default
    val = int(str(raw).strip())
    if not (minimum <= val <= maximum):
        raise ValueError(f'Integer out of range [{minimum}, {maximum}]: {val}')
    return val


@lru_cache(maxsize=1)
def _default_route_is_wireless(_second):
    """Inspect Linux /proc/net/route to check whether the lowest-metric default route is wireless."""
    try:
        routes = Path('/proc/net/route').read_text(errors='replace')
    except OSError:
        return False
    defaults = []
    for line in routes.splitlines():
        fields = line.split()
        if len(fields) < 8 or fields[1] != '00000000' or fields[7] != '00000000':
            continue
        try:
            if int(fields[3], 16) & 1:  # RTF_UP
                defaults.append((int(fields[6]), fields[0]))
        except ValueError:
            continue
    if not defaults:
        return False
    _, iface = min(defaults)
    return (Path('/sys/class/net') / iface / 'wireless').exists()


def detect_wireless_host(network_mode='auto'):
    """Return True when the active network profile should use Wi-Fi anti-bufferbloat limits."""
    mode = (network_mode or 'auto').strip().lower()
    if mode == 'wifi':
        return True
    if mode == 'ethernet':
        return False
    if mode != 'auto':
        raise ValueError(f'Invalid network_mode {network_mode!r}; expected auto, wifi, or ethernet')
    # Bound /proc reads to once per second without pinning the daemon to its boot interface.
    return _default_route_is_wireless(int(time.monotonic()))


def compute_stream_dl_limit(
    *,
    wireless=False,
    idle_dl_limit=None,
    streaming=False,
    opening=False,
    buffering=False,
    bps=0,
    lead_seconds=None,
    tail_pending=False,
    concurrent_opening=False,
    attach_yield=False,
):
    """Compute an anti-bufferbloat download rate cap in bytes/s (0 = unlimited).

    On Wi-Fi, an unthrottled swarm download can push local RTT above 200 ms and starve
    concurrent playback readers. During cold opens (opening=True), allow PLAY_BUFFER_DL_LIMIT
    so initial buffering completes quickly, then build a runway (lead_seconds) and settle at
    PLAY_DL_LIMIT or 1.25x-1.8x the media bitrate, whichever is higher.
    """
    if idle_dl_limit is None:
        idle_cap = WIFI_IDLE_DL_LIMIT if wireless else 0
    else:
        idle_cap = max(0, int(idle_dl_limit))

    if not streaming:
        return idle_cap

    rate = max(0.0, float(bps or 0))
    if attach_yield and wireless:
        return max(1_500_000, math.ceil(1.25 * rate))
    if opening:
        return max(PLAY_BUFFER_DL_LIMIT, math.ceil(1.5 * rate))
    if concurrent_opening or tail_pending:
        return max(PLAY_CONCURRENT_BUFFER_DL_LIMIT, math.ceil(1.5 * rate))
    if isinstance(lead_seconds, (int, float)):
        if lead_seconds < 20 or (buffering and lead_seconds < 60):
            return max(PLAY_CONCURRENT_BUFFER_DL_LIMIT, math.ceil(1.5 * rate))
        return max(PLAY_DL_LIMIT, math.ceil((1.25 if lead_seconds >= 180 else 1.8) * rate))
    base = PLAY_BUFFER_DL_LIMIT if buffering else PLAY_DL_LIMIT
    return max(base, math.ceil(1.5 * rate))


@dataclass(frozen=True)
class Config:
    """Runtime configuration for the spectre-lt daemon, ledger, and RPC client."""

    state_dir: Path
    data_dir: Path
    stream_tmp_dir: Path
    sock_path: Path
    port: int = DEFAULT_PORT
    listen_interfaces: str | None = None
    network_mode: str = 'auto'
    enable_dht: bool = True
    enable_lsd: bool = False
    private_only: bool = False
    idle_dl_limit: int | None = None
    play_upload_limit: int = PLAY_UPLOAD_RATE_LIMIT
    idle_upload_limit: int = IDLE_UPLOAD_RATE_LIMIT
    native_scheduler: bool = True  # used where it has been built, see build_native.py
    kill_switch: bool = True
    wifi_connections: int = 180
    wifi_torrent_connections: int = 40

    def __post_init__(self):
        mode = (self.network_mode or 'auto').strip().lower()
        if mode not in VALID_NETWORK_MODES:
            raise ValueError(f'Invalid SPECTRE_LT_NETWORK_MODE {self.network_mode!r}; expected auto|wifi|ethernet')
        object.__setattr__(self, 'network_mode', mode)
        object.__setattr__(self, 'state_dir', Path(self.state_dir))
        object.__setattr__(self, 'data_dir', Path(self.data_dir))
        object.__setattr__(self, 'stream_tmp_dir', Path(self.stream_tmp_dir))
        object.__setattr__(self, 'sock_path', Path(self.sock_path))
        object.__setattr__(self, 'kill_switch', _parse_bool(self.kill_switch, True) if isinstance(self.kill_switch, str) else bool(self.kill_switch))
        if not (0 <= int(self.port) <= 65535):
            raise ValueError(f'Invalid port: {self.port}')
        for attr in ('wifi_connections', 'wifi_torrent_connections'):
            raw_val = getattr(self, attr)
            if raw_val is None or isinstance(raw_val, bool):
                raise ValueError(f'Invalid {attr}: {raw_val!r}')
            try:
                val = int(raw_val)
            except (TypeError, ValueError) as exc:
                raise ValueError(f'Invalid {attr}: {raw_val!r}') from exc
            if not (2 <= val <= 2**31 - 1):
                raise ValueError(f'Invalid {attr}: {val}')
            object.__setattr__(self, attr, val)

    @classmethod
    def from_env(cls, env=None):
        src = os.environ if env is None else env
        home = Path.home()
        default_state = home / '.local' / 'state' / 'spectre-lt'
        default_data = home / '.local' / 'share' / 'spectre-lt' / 'downloads'

        state_dir = Path(src.get('SPECTRE_LT_STATE_DIR') or default_state).expanduser()
        data_dir = Path(src.get('SPECTRE_LT_DATA_DIR') or default_data).expanduser()
        stream_tmp_raw = src.get('SPECTRE_LT_STREAM_TMP_DIR')
        stream_tmp_dir = (
            Path(stream_tmp_raw).expanduser()
            if stream_tmp_raw
            else state_dir / 'stream-tmp'
        )
        sock_raw = src.get('SPECTRE_LT_SOCK')
        sock_path = Path(sock_raw).expanduser() if sock_raw else state_dir / 'ctl.sock'
        port = _parse_int(src.get('SPECTRE_LT_PORT'), DEFAULT_PORT, minimum=0, maximum=65535)
        listen_ifaces = (src.get('SPECTRE_LT_LISTEN_INTERFACES') or '').strip() or None
        network_mode = (src.get('SPECTRE_LT_NETWORK_MODE') or 'auto').strip().lower()
        enable_dht = _parse_bool(src.get('SPECTRE_LT_ENABLE_DHT'), True)
        enable_lsd = _parse_bool(src.get('SPECTRE_LT_ENABLE_LSD'), False)
        private_only = _parse_bool(src.get('SPECTRE_LT_PRIVATE_ONLY'), False)
        idle_dl_raw = src.get('SPECTRE_LT_IDLE_DL_LIMIT')
        idle_dl_limit = (
            _parse_int(idle_dl_raw, None, minimum=0)
            if idle_dl_raw is not None and str(idle_dl_raw).strip() != ''
            else None
        )
        play_up = _parse_int(src.get('SPECTRE_LT_PLAY_UPLOAD_LIMIT'), PLAY_UPLOAD_RATE_LIMIT, minimum=0)
        idle_up = _parse_int(src.get('SPECTRE_LT_IDLE_UPLOAD_LIMIT'), IDLE_UPLOAD_RATE_LIMIT, minimum=0)

        return cls(
            state_dir=state_dir,
            data_dir=data_dir,
            stream_tmp_dir=stream_tmp_dir,
            sock_path=sock_path,
            port=port,
            listen_interfaces=listen_ifaces,
            network_mode=network_mode,
            enable_dht=enable_dht,
            enable_lsd=enable_lsd,
            private_only=private_only,
            idle_dl_limit=idle_dl_limit,
            play_upload_limit=play_up,
            idle_upload_limit=idle_up,
            native_scheduler=_parse_bool(src.get('SPECTRE_LT_NATIVE_SCHEDULER'), True),
            kill_switch=_parse_bool(src.get('SPECTRE_LT_KILL_SWITCH'), True),
            wifi_connections=_parse_int(src.get('SPECTRE_LT_WIFI_CONNECTIONS'), 180, minimum=2),
            wifi_torrent_connections=_parse_int(src.get('SPECTRE_LT_WIFI_TORRENT_CONNECTIONS'), 40, minimum=2),
        )

    @property
    def db_path(self):
        return self.state_dir / 'ledger.sqlite3'

    @property
    def resume_dir(self):
        return self.state_dir / 'fastresume'

    @property
    def lock_path(self):
        return self.state_dir / 'daemon.lock'

    def is_wireless(self):
        return detect_wireless_host(self.network_mode)

    def effective_idle_dl_limit(self, wireless=None):
        if self.idle_dl_limit is not None:
            return self.idle_dl_limit
        w = self.is_wireless() if wireless is None else bool(wireless)
        return WIFI_IDLE_DL_LIMIT if w else 0

    def ensure_dirs(self):
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.state_dir, 0o700)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.stream_tmp_dir.mkdir(parents=True, exist_ok=True)
        self.resume_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.resume_dir, 0o700)
        self.sock_path.parent.mkdir(parents=True, exist_ok=True)
