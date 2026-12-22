# Time to the first picture on simulated swarms

How long does a viewer wait for a picture, when a film opens and after a jump to a part that is not downloaded yet? We measured spectre-lt and [TorrServer MatriX.152](https://github.com/YouROK/TorrServer/releases/tag/MatriX.152) on 2026-12-22, on the same simulated networks.

**In short:** with its opt-in unverified reads, spectre-lt 0.3.0 is about level with TorrServer's default mode, which also hands over data before a whole piece is checked. By default spectre-lt checks every piece first. That costs time, mostly with large pieces, and TorrServer's own verified mode is as fast or faster there.

## Results

Seconds until FFmpeg has decoded one picture. Start and far seek show **median / 90th percentile**, the first seek after a start its median. `n` is starts / seeks. One seek failed out of 1,500: TorrServer in verified mode passed the 20-second limit once, on four seeds with 16 MiB pieces.

### Four seeds, one of them fast

[One 60 Mbit/s seed and three at 1 to 3 Mbit/s](swarm/thin.txt).

| Pieces | Engine | Start | Far seek | First seek after a start | n |
| ---: | --- | ---: | ---: | ---: | ---: |
| 1 MiB | TorrServer (default) | 0.57 / 0.59 | 0.66 / 1.08 | 1.13 | 10 / 50 |
| 1 MiB | spectre-lt 0.3.0, unverified | 0.52 / 0.64 | 0.56 / 1.02 | 0.51 | 10 / 50 |
| 1 MiB | TorrServer, verified | 0.59 / 0.69 | 0.87 / 1.33 | 1.31 | 10 / 50 |
| 1 MiB | spectre-lt 0.3.0 (default) | 0.66 / 0.97 | 0.84 / 1.24 | 1.01 | 10 / 50 |
| 1 MiB | spectre-lt 0.2.0 | 0.90 / 1.01 | 0.87 / 2.03 | 1.04 | 10 / 50 |
| 4 MiB | TorrServer (default) | 0.58 / 0.60 | 0.87 / 1.38 | 1.47 | 10 / 50 |
| 4 MiB | spectre-lt 0.3.0, unverified | 0.52 / 0.64 | 0.86 / 1.31 | 1.26 | 10 / 50 |
| 4 MiB | TorrServer, verified | 0.95 / 1.23 | 1.35 / 2.06 | 1.78 | 10 / 50 |
| 4 MiB | spectre-lt 0.3.0 (default) | 1.28 / 1.52 | 1.39 / 2.00 | 2.05 | 10 / 50 |
| 4 MiB | spectre-lt 0.2.0 | 1.29 / 1.32 | 1.43 / 2.53 | 2.53 | 10 / 50 |
| 16 MiB | TorrServer (default) | 0.57 / 0.60 | 1.81 / 5.74 | 5.34 | 10 / 50 |
| 16 MiB | spectre-lt 0.3.0, unverified | 0.52 / 0.62 | 1.79 / 3.57 | 3.64 | 10 / 50 |
| 16 MiB | TorrServer, verified | 2.53 / 2.75 | 2.63 / 5.06 | 5.06 | 10 / 50 |
| 16 MiB | spectre-lt 0.3.0 (default) | 2.92 / 2.96 | 2.62 / 5.59 | 5.62 | 10 / 50 |
| 16 MiB | spectre-lt 0.2.0 | 2.67 / 3.02 | 2.62 / 9.22 | 9.22 | 10 / 50 |

### Fourteen seeds

[Uploads from 1 to 100 Mbit/s](swarm/seeds.txt), six of them at 3 Mbit/s or less.

| Pieces | Engine | Start | Far seek | First seek after a start | n |
| ---: | --- | ---: | ---: | ---: | ---: |
| 1 MiB | TorrServer (default) | 0.41 / 0.43 | 0.44 / 0.70 | 0.70 | 10 / 50 |
| 1 MiB | spectre-lt 0.3.0, unverified | 0.43 / 0.46 | 0.49 / 0.72 | 0.53 | 10 / 50 |
| 1 MiB | TorrServer, verified | 0.52 / 0.59 | 0.57 / 0.75 | 0.75 | 10 / 50 |
| 1 MiB | spectre-lt 0.3.0 (default) | 0.55 / 0.73 | 0.72 / 1.04 | 0.82 | 10 / 50 |
| 1 MiB | spectre-lt 0.2.0 | 0.64 / 0.72 | 0.81 / 1.19 | 1.03 | 10 / 50 |
| 4 MiB | TorrServer (default) | 0.44 / 0.45 | 0.60 / 0.89 | 0.76 | 10 / 50 |
| 4 MiB | spectre-lt 0.3.0, unverified | 0.38 / 0.55 | 0.60 / 0.88 | 0.69 | 10 / 50 |
| 4 MiB | TorrServer, verified | 0.71 / 0.81 | 0.69 / 1.09 | 1.08 | 10 / 50 |
| 4 MiB | spectre-lt 0.3.0 (default) | 0.69 / 0.77 | 0.83 / 1.88 | 1.59 | 10 / 50 |
| 4 MiB | spectre-lt 0.2.0 | 0.77 / 0.82 | 0.88 / 1.91 | 1.79 | 10 / 50 |
| 16 MiB | TorrServer (default) | 0.41 / 0.42 | 0.81 / 2.00 | 1.59 | 10 / 50 |
| 16 MiB | spectre-lt 0.3.0, unverified | 0.34 / 0.40 | 0.87 / 1.63 | 1.54 | 10 / 50 |
| 16 MiB | TorrServer, verified | 1.11 / 1.20 | 1.02 / 1.76 | 1.81 | 10 / 50 |
| 16 MiB | spectre-lt 0.3.0 (default) | 1.37 / 1.38 | 1.13 / 2.85 | 2.86 | 10 / 50 |
| 16 MiB | spectre-lt 0.2.0 | 1.38 / 1.42 | 1.15 / 3.53 | 3.53 | 10 / 50 |

### One 8 MiB/s seed and one at 150 KiB/s

A separate test on the loopback interface, without network delay: 2 MiB pieces, medians of the runs, jumps to 50 % and 75 % of a five-minute film.

| Engine | Start | Jump to 50 % | Jump to 75 % | Runs |
| --- | ---: | ---: | ---: | ---: |
| spectre-lt 0.3.0 (default) | 1.17 | 1.44 | 0.98 | 6 |
| spectre-lt 0.3.0, unverified | 0.81 | 1.27 | 0.99 | 6 |
| TorrServer (default) | 0.37 | 1.68 | 1.01 | 6 |
| TorrServer, verified | 0.27 | 2.80 | 1.98 | 6 |

## How it is measured

- Every profile and piece size runs on its own GitHub machine (Ubuntu 26.04, 4 threads, libtorrent 2.0.12). CPU wait inside the benchmark stayed below 3 % and the hypervisor took nothing.
- All engines get the same 22½-minute Matroska film at 9 Mbit/s with a keyframe every two seconds, the same peers and the same FFmpeg command. Each picture is compared with the same position in the local film. A wrong picture counts as a failure.
- **Start** begins just before the torrent is added. **Seek** begins just before FFmpeg starts. Each viewing is one start and five seeks from an empty folder. The order of the engines and of the five positions changes from round to round.
- Before a seek, the piece it lands in must not hold a single block, for both engines. Otherwise the viewing starts again.
- Linux netem gives each seed its delay (14 to 90 ms round trip) and upload rate. The client has a 300 Mbit/s link with 2 ms jitter and 0.03 % loss.
- TorrServer runs with its defaults. The verified rows turn `ResponsiveMode` off and nothing else.
- Every seed has an address that TorrServer's library tells apart from the others, and the traffic of each seed is recorded.

## Withdrawn results

Two earlier comparisons were wrong, in our favour or by accident, and should not be quoted:

- **Seeds that shared an address.** TorrServer's library keeps one waiting peer per [BEP 40](https://www.bittorrent.org/beps/bep_0040.html) priority, which ignores the port. With both loopback seeds on 127.0.0.1 it kept only the slow one and stalled for more than 45 s. On our first 14-seed network it saw 7 of the 14. Peers on the internet rarely collide like that.
- **An overloaded host.** The first table on this page came from a machine that was busy with other work.

## Reproduce

Push a branch named `bench/...` to a fork: [the workflow](../.github/workflows/benchmark.yml) runs everything and keeps the raw data. On your own Linux machine with sudo, FFmpeg, `python3-libtorrent` 2.0 and at least 8 GiB of free memory:

```bash
curl -fL https://github.com/YouROK/TorrServer/releases/download/MatriX.152/TorrServer-linux-amd64 -o ../TorrServer
echo '0bb8209079ce8a4babe0ff07f3b92cea01bfe93c8741ecdc1b62d6e250e457bb  ../TorrServer' | sha256sum -c -
chmod +x ../TorrServer
TORRSERVER=../TorrServer ENGINES='verified unverified' SIZES='4' ROUNDS=5 OUT=thin.json bash benchmarks/swarm/run.sh thin
TORRSERVER=../TorrServer ENGINES='verified unverified' ROUNDS=5 OUT=real.json bash benchmarks/swarm/run.sh real
python3 benchmarks/swarm/run.py benchmarks/frames/thin-4.json   # prints the table of a saved run
```

### The real profile

The optional `real` profile simulates a changing swarm on the home line (40 Mbit/s, 100 ms of buffer, 256 KiB pieces). It uses the same fourteen links. Three peers have the whole film. The other eleven each advertise a repeatable selection of runs of one to eight pieces. They upload only, so their maps stay the same across viewings.

The tracker lists all fourteen endpoints. Two peers hold off on the BitTorrent handshake until 1.1 and 2.3 seconds. Two disconnect after 1.6 and 3.2 seconds and stay offline until the next viewing. Three close their upload slots for two seconds out of every six. Times start just before add. The raw `peer_changes` rows record elapsed seconds, peer name and observed state, sampled every 50 ms. Libtorrent applies slot changes on its own clock and an engine may close a connection before the scheduled change. This profile uses synthetic media and isolated networks throughout.

## Limits

- The tables above use simulated swarms in which every peer has the whole film. They predate the real profile.
- FFmpeg is started afresh for every position. A player that stays open behaves differently, and so does a TV that wants several seconds of film before it starts.
- Stalls during playback are not measured.
- The samples are small. Differences below about 0.1 s changed sides from one series to the next.

Corrections are welcome, especially from people who know TorrServer better than we do.
