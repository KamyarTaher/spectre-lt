"""tables.py FILE...: the tables of the other programs for benchmarks/RESULTS.md, from the raw data of all runs

A file is .../others-<profile>-<pieces>-<part>/others.json or .../others-public-<part>/others.json."""
import collections
import math
import os
import statistics as st
import sys

from raw import SCENE, checks_first, load

OURS = os.environ.get('SPECTRE_LT', '0.5.2 2026-12-24').split()  # version and date
# version, date, licence, checks a piece before it hands it over, what one has to know
ABOUT = {
    'spectre-lt': (*OURS, 'MIT', 'yes', 'default settings'),
    'spectre-lt unverified': (*OURS, 'MIT', 'no', '`--unverified`'),
    'TorrServer': ('MatriX.152', '2026-11-27', 'GPL-3.0', 'no', ''),
    'TorrServer streaming': ('MatriX.152', '2026-11-27', 'GPL-3.0', 'no', 'the preset "streaming" of its makers'),
    'TorrServer performance': ('MatriX.152', '2026-11-27', 'GPL-3.0', 'no', 'the preset "performance" of its makers'),
    'Stremio': ('server 4.24.0', '2026-12-17', 'closed', 'up to 512 KiB', 'the server of the desktop app and of the Docker image, with the Node.js of that image'),
    'Stremio fast': ('server 4.24.0', '2026-12-17', 'closed', 'up to 512 KiB', 'the profile "fast" from the settings of the app'),
    'Stremio ultra fast': ('server 4.24.0', '2026-12-17', 'closed', 'up to 512 KiB', 'the profile "ultra fast" from the settings of the app'),
    'stream-server': ('0.1.8', '2026-06-28', 'MIT', 'yes', 'a free server for the Stremio apps'),
    'rivulet-engine': ('0.37.0', '2026-12-21', 'MIT', 'yes', 'the server of a Kodi add-on'),
    'seedpipe': ('1.5.1', '2026-12-22', 'Apache-2.0', 'yes', ''),
    'webtorrent-cli': ('6.0.1', '2026-08-19', 'MIT', 'yes', 'one command for each film, so its start includes starting the program'),
    'peerflix': ('0.39.0', '2018-06-09', 'MIT', 'yes', 'the same'),
    'rqbit': ('9.1.0', '2026-10-29', 'Apache-2.0', 'yes', ''),
    'confluence': ('1.18.0', '2026-12-11', 'MPL-2.0', 'yes', ''),
    'distribyted': ('0.15.0', '2026-01-17', 'GPL-3.0', 'yes', 'takes magnet links only while it runs, so it first asks the peers for the metadata'),
    'BitPlay': ('1.1.0', '2026-08-14', 'MIT', 'yes', 'takes magnet links only, as above'),
    'Torrest': ('0.0.8', '2025-05-07', 'MIT', 'yes', 'read at once. Its Kodi add-on waits for 20 MiB first'),
    'Elementum': ('0.1.121', '2026-12-23', 'MIT', 'yes', 'gives out the address only after it has buffered'),
    'Tribler': ('8.4.3', '2026-06-18', 'GPL-3.0', 'yes', 'without its anonymous network, which it uses by default'),
    'webtor': ('self-hosted 2.2.4', '2026-12-23', 'MIT', 'yes', 'the address that its add-on for Stremio gives to the player'),
}
CELLS = {
    'public': 'Real peers: the Ubuntu 26.04 desktop image, 256 KiB pieces, a line of 40 Mbit/s',
    'real-0.25': 'Simulated home line, peers that come and go, 256 KiB pieces',
    'home-1': 'Simulated home line, fourteen seeds, 1 MiB pieces',
    'home-4': 'Simulated home line, fourteen seeds, 4 MiB pieces',
    'home-16': 'Simulated home line, fourteen seeds, 16 MiB pieces',
}
slowest = lambda v: sorted(v)[math.ceil(.9 * len(v)) - 1]
say = lambda x: 'failed' if x == math.inf else f'{x:.2f}' if x < 9.995 else f'{x:.1f}'

data, left_out = load(sys.argv[1:])
cells, settings, apart, paused = ({scene: tools for (scene, kind), tools in data.items() if kind == series} for series in ('', 'settings', 'webtor', 'pause'))
assert data and {scene for scene, _ in data} <= set(CELLS), sorted(data)
wrong = []


def table(cell, tools):
    assert set(tools) <= set(ABOUT), sorted(set(tools) - set(ABOUT))
    ours = None  # what spectre-lt needs with its default settings
    print('| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |\n| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |')
    for name in ABOUT:
        rows = tools.get(name)
        if not rows:
            continue
        starts = [r['reads'][0]['times'] if r['reads'] else [None] * 3 for r in rows]
        jumps = [x['times'] for r in rows for x in r['reads'][1:]]
        missing = 5 * len(rows) - len(jumps)  # After a start without data no jump was tried.
        values = []
        for v in starts, jumps + [[None] * 3] * missing:
            for i in range(3):
                x = [math.inf if t[i] is None else t[i] for t in v]
                values += st.median(x), slowest(x)
        ours = ours or values
        shown = [f'**{say(x)}**' if x != math.inf and float(say(x)) < (o if o == math.inf else float(say(o))) else say(x) for x, o in zip(values, ours)]
        line = [f'{a} / {b}' for a, b in zip(shown[::2], shown[1::2])]
        print(f'| {name} | {"yes" if checks_first(name, cell) else "no"} | ' + ' | '.join(line) + f' | {sum(t[2] is None for t in starts)} of {len(starts)} | {sum(t[2] is None for t in jumps) + missing} of {len(jumps) + missing} |')
        bad = sum(x.get('right') is False for r in rows for x in r['reads'])
        if bad:
            wrong.append(f'{name}, {SCENE[cell]}: {bad} of {sum(len(r["reads"]) for r in rows)} reads')


for cell in CELLS:
    if cell in cells:
        viewings = next(iter(cells[cell].values()))
        n = len({r['machine'] for r in viewings})
        print(f'\n### {CELLS[cell]}\n\n{n} machine{"s" * (n > 1)}, {len(viewings)} viewings with each program, five jumps in each.\n')
        table(cell, cells[cell])
if settings:
    print('\n### Two more settings, on machines of their own')
    for cell in CELLS:
        if cell in settings:
            print(f'\n{CELLS[cell]}, {len(next(iter(settings[cell].values())))} viewings with each:\n')
            table(cell, settings[cell])
if apart:
    print('\n### webtor, on machines of its own')
    for cell in CELLS:
        if cell in apart:
            print(f'\n{CELLS[cell]}, {len(next(iter(apart[cell].values())))} viewings with each:\n')
            table(cell, apart[cell])
if paused:
    print('\n### With a second between hanging up and jumping\n\nFor distribyted, which often gives nothing when the next request comes at once. The second is not counted. It makes the jump easier for every program, so spectre-lt gets it here too.')
    for cell in CELLS:
        if cell in paused:
            print(f'\n{CELLS[cell]}, {len(next(iter(paused[cell].values())))} viewings with each:\n')
            table(cell, paused[cell])
print('\n### Wrong bytes\n\n' + ('\n'.join('- ' + x for x in wrong) or 'None in any read.'))

print('\n### The programs\n\n| Program | Version | Released | Licence | Checks a piece before it hands it over | Note |\n| --- | --- | --- | --- | --- | --- |')
seen = {name for scenes in (cells, settings, apart) for tools in scenes.values() for name in tools}
for name, (version, date, licence, checks, note) in ABOUT.items():
    if name in seen:
        print(f'| {name} | {version} | {date} | {licence} | {checks} | {note} |')

print('\n### Failures\n')
for cell in CELLS:
    for series, note in (cells, ''), (settings, ' (beside the two more settings)'), (apart, ' (beside webtor)'), (paused, ' (with a pause)'):
        for name in ABOUT:
            why = collections.Counter()
            for r in series.get(cell, {}).get(name, []):
                for i, x in enumerate(r['reads']):
                    if x['times'][2] is None:
                        why['start' if not i else 'jump', 'wrong bytes' if x.get('right') is False else 'no data at all' if x['times'][0] is None else 'the first MiB but not all four' if x['times'][1] is not None else '64 KiB but not the first MiB'] += 1
                if r.get('error') and not r['reads']:
                    why['start', 'an error: ' + r['error'][:160].strip()] += 1
                elif r.get('error') and r['reads'][0]['times'][0] is not None:
                    why['viewing', 'an error: ' + r['error'][:160].strip()] += 1
            if why:
                print(f'- {name}{note * (name != "webtor")}, {SCENE[cell]}: ' + ', '.join(f'{n} {a}{"s" * (n > 1)} with {b}' for (a, b), n in why.items()))
if left_out:
    print('\n### Not counted\n\n' + '\n'.join('- ' + x for x in left_out))
