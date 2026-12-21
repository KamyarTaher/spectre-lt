"""Bounded EBML parsing of verified Matroska headers (RFC 9559, sections 5 and 16)."""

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
