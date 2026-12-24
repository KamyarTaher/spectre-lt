"""Every program in turn, round after round, inside the lab's client. benchmarks/swarm/run.sh starts it with VIDEO=1.

    rounds.py ROOT SIZE ROUNDS PART TOOL...

ROUNDS is the number of runs of each program for the shown scene. The other scenes get 2 each, or none with ROUNDS=1."""
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import time

here = Path(__file__).resolve().parent
sys.path.insert(0, str(here.parent / 'others'))
from rounds import address

SHOWN, OTHERS = 322208, (382917, 339333, 698375, 380542)


def main(root, size, rounds, part, *names):
    root, part = Path(root), int(part)
    film = Path((root / 'source').read_text().removesuffix('\n'))
    seeds, turn = [line.split()[0] for line in (root / 'peers.txt').read_text().splitlines() if line.strip()], 0
    scenes = [SHOWN] * int(rounds) + list(OTHERS) * (2 if int(rounds) > 1 else 0)
    random.Random(1000 + part).shuffle(scenes)
    reference = root / size / 'references.json'
    reference.write_bytes(subprocess.run([sys.executable, '-B', here / 'jump.py', 'references', film, *map(str, {SHOWN: 0, **dict.fromkeys(OTHERS)})], check=True, stdout=subprocess.PIPE).stdout)
    rows, names = [], [n.replace('_', ' ') for n in names]
    for n, scene in enumerate(scenes):
        order = names[:]
        random.Random(100 * part + n).shuffle(order)
        for name in order:
            turn += 1  # The seeds let go of the last program.
            (root / size / 'clean').write_text(str(turn))
            end = time.monotonic() + 30
            while not all((p := root / size / f'{s}.clean').exists() and p.read_text() == str(turn) for s in seeds):
                if time.monotonic() > end:
                    raise RuntimeError('the seeds did not let go of the last program')
                time.sleep(.05)
            with tempfile.TemporaryDirectory(dir=root / size, ignore_cleanup_errors=True) as tmp:
                env = dict(os.environ, HOME=tmp, TMPDIR=tmp, LAB='1')
                r = None
                try:
                    r = subprocess.run([sys.executable, '-B', here / 'jump.py', name, root / f'{size}.torrent', reference, str(scene)], cwd=tmp, env=env, capture_output=True, text=True, timeout=300)
                    row = json.loads(r.stdout.strip().splitlines()[-1])
                except (subprocess.TimeoutExpired, IndexError, ValueError) as exc:
                    row = dict(tool=name, scene=scene, before=[], after=[], error=f'the measuring itself failed: {type(exc).__name__} {r and r.stderr[-600:]}')
                log = Path(tmp, 'log.txt')
                if 'error' in row and log.exists():
                    row['log'] = address.sub('-', log.read_text(errors='replace')[-3000:])
            row.update(piece=size, machine=part, round=n + 1, position=order.index(name) + 1, at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
            if 'error' in row:
                row['error'] = address.sub('-', row['error'])
            rows.append(row)
            stood = [b[2] - a[2] for a, b in zip(row['after'], row['after'][1:]) if b[2] - a[2] > .142]
            wrong = sum(not r[3] for r in row['before'] + row['after'])
            print(n + 1, scene, f'{name:24}', 'start', row.get('start'), 'jump', row.get('seconds'), 'left', row.get('left'), 'sought', row.get('sought'), 'stood still', [round(s, 2) for s in stood], 'pictures', len(row['after']), 'wrong', wrong, row.get('error', ''), flush=True)
            (root / f'others-{size}.json').write_text(json.dumps(rows))


main(*sys.argv[1:])
