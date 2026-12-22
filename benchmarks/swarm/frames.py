"""Generate and index a Matroska fixture and time first-frame playback over HTTP."""
import json
from pathlib import Path
import subprocess
import sys
import time

# Forward and backward jumps, at least 150 s apart, half a second into a GOP.
TARGETS = (690.5, 990.5, 840.5, 1290.5, 1140.5)
DEADLINE = 20


def generate(path):
    subprocess.run([
        'ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin',
        '-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=24',
        '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000',
        '-t', '1350', '-c:v', 'libx264', '-preset', 'ultrafast', '-threads', '4',
        '-g', '48', '-b:v', '9000k', '-minrate', '9000k', '-maxrate', '9000k',
        '-bufsize', '18000k', '-x264-params', 'nal-hrd=cbr:scenecut=0',
        '-c:a', 'aac', '-b:a', '128k', '-f', 'matroska', path,
    ], check=True)


def targets(packets):
    keys = [(float(p['pts_time']), int(p['pos'])) for p in packets if 'K' in p['flags']]
    result = []
    for seconds in TARGETS:
        pts, offset = max(((t, pos) for t, pos in keys if t <= seconds), default=(-2, 0))
        if seconds - pts >= 2:
            raise ValueError(f'No recent keyframe for {seconds} s')
        result.append(dict(seek_s=seconds, keyframe_s=pts, offset=offset))
    return result


def probe(path):
    data = json.loads(subprocess.check_output([
        'ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
        'packet=pts_time,pos,flags:format=duration,size,bit_rate', '-of', 'json', path,
    ]))
    version = subprocess.check_output(['ffmpeg', '-version'], text=True).splitlines()[0]
    from bench_seek import reference_frames

    keys = targets(data['packets'])
    hashes = reference_frames('ffmpeg', path, [t['seek_s'] for t in keys])
    return dict(ffmpeg=version, media=data['format'], deadline_s=DEADLINE, targets=keys,
                reference_thumbnails=hashes)


def measure(add, targets, decode, counter):
    """Return a start and as many cold seeks as possible before re-opening."""
    samples = []
    url = cached = None
    initial = int(counter.read_text())
    for target in [None, *targets]:
        if target is not None and cached(target['offset']):
            # A sequential download can reach the next target during earlier waits.
            # Return every observation. The parent resumes with a fresh client.
            break
        started = time.monotonic()
        if target is None:
            url, cached = add()
        seek = target['seek_s'] if target else None
        remaining = DEADLINE - (time.monotonic() - started)
        elapsed, ok, error = decode('ffmpeg', url, seek_s=seek, timeout_s=max(0, remaining))
        duration = time.monotonic() - started
        if duration >= DEADLINE or elapsed >= remaining:
            ok, error = False, f'timeout>{DEADLINE}s'
        sample = dict(seek_s=seek, seconds=round(duration, 6) if ok else None,
                      received_bytes=int(counter.read_text()) - initial)
        if not ok:
            sample['error'] = error
        samples.append(sample)
    return samples


if __name__ == '__main__':
    generate(Path(sys.argv[1]))
