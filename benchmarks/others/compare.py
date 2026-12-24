"""compare.py FILE...: where spectre-lt is ahead of each other program, level with it, or behind.

A comparison is one swarm and piece size, start or jump, the first 64 KiB, 1 MiB or 4 MiB, median or slowest tenth. Level: the difference may be nothing, by
20,000 draws of whole viewings (95 %), or it is under 0.03 s. A read that failed counts as the 60 seconds it was given."""
import collections
import json
import math
from pathlib import Path
import site
import sys
sys.path.append(site.getusersitepackages())
import numpy as np

LIMIT, DRAWS = 60., 20000
SCENE = {'public': 'real peers', 'real-0.25': 'peers that come and go', 'home-1': 'home line, 1 MiB pieces', 'home-4': 'home line, 4 MiB pieces', 'home-16': 'home line, 16 MiB pieces'}
UNCHECKED = {'spectre-lt unverified', 'TorrServer', 'TorrServer streaming', 'Stremio', 'Stremio ultra fast'}  # hand data over before its piece has been checked
PAUSE = ', 1 s pause'  # A comparison of its own, only from the files in which spectre-lt has the pause as well.
APART = {'spectre-lt', 'spectre-lt unverified', 'webtor'}  # webtor as well, with the spectre-lt of the same machines, if there is such a series.
cells = collections.defaultdict(lambda: collections.defaultdict(list))  # (scene, is it webtor's own series)
files = {f: json.loads(Path(f).read_text()) for f in sys.argv[1:]}
series = any({r['tool'] for r in rows} == APART for rows in files.values())
for f, rows in files.items():
    together = any(r['tool'] == 'spectre-lt' + PAUSE for r in rows)
    alone = {r['tool'] for r in rows} == APART
    for r in rows:
        if r['tool'].endswith(PAUSE) != together or (r['tool'] == 'webtor' and series and not alone):
            continue
        t = [[LIMIT if x is None else x for x in read['times']] for read in r['reads']]
        t += [[LIMIT] * 3] * (6 - len(t))  # After a start without data no jump was tried. Those count too.
        cells[Path(f).parent.name.rsplit('-', 1)[0].removeprefix('others-'), alone][r['tool']].append(t)
rng, slot = np.random.default_rng(1), lambda n: math.ceil(.9 * n) - 1
pick = {'median': lambda v: (v[..., (v.shape[-1] - 1) // 2] + v[..., v.shape[-1] // 2]) / 2, 'slowest tenth': lambda v: v[..., slot(v.shape[-1])]}  # of sorted values
score, notes = collections.defaultdict(collections.Counter), collections.defaultdict(list)
for (cell, _), tools in sorted(cells.items(), key=lambda x: (list(SCENE).index(x[0][0]), x[0][1])):
    once, drawn = {}, {}  # the figure itself, and that of each draw
    for name, v in tools.items():
        v = np.array(v)  # viewings, 6 reads, 3 marks
        sets = rng.integers(0, len(v), (DRAWS, len(v)))
        for kind, part in (('start', slice(0, 1)), ('jump', slice(1, 6))):
            for i in range(3):
                x = v[:, part, i]
                many = np.sort(x[sets].reshape(DRAWS, -1), axis=-1)
                for q, of in pick.items():
                    once[name, kind, i, q], drawn[name, kind, i, q] = float(of(np.sort(x.ravel()))), of(many)
    for name in tools:
        if name.startswith('spectre-lt'):
            continue
        for ours in ('spectre-lt', 'spectre-lt unverified'):
            mine = ours + PAUSE * name.endswith(PAUSE)
            if mine not in tools:
                continue
            for kind in ('start', 'jump'):
                for i, what in enumerate(('64 KiB', '1 MiB', '4 MiB')):
                    for q in pick:
                        lo, hi = np.percentile(drawn[mine, kind, i, q] - drawn[name, kind, i, q], (2.5, 97.5))
                        m, t = once[mine, kind, i, q], once[name, kind, i, q]
                        v = 'level' if lo <= 0 <= hi or abs(m - t) < .03 else 'ahead' if m < t else 'behind'
                        score[name, ours][v] += 1
                        if v != 'ahead':
                            notes[name, ours].append((v, f'{SCENE[cell]}, {kind}, first {what}, {q}: {m:.2f} against {t:.2f} s'))
ORDER = ['TorrServer', 'TorrServer streaming', 'Stremio', 'Stremio ultra fast', 'stream-server', 'rivulet-engine', 'seedpipe', 'webtorrent-cli', 'peerflix', 'rqbit', 'confluence', 'distribyted', 'BitPlay',
         'Torrest', 'Elementum', 'Tribler', 'webtor', 'distribyted' + PAUSE]
names = sorted({n for n, _ in score}, key=ORDER.index)
print('| Program | checks before it hands over | against spectre-lt (default): ahead, level, behind | against spectre-lt --unverified: ahead, level, behind |\n| --- | --- | ---: | ---: |')
for n in names:
    print(f'| {n} | {"no" if n in UNCHECKED else "yes"} | ' + ' | '.join('{ahead}, {level}, {behind}'.format(**{k: score[n, o][k] for k in ('ahead', 'level', 'behind')}) for o in ('spectre-lt', 'spectre-lt unverified')) + ' |')
for want in ('behind', 'level'):
    found = [(n, o, [t for k, t in notes[n, o] if k == want]) for o in ('spectre-lt', 'spectre-lt unverified') for n in names]
    total = sum(len(lines) for _, _, lines in found)
    print(f'\n### Where spectre-lt is {want}: {total}' if want == 'behind' else f'\n<details><summary>Where spectre-lt is {want}: {total}</summary>')
    for n, o, lines in found:
        if lines:
            print(f'\n**{o} against {n}** ({len(lines)})\n\n' + '\n'.join('- ' + x for x in lines))
print('\n</details>')
