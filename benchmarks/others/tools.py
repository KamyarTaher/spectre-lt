"""One viewing with one program that hands over a torrent while it is still downloading.

    tools.py TOOL TORRENT REFERENCE OFFSET...      in an empty folder of its own

Every program is treated the same. Its daemon is started, if it has one. WARM seconds pass. Then the clock runs: the torrent is added, and the first 4 MiB
of the film are read from the program's own HTTP address, as a player does: ask for everything from a place on, take what comes, hang up.
Then the same at each OFFSET, one jump after the other. Noted are the seconds until 64 KiB, 1 MiB and 4 MiB are here. An answer that is no
data (the address is not there yet, an error) is asked again 20 times a second, a connection that ends is taken up again where it ended.
After LIMIT seconds it counts as failed. All that was read is compared with REFERENCE: the film, or a folder with one file for each place.
Where the tools are: TOOLS (install.sh puts them there). Which spectre-lt: SPECTRE, or the one this file belongs to. The network interface to
count on: IFACE."""
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import shutil
import signal
import subprocess
import sys
import threading
import time
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener

MIB = 1 << 20
MARKS = 64 * 1024, MIB, 4 * MIB
LIMIT = float(os.environ.get('LIMIT', 60))
WARM = float(os.environ.get('WARM') or 0)  # how long a daemon has been running when the film is added
TOOLS = Path(os.environ.get('TOOLS') or Path.home() / 'tools')
SPECTRE = Path(os.environ.get('SPECTRE') or Path(__file__).resolve().parents[2])
opener = build_opener(ProxyHandler({}))


def bdecode(data, i=0):
    """(value, end), and for the info dictionary also where it begins and ends."""
    c = data[i:i + 1]
    if c == b'i':
        e = data.index(b'e', i)
        return int(data[i + 1:e]), e + 1
    if c in b'ld':
        out, i = [], i + 1
        while data[i:i + 1] != b'e':
            v, j = bdecode(data, i)
            if c == b'd' and len(out) % 2 == 1 and out[-1] == b'info':
                bdecode.info = i, j
            out.append(v)
            i = j
        return (dict(zip(out[::2], out[1::2])) if c == b'd' else out), i + 1
    e = data.index(b':', i)
    n = int(data[i:e])
    return data[e + 1:e + 1 + n], e + 1 + n


class Tool:
    note, pause = '', 0  # seconds between hanging up and jumping

    def __init__(self, torrent):
        self.path = Path(torrent).resolve()
        self.raw = self.path.read_bytes()
        meta, _ = bdecode(self.raw)
        a, b = bdecode.info
        self.hash = hashlib.sha1(self.raw[a:b]).hexdigest()
        self.name = meta[b'info'][b'name'].decode()  # One file, so also the name of the file.
        self.trackers = list(dict.fromkeys([meta[b'announce'], *(t for tier in meta.get(b'announce-list', []) for t in tier)] if b'announce' in meta else []))
        self.magnet = f'magnet:?xt=urn:btih:{self.hash}&dn={quote(self.name)}' + ''.join('&tr=' + quote(t.decode(), safe='') for t in self.trackers)
        self.here, self.proc, self.headers = Path.cwd(), None, {}

    def __enter__(self):
        self.log = open('log.txt', 'wb')
        try:
            self.start()
        except BaseException:  # Python does not call __exit__ then, and what has started would run on beside the next program.
            self.__exit__()
            raise
        return self

    def __exit__(self, *_):
        for sig, seconds in ((signal.SIGTERM, 15), (signal.SIGKILL, 10)):  # Time to say goodbye to its peers.
            for p in self.procs:
                try:
                    os.killpg(p.pid, sig)
                except ProcessLookupError:
                    pass
            end = time.monotonic() + seconds
            while time.monotonic() < end and any(p.poll() is None for p in self.procs):
                time.sleep(.05)

    procs = ()

    def run(self, *cmd, **env):
        p = subprocess.Popen([str(c) for c in cmd], stdin=subprocess.DEVNULL, stdout=self.log, stderr=subprocess.STDOUT, start_new_session=True,
                             env={**os.environ, **{k: str(v) for k, v in env.items()}})
        self.procs = *self.procs, p
        return p

    def alive(self):
        for p in self.procs:
            if p.poll() is not None:
                raise RuntimeError(f'it has ended with {p.returncode}')

    def ready(self, url, seconds=60):
        """Until its HTTP server answers, whatever it says."""
        end = time.monotonic() + seconds
        while True:
            self.alive()
            try:
                return opener.open(Request(url, headers=self.headers), timeout=5).read()
            except HTTPError:
                return b''
            except OSError:
                if time.monotonic() > end:
                    raise RuntimeError('its HTTP server never answered')
                time.sleep(.05)

    def call(self, url, data=None, method=None, kind='application/json', timeout=LIMIT):
        if isinstance(data, (dict, list)):
            data = json.dumps(data).encode()
        headers = {**self.headers, **({'Content-Type': kind} if data is not None else {})}
        with opener.open(Request(url, data, headers, method=method), timeout=timeout) as r:
            body = r.read()
        try:
            return json.loads(body) if body else None
        except ValueError:
            return body

    def start(self):
        pass

    def add(self):
        """The address of the film."""
        raise NotImplementedError


def multipart(name, data):
    return (f'--part\r\nContent-Disposition: form-data; name="{name}"; filename="film.torrent"\r\nContent-Type: application/x-bittorrent\r\n\r\n'.encode()
            + data + b'\r\n--part--\r\n'), 'multipart/form-data; boundary=part'


class Spectre(Tool):
    options, tree, library = (), '', ''

    def path_of(self):
        """Of the trees in TOOLS/trees, each with the module for its own libtorrent."""
        return f"{TOOLS}/trees/{self.tree}:{(TOOLS / 'trees' / self.tree / 'python').read_text().strip()}" if self.tree else SPECTRE

    def start(self):
        env = dict(SPECTRE_LT_STATE_DIR=self.here / 'state', SPECTRE_LT_DATA_DIR=self.here / 'data', PYTHONPATH=self.path_of())
        self.run(sys.executable, '-m', 'spectre_lt.daemon', **env)
        sys.path.insert(0, str(SPECTRE))
        from spectre_lt import RpcClient
        self.rpc = RpcClient(sock_path=self.here / 'state/ctl.sock')
        end = time.monotonic() + 30
        while True:
            self.alive()
            try:
                health = self.rpc.call('health', timeout=2)
                assert health['native_scheduler'] == ('deadlines' not in self.tree), 'the wrong scheduler'
                assert not self.library or health['libtorrent'].startswith(self.library), health['libtorrent']
                break
            except OSError:
                if time.monotonic() > end:
                    raise
                time.sleep(.05)
        self.run(sys.executable, '-m', 'spectre_lt.stream', '--port', 8765, '--sock', self.here / 'state/ctl.sock', *self.options, **env)
        self.ready('http://127.0.0.1:8765/')

    def add(self):
        import base64
        h = self.rpc.call('claim', torrent_b64=base64.b64encode(self.raw).decode(), file_index=0, intent='play')['hash']
        return f'http://127.0.0.1:8765/stream/{h}/0'


class SpectreUnverified(Spectre):
    options = ('--unverified',)


class SpectrePause(Spectre):
    """To compare with a program that needs the second."""
    pause = 1


class SpectreUnverifiedPause(SpectreUnverified):
    pause = 1


class TorrServer(Tool):
    def start(self):
        self.run(TOOLS / 'torrserver', '--ip', '127.0.0.1', '--port', 8090, '--path', self.here)
        self.ready('http://127.0.0.1:8090/echo')

    def add(self):
        body, kind = multipart('file', self.raw)
        h = self.call('http://127.0.0.1:8090/torrent/upload', body, kind=kind)
        h = (h[0] if isinstance(h, list) else h)['hash']
        return f'http://127.0.0.1:8090/stream/{quote(self.name)}?link={h}&index=1&play'


class TorrServerStreaming(TorrServer):
    """The preset "streaming" that its makers ship for the administrator (server/tgbot/admin_preset.go)."""
    preset = dict(CacheSize=256 * MIB, PreloadCache=75, ReaderReadAHead=95, ConnectionsLimit=50, ResponsiveMode=True)

    def start(self):
        super().start()
        now = self.call('http://127.0.0.1:8090/settings', dict(action='get'))
        self.call('http://127.0.0.1:8090/settings', dict(action='set', sets={**now, **self.preset}))
        kept = self.call('http://127.0.0.1:8090/settings', dict(action='get'))
        assert all(kept[k] == v for k, v in self.preset.items()), kept


class TorrServerPerformance(TorrServerStreaming):
    """The preset "performance" from the same file."""
    preset = dict(CacheSize=512 * MIB, PreloadCache=95, ReaderReadAHead=100, ConnectionsLimit=100, TorrentDisconnectTimeout=60, PeersListenPort=0,
                  DownloadRateLimit=0, UploadRateLimit=0, RetrackersMode=1, ResponsiveMode=True)


class Stremio(Tool):
    """The server of the desktop app and of the Docker image, started as the image starts it."""
    settings = None

    def start(self):
        self.run(TOOLS / 'node14/bin/node', TOOLS / 'stremio/server.js', APP_PATH=self.here / 'stremio', NO_CORS=1, CASTING_DISABLED=1,
                 FFMPEG_BIN=shutil.which('ffmpeg') or '', FFPROBE_BIN=shutil.which('ffprobe') or '')
        self.ready('http://127.0.0.1:11470/settings')
        if self.settings:
            self.call('http://127.0.0.1:11470/settings', self.settings)
            kept = self.call('http://127.0.0.1:11470/settings')['values']
            assert all(kept[k] == v for k, v in self.settings.items()), kept

    def add(self):
        self.call('http://127.0.0.1:11470/create', dict(blob=self.raw.hex()))
        return f'http://127.0.0.1:11470/{self.hash}/0'


class StremioFast(Stremio):
    """The profile between the default and "ultra fast", from the same file as that one."""
    settings = dict(btDownloadSpeedHardLimit=39321600, btDownloadSpeedSoftLimit=4194304, btHandshakeTimeout=20000, btMaxConnections=200, btMinPeersForStable=10, btRequestTimeout=4000)


class StremioUltraFast(Stremio):
    """The fastest torrent profile that the app offers in its settings (stremio-web, useStreamingOptions.ts)."""
    settings = dict(btDownloadSpeedHardLimit=78643200, btDownloadSpeedSoftLimit=8388608, btHandshakeTimeout=25000, btMaxConnections=400, btMinPeersForStable=10, btRequestTimeout=6000)


class StreamServer(Tool):
    def start(self):
        self.run(TOOLS / 'stream-server', '--no-tray')
        self.ready('http://127.0.0.1:11470/heartbeat')

    def add(self):
        said = self.call('http://127.0.0.1:11470/create', dict(blob=self.raw.hex()))
        if 'error' in said:
            raise RuntimeError(said['error'])
        return f'http://127.0.0.1:11470/{self.hash}/0'


class Rivulet(Stremio):
    """The server of the Rivulet add-on, with the same interface as Stremio's."""
    def start(self):
        self.run(TOOLS / 'rivulet/rivulet-engine', APP_PATH=self.here / 'rivulet', BIND_ADDRESS='127.0.0.1')
        self.ready('http://127.0.0.1:11470/settings')


class Seedpipe(Tool):
    def start(self):
        self.run(TOOLS / 'seedpipe/seedpipe', 'serve', '--listen', '127.0.0.1:7373')
        self.ready('http://127.0.0.1:7373/healthz')

    def add(self):
        self.call('http://127.0.0.1:7373/api/v1/torrents', self.raw, kind='application/x-bittorrent')
        return f'http://127.0.0.1:7373/stream/{self.hash}/0'


class WebTorrent(Tool):
    note = 'the command is started for each film, that is part of its start'

    def add(self):
        self.run('node', TOOLS / 'webtorrent/node_modules/webtorrent-cli/bin/cmd.js', 'download', self.path, '--port', 8000, '--out', self.here / 'out', '--quiet')
        return f'http://127.0.0.1:8000/webtorrent/{self.hash}/{quote(self.name)}'


class Peerflix(Tool):
    note = WebTorrent.note

    def add(self):
        self.run('node', TOOLS / 'peerflix/node_modules/peerflix/app.js', self.path, '--port', 8888, '--path', self.here / 'buffer', '--quiet')
        return 'http://127.0.0.1:8888/'


class Rqbit(Tool):
    def start(self):
        self.run(TOOLS / 'rqbit', '--http-api-listen-addr', '127.0.0.1:3030', 'server', 'start', self.here / 'downloads')
        self.ready('http://127.0.0.1:3030/')

    def add(self):
        said = self.call('http://127.0.0.1:3030/torrents?overwrite=true', self.raw, kind='application/octet-stream')
        return f'http://127.0.0.1:3030/torrents/{said["id"]}/stream/0'


class Confluence(Tool):
    def start(self):
        self.run(TOOLS / 'go/bin/confluence', '-addr=127.0.0.1:8080')
        self.ready('http://127.0.0.1:8080/health')

    def add(self):
        self.call(f'http://127.0.0.1:8080/metainfo?ih={self.hash}', self.raw, kind='application/x-bittorrent')
        return f'http://127.0.0.1:8080/data?ih={self.hash}&path={quote(self.name)}'


class Distribyted(Tool):
    note = 'takes magnet links only, so it asks the peers for the metadata first'

    def start(self):
        # A folder takes films only when it has something in it at the start: one byte that nobody has.
        (self.here / 'other.torrent').write_bytes(b'd4:infod6:lengthi1e4:name5:other12:piece lengthi16384e6:pieces20:' + bytes(20) + b'ee')
        (self.here / 'config.yaml').write_text('http:\n  ip: 127.0.0.1\n  port: 4444\n  httpfs: true\ntorrent:\n  metadata_folder: ./metadata\nlog:\n  path: ./logs\nroutes:\n  - name: films\n    torrents:\n      - torrent_path: ./other.torrent\n')
        self.run(TOOLS / 'distribyted', '--config', self.here / 'config.yaml')
        self.ready('http://127.0.0.1:4444/api/status')

    def add(self):
        self.call('http://127.0.0.1:4444/api/routes/films/torrent', dict(magnet=self.magnet))
        return f'http://127.0.0.1:4444/fs/films/{quote(self.name)}'


class DistribytedPause(Distribyted):
    """All its readers share one. When the old request closes it after the new one has begun, the new one never gets anything. So once more with time between the two."""
    pause = 1


class BitPlay(Tool):
    note = Distribyted.note

    def start(self):
        (self.here / 'client').symlink_to(TOOLS / 'bitplay/client')
        self.run(TOOLS / 'bitplay/bitplay')
        self.ready('http://127.0.0.1:3347/api/v1/capabilities')

    def add(self):
        h = self.call('http://127.0.0.1:3347/api/v1/torrent/add', dict(Magnet=self.magnet))['sessionId']
        return f'http://127.0.0.1:3347/api/v1/torrent/{h}/stream/0'


class Torrest(Tool):
    """Read at once. Its Kodi add-on waits for 20 MiB first."""
    def start(self):
        self.run(TOOLS / 'torrest/torrest', '--port', 8080, '--settings', self.here / 'settings.json')
        self.ready('http://127.0.0.1:8080/status')

    def add(self):
        body, kind = multipart('torrent', self.raw)
        self.call('http://127.0.0.1:8080/add/torrent?ignore_duplicate=true', body, kind=kind)
        self.call(f'http://127.0.0.1:8080/torrents/{self.hash}/files/0/download', method='PUT')
        return f'http://127.0.0.1:8080/torrents/{self.hash}/files/0/serve'


class Elementum(Tool):
    """Through the playback sessions of its JSON API, which give out the address once it has buffered as much as it wants."""
    note = 'gives out the address only after it has buffered'

    def start(self):
        folders = 'profile', 'temp', 'library', 'torrents', 'downloads'
        for k in folders:  # It wants to find them.
            (self.here / k).mkdir()
        self.run(TOOLS / 'elementum', f'-configPath={self.here}/settings.json', '-localHost=127.0.0.1', '-localPort=65220', '-disableParentProcessWatcher',
                 *(f'-{k}Path={self.here}/{k}' for k in folders))
        self.ready('http://127.0.0.1:65220/api/system/info')

    def add(self):
        api = 'http://127.0.0.1:65220/api/playback'
        file = self.here / 'temp' / f'{self.hash}.torrent'  # Where it puts those it has fetched itself. It plays no others.
        file.write_bytes(self.raw)
        s = self.call(api, dict(uri=str(file), type='movie', tmdb_id=10378))
        end = time.monotonic() + LIMIT
        while s['state'] != 'ready':
            if s['state'] in ('error', 'stopped') or time.monotonic() > end:
                raise RuntimeError(f'its playback session says {json.dumps(s)[:300]}')
            time.sleep(.05)
            s = self.call(f'{api}/{s["id"]}')
        # A session that nobody asks about for a minute is closed, also while its film is read. So its clients keep asking.
        threading.Thread(target=self.ask, args=(f'{api}/{s["id"]}',), daemon=True).start()
        url = s['stream_url']
        return url if url.startswith('http') else 'http://127.0.0.1:65220' + url

    def ask(self, url):
        while True:
            time.sleep(10)
            try:
                self.call(url)
            except (OSError, HTTPException):
                pass


class Tribler(Tool):
    note = 'without its anonymous network, which it would use by default'

    def start(self):
        self.headers = {'X-Api-Key': 'bench'}
        python, path = TOOLS / 'tribler/venv/bin/python', f'{TOOLS}/tribler/pyipv8:{TOOLS}/tribler/src'
        if os.environ.get('LAB'):  # It waits up to 30 s for 60 peers of the DHT before it adds a torrent. A lab without internet has none, so not there. In the public swarm it keeps that.
            (self.here / 'state/git').mkdir(parents=True)
            subprocess.run([python, '-c', "import json, sys; from tribler.tribler_config import DEFAULT_CONFIG as c; c['libtorrent']['dht_readiness_timeout'] = 0; json.dump(c, open(sys.argv[1], 'w'))",
                            self.here / 'state/git/configuration.json'], env={**os.environ, 'PYTHONPATH': path}, stdout=self.log, stderr=subprocess.STDOUT, check=True)
        self.run(python, TOOLS / 'tribler/src/run_tribler.py', '-s', '--log-level', 'INFO', TSTATEDIR=self.here / 'state', CORE_API_PORT=20100, CORE_API_KEY='bench', PYTHONPATH=path)
        self.ready('http://127.0.0.1:20100/api/settings', 90)

    def add(self):
        (self.here / 'downloads').mkdir()
        said = self.call(f'http://127.0.0.1:20100/api/downloads?anon_hops=0&safe_seeding=false&destination={quote(str(self.here / "downloads"))}', self.raw, 'PUT', 'applications/x-bittorrent')
        return f'http://127.0.0.1:20100/api/downloads/{said["infohash"]}/stream/0'


class Webtor(Tool):
    """The self-hosted image of webtor.io. The address is the one that its add-on for Stremio gives to the player: the export "download"."""
    note = 'seventeen services in one container'
    site = 'http://127.0.0.1:8080'
    podman = 'sudo', '-n', 'nsenter', '-t', '1', '-m', 'podman'  # With the machine's own files: the lab has another /sys.

    def start(self):
        # In our network. It refuses trackers in a local network, which the lab's is.
        self.run(*self.podman, 'run', '--rm', '--pull=never', '--name', 'webtor', '--network', f'ns:/proc/{os.getpid()}/ns/net', '-e', f'DOMAIN={self.site}',
                 *(('-e', 'ALLOW_LOCAL_NETWORKS=true') if os.environ.get('LAB') else ('--dns', '1.1.1.1')), 'localhost/webtor')
        end, web = time.monotonic() + 240, build_opener(ProxyHandler({}), HTTPCookieProcessor())
        while True:  # As its own tests do: until the page is there, and a key made there opens the interface.
            self.alive()
            try:
                token = re.search(r'name="_csrf"\s+value="([^"]*)"', web.open(f'{self.site}/profile', timeout=10).read().decode())[1]
                try:
                    web.open(f'{self.site}/api-credentials/generate', urlencode({'_csrf': token}).encode(), timeout=10).read()
                except HTTPError as exc:  # The key is made. Then it sends the browser on to a page that is not there.
                    if exc.code != 404:
                        raise
                key = json.loads(web.open(f'{self.site}/api-credentials/key', timeout=10).read())['key']
                self.headers = {'Authorization': f'Bearer {key}'}
                self.call(f'{self.site}/api/v1/library')
                return
            except (OSError, HTTPException, TypeError, ValueError):
                if time.monotonic() > end:
                    raise RuntimeError('its interface never answered')
                time.sleep(.5)

    def add(self):
        h = self.call(f'{self.site}/api/v1/resource', self.raw, kind='application/x-bittorrent')['id']
        url = self.call(f'{self.site}/api/v1/resource/{h}/export/0')['exports']['download']['url']
        self.headers = {}  # The address has all it needs.
        return url

    def __exit__(self, *_):  # It belongs to root.
        subprocess.run([*self.podman, 'rm', '--force', '--volumes', '--ignore', 'webtor'], stdin=subprocess.DEVNULL, stdout=self.log, stderr=subprocess.STDOUT, timeout=60)
        for proc in self.procs:
            proc.wait(20)


ALL = {'spectre-lt': Spectre, 'spectre-lt unverified': SpectreUnverified, 'spectre-lt, 1 s pause': SpectrePause, 'spectre-lt unverified, 1 s pause': SpectreUnverifiedPause, 'TorrServer': TorrServer, 'TorrServer streaming': TorrServerStreaming, 'TorrServer performance': TorrServerPerformance, 'Stremio': Stremio, 'Stremio fast': StremioFast, 'Stremio ultra fast': StremioUltraFast, 'stream-server': StreamServer,
       'rivulet-engine': Rivulet, 'seedpipe': Seedpipe,
       'webtorrent-cli': WebTorrent, 'peerflix': Peerflix, 'rqbit': Rqbit, 'confluence': Confluence, 'distribyted': Distribyted, 'distribyted, 1 s pause': DistribytedPause, 'BitPlay': BitPlay, 'Torrest': Torrest,
       'Elementum': Elementum, 'Tribler': Tribler, 'webtor': Webtor}


for tree, library in (('2.0', '2.0.16'), ('2.1', '2.1.3'), ('2.1 default writes', '2.1.3'), ('2.1 deadlines', '2.1.3')):
    for more, base in (('', Spectre), (' unverified', SpectreUnverified)):
        ALL[tree + more] = type(tree + more, (base,), dict(tree=tree.replace(' ', '_'), library=library))


def received():
    try:
        return int(Path(f'/sys/class/net/{os.environ.get("IFACE", "v0")}/statistics/rx_bytes').read_text())
    except OSError:
        return 0


def read(tool, url, offset, began):
    """What a player does: ask for everything from here on, take 4 MiB, hang up."""
    data, times, said, asked, before, end = bytearray(), [None] * len(MARKS), [], 0, received(), began + LIMIT
    while len(data) < MARKS[-1] and time.monotonic() < end:
        asked += 1
        at = offset + len(data)
        try:
            tool.alive()
            request = Request(url, headers={**tool.headers, 'Range': f'bytes={at}-', 'User-Agent': 'Lavf/61.7.100'})
            with opener.open(request, timeout=max(.1, end - time.monotonic())) as r:
                where = r.headers.get('Content-Range') or ''
                if not (r.status == 206 and where.startswith(f'bytes {at}-') or r.status == 200 and not at):
                    raise OSError(f'{r.status} {where}')
                while len(data) < MARKS[-1] and (chunk := r.read1(65536)):
                    data += chunk
                    for i, mark in enumerate(MARKS):
                        if times[i] is None and len(data) >= mark:
                            times[i] = round(time.monotonic() - began, 4)
                    if time.monotonic() > end:
                        break
            if len(data) < MARKS[-1]:
                said.append(f'ended after {len(data)} bytes')
        except RuntimeError as exc:
            said.append(str(exc))
            break
        except (OSError, HTTPException) as exc:
            said.append(f'{type(exc).__name__}: {exc}'[:160])
            time.sleep(.05)
    for i, mark in enumerate(MARKS):  # What came after the end is late.
        if times[i] is not None and times[i] > LIMIT:
            times[i] = None
    return dict(offset=offset, times=times, asked=asked, said=list(dict.fromkeys(said))[:3], received=received() - before), bytes(data)


def right(reference, offset, data):
    data = data[:MARKS[-1]]  # The last chunk may go past it, and a file for one place ends there.
    if reference.is_dir():
        with (reference / str(offset)).open('rb') as f:
            return data == f.read(len(data))
    with reference.open('rb') as f:
        f.seek(offset)
        return data == f.read(len(data))


def main(name, torrent, reference, *offsets):
    tool, reference, out = ALL[name](torrent), Path(reference).resolve(), dict(tool=name, reads=[])
    try:
        began = time.monotonic()
        with tool:
            out['ready'] = round(time.monotonic() - began, 3)
            time.sleep(WARM)  # A daemon has done its work at the start by then and knows its way around the DHT. For a program without one it is a pause.
            if os.environ.get('REAL'):  # The peers that come and go do so by this clock.
                sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'swarm'))
                import real
                real.begin(Path(os.environ['REAL']))
            began = time.monotonic()
            try:
                url = tool.add()
                out['added'] = round(time.monotonic() - began, 3)
            except (OSError, HTTPException, RuntimeError, KeyError, TypeError) as exc:
                detail = exc.read()[:300].decode(errors='replace') if isinstance(exc, HTTPError) else ''
                out['error'] = f'adding it failed: {type(exc).__name__}: {exc} {detail}'[:400]
                return
            for offset in (0, *map(int, offsets)):
                if offset:
                    time.sleep(tool.pause)
                r, data = read(tool, url, offset, began if not offset else time.monotonic())
                r['right'] = right(reference, offset, data)
                out['reads'].append(r)
                if not offset and r['times'][0] is None:
                    out['error'] = 'no data at the start, no jump was tried'
                    break
    except (OSError, HTTPException, RuntimeError, AssertionError, subprocess.SubprocessError) as exc:
        out['error'] = f'it did not start: {type(exc).__name__}: {exc}'[:400]
    finally:
        out['MiB'] = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss >> 10  # the most that one of its processes ever held
        print(json.dumps(out), flush=True)


if __name__ == '__main__':
    main(*sys.argv[1:])
