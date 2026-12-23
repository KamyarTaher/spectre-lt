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
import os, tempfile, time
import libtorrent as lt, _swarm
quiet = {'listen_interfaces': '127.0.0.1:0', 'enable_dht': False, 'enable_lsd': False, 'enable_upnp': False, 'enable_natpmp': False}
with tempfile.TemporaryDirectory() as folder:
    with open(os.path.join(folder, 'trial'), 'wb') as file:
        file.write(os.urandom(300_000))
    files = lt.file_storage()
    lt.add_files(files, file.name)
    torrent = lt.create_torrent(files, 65536)
    lt.set_piece_hashes(torrent, folder)
    info = lt.torrent_info(lt.bencode(torrent.generate()))
    here, there = lt.session(quiet), lt.session(quiet)
    _swarm.attach(here)
    seed = there.add_torrent({'ti': info, 'save_path': folder, 'flags': lt.torrent_flags.seed_mode})
    handle = here.add_torrent({'ti': info, 'save_path': os.path.join(folder, 'copy')})
    _swarm.read_order(handle, [(piece, 0, 4) for piece in reversed(range(info.num_pieces()))], 1)
    # The other one calls. libtorrent shows a plugin such a connection before it belongs to a torrent.
    seed.connect_peer(('127.0.0.1', here.listen_port()))
    limit = time.monotonic() + 20
    while not handle.status().is_seeding and time.monotonic() < limit:
        time.sleep(0.05)
    if not handle.status().is_seeding or not _swarm.fits():
        raise SystemExit('It does not work with the libtorrent that Python uses here.')
'''


def command(output, flags):
    major, minor = sys.version_info[:2]
    return [
        *shlex.split(os.environ.get('CXX', 'c++')), '-O2', '-shared', '-fPIC', '-o', str(output),
        str(PACKAGE / '_swarm.cpp'), f"-I{sysconfig.get_path('include')}",
        *shlex.split(flags), f'-lboost_python{major}{minor}', '-std=c++17',
    ]


def build(folder=PACKAGE):
    """Compile into folder and return the path. The old file stays in place until the new one has loaded."""
    folder = Path(folder)
    version = subprocess.run(['pkg-config', '--modversion', 'libtorrent-rasterbar'],
                             check=True, capture_output=True, text=True).stdout.strip()
    if not version.startswith('2.0.'):
        raise SystemExit(f'The native scheduler is not available for libtorrent {version}, only for 2.0. '
                         'spectre-lt works without it.')
    flags = subprocess.run(['pkg-config', '--cflags', '--libs', 'libtorrent-rasterbar'],
                           check=True, capture_output=True, text=True).stdout
    name = '_swarm' + sysconfig.get_config_var('EXT_SUFFIX')
    trial = folder / '_swarm_build' / 'spectre_lt'
    trial.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(command(trial / name, flags), check=True)
        # A process of its own: a module that does not fit could take this one down with it. A libtorrent that did
        # not come from the packages of the system, like the wheels on PyPI, does not know the types of this one.
        path = os.pathsep.join(filter(None, (str(trial), os.environ.get('PYTHONPATH'))))
        subprocess.run([sys.executable, '-c', TRY], check=True, env={**os.environ, 'PYTHONPATH': path})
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
