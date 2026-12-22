"""One new client, one add, one start and five far seeks."""
import base64
from contextlib import ExitStack
from functools import partial
from http.client import HTTPException
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from urllib.request import Request, urlopen


MIB = 1 << 20
LIMIT = 8
IP = '10.99.0.2'
OFFSETS = [0] + [n * MIB + 700_000 for n in (769, 1158, 1027, 1533, 1401)]


def buffered(handle, idx, engine=None):
    # Match TorrServer /cache, where a single written block counts. First
    # inspect partial pieces, then completed ones in case a hash just passed.
    if engine is not None and hasattr(engine, '_partial_pieces'):
        queue = engine._partial_pieces(handle)
    elif engine is not None and hasattr(engine, '_watch_blocks'):
        raise RuntimeError('Block reader lacks serialized queue snapshots')
    else:
        queue = handle.get_download_queue()  # Single caller on 0.1, 0.2 and sequential.
    return any(row['piece_index'] == idx and any(b['state'] >= 2 for b in row['blocks'])
               for row in queue) or handle.have_piece(idx)


def spectre(stack, root, version, raw, **mode):
    sys.path.insert(0, str(root / version))
    from spectre_lt import Config, HttpRangeBridge, RpcClient, __version__
    from spectre_lt.daemon import LtDaemon

    if version[0].isdigit() and version != __version__:
        raise RuntimeError(f'Expected {version}, imported {__version__}')
    cfg = Config(state_dir=Path.cwd() / 'state', data_dir=Path.cwd() / 'data',
                 stream_tmp_dir=Path.cwd() / 'tmp', sock_path=Path.cwd() / 'ctl.sock',
                 listen_interfaces=f'{IP}:6881', enable_dht=False)
    daemon = LtDaemon(config=cfg)
    daemon.start()
    stack.callback(daemon.stop)
    rpc = RpcClient(sock_path=cfg.sock_path)
    bridge = HttpRangeBridge(port=0, rpc_client=rpc, **mode)
    for server in (daemon, bridge):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    stack.callback(bridge.shutdown)

    def add():
        result = rpc.call('claim', torrent_b64=base64.b64encode(raw).decode(), file_index=0, intent='play')
        h = result['hash']

        def cached(offset):
            mt = daemon.engine._lookup_mt(h)
            return buffered(mt.handle, offset // mt.piece_length, daemon.engine)

        return f'http://127.0.0.1:{bridge.server_address[1]}/stream/{h}/0', cached

    asked = []
    handler = logging.Handler()
    handler.emit = lambda record: asked.append(1) if 'asked again' in str(record.msg) else None
    logger = logging.getLogger('spectre_lt')
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)

    def waste():
        status = next(iter(daemon.engine._iter_mts())).handle.status()
        return dict(asked_again=len(asked), redundant_bytes=status.total_redundant_bytes,
                    payload_bytes=status.total_payload_download)

    add.waste = waste
    return add


def sequential(stack, raw):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from bench_seek import SequentialBaselineServer

    def add():
        server = SequentialBaselineServer(raw, Path.cwd(), peer_ip=IP)
        stack.callback(server.close)
        return server.url, lambda offset: buffered(server.handle, offset // server.piece_len)

    return add


def torrserver(stack, binary, raw, *, verified=False):
    base = 'http://127.0.0.1:8090'
    log = stack.enter_context(open('server.log', 'wb'))
    proc = subprocess.Popen([binary, '--ip', '127.0.0.1', '--path', os.getcwd()],
                            stdout=log, stderr=subprocess.STDOUT)

    def stop():
        proc.terminate()
        try:
            proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    stack.callback(stop)
    for _ in range(100):
        try:
            with urlopen(base + '/echo', timeout=1):
                break
        except OSError:
            time.sleep(0.1)
    else:
        raise RuntimeError('TorrServer failed to start')

    def settings(action, **kwargs):
        req = Request(base + '/settings', json.dumps(dict(action=action, **kwargs)).encode(),
                      {'Content-Type': 'application/json'})
        with urlopen(req, timeout=8) as response:
            return json.load(response) if action == 'get' else response.read()

    # Keep the default comparison. For the other arm change just the
    # reader mode before adding a torrent, then check what the server kept.
    current = settings('get')
    if current.get('ResponsiveMode') is not True:
        raise RuntimeError('Unexpected TorrServer default read mode')
    if verified:
        settings('set', sets={**current, 'ResponsiveMode': False})
        if settings('get').get('ResponsiveMode') is not False:
            raise RuntimeError('TorrServer did not disable ResponsiveMode')

    def add():
        body = (b'--swarm\r\nContent-Disposition: form-data; name="save"\r\n\r\ntrue\r\n'
                b'--swarm\r\nContent-Disposition: form-data; name="file"; filename="sample.torrent"\r\n'
                b'Content-Type: application/x-bittorrent\r\n\r\n' + raw + b'\r\n--swarm--\r\n')
        req = Request(base + '/torrent/upload', body, {'Content-Type': 'multipart/form-data; boundary=swarm'})
        with urlopen(req, timeout=LIMIT) as response:
            h = json.load(response)['hash']

        def cached(offset):
            data = json.dumps({'action': 'get', 'hash': h}).encode()
            with urlopen(Request(base + '/cache', data, {'Content-Type': 'application/json'}), timeout=3) as response:
                state = json.load(response)
            return str(offset // state['PiecesLength']) in state['Pieces']

        return f'{base}/stream/sample.mkv?link={h}&index=1&play', cached

    return add


def timeout(*_):
    raise TimeoutError('deadline')


def read(url, src, offset, length, started):
    end = offset + length - 1
    req = Request(url, headers={'Range': f'bytes={offset}-{end}'})
    with urlopen(req, timeout=LIMIT) as response:
        if response.status != 206 or response.headers['Content-Range'] != f'bytes {offset}-{end}/{os.fstat(src.fileno()).st_size}':
            raise OSError('invalid HTTP range')
        data = response.read(length + 1)
    elapsed = time.monotonic() - started
    src.seek(offset)
    if len(data) != length or data != src.read(length):
        raise OSError('incorrect bytes')
    return round(elapsed, 6)


def measure(add, src):
    signal.signal(signal.SIGALRM, timeout)
    samples = []
    url = cached = None
    counter = Path('/sys/class/net/v0/statistics/rx_bytes')
    initial = int(counter.read_text())
    for offset in OFFSETS:
        if offset and url is None:
            samples.append({'offset': offset, 'seconds': None, 'error': 'add failed'})
            continue
        if offset and cached(offset):
            raise RuntimeError(f'Already buffered at {offset}')
        start = time.monotonic()
        signal.alarm(LIMIT)
        try:
            if not offset:
                url, cached = add()
            seconds = read(url, src, offset, 4 * MIB, start)
            sample = {'offset': offset, 'seconds': seconds}
        except (OSError, HTTPException) as exc:
            sample = {'offset': offset, 'seconds': None, 'error': type(exc).__name__ + ': ' + str(exc)}
        finally:
            signal.alarm(0)
        sample['received_bytes'] = int(counter.read_text()) - initial
        samples.append(sample)
        if offset != OFFSETS[-1] and sample['seconds'] is not None:
            signal.alarm(LIMIT)
            try:
                read(url, src, offset + 4 * MIB, 4 * MIB, time.monotonic())
            except (OSError, HTTPException) as exc:
                sample['continuation_error'] = str(exc)
            finally:
                signal.alarm(0)
    return samples


if __name__ == '__main__':
    import pressure

    pressure.slice_dir()
    directory, size, engine, binary, first = sys.argv[1:]
    root = Path(directory)
    raw = (root / f'{size}.torrent').read_bytes()
    with ExitStack() as stack:
        if engine == 'sequential':
            add = sequential(stack, raw)
        elif engine in ('TorrServer', 'TorrServer/verified'):
            add = torrserver(stack, binary, raw, verified=engine == 'TorrServer/verified')
        elif engine.endswith('verified'):
            tree, _, mode = engine.rpartition('/')
            add = spectre(stack, root, tree or 'head', raw, verified=mode == 'verified')
        else:
            add = spectre(stack, root, engine, raw)
        if (root / 'frames.json').exists():
            import frames

            sys.path.append(str(Path(__file__).resolve().parents[1]))
            from bench_seek import ffmpeg_decode_frame

            targets = json.loads((root / f'order-{size}.json').read_text())
            counter = Path('/sys/class/net/v0/statistics/rx_bytes')
            meta = json.loads((root / 'frames.json').read_text())
            hashes = meta['reference_thumbnails']
            if meta['profile'] == 'real':
                import real

                real.begin(root / size)
            decode = partial(ffmpeg_decode_frame, references=hashes)
            samples = frames.measure(add, targets[int(first):], decode, counter)
        else:
            with (root / 'sample.mkv').open('rb') as src:
                samples = measure(add, src)
        if hasattr(add, 'waste'):
            samples[-1].update(add.waste())
        print(json.dumps(samples), flush=True)
