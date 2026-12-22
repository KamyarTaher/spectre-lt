"""Refuse a benchmark on a busy Linux host, before creating any network."""
import os
from pathlib import Path
import sys
import time


def check(meminfo, load, threads):
    available = next((int(line.split()[1]) for line in meminfo.splitlines()
                      if line.startswith('MemAvailable:')), None)
    if available is None:
        raise SystemExit('Cannot determine MemAvailable from /proc/meminfo')
    if available < 8 * 1024**2:
        raise SystemExit(f'Only {available / 1024**2:.2f} GiB available, need at least 8 GiB')
    if load > threads:
        raise SystemExit(f'One-minute load {load:.2f} exceeds {threads} logical CPUs')


if __name__ == '__main__':
    # Encoding the film loads the host too: between two sizes, let our own work settle first.
    deadline = time.monotonic() + float(sys.argv[1] if len(sys.argv) > 1 else 0)
    threads = len(os.sched_getaffinity(0))
    while os.getloadavg()[0] > threads / 2 and time.monotonic() < deadline:
        time.sleep(2)
    check(Path('/proc/meminfo').read_text(), os.getloadavg()[0], threads)
