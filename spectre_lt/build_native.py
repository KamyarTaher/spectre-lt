"""Build the native block scheduler for the libtorrent of this machine: python3 -m spectre_lt.build_native

It works with the packages of Debian and Ubuntu, and needs a C++17 compiler:
apt install g++ pkg-config python3-dev python3-libtorrent libtorrent-rasterbar-dev libboost-python-dev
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
LOADED = """
import libtorrent
print(next(line.split()[-1] for line in open('/proc/self/maps') if 'libtorrent-rasterbar' in line))
"""
TRY = """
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
    while not handle.status().is_seeding and not _swarm.failure() and time.monotonic() < limit:
        time.sleep(0.05)
    if not handle.status().is_seeding or _swarm.failure():
        raise SystemExit('It does not work: ' + (_swarm.failure() or 'nothing came'))
"""


def said(*command):
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()


def owner(path):
    """The Debian package that a file comes from, and its version."""
    name = said('dpkg-query', '-S', path).partition(': ')[0]
    return name, said('dpkg-query', '-W', '-f', '${Version}', name)


def library():
    """The build id of the libtorrent that Python loads, and the flags for it.

    The plugin reaches into the objects of libtorrent. Where things are in them depends on the version and on how the
    library was built. The headers and the flags of a package tell it right, for the library of the same package.
    """
    path = said(sys.executable, '-c', LOADED)
    config = said('pkg-config', '--variable=pcfiledir', 'libtorrent-rasterbar') + '/libtorrent-rasterbar.pc'
    flags = said('pkg-config', '--cflags', '--libs', 'libtorrent-rasterbar')
    read = said(*compiler(), '-M', '-x', 'c++', '-include', 'libtorrent/version.hpp', *shlex.split(flags), '/dev/null')
    header = next(name for name in read.split() if name.endswith('/libtorrent/version.hpp'))
    packages = {name: owner(name) for name in (path, config, header)}
    if len({version for _, version in packages.values()}) != 1:
        raise SystemExit(f'Python loads another libtorrent than the one there are headers for: {packages}')
    found = [line.split()[-1] for line in said('readelf', '-n', path).splitlines() if 'Build ID:' in line]
    if not found:
        raise SystemExit(f'{path} has no build id')
    return found[0], flags


def compiler():
    return shlex.split(os.environ.get('CXX', 'c++'))


def copies():
    """Every spectre-lt that this Python finds.

    After pip install, python3 -m in the folder of the source code finds the package there, but the command spectre-lt starts the
    installed one. Both need the module.
    """
    found = [Path(entry or '.', 'spectre_lt').resolve() for entry in sys.path]
    return list(dict.fromkeys([PACKAGE, *(folder for folder in found if (folder / 'build_native.py').is_file() and (folder / '_swarm.cpp').is_file())]))


def command(output, build_id, flags, source=PACKAGE):
    major, minor = sys.version_info[:2]
    return [
        *compiler(), '-O2', '-shared', '-fPIC', '-o', str(output), str(source / '_swarm.cpp'),
        f"-I{sysconfig.get_path('include')}", *shlex.split(flags), f'-DLIBRARY="{build_id}"',
        f'-lboost_python{major}{minor}', '-std=c++17',
    ]


def build(folder=PACKAGE):
    """Compile into folder and return the path. The old file stays in place until the new one has loaded."""
    folder = Path(folder)
    version = said('pkg-config', '--modversion', 'libtorrent-rasterbar')
    if not version.startswith('2.0.'):
        raise SystemExit(f'The native scheduler is not available for libtorrent {version}, only for 2.0. '
                         'spectre-lt works without it.')
    build_id, flags = library()
    name = '_swarm' + sysconfig.get_config_var('EXT_SUFFIX')
    trial = folder / '_swarm_build' / 'spectre_lt'
    trial.mkdir(parents=True, exist_ok=True)
    try:
        source = folder if (folder / '_swarm.cpp').is_file() else PACKAGE
        subprocess.run(command(trial / name, build_id, flags, source), check=True)
        # A process of its own: a module that does not fit could take this one down with it.
        path = os.pathsep.join(filter(None, (str(trial), os.environ.get('PYTHONPATH'))))
        subprocess.run([sys.executable, '-c', TRY], check=True, env={**os.environ, 'PYTHONPATH': path}, timeout=60)
        os.replace(trial / name, folder / name)
    finally:
        shutil.rmtree(trial.parent)
    return folder / name


def main(argv=None):
    argparse.ArgumentParser(prog='python3 -m spectre_lt.build_native', description=__doc__.partition(':')[0]).parse_args(argv)
    try:
        for folder in copies():
            print('Built', build(folder), flush=True)
    except (OSError, subprocess.SubprocessError) as exc:
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            print(exc.stderr.strip(), file=sys.stderr)
        raise SystemExit(f'The native scheduler was not built: {exc}\n\n{__doc__.partition(chr(10) * 2)[2].strip()}') from exc


if __name__ == '__main__':
    main()
