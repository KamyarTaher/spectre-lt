# Time to the first picture

How long does a viewer wait for a picture, when a film opens and after a jump to a part that is not downloaded yet? We measured spectre-lt and [TorrServer MatriX.152](https://github.com/YouROK/TorrServer/releases/tag/MatriX.152) on 2026-12-22, with real peers and on simulated networks.

**In short:** with its opt-in unverified reads, spectre-lt 0.3.1 has the first data after a jump a little sooner than TorrServer, and TorrServer delivers a longer stretch a little sooner. On a home line TorrServer starts faster (0.5 against 0.6 to 0.8 s) and stays ahead with pieces of 4 MiB and more. On faster lines the two are about level. By default spectre-lt checks every piece before it hands it over. That costs time, mostly with large pieces.

## Real peers

The Ubuntu 26.04 desktop image from its public swarm: 256 KiB pieces, 7 to 30 peers, a line of about 40 Mbit/s. Ten viewings per engine in turn, each with five jumps. Seconds until the first MiB and until 4 MiB are here.

| Engine | First MiB, median / 90th percentile | 4 MiB, median / 90th percentile | Received twice |
| --- | ---: | ---: | ---: |
| spectre-lt 0.3.1, unverified | 0.74 / 1.02 | 2.33 / 3.23 | 10 % |
| spectre-lt 0.3.1 (default) | 0.85 / 1.47 | 2.58 / 4.61 | 12 % |
| TorrServer MatriX.152 (default) | 1.19 / 1.87 | 2.17 / 3.49 | not measured |
| spectre-lt 0.2.0 | 1.39 / 1.92 | 2.12 / 2.91 | 4 % |
| spectre-lt 0.3.0 | 1.58 / 2.19 | 2.71 / 4.10 | 25 % |

The first MiB is roughly what a player needs for a picture. This test reads bytes, it does not decode. Three earlier runs, made while tuning, gave the same order for the first MiB. Every swarm is different: [run it yourself](public_swarm.py).

## Simulated networks

Seconds until FFmpeg has decoded one picture. Start and far seek show **median / 90th percentile**, the first seek after a start its median. `n` is starts / seeks. Two of 2,500 seeks failed: TorrServer passed the 20-second limit twice on the home line with 16 MiB pieces.

### A home line with peers that come and go

Three complete peers and eleven partial ones, some of which choke, arrive late or leave. 40 Mbit/s, see [below](#the-real-profile).

| Pieces | Engine | Start | Far seek | First seek after a start | n |
| ---: | --- | ---: | ---: | ---: | ---: |
| 256 KiB | TorrServer (default) | 0.51 / 0.52 | 1.08 / 1.71 | 1.57 | 10 / 50 |
| 256 KiB | spectre-lt 0.3.1, unverified | 0.79 / 0.83 | 0.75 / 1.04 | 0.70 | 10 / 50 |
| 256 KiB | TorrServer, verified | 0.57 / 0.73 | 1.25 / 1.87 | 1.78 | 10 / 50 |
| 256 KiB | spectre-lt 0.3.1 (default) | 0.84 / 0.87 | 0.84 / 1.21 | 0.90 | 10 / 50 |
| 256 KiB | spectre-lt 0.2.0 | 1.05 / 1.09 | 1.39 / 2.01 | 1.83 | 10 / 50 |

### A home line with fourteen seeds

The [fourteen seeds](swarm/seeds.txt) behind 40 Mbit/s, so that the line is the limit.

| Pieces | Engine | Start | Far seek | First seek after a start | n |
| ---: | --- | ---: | ---: | ---: | ---: |
| 1 MiB | TorrServer (default) | 0.54 / 0.72 | 1.07 / 1.86 | 1.57 | 10 / 50 |
| 1 MiB | spectre-lt 0.3.1, unverified | 0.61 / 0.65 | 0.88 / 1.23 | 1.14 | 10 / 50 |
| 1 MiB | TorrServer, verified | 0.55 / 0.92 | 1.59 / 2.81 | 2.85 | 10 / 50 |
| 1 MiB | spectre-lt 0.3.1 (default) | 0.68 / 0.92 | 1.06 / 1.33 | 1.20 | 10 / 50 |
| 1 MiB | spectre-lt 0.2.0 | 0.85 / 0.99 | 1.48 / 2.33 | 2.36 | 10 / 50 |
| 4 MiB | TorrServer (default) | 0.49 / 0.53 | 1.47 / 2.27 | 2.29 | 10 / 50 |
| 4 MiB | spectre-lt 0.3.1, unverified | 0.59 / 0.67 | 1.86 / 2.95 | 2.90 | 10 / 50 |
| 4 MiB | TorrServer, verified | 1.68 / 2.10 | 2.24 / 3.39 | 3.07 | 10 / 50 |
| 4 MiB | spectre-lt 0.3.1 (default) | 1.21 / 1.23 | 2.24 / 3.94 | 4.01 | 10 / 50 |
| 4 MiB | spectre-lt 0.2.0 | 1.22 / 1.28 | 2.54 / 3.97 | 4.52 | 10 / 50 |
| 16 MiB | TorrServer (default) | 0.49 / 0.54 | 3.04 / 9.88 | 8.82 | 10 / 50 |
| 16 MiB | spectre-lt 0.3.1, unverified | 0.57 / 0.64 | 4.07 / 6.74 | 6.93 | 10 / 50 |
| 16 MiB | TorrServer, verified | 3.93 / 4.25 | 4.44 / 8.74 | 8.55 | 10 / 50 |
| 16 MiB | spectre-lt 0.3.1 (default) | 4.49 / 5.32 | 5.56 / 10.67 | 10.74 | 10 / 50 |
| 16 MiB | spectre-lt 0.2.0 | 4.32 / 4.79 | 5.64 / 12.89 | 12.94 | 10 / 50 |

### Four seeds, one of them fast

[One 60 Mbit/s seed and three at 1 to 3 Mbit/s](swarm/thin.txt), 300 Mbit/s line.

| Pieces | Engine | Start | Far seek | First seek after a start | n |
| ---: | --- | ---: | ---: | ---: | ---: |
| 1 MiB | TorrServer (default) | 0.54 / 0.60 | 0.69 / 1.04 | 1.02 | 10 / 50 |
| 1 MiB | spectre-lt 0.3.1, unverified | 0.59 / 0.72 | 0.41 / 1.04 | 0.62 | 10 / 50 |
| 1 MiB | TorrServer, verified | 0.57 / 0.69 | 0.96 / 1.48 | 1.40 | 10 / 50 |
| 1 MiB | spectre-lt 0.3.1 (default) | 0.83 / 0.96 | 1.00 / 2.42 | 1.06 | 10 / 50 |
| 1 MiB | spectre-lt 0.2.0 | 0.98 / 1.00 | 1.00 / 2.11 | 1.19 | 10 / 50 |
| 4 MiB | TorrServer (default) | 0.53 / 0.56 | 0.90 / 1.52 | 1.70 | 10 / 50 |
| 4 MiB | spectre-lt 0.3.1, unverified | 0.54 / 0.66 | 0.87 / 1.49 | 1.23 | 10 / 50 |
| 4 MiB | TorrServer, verified | 0.97 / 1.22 | 1.28 / 1.95 | 1.68 | 10 / 50 |
| 4 MiB | spectre-lt 0.3.1 (default) | 1.29 / 1.29 | 1.36 / 1.78 | 1.78 | 10 / 50 |
| 4 MiB | spectre-lt 0.2.0 | 1.29 / 1.62 | 1.42 / 2.71 | 2.82 | 10 / 50 |
| 16 MiB | TorrServer (default) | 0.53 / 0.58 | 1.78 / 5.65 | 5.49 | 10 / 50 |
| 16 MiB | spectre-lt 0.3.1, unverified | 0.48 / 0.73 | 1.76 / 3.33 | 3.50 | 10 / 50 |
| 16 MiB | TorrServer, verified | 2.52 / 2.67 | 2.58 / 5.03 | 5.03 | 10 / 50 |
| 16 MiB | spectre-lt 0.3.1 (default) | 2.84 / 2.96 | 2.59 / 5.56 | 5.57 | 10 / 50 |
| 16 MiB | spectre-lt 0.2.0 | 2.81 / 3.04 | 2.63 / 9.02 | 9.03 | 10 / 50 |

### Fourteen seeds on a fast line

[Uploads from 1 to 100 Mbit/s](swarm/seeds.txt), six of them at 3 Mbit/s or less, 300 Mbit/s line.

| Pieces | Engine | Start | Far seek | First seek after a start | n |
| ---: | --- | ---: | ---: | ---: | ---: |
| 1 MiB | TorrServer (default) | 0.44 / 0.47 | 0.45 / 0.62 | 0.66 | 10 / 50 |
| 1 MiB | spectre-lt 0.3.1, unverified | 0.44 / 0.53 | 0.48 / 0.93 | 0.69 | 10 / 50 |
| 1 MiB | TorrServer, verified | 0.44 / 0.60 | 0.61 / 0.87 | 0.92 | 10 / 50 |
| 1 MiB | spectre-lt 0.3.1 (default) | 0.58 / 0.79 | 0.63 / 1.11 | 0.87 | 10 / 50 |
| 1 MiB | spectre-lt 0.2.0 | 0.64 / 0.68 | 0.82 / 1.39 | 0.97 | 10 / 50 |
| 4 MiB | TorrServer (default) | 0.44 / 0.44 | 0.60 / 0.93 | 0.85 | 10 / 50 |
| 4 MiB | spectre-lt 0.3.1, unverified | 0.40 / 0.50 | 0.57 / 0.98 | 0.95 | 10 / 50 |
| 4 MiB | TorrServer, verified | 0.71 / 0.83 | 0.69 / 1.10 | 1.10 | 10 / 50 |
| 4 MiB | spectre-lt 0.3.1 (default) | 0.67 / 0.80 | 0.91 / 1.72 | 1.75 | 10 / 50 |
| 4 MiB | spectre-lt 0.2.0 | 0.79 / 0.81 | 0.85 / 2.16 | 2.16 | 10 / 50 |
| 16 MiB | TorrServer (default) | 0.44 / 0.45 | 0.86 / 1.94 | 1.79 | 10 / 50 |
| 16 MiB | spectre-lt 0.3.1, unverified | 0.37 / 0.44 | 0.88 / 2.02 | 1.34 | 10 / 50 |
| 16 MiB | TorrServer, verified | 1.14 / 1.26 | 1.05 / 1.79 | 1.73 | 10 / 50 |
| 16 MiB | spectre-lt 0.3.1 (default) | 1.40 / 1.45 | 1.18 / 2.83 | 2.91 | 10 / 50 |
| 16 MiB | spectre-lt 0.2.0 | 1.40 / 1.43 | 1.15 / 3.95 | 3.96 | 10 / 50 |

### One 8 MiB/s seed and one at 150 KiB/s

A separate test on the loopback interface, without network delay: 2 MiB pieces, medians of the runs, jumps to 50 % and 75 % of a five-minute film.

| Engine | Start | Jump to 50 % | Jump to 75 % | Runs |
| --- | ---: | ---: | ---: | ---: |
| spectre-lt 0.3.1 (default) | 1.22 | 1.25 | 0.98 | 6 |
| spectre-lt 0.3.1, unverified | 0.53 | 0.98 | 0.98 | 6 |
| TorrServer (default) | 0.52 | 1.93 | 1.25 | 6 |
| TorrServer, verified | 0.29 | 2.47 | 1.74 | 6 |

## How it is measured

- Every profile and piece size runs on its own GitHub machine (Ubuntu 26.04, 4 threads, libtorrent 2.0.12). CPU wait inside the benchmark stayed below 4 % and the hypervisor took nothing.
- All engines get the same 22½-minute Matroska film at 9 Mbit/s with a keyframe every two seconds, the same peers and the same FFmpeg command. Each picture is compared with the same position in the local film. A wrong picture counts as a failure.
- **Start** begins just before the torrent is added. **Seek** begins just before FFmpeg starts. Each viewing is one start and five seeks from an empty folder. The order of the engines and of the five positions changes from round to round.
- Before a seek, the piece it lands in must not hold a single block, for both engines. Otherwise the viewing starts again.
- Linux netem gives each seed its delay (14 to 90 ms round trip) and upload rate. The client has a 300 Mbit/s link with 2 ms jitter and 0.03 % loss. The home line has 40 Mbit/s and 100 ms of buffer in the router.
- TorrServer runs with its defaults. The verified rows turn `ResponsiveMode` off and nothing else.
- Every seed has an address that TorrServer's library tells apart from the others, and the traffic of each seed is recorded.

## Withdrawn results

Three earlier comparisons should not be quoted:

- **Seeds that shared an address.** TorrServer's library keeps one waiting peer per [BEP 40](https://www.bittorrent.org/beps/bep_0040.html) priority, which ignores the port. With both loopback seeds on 127.0.0.1 it kept only the slow one and stalled for more than 45 s. On our first 14-seed network it saw 7 of the 14. Peers on the internet rarely collide like that.
- **An overloaded host.** The first table on this page came from a machine that was busy with other work.
- **No home line.** The figures for 0.3.0 were right, but every simulated line was faster than the seeds together. With real peers behind 40 Mbit/s that version was slower than 0.2.0. Now such a line is part of the benchmark.

## Reproduce

Push a branch named `bench/...` to a fork: [the workflow](../.github/workflows/benchmark.yml) runs everything and keeps the raw data. On your own Linux machine with sudo, FFmpeg, `python3-libtorrent` 2.0 and at least 8 GiB of free memory:

```bash
curl -fL https://github.com/YouROK/TorrServer/releases/download/MatriX.152/TorrServer-linux-amd64 -o ../TorrServer
echo '0bb8209079ce8a4babe0ff07f3b92cea01bfe93c8741ecdc1b62d6e250e457bb  ../TorrServer' | sha256sum -c -
chmod +x ../TorrServer
TORRSERVER=../TorrServer ENGINES='verified unverified' SIZES='4' ROUNDS=5 OUT=thin.json bash benchmarks/swarm/run.sh thin
TORRSERVER=../TorrServer ENGINES='verified unverified' ROUNDS=5 OUT=real.json bash benchmarks/swarm/run.sh real
python3 benchmarks/swarm/run.py benchmarks/frames/thin-4.json   # prints the table of a saved run

python3 benchmarks/public_swarm.py some.torrent ../TorrServer    # real peers, use a torrent you may share
python3 benchmarks/public_swarm.py benchmarks/frames/public-swarm.json
```

### The real profile

The optional `real` profile simulates a changing swarm on the home line (40 Mbit/s, 100 ms of buffer, 256 KiB pieces). It uses the same fourteen links. Three peers have the whole film. The other eleven each advertise a repeatable selection of runs of one to eight pieces. They upload only, so their maps stay the same across viewings.

The tracker lists all fourteen endpoints. Two peers hold off on the BitTorrent handshake until 1.1 and 2.3 seconds. Two disconnect after 1.6 and 3.2 seconds and stay offline until the next viewing. Three close their upload slots for two seconds out of every six. Times start just before add. The raw `peer_changes` rows record elapsed seconds, peer name and observed state, sampled every 50 ms. Libtorrent applies slot changes on its own clock and an engine may close a connection before the scheduled change. This profile uses synthetic media and isolated networks throughout.

## Limits

- One public swarm on one evening. Another torrent or another line can give another order.
- The larger tables use simulated swarms, and only the changing one has partial, choking and vanishing peers.
- FFmpeg is started afresh for every position. A player that stays open behaves differently, and so does a TV that wants several seconds of film before it starts.
- Stalls during playback are not measured.
- The samples are small. Differences below about 0.1 s changed sides from one series to the next.

Corrections are welcome, especially from people who know TorrServer better than we do.
