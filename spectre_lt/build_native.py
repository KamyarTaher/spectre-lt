"""Build the native block scheduler for the libtorrent of this machine: python3 -m spectre_lt.build_native

It works on Linux with libtorrent 2.0 and 2.1, and needs its headers and a C++17 compiler. On Debian and Ubuntu:
apt install g++ pkg-config python3-dev python3-libtorrent libtorrent-rasterbar-dev libboost-python-dev
README.md has the packages of other systems, and how to build libtorrent from source.
"""
import argparse
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import sysconfig

PACKAGE = Path(__file__).resolve().parent
LOADED = """
import libtorrent
print(libtorrent.__version__)
files = {line[line.index('/'):].strip() for line in open('/proc/self/maps', errors='replace') if '/' in line}
for name in 'libtorrent-rasterbar.so', 'libboost_python':
    print(next((file for file in files if file.rpartition('/')[2].startswith(name)), ''))
"""
TRY = """
import os, tempfile, time
import libtorrent as lt, _swarm
if os.path.dirname(os.path.realpath(_swarm.__file__)) != os.getcwd():
    raise SystemExit(f'Python has loaded another module: {_swarm.__file__}')
quiet = {'listen_interfaces': '127.0.0.1:0', 'enable_dht': False, 'enable_lsd': False, 'enable_upnp': False, 'enable_natpmp': False}
with tempfile.TemporaryDirectory() as folder:
    with open(os.path.join(folder, 'trial'), 'wb') as file:
        file.write(os.urandom(300_000))
    files = lt.file_storage()
    lt.add_files(files, file.name)
    torrent = lt.create_torrent(files, 65536)
    lt.set_piece_hashes(torrent, folder)
    info = lt.torrent_info(lt.bencode(torrent.generate()))
    here, there = lt.session({**quiet, 'torrent_connect_boost': 77}), lt.session(quiet)
    _swarm.attach(here)
    seed = there.add_torrent({'ti': info, 'save_path': folder, 'flags': lt.torrent_flags.seed_mode})
    handle = here.add_torrent({'ti': info, 'save_path': os.path.join(folder, 'copy')})
    pieces = [(piece, 0, 4) for piece in reversed(range(info.num_pieces()))]

    def fetch(count):
        _swarm.read_order(handle, pieces[:count], 1)
        limit = time.monotonic() + 20
        while handle.status().num_pieces < count and not _swarm.failure() and time.monotonic() < limit:
            time.sleep(0.05)
        if handle.status().num_pieces < count or _swarm.failure():
            raise SystemExit('It does not work: ' + (_swarm.failure() or 'nothing came'))

    # The other one calls. libtorrent shows a plugin such a connection before it belongs to a torrent.
    seed.connect_peer(('127.0.0.1', here.listen_port()))
    fetch(len(pieces) - 1)  # With the last one libtorrent forgets the seed.
    if not _swarm.fits(handle, 77, len(pieces) - 1):
        raise SystemExit('This libtorrent was not built with the flags that its .pc file names')
    fetch(len(pieces))
"""


def said(*command):
    return subprocess.run(command, check=True, capture_output=True, text=True, env={**os.environ, 'LC_ALL': 'C'}).stdout.strip()


def owner(path):
    """The Debian package that a file comes from, and its version. None when it comes from none."""
    try:
        name = said('dpkg-query', '-S', path).partition(': ')[0]
    except (FileNotFoundError, subprocess.CalledProcessError):
        return None
    return name, said('dpkg-query', '-W', '-f', '${Version}', name)


def one_installation(path, config, header, loaded):
    """Whether these were installed together: all where the .pc file says, and of one version.

    So it is with one package for all, as on Arch, and after a `make install`. Whether the library was built with the flags
    that the .pc file names, the trial finds out: see fits() in _swarm.cpp.
    """
    prefix, folder = (said('pkg-config', f'--variable={name}', 'libtorrent-rasterbar') for name in ('prefix', 'libdir'))
    places = {path: folder, config: f'{folder}/pkgconfig', header: f'{prefix}/include/libtorrent'}
    return (all(os.path.dirname(os.path.realpath(file)) == os.path.realpath(place) for file, place in places.items())
            and f'"{loaded}"' in Path(header).read_text())


def library():
    """The build id of the libtorrent that Python loads, and the flags for it.

    The plugin reaches into the objects of libtorrent. Where things are in them depends on the version and on how the
    library was built. So all three have to come from one package or one installation. Whether they fit indeed, the trial
    finds out.
    """
    loaded, path, boost = (said(sys.executable, '-c', LOADED) + '\n\n').split('\n')[:3]
    if not loaded.startswith(('2.0.', '2.1.')):
        raise SystemExit(f'The native scheduler is not available for libtorrent {loaded}, only for 2.0 and 2.1. '
                         'spectre-lt works without it.')
    if not path:
        raise SystemExit(f'The libtorrent {loaded} that Python loads has the library inside, like the packages of PyPI, and '
                         'there are no headers for it. The native scheduler needs the libtorrent of your distribution, or '
                         'one built from source. spectre-lt works without it.')
    config = said('pkg-config', '--variable=pcfiledir', 'libtorrent-rasterbar') + '/libtorrent-rasterbar.pc'
    flags = said('pkg-config', '--cflags', '--libs', 'libtorrent-rasterbar')
    read = said(*compiler(), '-M', '-x', 'c++', '-include', 'libtorrent/version.hpp', *shlex.split(flags), '/dev/null')
    header = next(name for name in read.split() if name.endswith('/libtorrent/version.hpp'))
    packages = {name: owner(name) for name in (path, config, header)}
    if not any(packages.values()):
        if not one_installation(path, config, header, loaded):
            raise SystemExit(f'Python loads another libtorrent ({loaded}) than the one there are headers for: {list(packages)}')
    elif None in packages.values() or len({version for _, version in packages.values()}) != 1:
        raise SystemExit(f'Python loads another libtorrent than the one there are headers for: {packages}')
    # libtorrent and this module also share objects of Boost. Its libraries have the version in their name.
    names = said(*compiler(), '-E', '-dM', '-x', 'c++', '-include', 'boost/version.hpp', *shlex.split(flags), '/dev/null')
    built_with, there = re.search(r'\.so\.(\d+\.\d+)', boost), re.search(r'BOOST_LIB_VERSION "(\d+_\d+)', names)
    if built_with and there and built_with[1] != there[1].replace('_', '.'):
        raise SystemExit(f'The libtorrent that Python loads was built with Boost {built_with[1]}, and the headers here are of '
                         f'Boost {there[1].replace("_", ".")}. Install those of {built_with[1]}.')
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
    folder = Path(folder).resolve()
    if not sys.platform.startswith('linux'):
        raise SystemExit('The native scheduler is only available on Linux. spectre-lt works without it.')
    build_id, flags = library()
    name = '_swarm' + sysconfig.get_config_var('EXT_SUFFIX')
    trial = folder / '_swarm_build' / 'spectre_lt'
    trial.mkdir(parents=True, exist_ok=True)
    try:
        source = folder if (folder / '_swarm.cpp').is_file() else PACKAGE
        subprocess.run(command(trial / name, build_id, flags, source), check=True)
        # A process of its own: a module that does not fit could take this one down with it.
        # The folder of the new module comes first, so that Python takes no other one.
        path = os.pathsep.join([str(trial), *(os.path.abspath(p) for p in os.environ.get('PYTHONPATH', '').split(os.pathsep) if p)])
        trial_run = [sys.executable, '-W', 'ignore::DeprecationWarning', '-c', TRY]
        subprocess.run(trial_run, check=True, cwd=trial, env={**os.environ, 'PYTHONPATH': path}, timeout=60)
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
