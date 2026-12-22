#!/usr/bin/env python3
"""Read a free Linux image from its real, public swarm: a start, then five jumps, 4 MiB each.

  public_swarm.py TORRENT [TORRSERVER_BINARY] [--rounds N]

Every viewing runs in a process and a folder of its own, and the order changes from round to round. Times are
seconds until the first MiB and until all 4 MiB are here. The swarm is never the same twice: compare engines
within one run only, and use a torrent whose licence lets you.
"""
import argparse
import base64
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request as web

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
MIB = 1 << 20
PLACES = 0, .5, .25, .75, .1, .9
PORT = 18090


def view(url, size):
    seen = []
    for place in PLACES:
        a, began, first, n = int(size * place), time.monotonic(), None, 0
        try:
            with web.urlopen(web.Request(url, headers={'Range': f'bytes={a}-{a + 4 * MIB - 1}'}), timeout=12) as r:
                while n < 4 * MIB and (data := r.read(64 * 1024)):
                    n += len(data)
                    if first is None and n >= MIB:
                        first = round(time.monotonic() - began, 2)
        except OSError:
            n = 0
        seen.append([first, round(time.monotonic() - began, 2)] if n == 4 * MIB else None)
    return seen


def spectre(raw, verified):
    from spectre_lt import Config, HttpRangeBridge, RpcClient
    from spectre_lt.daemon import LtDaemon

    here = Path.cwd()
    config = Config(state_dir=here / 'state', data_dir=here / 'data', stream_tmp_dir=here / 'tmp',
                    sock_path=here / 'ctl.sock', listen_interfaces='0.0.0.0:0', enable_dht=True)
    daemon = LtDaemon(config=config)
    daemon.start()
    rpc = RpcClient(sock_path=config.sock_path)
    bridge = HttpRangeBridge(port=0, rpc_client=rpc, verified=verified)
    for server in (daemon, bridge):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    meta = rpc.call('claim', torrent_b64=base64.b64encode(raw).decode(), file_index=0, intent='play')
    seen = view(f"http://127.0.0.1:{bridge.server_address[1]}/stream/{meta['hash']}/0", meta['file_size'])
    status = daemon.engine._lookup_mt(meta['hash']).handle.status()
    return dict(seen=seen, peers=status.num_peers, received=status.total_payload_download,
                twice=status.total_redundant_bytes)


def torrserver(raw, binary, size):
    base = f'http://127.0.0.1:{PORT}'
    server = subprocess.Popen([binary, '--ip', '127.0.0.1', '--port', str(PORT), '--path', os.getcwd()],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                web.urlopen(base + '/echo', timeout=1).read()
                break
            except OSError:
                time.sleep(0.1)
        body = (b'--x\r\nContent-Disposition: form-data; name="save"\r\n\r\ntrue\r\n--x\r\nContent-Disposition: '
                b'form-data; name="file"; filename="a.torrent"\r\n\r\n' + raw + b'\r\n--x--\r\n')
        reply = web.urlopen(web.Request(base + '/torrent/upload', body,
                                        {'Content-Type': 'multipart/form-data; boundary=x'}), timeout=10)
        return dict(seen=view(f"{base}/stream/a?link={json.load(reply)['hash']}&index=1&play", size))
    finally:
        server.terminate()
        server.wait()


def summary(viewings):
    print(f"{'':32}first MiB after a jump     4 MiB after a jump")
    print(f"{'':32}median   p90               median   p90    failed/n  received twice")
    for name in dict.fromkeys(v['engine'] for v in viewings):
        mine = [v for v in viewings if v['engine'] == name and any(v['seen'])]  # Without a single peer: no viewing.
        jumps = [x or [12, 12] for v in mine for x in v['seen'][1:]]
        if not jumps:
            continue
        cells = []
        for column in zip(*jumps):
            cells.append(f'{statistics.median(column):6.2f} {sorted(column)[-(-9 * len(column) // 10) - 1]:6.2f}')
        failed = sum(x is None for v in mine for x in v['seen'][1:])
        shares = [100 * v['twice'] / v['received'] for v in mine if v.get('received')]
        twice = f'{statistics.median(shares):5.1f} %' if shares else ''
        print(f'{name:30}  {cells[0]}              {cells[1]}   {failed:3}/{len(jumps):<4}  {twice}')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('torrent', type=Path, help='a .torrent file, or the JSON of an earlier run to print again')
    ap.add_argument('torrserver', nargs='?')
    ap.add_argument('--rounds', type=int, default=5)
    ap.add_argument('--one', help=argparse.SUPPRESS)
    ap.add_argument('--size', type=int, default=0, help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.torrent.suffix == '.json':
        return summary(json.loads(args.torrent.read_text())['viewings'])
    raw = args.torrent.read_bytes()
    if args.one:
        got = torrserver(raw, args.torrserver, args.size) if args.one == 'TorrServer' else spectre(raw, args.one == 'verified')
        print(json.dumps(got), flush=True)
        os._exit(0)
    import libtorrent as lt
    size = lt.torrent_info(raw).files().file_size(0)
    engines = ['unverified', 'verified'] + (['TorrServer'] if args.torrserver else [])
    viewings = []
    for n in range(args.rounds):
        for k in range(len(engines)):
            engine = engines[(n + k) % len(engines)]
            with tempfile.TemporaryDirectory() as folder:
                command = [sys.executable, os.path.abspath(__file__), str(args.torrent.resolve()),
                           *([os.path.abspath(args.torrserver)] if args.torrserver else []), '--one', engine, '--size', str(size)]
                done = subprocess.run(command, cwd=folder, capture_output=True, text=True, timeout=180)
            viewings.append(dict(engine=engine, round=n + 1, **json.loads(done.stdout.splitlines()[-1])))
            print(engine, viewings[-1]['seen'], file=sys.stderr, flush=True)
    summary(viewings)


if __name__ == '__main__':
    main()
