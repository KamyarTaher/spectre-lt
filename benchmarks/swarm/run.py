"""Rotate client order inside each namespace, then summarize the raw viewings."""
import datetime
import json
import math
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import tempfile
from typing import TYPE_CHECKING


if __package__ or TYPE_CHECKING:
    from . import pressure, real
else:
    import pressure, real


def seed_rx(root, size):
    # All namespaces share a PID namespace. The hub receives each seed's
    # transmissions on the peer side of that seed's veth (run.sh, node).
    hub = json.loads((root / size / 'hub.json').read_text())
    lines = Path(f"/proc/{hub['pid']}/net/dev").read_text().splitlines()[2:]
    counters = {}
    for line in lines:
        link, fields = line.split(':', 1)
        ip = hub['links'].get(link.strip())
        if ip:
            counters[ip] = int(fields.split()[0])
    if len(counters) != len(hub['links']):
        raise RuntimeError('Incomplete seed link counters')
    return counters


def run(root, size, index, rounds, binary, *engines):
    group = pressure.slice_dir()
    frames = root / 'frames.json'
    engines = list(engines)
    metadata = json.loads(frames.read_text()) if frames.exists() else {}
    mixed = metadata.get('profile') == 'real'
    seeks = len(metadata['targets']) if frames.exists() else 5
    version = None
    if binary:
        engines.insert(1, 'TorrServer')
        if frames.exists() and 'verified' in engines:
            engines.insert(2, 'TorrServer/verified')
        version = subprocess.check_output([binary, '--version'], cwd=root / size, text=True, stderr=subprocess.STDOUT).strip()
    if os.environ.get('STREAM_ONLY') == '1' and 'sequential' in engines:
        engines.remove('sequential')
    trials = []
    for n in range(int(rounds)):
        if frames.exists():
            # Every engine in this round sees the identical, preselected order.
            # Change phase after each cycle to vary the engine slot a target sees.
            targets = json.loads(frames.read_text())['targets']
            shift = (n + n // seeks) % seeks
            (root / f'order-{size}.json').write_text(json.dumps(targets[shift:] + targets[:shift]))
        k = (int(index) + n) % len(engines)
        for engine in engines[k:] + engines[:k]:
            first = 0
            while first < seeks:
                print(f'{size} MiB round {n+1}: {engine} (seek {first+1})', flush=True)
                if mixed:
                    real.prepare(root / size)
                rx = seed_rx(root, size)
                before = pressure.snapshot(group)
                samples = viewing(root, size, engine, binary, first)
                host = pressure.interval(before, pressure.snapshot(group))
                if len(samples) < 2:
                    raise RuntimeError('Target already buffered after a fresh start')
                # Includes protocol, retransmissions and teardown. A small delta
                # can be ARP or other control traffic, not evidence of payload.
                deltas = {ip: count - rx[ip] for ip, count in seed_rx(root, size).items()}
                trials.append(dict(engine=engine, round=n+1, samples=samples, host=host,
                                   hub_rx_bytes_by_seed=deltas))
                if mixed:
                    trials[-1]['peer_changes'] = real.observed(root / size)
                print(size, engine, [s['seconds'] for s in samples], flush=True)
                (root / f'{size}.json').write_text(json.dumps(dict(torrserver=version, trials=trials)))
                first += len(samples) - 1


def viewing(root, size, engine, binary, first):
    with tempfile.TemporaryDirectory(dir=root / size) as tmp:
        cmd = [sys.executable, '-B', Path(__file__).with_name('trial.py'), root, size, engine, binary, str(first)]
        env = dict(os.environ, HOME=tmp, TMPDIR=tmp)
        result = subprocess.run(cmd, cwd=tmp, env=env, stdout=subprocess.PIPE, timeout=160)
        log = Path(tmp) / 'server.log'
        if result.returncode and log.exists():
            print(log.read_text(errors='replace')[-2000:], file=sys.stderr)
        result.check_returncode()
        return json.loads(result.stdout)


def stats(samples):
    values = sorted(s['seconds'] if s['seconds'] is not None else math.inf for s in samples)
    n = len(values)
    median, p90 = statistics.median(values), values[math.ceil(0.9 * n) - 1]

    def fmt(x):
        return f'{x:.3f}' if math.isfinite(x) else 'FAIL'

    return f'{fmt(median):>7} {fmt(p90):>7} {n:3} {values.count(math.inf):4}'


def report(root, out):
    import libtorrent as lt

    results = dict(date=str(datetime.date.today()), kernel=platform.release(),
                   python=platform.python_version(), libtorrent=lt.__version__, pieces={})
    group = pressure.slice_dir()
    controls = ('cpu.weight', 'cpu.max', 'io.weight', 'memory.max', 'memory.swap.max', 'memory.peak')
    results['slice'] = {k: (group / k).read_text().strip() for k in controls}
    results['revisions'] = {p.parent.name: p.read_text().strip() for p in root.glob('*/revision.txt')}
    results['seed_links'] = (root / 'peers.txt').read_text().splitlines()
    results['infohashes'] = {}
    if (root / 'frames.json').exists():
        results.update(json.loads((root / 'frames.json').read_text()))
    for size in (0.25, 1, 4, 16):
        if not (root / f'{size}.json').exists():
            continue  # SIZES left it out
        data = json.loads((root / f'{size}.json').read_text())
        results['torrserver'] = data['torrserver']
        results['pieces'][str(size)] = data['trials']
        ti = lt.torrent_info((root / f'{size}.torrent').read_bytes())
        results['infohashes'][str(size)] = str(ti.info_hash())
    Path(out).write_text(json.dumps(results, indent=2) + '\n')
    summary(results)


def summary(results):
    if 'profile' in results:
        print(f"First decoded frame, {results['profile']} swarm")
        print('First seek after each open and subsequent seeks, seconds')
        print('MiB Engine                median     p90   n fail     median     p90   n fail')
        for size, trials in results['pieces'].items():
            for engine in dict.fromkeys(t['engine'] for t in trials):
                rows = [t['samples'] for t in trials if t['engine'] == engine]
                first = stats([row[1] for row in rows if len(row) > 1])
                later = [s for row in rows for s in row[2:]]
                print(f'{size:>3} {engine:20} {first}    {stats(later) if later else "none"}')
    print('Seconds            Start                       Seek')
    print('MiB Engine        median     p90   n fail     median     p90   n fail')
    for size, trials in results['pieces'].items():
        known = '0.2.0', '0.1.0', 'verified', 'unverified', 'sequential', 'TorrServer'
        for engine in dict.fromkeys((*known, *(t['engine'] for t in trials))):
            rows = [t['samples'] for t in trials if t['engine'] == engine]
            if rows:
                starts = stats([r[0] for r in rows])
                seeks = stats([s for r in rows for s in r[1:]])
                print(f'{size:>3} {engine:12} {starts}    {seeks}')


if __name__ == '__main__':
    if len(sys.argv) == 2:
        summary(json.loads(Path(sys.argv[1]).read_text()))
    elif sys.argv[1] == 'report':
        report(Path(sys.argv[2]), sys.argv[3])
    else:
        run(Path(sys.argv[1]), *sys.argv[2:])
