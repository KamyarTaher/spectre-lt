"""Record CPU contention for the whole benchmark slice during each client session."""
import os
from pathlib import Path
import time


def slice_dir():
    name = os.environ['SWARM_SLICE']
    if not Path('/proc/self/cgroup').read_text().startswith(f'0::/{name}/'):
        raise RuntimeError(f'Outside benchmark slice {name}')
    return Path('/sys/fs/cgroup') / name


def snapshot(group):
    psi = {}
    path = group / 'cpu.pressure'  # absent from kernels that leave PSI off, as on GitHub's machines
    for line in path.read_text().splitlines() if path.exists() else ():
        kind, *fields = line.split()
        values = dict(field.split('=') for field in fields)
        psi[kind] = {key: int(value) if key == 'total' else float(value) for key, value in values.items()}
    cpu = dict(line.split() for line in (group / 'cpu.stat').read_text().splitlines())
    # Time the hypervisor gave to other machines, in ticks, out of all CPU time.
    ticks = [int(n) for n in Path('/proc/stat').read_text().splitlines()[0].split()[1:9]]
    return dict(steal_ticks=ticks[7], total_ticks=sum(ticks), memory_bytes=int((group / 'memory.current').read_text()), throttled_us=int(cpu['throttled_usec']),
                time_us=time.monotonic_ns() // 1000, loadavg=[round(n, 2) for n in os.getloadavg()],
                cpu_pressure=psi)


def interval(before, after):
    # PSI totals are in microseconds. Unlike avg10, differences cover exactly this viewing.
    elapsed = after['time_us'] - before['time_us']
    pct = {}
    for kind in after['cpu_pressure']:
        delta = after['cpu_pressure'][kind]['total'] - before['cpu_pressure'][kind]['total']
        pct[kind] = round(100 * delta / elapsed, 3)
    total = after['total_ticks'] - before['total_ticks']
    steal = round(100 * (after['steal_ticks'] - before['steal_ticks']) / total, 3) if total else 0.0
    return dict(before=before, after=after, stall_pct=pct, steal_pct=steal)
