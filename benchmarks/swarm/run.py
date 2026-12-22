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


def run(root, size, index, rounds, binary, *engines):
    engines = list(engines)
    version = None
    if binary:
        engines.insert(1, 'TorrServer')
        version = subprocess.check_output([binary, '--version'], cwd=root / size, text=True, stderr=subprocess.STDOUT).strip()
    trials = []
    for n in range(int(rounds)):
        k = (int(index) + n) % len(engines)
        for engine in engines[k:] + engines[:k]:
            with tempfile.TemporaryDirectory(dir=root / size) as tmp:
                print(f'{size} MiB round {n+1}: {engine}', flush=True)
                cmd = [sys.executable, '-B', Path(__file__).with_name('trial.py'), root, size, engine, binary]
                env = dict(os.environ, HOME=tmp, TMPDIR=tmp)
                result = subprocess.run(cmd, cwd=tmp, env=env, stdout=subprocess.PIPE, timeout=130)
                log = Path(tmp) / 'server.log'
                if result.returncode and log.exists():
                    print(log.read_text(errors='replace')[-2000:], file=sys.stderr)
                result.check_returncode()
                samples = json.loads(result.stdout)
                trials.append(dict(engine=engine, round=n+1, samples=samples))
                print(size, engine, [s['seconds'] for s in samples], flush=True)
                (root / f'{size}.json').write_text(json.dumps(dict(torrserver=version, trials=trials)))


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
                   python=platform.python_version(), libtorrent=lt.version, pieces={})
    for size in (1, 4, 16):
        data = json.loads((root / f'{size}.json').read_text())
        results['torrserver'] = data['torrserver']
        results['pieces'][str(size)] = data['trials']
    Path(out).write_text(json.dumps(results, indent=2) + '\n')
    summary(results)


def summary(results):
    print('Seconds            Start                       Seek')
    print('MiB Engine        median     p90   n fail     median     p90   n fail')
    for size, trials in results['pieces'].items():
        for engine in ('0.2.0', '0.1.0', 'verified', 'unverified', 'sequential', 'TorrServer'):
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
