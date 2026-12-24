"""spectre-lt: libtorrent 2.0 instant-seek BitTorrent streaming daemon and library."""
import importlib

__version__ = '0.6.0'

_EXPORTS = {
    'Config': ('spectre_lt.config', 'Config'),
    'compute_stream_dl_limit': ('spectre_lt.config', 'compute_stream_dl_limit'),
    'detect_wireless_host': ('spectre_lt.config', 'detect_wireless_host'),
    'Ledger': ('spectre_lt.ledger', 'Ledger'),
    'LtUnavailable': ('spectre_lt.ledger', 'LtUnavailable'),
    'RpcClient': ('spectre_lt.ledger', 'RpcClient'),
    'daemon_healthy': ('spectre_lt.ledger', 'daemon_healthy'),
    'rpc': ('spectre_lt.ledger', 'rpc'),
    'HttpRangeBridge': ('spectre_lt.stream', 'HttpRangeBridge'),
    'LtPieceFile': ('spectre_lt.stream', 'LtPieceFile'),
    'parse_byte_range': ('spectre_lt.stream', 'parse_byte_range'),
    'HASH_RE': ('spectre_lt.torrent_id', 'HASH_RE'),
    'identities': ('spectre_lt.torrent_id', 'identities'),
    'inspect': ('spectre_lt.torrent_id', 'inspect'),
    'is_pure_v2': ('spectre_lt.torrent_id', 'is_pure_v2'),
    'is_valid_hash': ('spectre_lt.torrent_id', 'is_valid_hash'),
    'is_video_name': ('spectre_lt.torrent_id', 'is_video_name'),
    'magnet_ids': ('spectre_lt.torrent_id', 'magnet_ids'),
    'metainfo_files': ('spectre_lt.torrent_id', 'metainfo_files'),
    'trackers': ('spectre_lt.torrent_id', 'trackers'),
}

__all__ = ['__version__', *_EXPORTS]


def __getattr__(name):
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
    mod_name, attr_name = target
    mod = importlib.import_module(mod_name)
    val = getattr(mod, attr_name)
    globals()[name] = val
    return val
