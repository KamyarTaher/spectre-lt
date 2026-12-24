"""Every program in turn, round after round, on one machine and one line.

    rounds.py lab ROOT SIZE ROUNDS PART TOOL...                      inside the lab's client: benchmarks/swarm/run.sh with OTHERS starts it
    rounds.py public TORRENT REFERENCE OUT ROUNDS PART TOOL...       with OFFSETS in the environment
    rounds.py show FILE...                                           the tables

A tool name with spaces is written with underscores. The order changes with each round. Each program runs in an empty folder of its own, and
nothing of it is left when the next one begins."""
import collections
import json
import math
import os
from pathlib import Path
import random
import re
import statistics as st
import subprocess
import sys
import tempfile
import time

here = Path(__file__).resolve().parent
address = re.compile(r'\b\d{1,3}(?:\.\d{1,3}){3}\b|\[?(?:[0-9a-fA-F]{0,4}:){3,7}[0-9a-fA-F]{0,4}\]?')  # The logs are public, the people are not.


def rounds_of(folder, torrent, reference, offsets, rounds, part, names, out, before=lambda: {}):
    rows, names, tools = [], [n.replace('_', ' ') for n in names], os.environ.get('TOOLS') or Path.home() / 'tools'
    warms = (os.environ.get('WARM') or '0').split()  # Seconds that a daemon has been running. More than one: in turns.
    for n in range(int(rounds)):
        order, warm = names[:], warms[n % len(warms)]
        random.Random(100 * int(part) + n).shuffle(order)
        for name in order:
            stuck = False
            with tempfile.TemporaryDirectory(dir=folder, ignore_cleanup_errors=True) as tmp:
                env = dict(os.environ, HOME=tmp, TMPDIR=tmp, TOOLS=tools, WARM=warm, **before())
                try:
                    r = subprocess.run([sys.executable, '-B', here / 'tools.py', name, torrent, reference, *map(str, offsets)], cwd=tmp, env=env, capture_output=True, text=True, timeout=900)
                    row = json.loads(r.stdout.strip().splitlines()[-1])
                    if r.returncode:
                        row['error'] = r.stderr.strip()[-300:]
                except (subprocess.TimeoutExpired, IndexError, ValueError) as exc:
                    row, stuck = dict(tool=name, reads=[], error=f'the measuring itself failed: {type(exc).__name__}'), True
                log = Path(tmp, 'log.txt')
                said, size = '', log.stat().st_size if log.exists() else 0
                if size:  # Its end only: distribyted has written gigabytes in one viewing.
                    with log.open('rb') as f:
                        f.seek(max(0, size - 100_000))
                        said = address.sub('-', f.read().decode(errors='replace'))
            row.update(round=n + 1, part=int(part), warm=float(warm), log_bytes=size)
            if 'error' in row:
                row['error'] = address.sub('-', row['error'])
            bad = row.get('error') or any(r['times'][2] is None or r['times'][2] > 20 or r.get('right') is False or r['said'] for r in row['reads'])
            if bad:
                row['log'] = said[-6000:]
            rows.append(row)
            print(n + 1, *([f'warm {warm}'] if len(warms) > 1 else []), f'{name:22}', *(('/'.join('-' if t is None else f'{t:.2f}' for t in r['times']) + ('' if r['right'] else ' WRONG BYTES')) for r in row['reads']), f"{row.get('MiB', 0)} MiB", row.get('error', ''), flush=True)
            for r in row['reads']:
                if r['said']:
                    r['said'] = [address.sub('-', s) for s in r['said']]
                    print('        at', r['offset'], r['asked'], 'times asked:', r['said'], flush=True)
            if os.environ.get('LOGS'):  # For trying things out.
                print('        log:', said[-int(os.environ['LOGS']):].replace('\n', '\n             '), flush=True)
            part_file = Path(f'{out}.part')
            part_file.write_text(json.dumps(rows))
            part_file.replace(out)
            if stuck:  # The program may still be running, so nothing after it would be equal. raw.py leaves this round out.
                print('stopped here', flush=True)
                return


def lab(root, size, rounds, part, *names):
    root = Path(root)
    film = Path((root / 'source').read_text().removesuffix('\n')) if (root / 'source').exists() else root / 'sample.mkv'
    meta = json.loads((root / 'frames.json').read_text())
    seeds, turn = [line.split()[0] for line in (root / 'peers.txt').read_text().splitlines() if line.strip()], [0]

    def clean():
        turn[0] += 1
        (root / size / 'clean').write_text(str(turn[0]))
        end = time.monotonic() + 30
        while not all((p := root / size / f'{s}.clean').exists() and p.read_text() == str(turn[0]) for s in seeds):
            if time.monotonic() > end:
                raise RuntimeError('the seeds did not let go of the last program')
            time.sleep(.05)

    def before():
        clean()
        return dict(LAB='1')
    if meta['profile'] == 'real':
        sys.path.insert(0, str(here.parent / 'swarm'))
        import real

        def before(first=[True]):
            if first or (root / size / 'client').exists():  # If the last program never got as far as the swarm, that still stands at its beginning.
                real.prepare(root / size)
            first.clear()
            clean()
            return dict(LAB='1', REAL=str(root / size))
    rounds_of(root / size, root / f'{size}.torrent', film, [t['offset'] for t in meta['targets']], rounds, part, names, root / f'others-{size}.json', before)


def public(torrent, reference, out, rounds, part, *names):
    rounds_of(None, Path(torrent).resolve(), Path(reference).resolve(), os.environ['OFFSETS'].split(), rounds, part, names, out)


slowest = lambda v: sorted(v)[math.ceil(.9 * len(v)) - 1]
say = lambda x: 'failed' if x == math.inf else f'{x:.2f}'


def show(*files):
    cells, order = collections.defaultdict(lambda: collections.defaultdict(list)), []
    for f in files:
        for row in json.loads(Path(f).read_text()):
            cells[Path(f).parent.name.rsplit('-', 1)[0]][row['tool']].append(row)
            if row['tool'] not in order: order.append(row['tool'])
    for cell, tools in sorted(cells.items()):
        print(f'\n### {cell}\n\n| Program | Start: first 64 KiB | first MiB | first 4 MiB | Jump: first 64 KiB | first MiB | first 4 MiB | starts, failed | jumps, failed |\n| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |')
        for name in order:
            rows = tools.get(name)
            if not rows: continue
            starts = [r['reads'][0]['times'] if r['reads'] else [None] * 3 for r in rows]
            jumps = [x['times'] for r in rows for x in r['reads'][1:]]
            line = []
            for v in (starts, jumps):
                for i in range(3):
                    x = [math.inf if t[i] is None else t[i] for t in v]
                    line.append(f'{say(st.median(x))} / {say(slowest(x))}' if x else '-')
            print(f'| {name} | ' + ' | '.join(line) + f' | {len(starts)}, {sum(t[2] is None for t in starts)} | {len(jumps)}, {sum(t[2] is None for t in jumps)} |')
        wrong = {name: sum(x.get('right') is False for r in rows for x in r['reads']) for name, rows in tools.items()}
        print('\nWrong bytes:', {k: v for k, v in wrong.items() if v} or 'none')


if __name__ == '__main__':
    {'lab': lab, 'public': public, 'show': show}[sys.argv[1]](*sys.argv[2:])
