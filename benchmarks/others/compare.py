"""compare.py FILE...: where spectre-lt is ahead of each other program, level with it, or behind.

A comparison is one swarm and piece size, start or jump, the first 64 KiB, 1 MiB or 4 MiB, median or slowest tenth. Level: the difference may be nothing, by
20,000 draws of whole viewings (95 %), or it is under 0.03 s. A read that failed counts as the 60 seconds it was given. At the end stands how the count changes
when machines are drawn first and then rounds on them, because the viewings of one machine are alike."""
import collections
import math
import site
import sys

from raw import PAUSE, SCENE, checks_first, load
sys.path.append(site.getusersitepackages())
import numpy as np

LIMIT, DRAWS = 60., 20000
LATER = 'TorrServer performance', 'Stremio fast'  # What counts from the series of the two more settings. The other programs there are only for comparison.
MODES = 'spectre-lt', 'spectre-lt unverified'
slot = lambda n: math.ceil(.9 * n) - 1
pick = {'median': lambda v: (v[..., (v.shape[-1] - 1) // 2] + v[..., v.shape[-1] // 2]) / 2, 'slowest tenth': lambda v: v[..., slot(v.shape[-1])]}  # of sorted values


def times(row):
    t = [[LIMIT if x is None else x for x in read['times']] for read in row['reads']]
    return t + [[LIMIT] * 3] * (6 - len(t))  # After a start without data no jump was tried. Those count too.


def count(data, machines_first):
    """How often spectre-lt is ahead, level and behind for each program, and a line for each comparison in which it is not ahead."""
    rng, score, notes = np.random.default_rng(1), collections.defaultdict(collections.Counter), collections.defaultdict(list)
    total = collections.defaultdict(collections.Counter)  # by mode, and whether the other program checks first
    for (scene, series), tools in data.items():
        once, drawn, own = {}, {}, collections.defaultdict(list)  # the figure itself, and that of each draw
        for n, row in enumerate(tools[MODES[0]]):
            own[row['machine']].append(n)
        if machines_first:  # The same machines and rounds for all programs, which took turns there.
            many = np.array([len(own[m]) for m in own])
            first = np.concatenate([[0], np.cumsum(many)[:-1]])  # Viewings are in the order of their machines.
            chosen = np.repeat(rng.integers(0, len(own), (DRAWS, len(own))), max(1, round(many.mean())), axis=1)
            matched = first[chosen] + rng.integers(0, many[chosen])
        for name, rows in tools.items():
            v = np.array([times(r) for r in rows])  # viewings, 6 reads, 3 marks
            sets = matched if machines_first else rng.integers(0, len(v), (DRAWS, len(v)))
            for kind, part in (('start', slice(0, 1)), ('jump', slice(1, 6))):
                for i in range(3):
                    x = v[:, part, i]
                    many_x = np.sort(x[sets].reshape(DRAWS, -1), axis=-1)
                    for q, of in pick.items():
                        once[name, kind, i, q], drawn[name, kind, i, q] = float(of(np.sort(x.ravel()))), of(many_x)
        for name in tools:
            if name in MODES or (series == 'settings' and name not in LATER):
                continue
            for mine in MODES:
                if mine not in tools:
                    continue
                shown = name + PAUSE * (series == 'pause')
                for kind in ('start', 'jump'):
                    for i, what in enumerate(('64 KiB', '1 MiB', '4 MiB')):
                        for q in pick:
                            lo, hi = np.percentile(drawn[mine, kind, i, q] - drawn[name, kind, i, q], (2.5, 97.5))
                            m, t = once[mine, kind, i, q], once[name, kind, i, q]
                            v = 'level' if lo <= 0 <= hi or abs(m - t) < .03 else 'ahead' if m < t else 'behind'
                            score[shown, mine][v] += 1
                            if series in ('', 'webtor'):
                                total[mine, checks_first(name, scene)][v] += 1
                            if v != 'ahead':
                                notes[shown, mine].append((v, f'{SCENE[scene]}, {kind}, first {what}, {q}: {m:.2f} against {t:.2f} s'))
    return score, total, notes


say = lambda c: '{}, {}, {}'.format(*(c[k] for k in ('ahead', 'level', 'behind'))) if c else 'not measured'
data, left_out = load(sys.argv[1:])
score, overall, notes = count(data, False)
ORDER = ['TorrServer', 'TorrServer streaming', 'TorrServer performance', 'Stremio', 'Stremio fast', 'Stremio ultra fast', 'stream-server', 'rivulet-engine', 'seedpipe', 'webtorrent-cli', 'peerflix', 'rqbit', 'confluence', 'distribyted', 'BitPlay',
         'Torrest', 'Elementum', 'Tribler', 'webtor', 'distribyted' + PAUSE]
names = sorted({n for n, _ in score}, key=ORDER.index)
print('| Program | checks before it hands over | against spectre-lt (default): ahead, level, behind | against spectre-lt --unverified: ahead, level, behind |\n| --- | --- | ---: | ---: |')
for n in names:
    print(f'| {n} | {"up to 512 KiB" if n.startswith("Stremio") else "yes" if checks_first(n, "") else "no"} | ' + ' | '.join(say(score.get((n, o))) for o in MODES) + ' |')
for want in ('behind', 'level'):
    found = [(n, o, [t for k, t in notes.get((n, o), []) if k == want]) for o in MODES for n in names]
    total = sum(len(lines) for _, _, lines in found)
    print(f'\n### Where spectre-lt is {want}: {total}' if want == 'behind' else f'\n<details><summary>Where spectre-lt is {want}: {total}</summary>')
    for n, o, lines in found:
        if lines:
            print(f'\n**{o} against {n}** ({len(lines)})\n\n' + '\n'.join('- ' + x for x in lines))
print('\n</details>')
_, strict, _ = count(data, True)
print('\n**All programs together**, without the series with a pause and the two more settings (ahead, level, behind):\n\n| Against | Draws | spectre-lt (default) | spectre-lt --unverified |\n| --- | --- | ---: | ---: |')
for against, kinds in ('all', (True, False)), ('those that check first', (True,)), ('those that do not', (False,)):
    for what, t in ('whole viewings, as above', overall), ('machines first, then rounds on them', strict):
        print(f'| {against} | {what} | ' + ' | '.join(say(sum((t[mode, kind] for kind in kinds), collections.Counter())) for mode in MODES) + ' |')
if left_out:
    print('\nNot counted:\n\n' + '\n'.join('- ' + x for x in left_out))
