"""The raw data of a comparison, as tables.py and compare.py count it.

A file is .../others-<scene>-<machine>/others.json. Machines 71 to 80 measured webtor apart, those from 81 on with a second of pause before each jump."""
import collections
import json
from pathlib import Path

PAUSE = ', 1 s pause'
SCENE = {'public': 'real peers', 'real-0.25': 'peers that come and go', 'home-1': 'home line, 1 MiB pieces', 'home-4': 'home line, 4 MiB pieces', 'home-16': 'home line, 16 MiB pieces'}


def load(files):
    """{(scene, series): {program: [viewing]}} and what does not count. The series are '', 'webtor' and 'pause'.

    Only whole rounds count, in which every program of the scene had its turn on that machine. A read with wrong bytes has failed."""
    machines, notes = collections.defaultdict(dict), []
    for f in sorted(files, key=lambda f: Path(f).parent.name):  # The same order each time, because the draws of compare.py go by it.
        scene, machine = Path(f).parent.name.removeprefix('others-').rsplit('-', 1)
        try:
            rows = json.loads(Path(f).read_text())
        except ValueError:
            notes.append(f'{SCENE[scene]}, machine {machine}: its file is not whole')
            continue
        machines[scene, 'pause' if int(machine) > 80 else 'webtor' if int(machine) > 70 else ''][int(machine)] = rows
    apart = any(series == 'webtor' for _, series in machines)
    out = {}
    for (scene, series), parts in sorted(machines.items(), key=lambda x: (list(SCENE).index(x[0][0]), x[0][1])):
        for rows in parts.values():  # With a series of its own webtor counts only there: in our large one its image did not start, by a mistake of ours.
            rows[:] = [r for r in rows if series or r['tool'] != 'webtor' or not apart]
        names, tools = {r['tool'] for rows in parts.values() for r in rows}, collections.defaultdict(list)
        for machine, rows in parts.items():
            for number in sorted({r['round'] for r in rows}):
                turn = [r for r in rows if r['round'] == number]
                broken = [r['tool'] for r in turn if r.get('error', '').startswith('the measuring itself failed')]
                missing = names - {r['tool'] for r in turn}
                if broken or missing:
                    notes.append(f'{SCENE[scene]}, machine {machine}, round {number}: ' + '; '.join(filter(None, [broken and 'the measuring failed for ' + ', '.join(broken), missing and 'without ' + ', '.join(sorted(missing))])))
                    continue
                for r in turn:
                    r['machine'] = machine
                    for read in r['reads']:
                        if read.get('right') is False:
                            read['times'] = [None] * 3
                    tools[r['tool'].removesuffix(PAUSE)].append(r)
        if tools:
            out[scene, series] = dict(tools)
    return out, notes
