"""Deterministic availability and connection changes on the 40 Mbit/s link."""
import random
import time

# Same fourteen links as home. The full seeds together cannot fill the line.
FULL = {'s1', 's4', 's10'}
PARTIAL = {'s2': .38, 's3': .72, 's5': .58, 's6': .74, 's7': .50, 's8': .66,
           's9': .25, 's11': .82, 's12': .46, 's13': .80, 's14': .32}
CHOKE = {'s5': 1.0, 's7': 2.5, 's13': .5}
LEAVE = {'s8': 1.6, 's9': 3.2}
JOIN = {'s12': 1.1, 's6': 2.3}
CHANGING = CHOKE.keys() | JOIN.keys() | LEAVE.keys()


def availability(name, count):
    """A partial peer has runs of pieces, not independent blocks."""
    if name in FULL:
        return [True] * count
    rng = random.Random(name)
    pieces = []
    while len(pieces) < count:
        pieces.extend([rng.random() < PARTIAL[name]] * rng.randint(1, 8))
    return pieces[:count]


def reset(name, session, handle):
    if name in JOIN:
        # At 1 byte/s a new connection cannot receive the 68-byte handshake
        # before its scheduled arrival, even on an already established TCP link.
        session.apply_settings({'download_rate_limit': 1})
    elif name in LEAVE:
        handle.resume()
    else:
        session.apply_settings({'unchoke_slots_limit': 8})


def choking(name, age):
    return CHOKE[name] <= age % 6 < CHOKE[name] + 2


def update(name, session, handle, age, active):
    if name in CHOKE:
        if active != choking(name, age):
            active = not active
            session.apply_settings({'unchoke_slots_limit': 0 if active else 8})
    elif not active and name in JOIN and age >= JOIN[name]:
        session.apply_settings({'download_rate_limit': 0})
        active = True
    elif not active and name in LEAVE and age >= LEAVE[name]:
        handle.pause(0)
        active = True
    return active


def prepare(root):
    """Wait outside the timer until each changing peer has reset its state."""
    (root / 'client').unlink(missing_ok=True)
    deadline = time.monotonic() + 10
    for name in CHANGING:
        marker = root / f'{name}.reset'
        while not marker.exists():
            if time.monotonic() >= deadline:
                raise RuntimeError(f'{name} did not reset')
            time.sleep(.02)
        marker.unlink()


def begin(root):
    """Publish a complete timestamp atomically immediately before add."""
    temp = root / 'client.tmp'
    temp.write_text(str(time.monotonic()))
    temp.replace(root / 'client')


def change_peers(root, name, session, handle, lt):
    """Follow the same clock from add for every engine, regardless of viewing order."""
    if name not in CHANGING:
        return
    while True:
        reset(name, session, handle)
        (root / f'{name}.reset').touch()
        while not (root / 'client').exists():
            time.sleep(.02)
        start = (root / 'client').read_text()
        active = False
        previous = 'offline'
        while (root / 'client').exists():
            age = time.monotonic() - float(start)
            active = update(name, session, handle, age, active)
            # Record actual transitions. The library applies a slot change on its own clock.
            state = 'offline'
            for peer in handle.get_peer_info():
                if not peer.flags & (lt.peer_info.connecting | lt.peer_info.handshake):
                    state = 'choked' if peer.flags & lt.peer_info.choked else 'open'
                    break
            if state != previous:
                with (root / 'changes').open('a') as f:
                    f.write(f'{start} {age:.3f} {name} {state}\n')
                previous = state
            time.sleep(.05)


def observed(root):
    epoch = (root / 'client').read_text()
    try:
        changes = (root / 'changes').read_text().splitlines()
    except FileNotFoundError:
        return []  # Preserve failed viewings even when no peer connected.
    return [s.split(' ', 1)[1] for s in changes if s.startswith(epoch + ' ')]
