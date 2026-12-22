"""Process-wide byte accounting for immutable, independently verified file slices."""
from collections import OrderedDict, deque
from dataclasses import dataclass
import threading
import weakref

STREAM_LIMIT = 16 * 1024**2
GLOBAL_LIMIT = 64 * 1024**2


@dataclass
class _Entry:
    data: bytes
    pins: int = 0
    retired: bool = False


@dataclass
class WaitingSlice:
    data: bytes | memoryview | None = None
    pinned: bool = False


class VerifiedRAM:
    """Byte-bounded LRU. A response pins its entry until it owns the encoded slice."""

    # Never take a torrent condition while holding the accounting lock.
    _lock = threading.Lock()
    _lru = OrderedDict()
    _total = 0
    _dead = deque()  # entries of collected streams, still counted in _total

    def __init__(self):
        self._entries = OrderedDict()
        self._token = object()
        # The global index contains the entries, never the stream or torrent.
        weakref.finalize(self, self._collect, self._token, self._entries)

    @classmethod
    def _discard(cls, token, entries, idx):
        entry = entries.get(idx)
        if entry is None:
            return
        if entry.pins:
            entry.retired = True
            return
        cls._total -= len(entries.pop(idx).data)
        del cls._lru[token, idx]

    @classmethod
    def _clear(cls, token, entries):
        with cls._lock:
            for idx in list(entries):
                cls._discard(token, entries, idx)

    @classmethod
    def _collect(cls, token, entries):
        # A garbage collection can start inside put(), in the very thread that holds the lock.
        cls._dead.append((token, entries))
        if cls._lock.acquire(blocking=False):
            try:
                cls._bury()
            finally:
                cls._lock.release()

    @classmethod
    def _bury(cls):
        while cls._dead:
            token, entries = cls._dead.popleft()
            for idx in list(entries):
                cls._discard(token, entries, idx)

    def clear(self):
        self._clear(self._token, self._entries)

    def discard(self, idx):
        with self._lock:
            self._discard(self._token, self._entries, idx)

    def __contains__(self, idx):
        with self._lock:
            return idx in self._entries and not self._entries[idx].retired

    def acquire(self, idx):
        with self._lock:
            entry = self._entries.get(idx)
            if entry is None or entry.retired:
                return None
            entry.pins += 1
            self._entries.move_to_end(idx)
            self._lru.move_to_end((self._token, idx))
            return entry.data

    def release(self, idx):
        with self._lock:
            entry = self._entries[idx]
            entry.pins -= 1
            if entry.retired and not entry.pins:
                self._discard(self._token, self._entries, idx)

    def put(self, idx, data):
        size = len(data)
        if not size or size > min(STREAM_LIMIT, GLOBAL_LIMIT):
            return
        with self._lock:
            self._bury()
            if idx in self._entries:
                return  # Same piece hash, even if a second alert arrived.
            used = sum(len(e.data) for e in self._entries.values())
            while used + size > STREAM_LIMIT:
                victim = next((i for i, e in self._entries.items() if not e.pins), None)
                if victim is None:
                    return
                used -= len(self._entries[victim].data)
                self._discard(self._token, self._entries, victim)
            while self._total + size > GLOBAL_LIMIT:
                key = next((key for key, entries in self._lru.items() if not entries[key[1]].pins), None)
                if key is None:
                    return
                self._discard(key[0], self._lru[key], key[1])
            self._entries[idx] = _Entry(bytes(data))
            self._lru[self._token, idx] = self._entries
            type(self)._total += size
