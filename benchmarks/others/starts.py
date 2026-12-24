"""starts.py FILE...: the tables of 0.5.2 beside 0.5.1, seedpipe and TorrServer with real peers, from the raw data.

A file is .../<scene>-<run>-<part>/others.json. Below each table stands the range of the difference to spectre-lt 0.5.2 (95 % of the draws:
first machines, then rounds). A read that failed counts as the 60 seconds it was given. After a start without data no jump was tried."""
import collections
import json
import math
from pathlib import Path
import site
import sys
sys.path.append(site.getusersitepackages())
import numpy as np

LIMIT, DRAWS = 60., 4000
SCENE = {'ubuntu': 'Ubuntu 26.04 desktop image, 256 KiB pieces', 'ubuntu-more': 'The same without seedpipe', 'mint': 'Linux Mint image, 4 MiB pieces', 'ubuntu-trackers': 'The same Ubuntu image with seven trackers'}
NAME = {'new verified': 'spectre-lt 0.5.2', 'old verified': 'spectre-lt 0.5.1', 'new': 'spectre-lt 0.5.2 unverified', 'old': 'spectre-lt 0.5.1 unverified'}
ORDER = ['new verified', 'new', 'old verified', 'old', 'seedpipe', 'TorrServer']
data = collections.defaultdict(lambda: collections.defaultdict(lambda: collections.defaultdict(list)))
failed, wrong = collections.Counter(), collections.Counter()
for f in sys.argv[1:]:
    scene = Path(f).parent.name.rsplit('-', 2)[0]
    for row in json.loads(Path(f).read_text()):
        times = [[LIMIT if t is None else t for t in r['times']] for r in row['reads']]
        failed[scene, row['tool']] += any(None in r['times'] for r in row['reads'][:1])
        wrong[scene, row['tool']] += sum(r['right'] is False for r in row['reads'])
        data[scene][row['tool']][Path(f).parent.name].append(times)  # the start and five jumps
assert data and set(data) <= set(SCENE), sorted(data)
rng, slot = np.random.default_rng(1), lambda n: math.ceil(.9 * n) - 1


def both(x):
    x = np.sort(x, axis=0)
    return np.array([np.median(x, axis=0), x[slot(len(x))]])


for scene in sorted(data, key=list(SCENE).index):
    tools, machines = data[scene], sorted({m for v in data[scene].values() for m in v})
    print(f'\n### {SCENE[scene]}\n\n{len(machines)} machines.\n')
    print('| Program | starts | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | wrong reads |\n| --- |' + ' ---: |' * 9)
    for tool in sorted(tools, key=ORDER.index):
        rows = [r for m in machines for r in tools[tool][m]]
        cells = [both(np.array([r[0] for r in rows])), both(np.array([j for r in rows for j in r[1:]]))]
        print(f'| {NAME.get(tool, tool)} | {len(rows)} |', ' | '.join(f'{c[0, i]:.2f} / {c[1, i]:.2f}' for c in cells for i in range(3)), f'| {failed[scene, tool]} | {wrong[scene, tool]} |')
    print('\nDifference of the medians and of the slowest tenths of the first MiB, 0.5.2 minus the other:\n')
    for mine, other in (('new', 'old'), ('new', 'TorrServer'), ('new', 'seedpipe'), ('new verified', 'old verified'), ('new verified', 'seedpipe')):
        if mine not in tools or other not in tools:
            continue
        for kind, part in (('start', slice(0, 1)), ('jump', slice(1, 6))):
            a, b = ([[np.array(row[part])[:, 1] for row in tools[t][m] if row[part]] for m in machines] for t in (mine, other))
            drawn = []
            for _ in range(DRAWS):
                x, y = [], []
                for m in rng.integers(0, len(machines), len(machines)):
                    k = min(len(a[m]), len(b[m]))
                    for i in rng.integers(0, k, k):
                        x.append(a[m][i])
                        y.append(b[m][i])
                drawn.append(both(np.concatenate(x)) - both(np.concatenate(y)))
            lo, hi = np.percentile(np.array(drawn), (2.5, 97.5), axis=0)
            print(f'- {NAME[mine]} against {NAME.get(other, other)}, {kind}: {lo[0]:+.2f} to {hi[0]:+.2f} s, slowest tenth {lo[1]:+.2f} to {hi[1]:+.2f} s')
