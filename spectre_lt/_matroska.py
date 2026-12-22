"""Bounded EBML parsing of verified Matroska headers (RFC 9559, sections 5 and 16)."""
import math
import struct

OPENING_LIMIT = 64 * 1024
CUES_ID = 0x1C53BB6B


def _vint(data, pos, *, element_id=False):
    if pos >= len(data) or not data[pos]:
        raise ValueError
    width = 9 - data[pos].bit_length()
    end = pos + width
    if end > len(data) or (element_id and width > 4):
        raise ValueError
    value = int.from_bytes(data[pos:end], 'big')
    if not element_id:
        mask = (1 << (7 * width)) - 1
        value &= mask
        if value == mask:
            value = None  # Unknown Segment size is common in streaming files.
    return value, end


def _elements(data, pos, limit):
    # Skip by declared size, never search arbitrary media payload for a magic ID.
    while pos < min(len(data), limit):
        tag, pos = _vint(data, pos, element_id=True)
        size, pos = _vint(data, pos)
        if size is None and tag != 0x18538067:
            raise ValueError
        end = limit if size is None else pos + size
        if end > limit or pos > end:
            raise ValueError
        yield tag, pos, end
        pos = end


def byte_rate(opening, file_size):
    """Estimate bytes/s from Segment Info. Zero means the verified opening gave no usable duration."""
    data = memoryview(opening)[:OPENING_LIMIT]
    try:
        roots = _elements(data, 0, file_size)
        if next(roots)[0] != 0x1A45DFA3:
            return 0
        base, limit = next((a, b) for tag, a, b in roots if tag == 0x18538067)
        start, end = next((a, b) for tag, a, b in _elements(data, base, limit) if tag == 0x1549A966)
        if end > len(data):
            return 0
        scale = 1_000_000  # TimestampScale defaults to one millisecond, expressed in ns.
        duration = 0.0
        for tag, a, b in _elements(data, start, end):
            if tag == 0x2AD7B1:
                if not 1 <= b - a <= 8:
                    return 0
                scale = int.from_bytes(data[a:b], 'big')
            elif tag == 0x4489 and b - a in (4, 8):
                duration, = struct.unpack('>f' if b - a == 4 else '>d', data[a:b])
        seconds = duration * scale / 1_000_000_000
        if seconds > 0 and math.isfinite(seconds):
            return int(file_size / max(1.0, seconds))
    except (ValueError, StopIteration):
        pass
    return 0


def cues_offset(opening, file_size):
    """Return a file-relative Cues offset or None on missing, malformed or truncated input."""
    data = memoryview(opening)[:OPENING_LIMIT]
    try:
        roots = _elements(data, 0, file_size)
        if next(roots)[0] != 0x1A45DFA3:
            return None
        for tag, base, limit in roots:
            if tag != 0x18538067:
                continue
            for tag, head, end in _elements(data, base, limit):
                if tag != 0x114D9B74:
                    continue
                for tag, seek, stop in _elements(data, head, end):
                    if tag != 0x4DBB or stop > len(data):
                        continue
                    seek_id = position = None
                    for field, a, b in _elements(data, seek, stop):
                        if field == 0x53AB and b - a == 4:
                            seek_id = int.from_bytes(data[a:b], 'big')
                        elif field == 0x53AC and 1 <= b - a <= 8:
                            position = int.from_bytes(data[a:b], 'big')
                    if seek_id == CUES_ID and position is not None and base + position + 5 <= limit:
                        return base + position
            break
    except (ValueError, StopIteration):
        pass
    return None


def cues_size(header, available):
    """Only the Cues element's own header can give its length. SeekPosition gives its start."""
    try:
        tag, pos = _vint(header, 0, element_id=True)
        size, pos = _vint(header, pos)
        if tag == CUES_ID and size is not None and pos + size <= available:
            return pos + size
    except ValueError:
        pass
    return None
