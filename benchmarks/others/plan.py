"""plan.py PROGRAMS MACHINES ROUNDS: which GitHub machine measures what, as the matrix of .github/workflows/compare.yml

PROGRAMS are names from tools.py with underscores for spaces, or "all". MACHINES is how many there are for each scene, ROUNDS how many viewings of
each program on each of them. spectre-lt always takes part, because everything is compared with it."""
import json
import sys

from tools import ALL

INSTALL = {'spectre-lt': '', 'spectre-lt unverified': '', 'TorrServer streaming': 'torrserver', 'TorrServer performance': 'torrserver', 'Stremio fast': 'stremio', 'Stremio ultra fast': 'stremio', 'rivulet-engine': 'rivulet', 'webtorrent-cli': 'webtorrent'}  # The others: in small letters.
SCENES = ('public', .25), ('real', .25), ('home', 1), ('home', 4), ('home', 16)
PAUSE = ', 1 s pause'


def plan(programs, machines, rounds):
    known = [name for name in ALL if not name.endswith(PAUSE)]
    names = known if programs.split() == ['all'] else [p.replace('_', ' ') for p in programs.split()]
    if wrong := [name for name in names if name not in known]:
        raise SystemExit(f'Unknown: {", ".join(wrong)}. There are: {" ".join(k.replace(" ", "_") for k in known)}')
    names = [name for name in known if name in names or name == 'spectre-lt']
    if not 1 <= machines <= 20 or not 1 <= rounds <= 12:
        raise SystemExit('1 to 20 machines for each scene, and 1 to 12 rounds')
    if machines * rounds < 4:
        raise SystemExit('At least 4 viewings of each program (machines times rounds). With fewer the noise decides')
    if len(names) * rounds > 150:  # With real peers a viewing takes about 100 seconds, and GitHub stops a job after six hours.
        raise SystemExit(f'{len(names)} programs and {rounds} rounds are too much for one machine. Take fewer rounds and more machines')

    def row(profile, pieces, part, rounds, tools):
        needs = dict.fromkeys(INSTALL.get(t, t.lower()) for t in (t.removesuffix(PAUSE) for t in tools))
        return dict(profile=profile, pieces=pieces, part=part, rounds=rounds, install=' '.join(filter(None, needs)), tools=' '.join(t.replace(' ', '_') for t in tools))
    rows = [row(profile, pieces, part, rounds, [n for n in names if profile != 'public' or n != 'Tribler'])  # With real peers Tribler looks up other people's torrents.
            for part in range(1, machines + 1) for profile, pieces in SCENES]
    if 'distribyted' in names:  # Often gives nothing when a jump comes at once, so it gets a second series, see OTHER-TOOLS.md.
        rows += [row(profile, pieces, 81, min(12, machines * rounds), [n + PAUSE for n in ('spectre-lt', 'spectre-lt unverified', 'distribyted')]) for profile, pieces in SCENES[:3]]
    return rows


if __name__ == '__main__':
    print(json.dumps({'include': plan(sys.argv[1], int(sys.argv[2]), int(sys.argv[3]))}))
