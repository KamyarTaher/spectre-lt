"""versions.py FILE...: spectre-lt with libtorrent 2.1 beside itself with 2.0, from the raw data.

A file is .../others-<scene>-<pieces>-<part>/others.json. Behind each difference stands its range (95 % of the draws: first machines, then
rounds). Level is a range that holds zero, or a difference under 0.03 s. A read that failed counts as the 60 seconds it was given."""
import collections
import json
import math
from pathlib import Path
import sys

import numpy as np

LIMIT, DRAWS, LEVEL = 60., 4000, 0.03
SCENES = {'home-1': 'Home line, 1 MiB pieces', 'home-16': 'Home line, 16 MiB pieces', 'real-0.25': 'Home line, peers that come and go',
          'public-0.25': 'Real peers, Ubuntu image'}
MARKS = '64 KiB', '1 MiB', '4 MiB'
data = collections.defaultdict(lambda: collections.defaultdict(dict))  # scene, tool, (machine, round)
wrong, failed, reads, broken = (collections.Counter() for _ in range(4))
for name in sys.argv[1:]:
    folder = Path(name).parent
    scene = folder.name.removeprefix('others-').rpartition('-')[0]
    for row in json.loads(Path(name).read_text()):
        key = scene, row['tool']
        broken[key] += len(row['reads']) != 6
        reads[key] += len(row['reads'])
        failed[key] += sum(None in r['times'] for r in row['reads'])
        wrong[key] += sum(not r['right'] and None not in r['times'] for r in row['reads'])
        if len(row['reads']) == 6:
            data[scene][row['tool']][str(folder), row['round']] = np.array(
                [[LIMIT if t is None else t for t in r['times']] for r in row['reads']])


def both(x):
    """The median and the 90th percentile of each column."""
    x = np.sort(x, axis=0)
    return np.array([np.median(x, axis=0), x[math.ceil(.9 * len(x)) - 1]])


def compare(mine, other, part):
    """The difference and its range, for the median and the slowest tenth of each mark. Only rounds that both have."""
    rounds = collections.defaultdict(list)
    for key in sorted(mine.keys() & other.keys()):
        rounds[key[0]].append((mine[key][part], other[key][part]))
    machines, rng = list(rounds.values()), np.random.default_rng(1)

    def difference(pairs):
        return both(np.concatenate([a for a, _ in pairs])) - both(np.concatenate([b for _, b in pairs]))

    drawn = [difference([machines[m][i] for m in rng.integers(0, len(machines), len(machines))
                         for i in rng.integers(0, len(machines[m]), len(machines[m]))]) for _ in range(DRAWS)]
    return difference([pair for machine in machines for pair in machine]), np.percentile(np.array(drawn), (2.5, 97.5), axis=0)


for scene in sorted(data, key=list(SCENES).index):
    tools = data[scene]
    print(f'\n### {SCENES[scene]}\n\n{len({m for t in tools.values() for m, _ in t})} machines.\n')
    print('| libtorrent | viewings |', ' | '.join(f'{kind}, {mark}' for kind in ('Start', 'Jump') for mark in MARKS), '| failed reads | wrong reads |')
    print('| --- |' + ' ---: |' * 9)
    for tool, rows in sorted(tools.items()):
        cells = [both(np.concatenate([r[part] for r in rows.values()])) for part in (slice(0, 1), slice(1, 6))]
        print(f'| {tool} | {len(rows)} |', ' | '.join(f'{c[0, i]:.2f} / {c[1, i]:.2f}' for c in cells for i in range(3)),
              f'| {failed[scene, tool]} of {reads[scene, tool]} | {wrong[scene, tool]} |', f'{broken[scene, tool]} viewings broke off' if broken[scene, tool] else '')
    for mine, other in (('2.1', '2.0'), ('2.1 unverified', '2.0 unverified'), ('2.1 default writes', '2.1'),
                        ('2.1 default writes unverified', '2.1 unverified')):
        if mine not in tools or other not in tools:
            continue
        print(f'\n{mine} minus {other}, seconds:\n')
        for kind, part in (('start', slice(0, 1)), ('jump', slice(1, 6))):
            real, (low, high) = compare(tools[mine], tools[other], part)
            for row, what in enumerate(('median', 'slowest tenth')):
                cells = []
                for i, mark in enumerate(MARKS):
                    d, a, b = real[row, i], low[row, i], high[row, i]
                    word = 'level' if a <= 0 <= b or abs(d) < LEVEL else 'slower' if d > 0 else 'faster'
                    cells.append(f'{mark} {d:+.2f} ({a:+.2f} to {b:+.2f}) {word}')
                print(f'- {kind}, {what}:', ', '.join(cells))
