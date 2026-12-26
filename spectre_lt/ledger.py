"""Write-ahead SQLite ownership ledger, atomic fastresume storage, and Unix-socket RPC client.

Intentionally imports NO libtorrent so clients, HTTP bridges, and management scripts
can inspect ownership and speak to the spectre-lt daemon without python3-libtorrent installed.
"""
import contextlib
import fcntl
import json
import logging
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
import urllib.parse
import uuid

from spectre_lt.config import Config
from spectre_lt import torrent_id

log = logging.getLogger('spectre_lt.ledger')

STATES = ('CLAIMED', 'LT_ACTIVE', 'LT_SEEDING', 'ABANDONING')
ACTIVE_STATES = ('CLAIMED', 'LT_ACTIVE')
PERSISTENT_STATES = ('LT_ACTIVE', 'LT_SEEDING')
_ALLOWED_TRANSITIONS = {
    'CLAIMED': {'LT_ACTIVE', 'LT_SEEDING', 'ABANDONING'},
    'LT_ACTIVE': {'LT_SEEDING', 'ABANDONING'},
    'LT_SEEDING': {'LT_ACTIVE'},
    'ABANDONING': set(),
}
_META_COLS = (
    'hash, ids, state, save_path, intent, file_index, selected_files_json, '
    'selected_sizes_json, cap_bytes, file_size, is_pack, boot, '
    'key_json, meta_json, updated_at'
)

_initialized = set()
_schema_lock = threading.Lock()
_schema_tls = threading.local()
_BOOT_FALLBACK = uuid.uuid4().hex
_CLIENT_REJECT_KEYWORDS = (
    'client not allowed',
    'client is not',
    'banned client',
    'unauthorized client',
    'unregistered client',
    'unsupported client',
    'whitelist',
    'blacklisted',
    'user-agent',
    'peer_id',
    'libtorrent',
)


def boot_id():
    """Return the kernel boot UUID on Linux, or a process-local fallback UUID."""
    try:
        return Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    except OSError:
        return _BOOT_FALLBACK


CLIENT_REFUSAL_SECONDS = 24 * 3600


def is_client_rejection(message):
    """Return True when a tracker error string indicates client-fingerprint rejection."""
    low = str(message or '').lower()
    return any(k in low for k in _CLIENT_REJECT_KEYWORDS)


def tracker_host(url):
    """Extract lowercase hostname from a tracker announce URL."""
    try:
        return (urllib.parse.urlparse(str(url or '')).hostname or '').lower()
    except Exception:
        return ''


def _is_multi_video_metainfo(raw):
    if not raw:
        return False
    try:
        return torrent_id.inspect(raw)['video_count'] > 1
    except Exception:
        return False


def _decode_row(row):
    if row is None:
        return None
    d = dict(row)
    d['ids'] = json.loads(d.get('ids') or '[]')
    d['key'] = json.loads(d.get('key_json') or '[]')
    d['meta'] = json.loads(d.get('meta_json') or '{}')
    sel = json.loads(d.get('selected_files_json') or '[]')
    if not sel:
        sel = [int(d.get('file_index') or 0)]
    d['selected_files'] = sorted({int(x) for x in sel if isinstance(x, int) or str(x).isdigit()})
    raw_sizes = json.loads(d.get('selected_sizes_json') or '{}')
    d['selected_sizes'] = (
        {
            int(k): int(v)
            for k, v in raw_sizes.items()
            if (isinstance(k, int) or str(k).isdigit()) and isinstance(v, (int, float)) and int(v) > 0
        }
        if isinstance(raw_sizes, dict)
        else {}
    )
    d['is_pack'] = bool(d.get('is_pack'))
    return d


class Ledger:
    """Durable SQLite state machine + atomic fastresume persistence for spectre-lt."""

    def __init__(self, config=None):
        self.config = config if config is not None else Config.from_env()

    @property
    def db_path(self):
        return self.config.db_path

    @property
    def downloads_root(self):
        return self.config.data_dir

    @property
    def stream_tmp_root(self):
        return self.config.stream_tmp_dir

    @property
    def resume_dir(self):
        return self.config.resume_dir

    def _ensure_schema(self, conn, identity):
        if identity in _initialized:
            return
        with self.lock('schema'), _schema_lock:
            if identity in _initialized:
                return
            conn.execute('PRAGMA journal_mode=WAL')
            conn.executescript(
                '''
                CREATE TABLE IF NOT EXISTS lt_owner (
                    hash TEXT PRIMARY KEY,
                    ids TEXT NOT NULL,
                    state TEXT NOT NULL,
                    torrent BLOB NOT NULL,
                    save_path TEXT NOT NULL,
                    intent TEXT NOT NULL,
                    file_index INTEGER NOT NULL DEFAULT 0,
                    selected_files_json TEXT NOT NULL DEFAULT '[]',
                    selected_sizes_json TEXT NOT NULL DEFAULT '{}',
                    cap_bytes INTEGER NOT NULL DEFAULT 0,
                    file_size INTEGER NOT NULL DEFAULT 0,
                    is_pack INTEGER NOT NULL DEFAULT 0,
                    boot TEXT NOT NULL,
                    key_json TEXT NOT NULL DEFAULT '[]',
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS lt_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_lt_owner_state ON lt_owner(state);
                CREATE INDEX IF NOT EXISTS idx_lt_owner_key ON lt_owner(key_json);
                '''
            )
            self._extend_schema(conn)
            conn.commit()
            _initialized.add(identity)

    def _extend_schema(self, conn):
        """Hook for subclasses adding columns or tables inside the schema file lock.

        Runs while both ``self.lock('schema')`` and ``_schema_lock`` are held:
        subclasses must operate on ``conn`` directly and never call ``self.db()``.
        """

    @contextlib.contextmanager
    def db(self):
        self.config.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.config.state_dir, 0o700)
        path = self.db_path.resolve()
        if not path.exists():
            fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        os.chmod(path, 0o600)
        with contextlib.closing(sqlite3.connect(path, timeout=15)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA busy_timeout=15000')
            conn.execute('PRAGMA synchronous=NORMAL')
            self._ensure_schema(conn, str(path))
            for suffix in ('-wal', '-shm'):
                sidecar = Path(f'{path}{suffix}')
                if sidecar.exists() and not sidecar.is_symlink():
                    try:
                        os.chmod(sidecar, 0o600)
                    except OSError:
                        pass
            yield conn
            conn.commit()

    @contextlib.contextmanager
    def lock(self, name='submit', *, blocking=True):
        self.config.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.config.state_dir, 0o700)
        lock_path = (self.config.state_dir / f'{name}.lock').resolve()
        held = None
        if name == 'schema':
            held = getattr(_schema_tls, 'held', None)
            if held is None:
                held = _schema_tls.held = set()
            if lock_path in held:
                yield
                return
        with open(lock_path, 'a') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            if held is not None:
                held.add(lock_path)
            try:
                yield
            finally:
                if held is not None:
                    held.discard(lock_path)
                fcntl.flock(stream, fcntl.LOCK_UN)

    # --- Path validation & containment ---

    def resume_path(self, infohash):
        h = (infohash or '').lower()
        if not torrent_id.is_valid_hash(h):
            raise ValueError('Invalid infohash')
        return self.resume_dir / f'{h}.fastresume'

    def write_resume_atomic(self, infohash, data):
        """Write libtorrent fastresume bytes atomically (0600, fsync, replace)."""
        path = self.resume_path(infohash)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix='.fr-', suffix='.tmp', dir=str(path.parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, 'wb') as f:
                f.write(bytes(data))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, path)
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        return path

    def read_resume(self, infohash):
        try:
            p = self.resume_path(infohash)
            if p.is_file():
                return p.read_bytes()
        except (OSError, ValueError):
            pass
        return None

    def delete_resume(self, infohash):
        try:
            self.resume_path(infohash).unlink(missing_ok=True)
        except (OSError, ValueError):
            pass

    def safe_tmp_path(self, infohash):
        h = (infohash or '').lower()
        if not torrent_id.is_valid_hash(h):
            raise ValueError('Invalid infohash')
        root = self.stream_tmp_root.resolve()
        target = (root / h).resolve()
        if root not in target.parents:
            raise ValueError('Invalid stream-tmp target path')
        return target

    def safe_download_path(self, infohash):
        h = (infohash or '').lower()
        if not torrent_id.is_valid_hash(h):
            raise ValueError('Invalid infohash')
        root = self.downloads_root.resolve()
        target = (root / h).resolve()
        if root not in target.parents:
            raise ValueError('Invalid download target path')
        return target

    def validate_save_path(self, path):
        p = Path(path).resolve()
        dl = self.downloads_root.resolve()
        st = self.stream_tmp_root.resolve()
        if p == dl or dl in p.parents or st in p.parents:
            return p
        raise ValueError('Save path escapes configured data_dir and stream_tmp_dir')

    def safe_rmtree_tmp(self, save_path):
        if not save_path:
            return
        try:
            root = self.stream_tmp_root.resolve()
            target = Path(save_path).resolve()
            if root in target.parents and target.exists():
                shutil.rmtree(target, ignore_errors=True)
        except OSError:
            pass

    # --- Per-tracker rejection kill switch metadata ---

    @staticmethod
    def _kill_key(host=None):
        host = (host or '').strip().lower()
        return f'kill_switch:{host}' if host else 'kill_switch'

    def kill_switches(self):
        """The refusals in force, the newest first. That of a tracker ends after a day, or when it is cleared."""
        if not getattr(self.config, 'kill_switch', True):
            return []
        found = []
        with self.db() as c:
            rows = c.execute("SELECT key, value, updated_at FROM lt_meta WHERE key='kill_switch' OR key LIKE 'kill_switch:%' "
                             'ORDER BY updated_at DESC').fetchall()
        for row in rows:
            host = row['key'].partition(':')[2]
            if host and row['updated_at'] < time.time() - CLIENT_REFUSAL_SECONDS:
                continue
            try:
                data = json.loads(row['value'])
            except (TypeError, ValueError):
                data = {'reason': str(row['value'])}
            if not isinstance(data, dict):
                data = {'reason': str(data)}
            data.setdefault('at', row['updated_at'])
            found.append({**data, 'host': host})
        return found

    def kill_switch(self, host=None):
        host = (host or '').strip().lower()
        return next((refusal for refusal in self.kill_switches() if refusal['host'] == host), None)

    def set_kill_switch(self, reason, *, host=None):
        if not getattr(self.config, 'kill_switch', True):
            log.error('Tracker refused this client%s: %s', f' ({host})' if host else '', str(reason)[:200])
            return
        now = time.time()
        payload = json.dumps(
            {'reason': str(reason or 'tracker client rejection')[:300], 'at': now, 'host': host or ''}
        )
        with self.db() as c:
            c.execute(
                'INSERT OR REPLACE INTO lt_meta(key, value, updated_at) VALUES (?, ?, ?)',
                (self._kill_key(host), payload, now),
            )
        log.error('Tracker kill switch armed%s: %s', f' ({host})' if host else '', str(reason)[:200])

    def clear_kill_switch(self, host=None):
        with self.db() as c:
            if host:
                c.execute('DELETE FROM lt_meta WHERE key=?', (self._kill_key(host),))
            else:
                c.execute("DELETE FROM lt_meta WHERE key='kill_switch' OR key LIKE 'kill_switch:%'")

    # --- Ownership queries & mutations ---

    def owner_state(self, infohash):
        """Exact primary-key state lookup without an alias scan."""
        h = (infohash or '').lower()
        if not h:
            return None
        with self.db() as c:
            row = c.execute('SELECT state FROM lt_owner WHERE hash=?', (h,)).fetchone()
            return row['state'] if row else None

    def get_owner(self, infohash, *, include_torrent=False):
        h = (infohash or '').lower()
        if not h:
            return None
        cols = '*' if include_torrent else _META_COLS
        with self.db() as c:
            row = c.execute(f'SELECT {cols} FROM lt_owner WHERE hash=?', (h,)).fetchone()
            if row:
                return _decode_row(row)
            for row in c.execute(f'SELECT {cols} FROM lt_owner').fetchall():
                ids = json.loads(row['ids'] or '[]')
                if h in ids:
                    return _decode_row(row)
        return None

    def get_torrent_blob(self, infohash):
        h = (infohash or '').lower()
        if not h:
            return None
        with self.db() as c:
            row = c.execute('SELECT torrent FROM lt_owner WHERE hash=?', (h,)).fetchone()
            return bytes(row['torrent']) if row and row['torrent'] else None

    def owned_any(self, ids, *, states=None):
        want = {str(h).lower() for h in (ids or ()) if h}
        if not want:
            return None
        with self.db() as c:
            h_marks = ','.join('?' for _ in want)
            if states:
                s_marks = ','.join('?' for _ in states)
                hit = c.execute(
                    f'SELECT {_META_COLS} FROM lt_owner WHERE hash IN ({h_marks}) AND state IN ({s_marks}) LIMIT 1',
                    tuple(want) + tuple(states),
                ).fetchone()
            else:
                hit = c.execute(
                    f'SELECT {_META_COLS} FROM lt_owner WHERE hash IN ({h_marks}) LIMIT 1',
                    tuple(want),
                ).fetchone()
            if hit:
                return _decode_row(hit)
            if states:
                marks = ','.join('?' for _ in states)
                rows = c.execute(
                    f'SELECT {_META_COLS} FROM lt_owner WHERE state IN ({marks})', tuple(states)
                ).fetchall()
            else:
                rows = c.execute(f'SELECT {_META_COLS} FROM lt_owner').fetchall()
            for row in rows:
                row_ids = {row['hash'].lower()} | {str(x).lower() for x in json.loads(row['ids'] or '[]')}
                if want & row_ids:
                    return _decode_row(row)
        return None

    def owned_by_key(self, key):
        target_json = json.dumps(list(key))
        with self.db() as c:
            row = c.execute(
                f'SELECT {_META_COLS} FROM lt_owner WHERE key_json=? ORDER BY updated_at DESC LIMIT 1',
                (target_json,),
            ).fetchone()
            return _decode_row(row) if row else None

    def list_owners(self, states=None, *, include_torrent=False):
        cols = '*' if include_torrent else _META_COLS
        with self.db() as c:
            if states:
                marks = ','.join('?' for _ in states)
                rows = c.execute(
                    f'SELECT {cols} FROM lt_owner WHERE state IN ({marks}) ORDER BY updated_at',
                    tuple(states),
                ).fetchall()
            else:
                rows = c.execute(f'SELECT {cols} FROM lt_owner ORDER BY updated_at').fetchall()
            return [_decode_row(r) for r in rows]

    def pending_bytes(self, *, states=ACTIVE_STATES, exclude_hashes=None):
        """Return total disk bytes reserved by in-flight non-seeding streams and prebuffers."""
        excl = {str(x).lower() for x in (exclude_hashes or ()) if x}
        total = 0
        for row in self.list_owners(states):
            if excl:
                row_ids = {str(row.get('hash') or '').lower()} | {str(x).lower() for x in (row.get('ids') or ())}
                if row_ids & excl:
                    continue
            sizes = row.get('selected_sizes') or {}
            sel_total = sum(int(sizes[i]) for i in row.get('selected_files', []) if i in sizes)
            base_size = max(sel_total, int(row.get('file_size') or 0))
            if row['intent'] == 'prebuffer' and row['cap_bytes'] > 0:
                total += min(base_size or int(row['cap_bytes']), int(row['cap_bytes']))
            else:
                total += max(0, base_size)
        return total

    def claim(
        self,
        infohash,
        ids,
        raw_torrent,
        *,
        intent='play',
        file_index=0,
        cap_bytes=0,
        file_size=0,
        key=(),
        meta=None,
        save_path=None,
        is_pack=None,
    ):
        """Insert a CLAIMED write-ahead ownership row."""
        h = (infohash or '').lower()
        if not torrent_id.is_valid_hash(h):
            raise ValueError('Invalid infohash')
        if intent not in ('play', 'prebuffer', 'manual'):
            raise ValueError(f'Invalid intent: {intent!r}')
        if not isinstance(raw_torrent, (bytes, bytearray)):
            raise ValueError('raw_torrent must be bytes')
        raw_bytes = bytes(raw_torrent)
        norm_ids = list(
            dict.fromkeys([h] + [str(x).lower() for x in (ids or ()) if torrent_id.is_valid_hash(str(x).lower())])
        )
        if save_path is not None:
            resolved_save = str(self.validate_save_path(save_path))
        elif intent == 'prebuffer':
            resolved_save = str(self.safe_tmp_path(h))
        else:
            resolved_save = str(self.safe_download_path(h))
        pack_flag = int(_is_multi_video_metainfo(raw_bytes)) if is_pack is None else int(bool(is_pack))
        fidx = int(file_index)
        fsize = max(0, int(file_size or 0))
        sizes = {str(fidx): fsize} if fsize > 0 else {}
        now = time.time()
        with self.db() as c:
            c.execute('BEGIN IMMEDIATE')
            for row in c.execute('SELECT hash, ids FROM lt_owner').fetchall():
                existing = {row['hash'].lower()} | {str(x).lower() for x in json.loads(row['ids'] or '[]')}
                if set(norm_ids) & existing:
                    raise ValueError('Torrent is already owned by spectre-lt')
            c.execute(
                '''INSERT INTO lt_owner
                (hash, ids, state, torrent, save_path, intent, file_index, selected_files_json,
                 selected_sizes_json, cap_bytes, file_size, is_pack, boot,
                 key_json, meta_json, updated_at)
                VALUES (?, ?, 'CLAIMED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (
                    h,
                    json.dumps(norm_ids),
                    sqlite3.Binary(raw_bytes),
                    resolved_save,
                    intent,
                    fidx,
                    json.dumps([fidx]),
                    json.dumps(sizes),
                    max(0, int(cap_bytes or 0)),
                    fsize,
                    pack_flag,
                    boot_id(),
                    json.dumps(list(key)),
                    json.dumps(meta or {}),
                    now,
                ),
            )
            return _decode_row(c.execute(f'SELECT {_META_COLS} FROM lt_owner WHERE hash=?', (h,)).fetchone())

    def register_permanent(
        self,
        infohash,
        ids,
        raw_torrent,
        *,
        save_path,
        state='LT_SEEDING',
        intent='play',
        file_index=0,
        selected_files=None,
        selected_sizes=None,
        file_size=0,
        is_pack=None,
        key=(),
        meta=None,
    ):
        """Idempotently register a persistent torrent (manual add or fastresume import)."""
        h = (infohash or '').lower()
        if not torrent_id.is_valid_hash(h):
            raise ValueError('Invalid infohash')
        if state not in PERSISTENT_STATES:
            raise ValueError(f'Invalid persistent state: {state!r}')
        norm_ids = list(
            dict.fromkeys([h] + [str(x).lower() for x in (ids or ()) if torrent_id.is_valid_hash(str(x).lower())])
        )
        resolved_save = str(self.validate_save_path(save_path))
        raw_bytes = bytes(raw_torrent) if raw_torrent else b''
        pack_flag = int(_is_multi_video_metainfo(raw_bytes)) if (is_pack is None and raw_bytes) else int(bool(is_pack))
        fidx = int(file_index)
        sel = sorted({int(x) for x in (selected_files if selected_files is not None else [fidx])})
        if not sel:
            sel = [fidx]
        sizes = {str(int(k)): int(v) for k, v in (selected_sizes or {}).items() if int(v) > 0}
        fsize = max(0, int(file_size or 0))
        if fsize > 0 and str(fidx) not in sizes:
            sizes[str(fidx)] = fsize
        now = time.time()
        with self.db() as c:
            c.execute('BEGIN IMMEDIATE')
            for row in c.execute("SELECT hash, ids FROM lt_owner WHERE state IN ('CLAIMED', 'ABANDONING')").fetchall():
                existing = {row['hash'].lower()} | {str(x).lower() for x in json.loads(row['ids'] or '[]')}
                if set(norm_ids) & existing:
                    raise ValueError('Torrent is already owned by spectre-lt')
            c.execute(
                '''INSERT OR REPLACE INTO lt_owner
                (hash, ids, state, torrent, save_path, intent, file_index, selected_files_json,
                 selected_sizes_json, cap_bytes, file_size, is_pack, boot,
                 key_json, meta_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)''',
                (
                    h,
                    json.dumps(norm_ids),
                    state,
                    sqlite3.Binary(raw_bytes),
                    resolved_save,
                    intent,
                    fidx,
                    json.dumps(sel),
                    json.dumps(sizes),
                    fsize,
                    pack_flag,
                    boot_id(),
                    json.dumps(list(key)),
                    json.dumps(meta or {}),
                    now,
                ),
            )
            return _decode_row(c.execute(f'SELECT {_META_COLS} FROM lt_owner WHERE hash=?', (h,)).fetchone())

    def update_save_path(self, infohash, new_save_path):
        h = (infohash or '').lower()
        resolved = str(self.validate_save_path(new_save_path))
        with self.db() as c:
            c.execute('UPDATE lt_owner SET save_path=?, updated_at=? WHERE hash=?', (resolved, time.time(), h))

    def update_torrent_blob(
        self, infohash, raw_torrent, *, file_index, selected_sizes, ids=None, expected_claimed=None
    ):
        """What a magnet link has led to, and the files that are wanted of it: the size of each by its number."""
        h = (infohash or '').lower()
        if not raw_torrent:
            return False
        raw = bytes(raw_torrent)
        sizes = {int(number): max(0, int(size)) for number, size in selected_sizes.items()}
        with self.db() as c:
            if expected_claimed is not None:
                exp_save, exp_intent, exp_ts = expected_claimed
                cur = c.execute(
                    "UPDATE lt_owner SET torrent=?, is_pack=?, file_index=?, selected_files_json=?, "
                    "selected_sizes_json=?, file_size=?, updated_at=? "
                    "WHERE hash=? AND state='CLAIMED' AND save_path=? AND intent=? AND updated_at=?",
                    (sqlite3.Binary(raw), int(_is_multi_video_metainfo(raw)), int(file_index), json.dumps(sorted(sizes)),
                     json.dumps({str(number): size for number, size in sizes.items() if size}),
                     max(sizes.values(), default=0), time.time(), h, exp_save, exp_intent, exp_ts),
                )
                return cur.rowcount == 1
            if ids:
                c.execute('BEGIN IMMEDIATE')
                row = c.execute('SELECT ids FROM lt_owner WHERE hash=?', (h,)).fetchone()
                if not row:
                    return False
                cur_ids = [str(x).lower() for x in json.loads(row['ids'] or '[]')]
                merged = list(dict.fromkeys(
                    [h] + cur_ids + [str(x).lower() for x in ids if torrent_id.is_valid_hash(str(x).lower())]
                ))
                c.execute(
                    'UPDATE lt_owner SET ids=?, torrent=?, is_pack=?, file_index=?, selected_files_json=?, '
                    'selected_sizes_json=?, file_size=?, updated_at=? WHERE hash=?',
                    (json.dumps(merged), sqlite3.Binary(raw), int(_is_multi_video_metainfo(raw)), int(file_index),
                     json.dumps(sorted(sizes)), json.dumps({str(number): size for number, size in sizes.items() if size}),
                     max(sizes.values(), default=0), time.time(), h),
                )
                return True
            else:
                c.execute(
                    'UPDATE lt_owner SET torrent=?, is_pack=?, file_index=?, selected_files_json=?, selected_sizes_json=?, file_size=?, '
                    'updated_at=? WHERE hash=?',
                    (sqlite3.Binary(raw), int(_is_multi_video_metainfo(raw)), int(file_index), json.dumps(sorted(sizes)),
                     json.dumps({str(number): size for number, size in sizes.items() if size}), max(sizes.values(), default=0), time.time(), h),
                )
                return True

    def transition(self, infohash, expected_states, new_state, *, intent=None, cap_bytes=None):
        """Execute an atomic state machine transition."""
        h = (infohash or '').lower()
        if new_state not in STATES:
            raise ValueError(f'Invalid state: {new_state!r}')
        if isinstance(expected_states, str):
            expected_states = (expected_states,)
        with self.db() as c:
            c.execute('BEGIN IMMEDIATE')
            row = c.execute(f'SELECT {_META_COLS} FROM lt_owner WHERE hash=?', (h,)).fetchone()
            if not row:
                return None
            cur = row['state']
            if cur not in expected_states:
                return None
            if new_state != cur and new_state not in _ALLOWED_TRANSITIONS.get(cur, set()):
                raise ValueError(f'Illegal state transition {cur} -> {new_state}')
            if new_state == 'ABANDONING' and (intent or row['intent']) != 'prebuffer' and cur != 'CLAIMED':
                raise ValueError('Only prebuffer or unstarted CLAIMED rows may enter ABANDONING')
            new_intent = intent if intent is not None else row['intent']
            new_cap = row['cap_bytes'] if cap_bytes is None else max(0, int(cap_bytes))
            c.execute(
                'UPDATE lt_owner SET state=?, intent=?, cap_bytes=?, updated_at=? WHERE hash=?',
                (new_state, new_intent, new_cap, time.time(), h),
            )
            return _decode_row(c.execute(f'SELECT {_META_COLS} FROM lt_owner WHERE hash=?', (h,)).fetchone())

    def promote_to_play(self, infohash, *, file_index=None, file_size=None, key=None, replace_prebuffer=False):
        """Promote a prebuffer row to play (and record any newly selected file) before widening priorities."""
        return self.record_selected_file(
            infohash,
            file_index,
            intent='play',
            file_size=file_size or 0,
            key=key,
            replace_prebuffer=replace_prebuffer,
        )

    def record_selected_file(
        self,
        infohash,
        file_index=None,
        *,
        intent='play',
        file_size=0,
        key=None,
        replace_prebuffer=False,
    ):
        """Add file_index to selected_files_json and promote row to play when requested."""
        h = (infohash or '').lower()
        with self.db() as c:
            c.execute('BEGIN IMMEDIATE')
            row = c.execute(f'SELECT {_META_COLS} FROM lt_owner WHERE hash=?', (h,)).fetchone()
            if not row or row['state'] not in ('CLAIMED', 'LT_ACTIVE', 'LT_SEEDING'):
                return None
            was_prebuffer = row['intent'] == 'prebuffer'
            old_fidx = int(row['file_index'] or 0)
            fidx = old_fidx if file_index is None else int(file_index)
            sel = set(json.loads(row['selected_files_json'] or '[]') or [old_fidx])
            sizes = json.loads(row['selected_sizes_json'] or '{}')
            if not isinstance(sizes, dict):
                sizes = {}
            if was_prebuffer and replace_prebuffer and intent == 'play' and file_index is not None and fidx != old_fidx:
                sel = {fidx}
                sizes = {}
            else:
                sel.add(fidx)
            if file_size is not None and int(file_size or 0) > 0:
                sizes[str(fidx)] = int(file_size)
            new_intent = 'play' if (row['intent'] == 'play' or intent == 'play') else row['intent']
            new_cap = 0 if new_intent == 'play' else row['cap_bytes']
            new_size = max(int(row['file_size'] or 0), int(file_size or 0))
            new_state = 'LT_ACTIVE' if (row['state'] == 'LT_SEEDING' and intent == 'play') else row['state']
            kjson = json.dumps(list(key)) if key else row['key_json']
            c.execute(  # What is fetched ahead does not become what is watched.
                'UPDATE lt_owner SET state=?, intent=?, cap_bytes=?, file_index=?, '
                'selected_files_json=?, selected_sizes_json=?, file_size=?, key_json=?, updated_at=? WHERE hash=?',
                (
                    new_state,
                    new_intent,
                    new_cap,
                    fidx if intent == 'play' or was_prebuffer else old_fidx,
                    json.dumps(sorted(sel)),
                    json.dumps(sizes),
                    new_size,
                    kjson,
                    time.time(),
                    h,
                ),
            )
            return _decode_row(c.execute(f'SELECT {_META_COLS} FROM lt_owner WHERE hash=?', (h,)).fetchone())

    def set_selected_files(self, infohash, selected_files, *, selected_sizes=None):
        """Overwrite selected_files_json after file priority changes."""
        h = (infohash or '').lower()
        sel = sorted({int(x) for x in selected_files})
        with self.db() as c:
            c.execute('BEGIN IMMEDIATE')
            row = c.execute(f'SELECT {_META_COLS} FROM lt_owner WHERE hash=?', (h,)).fetchone()
            if not row:
                return None
            sizes = json.loads(row['selected_sizes_json'] or '{}')
            if not isinstance(sizes, dict):
                sizes = {}
            if selected_sizes:
                for k, v in selected_sizes.items():
                    if int(v) > 0:
                        sizes[str(int(k))] = int(v)
            sizes = {k: v for k, v in sizes.items() if int(k) in sel}
            fidx = sel[0] if sel and int(row['file_index']) not in sel else int(row['file_index'])
            c.execute(
                'UPDATE lt_owner SET file_index=?, selected_files_json=?, selected_sizes_json=?, updated_at=? WHERE hash=?',
                (fidx, json.dumps(sel), json.dumps(sizes), time.time(), h),
            )
            return _decode_row(c.execute(f'SELECT {_META_COLS} FROM lt_owner WHERE hash=?', (h,)).fetchone())

    def delete_owner(self, infohash, *, allowed_states=None):
        h = (infohash or '').lower()
        with self.db() as c:
            c.execute('BEGIN IMMEDIATE')
            row = c.execute('SELECT state FROM lt_owner WHERE hash=?', (h,)).fetchone()
            if not row:
                return False
            if allowed_states and row['state'] not in allowed_states:
                return False
            self.delete_resume(h)  # Before somebody else can claim it and write one.
            c.execute('DELETE FROM lt_owner WHERE hash=?', (h,))
        return True

    def abandon_files(self, row):
        """Delete temporary files for an abandoned prebuffer (or unstarted CLAIMED) and drop its row."""
        h = row['hash']
        self.safe_rmtree_tmp(row.get('save_path'))
        self.delete_owner(h, allowed_states=('CLAIMED', 'ABANDONING'))
        return True

    def prune_empty_stream_tmp(self):
        """Remove empty stream-tmp/<hash> directories no longer referenced by lt_owner."""
        root = self.stream_tmp_root
        if not root.is_dir():
            return 0
        owned = {r['hash'] for r in self.list_owners()}
        removed = 0
        try:
            for child in root.iterdir():
                if child.is_symlink() or not child.is_dir():
                    continue
                if child.name.lower() in owned:
                    continue
                try:
                    if not any(child.iterdir()):
                        child.rmdir()
                        removed += 1
                except OSError:
                    continue
        except OSError:
            pass
        return removed

    def recover_ledger(self, *, engine_dead_lock=True):
        """Replay incomplete lt_owner rows after daemon crash or restart.

        Permanent LT_ACTIVE (play/manual) and LT_SEEDING rows remain in lt_owner so the
        daemon reloads them from fastresume on startup; CLAIMED, ABANDONING, and stale
        prebuffer rows are cleaned up safely.
        """
        lock_stream = None
        if engine_dead_lock:
            self.config.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(self.config.state_dir, 0o700)
            lock_stream = open(self.config.lock_path, 'a')
            try:
                fcntl.flock(lock_stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                lock_stream.close()
                return {'recovered': 0, 'engine_alive': True}
        recovered = 0
        errors = 0
        try:
            rows = self.list_owners()
            if not rows:
                self.prune_empty_stream_tmp()
                return {'recovered': 0, 'engine_alive': not engine_dead_lock}
            try:
                with self.lock('submit', blocking=not engine_dead_lock):
                    for row in self.list_owners():
                        h = row['hash']
                        st = row['state']
                        try:
                            if st in ('CLAIMED', 'ABANDONING'):
                                self.abandon_files(row)
                                recovered += 1
                            elif st == 'LT_ACTIVE' and row['intent'] == 'prebuffer':
                                updated = self.transition(h, ('LT_ACTIVE',), 'ABANDONING')
                                if updated:
                                    self.abandon_files(updated)
                                    recovered += 1
                        except Exception as exc:
                            errors += 1
                            log.warning('Ledger recovery deferred for %s (%s): %s', h[:8], st, type(exc).__name__)
            except BlockingIOError:
                return {'recovered': recovered, 'deferred': True, 'engine_alive': not engine_dead_lock}
            self.prune_empty_stream_tmp()
            return {'recovered': recovered, 'errors': errors, 'engine_alive': not engine_dead_lock}
        finally:
            if lock_stream is not None:
                try:
                    fcntl.flock(lock_stream, fcntl.LOCK_UN)
                finally:
                    lock_stream.close()


class LtUnavailable(OSError):
    """Raised when the spectre-lt Unix-socket daemon cannot be reached."""


MAX_BINARY_FRAME_BYTES = 32 * 1024 * 1024
MAX_RPC_RESPONSE_BYTES = 64 * 1024 * 1024
_ALLOWED_BIN_FIELDS = frozenset({'ram_bytes', 'shared_bytes'})


class RpcClient:
    """Newline-delimited JSON RPC client for the spectre-lt Unix domain socket."""

    supports_binary_ram = True

    def __init__(self, sock_path=None):
        self.sock_path = Path(sock_path) if sock_path is not None else Config.from_env().sock_path

    def call(self, cmd, timeout=5.0, **params):
        """Send one newline-delimited JSON RPC command to spectre-lt."""
        if not self.sock_path.exists():
            raise LtUnavailable(f'spectre-lt socket missing: {self.sock_path}')
        payload = json.dumps({'cmd': cmd, **params}, separators=(',', ':')).encode() + b'\n'
        deadline = time.monotonic() + max(0.01, float(timeout))

        def _remaining():
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError('spectre-lt RPC timed out')
            return rem

        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(_remaining())
            s.connect(str(self.sock_path))
            s.settimeout(_remaining())
            s.sendall(payload)
            buf = bytearray()
            while True:
                s.settimeout(_remaining())
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > MAX_RPC_RESPONSE_BYTES:
                    raise OSError(f'spectre-lt RPC response exceeded {MAX_RPC_RESPONSE_BYTES} byte limit')
                if b'\n' in chunk:
                    break
            if not buf:
                raise LtUnavailable('spectre-lt closed connection without reply')
            nl = buf.find(b'\n')
            line = bytes(buf[:nl]) if nl >= 0 else bytes(buf)
            data = json.loads(line)
            if not isinstance(data, dict):
                raise OSError('Invalid JSON RPC response from spectre-lt')
            if '_bin_len' in data:
                if nl < 0:
                    raise OSError('Malformed binary RPC frame: missing header newline')
                bin_len = data.pop('_bin_len')
                bin_field = data.pop('_bin_field', None)
                if (
                    isinstance(bin_len, bool)
                    or not isinstance(bin_len, int)
                    or bin_len < 0
                    or bin_len > MAX_BINARY_FRAME_BYTES
                ):
                    raise OSError(f'Invalid binary RPC frame length: {bin_len!r}')
                if not isinstance(bin_field, str) or bin_field not in _ALLOWED_BIN_FIELDS:
                    raise OSError(f'Invalid binary RPC frame field: {bin_field!r}')
                rem_len = len(buf) - (nl + 1)
                if rem_len > bin_len:
                    raise OSError('Binary RPC frame exceeded declared length')
                raw = bytearray(bin_len)
                if rem_len:
                    raw[:rem_len] = buf[nl + 1:]
                pos = rem_len
                mv = memoryview(raw)
                try:
                    while pos < bin_len:
                        s.settimeout(_remaining())
                        n = s.recv_into(mv[pos:])
                        if n == 0:
                            raise OSError(f'Truncated binary RPC payload ({pos}/{bin_len} bytes)')
                        pos += n
                finally:
                    mv.release()
                data[bin_field] = raw
            elif '_bin_field' in data:
                raise OSError('Malformed binary RPC frame: missing _bin_len')
            return data
        except (FileNotFoundError, ConnectionRefusedError, ConnectionResetError, BrokenPipeError) as exc:
            raise LtUnavailable(str(exc)) from exc
        finally:
            s.close()

    def healthy(self, timeout=0.5):
        try:
            res = self.call('health', timeout=timeout)
            return bool(res.get('ok'))
        except Exception:
            return False


def rpc(cmd, timeout=5.0, *, sock_path=None, **params):
    """Convenience helper to issue one RPC command to the configured spectre-lt socket."""
    return RpcClient(sock_path=sock_path).call(cmd, timeout=timeout, **params)


def daemon_healthy(timeout=0.5, *, sock_path=None):
    """Return True if the configured spectre-lt daemon responds ok to health."""
    return RpcClient(sock_path=sock_path).healthy(timeout=timeout)
