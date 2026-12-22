# HTTP range latency on a simulated swarm

On 2026-12-22 we ran four viewings per engine and piece size. Each viewing used a fresh client and empty download directory. All engines read the same 1,600 MiB of deterministic pseudorandom data.

## Results

Times are seconds to receive 4 MiB. Each timing cell shows **median / p90**. All 66 failures hit the eight-second deadline. `timeout` means the statistic includes a timed-out read and its exact value is unknown. Failures count towards the sample size and sort after all successful reads. We use the average of the two middle values for the median and nearest rank for p90. With four starts, p90 is the worst start.

| Pieces | Engine | Start (s) | Failed / n | Far seek (s) | Failed / n |
| ---: | --- | ---: | ---: | ---: | ---: |
| 1 MiB | spectre-lt 0.2.0 | 0.859 / 0.917 | 0 / 4 | 1.105 / 1.606 | 0 / 20 |
| 1 MiB | spectre-lt 0.1.0 | 1.576 / 3.015 | 0 / 4 | 1.736 / 2.219 | 0 / 20 |
| 1 MiB | Sequential | timeout / timeout | 3 / 4 | timeout / timeout | 20 / 20 |
| 1 MiB | TorrServer | 0.938 / 1.105 | 0 / 4 | 0.601 / 0.693 | 0 / 20 |
| 4 MiB | spectre-lt 0.2.0 | 0.906 / 1.373 | 0 / 4 | 1.247 / 1.722 | 0 / 20 |
| 4 MiB | spectre-lt 0.1.0 | 1.488 / 1.700 | 0 / 4 | 1.232 / 2.059 | 0 / 20 |
| 4 MiB | Sequential | 2.864 / 3.309 | 0 / 4 | timeout / timeout | 20 / 20 |
| 4 MiB | TorrServer | 1.086 / 1.341 | 0 / 4 | 0.728 / 0.946 | 0 / 20 |
| 16 MiB | spectre-lt 0.2.0 | 1.685 / 1.977 | 0 / 4 | 2.329 / 3.484 | 0 / 20 |
| 16 MiB | spectre-lt 0.1.0 | 3.868 / timeout | 1 / 4 | 2.773 / 3.601 | 0 / 20 |
| 16 MiB | Sequential | timeout / timeout | 2 / 4 | timeout / timeout | 20 / 20 |
| 16 MiB | TorrServer | 0.932 / 1.118 | 0 / 4 | 0.790 / 1.118 | 0 / 20 |

Compared with 0.1.0, spectre-lt 0.2.0 started faster at all three piece sizes. Its median seek was lower at 1 and 16 MiB. At 4 MiB the median was 15 ms higher and p90 was 337 ms lower. TorrServer had the lowest median seek at every size. The sequential client kept downloading but missed all 60 seek deadlines.

[Raw measurements](swarm.json) include the byte offsets and cumulative bytes received on the client link, including protocol overhead and read-ahead. Recompute the table with Python alone from the repository root.

```bash
python3 benchmarks/swarm/run.py benchmarks/swarm.json
```

## Reproduce

Use a full Git clone on Linux with Bash, Git, tar, iproute2 (`ip` and `tc`), util-linux (`setpriv`), Python 3.10+ and `python3-libtorrent` 2.0. Allow roughly 7 GiB of temporary space. Run as an ordinary user with noninteractive sudo access for network namespace and link setup, entry and teardown. Each process drops privileges before running client or seed code. The networks have no route to the host or internet.

We ran the benchmark at `cc0bece` on an Intel Core i7-11800H (8 cores, 16 threads) running Linux 7.0.0-48-generic, Python 3.14.4 and libtorrent 2.0.12.0. Temporary files were on tmpfs. The runner extracts spectre-lt 0.2.0 (`e96a016`) and 0.1.0 (`356d0c7`) from Git. We used the official Linux x86-64 [TorrServer MatriX.152 release](https://github.com/YouROK/TorrServer/releases/tag/MatriX.152).

```bash
curl -fL https://github.com/YouROK/TorrServer/releases/download/MatriX.152/TorrServer-linux-amd64 -o ../TorrServer
echo '0bb8209079ce8a4babe0ff07f3b92cea01bfe93c8741ecdc1b62d6e250e457bb  ../TorrServer' | sha256sum -c -
chmod +x ../TorrServer
```

We ran this command from the repository root with a writable parent directory.

```bash
export TMPDIR="$PWD/.."
TORRSERVER=../TorrServer OUT=../swarm.json bash benchmarks/swarm/run.sh
```

For the three libtorrent clients alone, run `bash benchmarks/swarm/run.sh`. It prints the table and writes `swarm.json` in the current directory. Set `ROUNDS=1` for a smoke test.

## Workload

- Each piece size runs in its own network at the same time. Each network has one client and [14 full seeds](swarm/seeds.txt). The columns are name, address, nominal RTT in ms, upload Mbit/s and transport. Five accept only TCP, nine accept TCP and uTP. Six upload at 1 to 3 Mbit/s. The fastest uploads at 100 Mbit/s.
- Linux netem applies the seed delay on egress. The 14 to 90 ms nominal RTT includes 7 ms on the 300 Mbit/s client link. Downstream delay is 4 ms with 2 ms jitter and 0.03% loss. Upstream delay is 3 ms with 1 ms jitter. Seeds use libtorrent's default send buffers. The separate loopback benchmark has no link delay and lets seeds queue up to 4 MiB, which can change the relative performance of the two releases.
- The engine order rotates each round and starts at a different point for each piece size. Seed processes persist. Clients run at nice +10. All use the same HTTP client and the same peer list. The sequential baseline from [bench_seek.py](bench_seek.py) gives first and last pieces priority 7 and polls `have_piece()` every 20 ms. It never retargets on a seek.
- **Start** begins immediately before the add, claim or upload and ends after reading bytes 0 through 4,194,303. The spectre-lt daemon and TorrServer are already running. The sequential baseline constructs its session and HTTP server as part of adding the torrent.
- **Seek** begins at the HTTP request. The five offsets are 769, 1158, 1027, 1533 and 1401 MiB, each plus 700,000 bytes. One of the five ranges crosses a 16 MiB piece boundary. Before each request the runner checks that the landing piece is missing using verified lead, `have_piece()` or TorrServer's cache. A buffered target invalidates the run. After each successful timed read except the last, it reads another 4 MiB in order outside the timer.
- Each read has an eight-second deadline. The client requires HTTP 206 and the correct Content-Range, length and bytes. It compares against the original after stopping the timer. After a timeout it moves on to the next target without restarting the download.
- TorrServer used defaults with only the web bind address and state directory specified. Its [default ResponsiveMode](https://github.com/YouROK/TorrServer/blob/MatriX.152/server/settings/btsets.go#L210) allows reads before a whole piece is complete. spectre-lt waits for piece verification. Checking the returned bytes independently does not make those guarantees equivalent.

## Limits

One shared CI host ran all three simulated networks. Scheduling, jitter, packet loss and peer choices vary across runs. Four starts and 20 seeks per row are small samples, and seeks in one viewing share connections and download state. All peers have the full file. The test measures byte delivery under this workload. It cannot predict public swarm speeds, time to a decoded frame or continuous playback stalls.
