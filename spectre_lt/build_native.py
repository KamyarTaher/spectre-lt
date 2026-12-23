"""Build the native block scheduler for the libtorrent of this machine: python3 -m spectre_lt.build_native

It needs a C++17 compiler and the headers of libtorrent and Boost.Python. On Debian and Ubuntu:
apt install g++ pkg-config python3-dev libtorrent-rasterbar-dev libboost-python-dev
"""
import argparse
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import sysconfig

PACKAGE = Path(__file__).resolve().parent
TRY = '''
import libtorrent, _swarm
_swarm.attach(libtorrent.session({
    'listen_interfaces': '127.0.0.1:0', 'enable_dht': False, 'enable_lsd': False, 'enable_upnp': False, 'enable_natpmp': False}))
'''


def command(output, flags):
    major, minor = sys.version_info[:2]
    return [
        *shlex.split(os.environ.get('CXX', 'c++')), '-O2', '-std=c++17', '-shared', '-fPIC', '-o', str(output),
        str(PACKAGE / '_swarm.cpp'), f"-I{sysconfig.get_path('include')}",
        *shlex.split(flags), f'-lboost_python{major}{minor}',
    ]


def build(folder=PACKAGE):
    """Compile into folder and return the path. The old file stays in place until the new one has loaded."""
    folder = Path(folder)
    flags = subprocess.run(['pkg-config', '--cflags', '--libs', 'libtorrent-rasterbar'],
                           check=True, capture_output=True, text=True).stdout
    name = '_swarm' + sysconfig.get_config_var('EXT_SUFFIX')
    trial = folder / '_swarm_build' / 'spectre_lt'
    trial.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(command(trial / name, flags), check=True)
        # A process of its own: a module that does not fit could take this one down with it. A libtorrent that did
        # not come from the packages of the system, like the wheels on PyPI, does not know the types of this one.
        subprocess.run([sys.executable, '-c', TRY], check=True, env={**os.environ, 'PYTHONPATH': str(trial)})
        os.replace(trial / name, folder / name)
    finally:
        shutil.rmtree(trial.parent)
    return folder / name


def main(argv=None):
    argparse.ArgumentParser(prog='python3 -m spectre_lt.build_native', description=__doc__.partition(':')[0]).parse_args(argv)
    try:
        print('Built', build())
    except (OSError, subprocess.CalledProcessError) as exc:
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            print(exc.stderr.strip(), file=sys.stderr)
        raise SystemExit(f'The native scheduler was not built: {exc}\n\n{__doc__.partition(chr(10) * 2)[2].strip()}') from exc


if __name__ == '__main__':
    main()
