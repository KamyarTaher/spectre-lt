"""versions.py FILE...: spectre-lt beside itself, with libtorrent 2.1 and 2.0 or with and without its scheduler, from the raw data.

A file is .../others-<scene>-<pieces>-<part>/others.json. Behind each difference stands its range (95 % of the draws: first machines, then
rounds). Level is a range that holds zero, or a difference under 0.03 s. A read that failed counts as the 60 seconds it was given. After a
start without data no jump was tried."""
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
wrong, failed, dead = (collections.defaultdict(collections.Counter) for _ in range(3))  # scene and tool, then (machine, round)
for name in sys.argv[1:]:
    folder = Path(name).parent
    scene = folder.name.removeprefix('others-').rpartition('-')[0]
    for row in json.loads(Path(name).read_text()):
        key, viewing = (scene, row['tool']), (str(folder), row['round'])
        times = np.array([[LIMIT if t is None else t for t in r['times']] for r in row['reads']])
        dead[key][viewing] += len(times) == 1
        failed[key][viewing] += sum(None in r['times'] for r in row['reads'][1:])
        wrong[key][viewing] += sum(not r['right'] and None not in r['times'] for r in row['reads'])
        data[scene][row['tool']][viewing] = times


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
    print(f'\n### {SCENES[scene]}')
    beside = {m for m, _ in tools.get('2.0', ())}  # The machines that measured the default writes of 2.1 had no 2.0. They get a table of their own.
    for apart in (False, True):
        taken = {tool: {key: r for key, r in rows.items() if (key[0] not in beside) == apart} for tool, rows in tools.items()}
        taken = {tool: rows for tool, rows in taken.items() if rows}
        if not taken:
            continue
        print(f'\nMachines: {len({m for rows in taken.values() for m, _ in rows})}\n')
        print('| libtorrent | viewings |', ' | '.join(f'{kind}, {mark}' for kind in ('Start', 'Jump') for mark in MARKS), '| starts without data | failed jumps | wrong reads |')
        print('| --- |' + ' ---: |' * 10)
        for tool, rows in sorted(taken.items()):
            cells = [both(np.concatenate([r[part] for r in rows.values()])) for part in (slice(0, 1), slice(1, 6))]
            print(f'| {tool} | {len(rows)} |', ' | '.join(f'{c[0, i]:.2f} / {c[1, i]:.2f}' for c in cells for i in range(3)),
                  '|', ' | '.join(str(sum(count[key] for key in rows)) for count in (dead[scene, tool], failed[scene, tool], wrong[scene, tool])), '|')
    for mine, other in (('2.1', '2.0'), ('2.1 unverified', '2.0 unverified'), ('2.1 default writes', '2.1'),
                        ('2.1 default writes unverified', '2.1 unverified'),
                        ('2.1', '2.1 deadlines'), ('2.1 unverified', '2.1 deadlines unverified')):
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
