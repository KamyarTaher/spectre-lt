"""analyze.py RAW_FOLDER: every median, and the runs that the rule in SELECTION.md picks. Writes select.json into the current folder.

The clock starts when the player has left its old read. Our player waits for a read under way instead of breaking it off, which cost Stremio
0.09 s in the median and up to 0.32 s, spectre-lt 0.002 s. A real player breaks it off, so that time is taken off for every program."""
import collections, json, math, statistics as st, sys
from pathlib import Path

raw = Path(sys.argv[1])
SHOWN = 322208
NAMES = 'spectre-lt unverified', 'spectre-lt', 'TorrServer', 'TorrServer streaming', 'Stremio', 'Stremio ultra fast'
cells = collections.defaultdict(list)
files = sorted(raw.glob('jump-*/others-*/others.json'))
for f in files:
    for r in json.loads(f.read_text()):
        if r.get('left') is not None and r['after']:
            for p in r['before'] + r['after']: p[1], p[2] = p[1] - r['left'], p[2] - r['left']
            r['seconds'] = None if r['seconds'] is None else r['seconds'] - r['left']
        r['file'] = str(f.relative_to(raw))
        cells[str(r['piece']), r['scene'], r['tool']].append(r)
value = lambda r: math.inf if r.get('seconds') is None or 'error' in r else r['seconds']
slow = lambda v: sorted(v)[math.ceil(.9 * len(v)) - 1]
say = lambda x: 'failed' if x == math.inf else f'{x:.2f}'
gaps = lambda r: [b[2] - a[2] - (b[0] - a[0]) / 1000 for a, b in zip(r['after'], r['after'][1:]) if b[2] - a[2] > .142]
for piece in ('16', '1'):
    scenes = sorted({s for p, s, _ in cells if p == piece}, key=lambda s: (s != SHOWN, s))
    for scene in scenes + ['all other scenes', 'all scenes']:
        sel = [scene] if isinstance(scene, int) else [s for s in scenes if scene == 'all scenes' or s != SHOWN]
        print(f'\n{piece} MiB pieces, scene {scene / 1000 if isinstance(scene, int) else scene}{" (shown)" if scene == SHOWN else ""}\n\n| Program | jumps | median s | slowest tenth s | fastest | slowest | failed | jumps in which the film stood still afterwards | wrong pictures |\n| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |')
        for name in NAMES:
            rows = [r for s in sel for r in cells.get((piece, s, name), [])]
            if not rows: continue
            v = [value(r) for r in rows]
            print(f'| {name} | {len(v)} | {say(st.median(v))} | {say(slow(v))} | {say(min(v))} | {say(max(v))} | {v.count(math.inf)} | {sum(bool(gaps(r)) for r in rows)} | {sum(not p[3] for r in rows for p in r["before"] + r["after"])} |')
chosen = {}
med = lambda n: st.median(value(r) for r in cells['16', SHOWN, n])
for key, options in (('spectre-lt', ['spectre-lt unverified']), ('TorrServer', ['TorrServer', 'TorrServer streaming']), ('Stremio', ['Stremio', 'Stremio ultra fast']), ('spectre-lt default', ['spectre-lt'])):
    name = min(options, key=med)
    rows = sorted(cells['16', SHOWN, name], key=lambda r: (value(r), int(r['machine']), r['round']))
    n = len(rows)
    i = n // 2 if n % 2 or key.startswith('spectre') else n // 2 - 1
    r = rows[i]
    chosen[key] = dict(tool=name, n=n, median=med(name), tenth=slow([value(x) for x in rows]), run={k: r[k] for k in ('tool', 'machine', 'round', 'position', 'at', 'seconds', 'file', 'before', 'after')})
    print(f'\nshown for {key}: {name}, number {i + 1} of {n}, {r["seconds"]} s, machine {r["machine"]}, round {r["round"]}, {r["at"]}, stood still {gaps(r)}')
Path('select.json').write_text(json.dumps(chosen))
