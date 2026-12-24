"""One run: a program streams the film, a player opens it, plays and jumps once.

    jump.py TOOL TORRENT REFERENCES SCENE       in an empty folder of its own
    jump.py references FILM SCENE...            the pictures of the film itself, to compare with

The player uses ffmpeg's libraries (PyAV): one thread reads packets from the program's HTTP address, at most AHEAD seconds of film before the
picture, one decodes, and one shows each picture when its time has come. The index of the film is read when it is opened. After a jump the
first picture is shown as soon as it is decoded, the next ones in the rhythm of the film. A picture that is late stops the film until it is there.
For every picture is noted which one it is (its time in the film in ms), when it was decoded, when it was shown, both in seconds from the jump,
and whether it is the same picture as in the film (a checksum of its brightness, all pixels). The pictures before the jump have negative times."""
import json
import os
from pathlib import Path
import sys
import threading
import time
import zlib

import av
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'others'))
import tools

BEFORE, AFTER, AHEAD = 8.0, 9.0, 10.0  # seconds of film
OPEN, LIMIT = 60, 40  # seconds of patience
OPTIONS = dict(reconnect='1', reconnect_streamed='1', reconnect_delay_max='1')
now = time.monotonic


def checksum(frame):
    p = frame.planes[0]
    return zlib.crc32(np.frombuffer(p, np.uint8).reshape(-1, p.line_size)[:frame.height, :frame.width].tobytes())


class Player:
    def __init__(self, container):
        self.container, self.video = container, container.streams.video[0]
        self.video.codec_context.thread_count = 1  # More would hold pictures back.
        self.base = self.video.time_base

    def seek(self, ms):
        self.container.seek(round(ms / 1000 / self.base), stream=self.video)

    def play(self, first, last):
        """Pictures from first to last (ms): (ms, decoded, shown, checksum) each, by the clock."""
        packets, pictures, change = [], [], threading.Condition()
        state = dict(stop=False, end=False, error=None, at=first)

        def demux():
            try:
                for packet in self.container.demux(self.video):
                    with change:
                        packets.append(packet)
                        change.notify_all()
                        ms = None if packet.pts is None else float(packet.pts * self.base) * 1000
                        while not state['stop'] and ms is not None and ms > state['at'] + AHEAD * 1000:
                            change.wait()
                        if state['stop']:
                            return
            except Exception as exc:
                state['error'] = f'{type(exc).__name__}: {exc}'[:200]
            with change:
                state['end'] = True
                change.notify_all()

        def decode():
            try:
                while True:
                    with change:
                        while not state['stop'] and not state['end'] and not packets:
                            change.wait()
                        if state['stop'] or not packets:
                            return
                        packet = packets.pop(0)
                    for frame in packet.decode():
                        ready, ms = now(), round(float(frame.pts * self.base) * 1000)
                        if ms < first:
                            continue
                        with change:
                            pictures.append((ms, ready, frame))
                            change.notify_all()
                            while not state['stop'] and len(pictures) > 3:
                                change.wait()
                            if state['stop']:
                                return
            except Exception as exc:
                state['error'] = state['error'] or f'{type(exc).__name__}: {exc}'[:200]
            finally:
                with change:
                    state['done'] = True
                    change.notify_all()

        threads = [threading.Thread(target=f, daemon=True) for f in (demux, decode)]
        for t in threads:
            t.start()
        out, start, patience = [], None, now() + LIMIT + last / 1000 - first / 1000
        while True:
            with change:
                while not pictures and not state.get('done') and now() < patience:
                    change.wait(.5)
                if not pictures:
                    state['error'] = state['error'] or 'no more pictures'
                    break
                ms, ready, frame = pictures.pop(0)
                change.notify_all()
            due = now() if start is None else start + ms / 1000
            if (wait := due - now()) > 0:
                time.sleep(wait)
            shown = now()
            if start is None or shown - due > .1:  # The first one, or the film stood still.
                start = shown - ms / 1000
            out.append((ms, ready, shown, checksum(frame)))
            with change:
                state['at'] = ms
                change.notify_all()
            if ms >= last:
                break

        def stop():
            with change:
                state['stop'] = True
                change.notify_all()
            for t in threads:
                t.join()
        self.error = state['error']
        return out, stop


def references(film, *scenes):
    out = {}
    with av.open(film) as container:
        player = Player(container)
        for first, last in [(0, BEFORE * 1000), *((int(s), int(s) + AFTER * 1000) for s in scenes)]:
            player.seek(first)
            for frame in container.decode(player.video):
                ms = round(float(frame.pts * player.base) * 1000)
                if ms >= first:
                    out[ms] = checksum(frame)
                if ms >= last:
                    break
    return out


def main(name, torrent, reference, scene):
    tool, scene, out = tools.ALL[name](torrent), int(scene), dict(tool=name, scene=int(scene), av=av.__version__, before=[], after=[])
    same = {int(k): v for k, v in json.loads(Path(reference).read_text()).items()}
    try:
        with tool:
            time.sleep(tools.WARM)
            began, container = now(), None
            url = tool.add()
            while container is None:
                tool.alive()
                try:
                    container = av.open(url, options=OPTIONS, timeout=(LIMIT, LIMIT))
                except (OSError, av.error.FFmpegError) as exc:  # Not there yet.
                    if now() - began > OPEN:
                        raise RuntimeError(f'the film did not open: {type(exc).__name__}')
                    time.sleep(.05)
            player = Player(container)
            player.seek(0)  # Reads the index at the end of the film.
            out['opened'] = round(now() - began, 3)
            played, stop = player.play(0, BEFORE * 1000)
            out['received_before'] = tools.received()
            if player.error:
                raise RuntimeError(f'before the jump: {player.error}')
            jump = now()
            stop()  # The player has to leave its last read first, as every player.
            out['left'] = round(now() - jump, 4)
            player.seek(scene)
            out['sought'] = round(now() - jump, 4)
            shown, stop = player.play(scene, scene + AFTER * 1000)
            if player.error:
                out['error'] = f'after the jump: {player.error}'
            out['received_after'] = tools.received()
            line = lambda rows: [[ms, round(a - jump, 4), round(b - jump, 4), int(same.get(ms) == c)] for ms, a, b, c in rows]
            out['before'], out['after'] = line(played), line(shown)
            out['start'] = round(played[0][2] - began, 3)
            out['seconds'] = out['after'][0][2] if shown and out['after'][0][2] <= LIMIT else None
            if shown and shown[0][0] != scene:
                out['error'] = f'the first picture is {shown[0][0]}'
            tool.alive()
            print(json.dumps(out), flush=True)
            os.environ['DONE'] = '1'
            threading.Thread(target=stop, daemon=True).start()  # It may hang in a read until the program ends.
    except Exception as exc:
        if not os.environ.get('DONE'):
            out['error'] = f'{type(exc).__name__}: {exc}'[:300]
            print(json.dumps(out), flush=True)
    sys.stdout.flush()
    os._exit(0)


if __name__ == '__main__':
    if sys.argv[1] == 'references':
        print(json.dumps(references(*sys.argv[2:])))
    else:
        main(*sys.argv[1:])
