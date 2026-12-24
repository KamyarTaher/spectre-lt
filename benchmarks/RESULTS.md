# Time to the first picture

How long does a viewer wait for a picture, when a film opens and after a jump to a part that is not downloaded yet? We measured spectre-lt 0.5.0 with its native scheduler, spectre-lt 0.4.1 and [TorrServer MatriX.152](https://github.com/YouROK/TorrServer/releases/tag/MatriX.152) on 2026-12-23, with real peers and on simulated networks.

**In short:** with the native scheduler, spectre-lt 0.5.0 shows a picture sooner than TorrServer on every simulated network, at the start and after a jump, when both serve data before the check. After a jump on a home line it takes 0.4 to 0.5 s, TorrServer 1.0 to 2.9 s. When both check every piece first, spectre-lt is ahead in all but one of 40 comparisons, there by 0.01 s. With real peers it was ahead in 45 of 48 comparisons. Large pieces still cost time when every piece is checked first: with 16 MiB pieces on a home line about 3.7 s for both.

Where TorrServer was faster:

- Real peers, one machine of three, median start: first MiB after 1.29 s, ours 1.34 s, and 4 MiB after 2.10 s, ours 2.25 s (2.17 s with verified reads). Its slowest tenth took longer: 3.21 s against 1.89 s, and 4.48 s against 2.73 s.
- Fourteen seeds on a fast line, 1 MiB pieces, verified: median start 0.42 s, ours 0.43 s. The slowest tenth: 0.59 s, ours 0.43 s.

Where 0.4.1 was faster: real peers, one machine of three, verified, first MiB after a jump: median 0.57 s, now 0.60 s. The slowest tenth: 0.94 s, now 0.77 s.

## Real peers

The Ubuntu 26.04 desktop image from its public swarm: 256 KiB pieces, a line of 40 Mbit/s. Three machines, ten viewings per engine on each, in turn, each with five jumps. Seconds until the first MiB and until 4 MiB are here, **median / 90th percentile**. A start or a jump without data counts as 12 s. All machines together:

| Engine | Start, first MiB | Start, 4 MiB | Seek, first MiB | Seek, 4 MiB | Received twice |
| --- | ---: | ---: | ---: | ---: | ---: |
| spectre-lt 0.5.0, unverified | 1.58 / 2.06 | 2.38 / 3.08 | 0.52 / 0.78 | 1.22 / 1.42 | 5 % |
| spectre-lt 0.5.0 (default) | 1.54 / 1.98 | 2.45 / 2.84 | 0.61 / 0.81 | 1.27 / 1.48 | 5 % |
| TorrServer MatriX.152 (default) | 2.00 / 3.81 | 3.13 / 6.94 | 0.83 / 1.48 | 1.64 / 2.23 | not measured |
| spectre-lt 0.4.1, unverified | 2.75 / 7.13 | 4.09 / 8.15 | 0.63 / 1.04 | 2.23 / 3.08 | 9 % |
| spectre-lt 0.4.1 (default) | 2.58 / 6.32 | 4.48 / 7.86 | 0.65 / 1.15 | 2.27 / 3.44 | 11 % |

Machine 1:

| Engine | Start, first MiB | Start, 4 MiB | Seek, first MiB | Seek, 4 MiB | Received twice |
| --- | ---: | ---: | ---: | ---: | ---: |
| spectre-lt 0.5.0, unverified | 1.81 / 2.35 | 2.63 / 3.13 | 0.53 / 0.83 | 1.23 / 1.42 | 5 % |
| spectre-lt 0.5.0 (default) | 1.50 / 1.92 | 2.41 / 2.88 | 0.60 / 0.82 | 1.31 / 1.52 | 6 % |
| TorrServer MatriX.152 (default) | 2.08 / 2.83 | 3.13 / 4.07 | 0.85 / 1.43 | 1.76 / 2.24 | not measured |
| spectre-lt 0.4.1, unverified | 2.60 / 4.57 | 4.50 / 6.71 | 0.68 / 1.20 | 2.38 / 3.30 | 10 % |
| spectre-lt 0.4.1 (default) | 2.79 / 6.84 | 4.85 / 9.08 | 0.76 / 1.43 | 2.71 / 3.95 | 12 % |

Machine 2:

| Engine | Start, first MiB | Start, 4 MiB | Seek, first MiB | Seek, 4 MiB | Received twice |
| --- | ---: | ---: | ---: | ---: | ---: |
| spectre-lt 0.5.0, unverified | 1.34 / 1.89 | 2.25 / 2.73 | 0.55 / 0.75 | 1.21 / 1.43 | 5 % |
| spectre-lt 0.5.0 (default) | 1.20 / 1.85 | 2.17 / 2.59 | 0.64 / 0.79 | 1.25 / 1.48 | 5 % |
| TorrServer MatriX.152 (default) | 1.29 / 3.21 | 2.10 / 4.48 | 0.81 / 1.48 | 1.65 / 2.14 | not measured |
| spectre-lt 0.4.1, unverified | 2.75 / 6.53 | 4.28 / 7.92 | 0.59 / 0.95 | 2.19 / 2.67 | 10 % |
| spectre-lt 0.4.1 (default) | 2.36 / 3.10 | 4.53 / 4.93 | 0.68 / 1.06 | 2.21 / 3.37 | 14 % |

Machine 3:

| Engine | Start, first MiB | Start, 4 MiB | Seek, first MiB | Seek, 4 MiB | Received twice |
| --- | ---: | ---: | ---: | ---: | ---: |
| spectre-lt 0.5.0, unverified | 1.48 / 1.95 | 2.24 / 2.79 | 0.48 / 0.78 | 1.22 / 1.37 | 5 % |
| spectre-lt 0.5.0 (default) | 1.64 / 1.98 | 2.62 / 2.84 | 0.60 / 0.77 | 1.25 / 1.42 | 5 % |
| TorrServer MatriX.152 (default) | 3.21 / 5.11 | 3.85 / 7.89 | 0.83 / 1.50 | 1.59 / 2.17 | not measured |
| spectre-lt 0.4.1, unverified | 2.77 / 7.13 | 4.03 / 8.15 | 0.61 / 0.98 | 2.00 / 3.30 | 6 % |
| spectre-lt 0.4.1 (default) | 2.59 / 6.32 | 3.90 / 7.86 | 0.57 / 0.94 | 2.07 / 2.63 | 7 % |

Two starts of 0.4.1 found no peer. One jump of TorrServer brought no data.

## Simulated networks

Seconds until FFmpeg has decoded one picture, **median / 90th percentile**, the first seek after a start its median. `n` is starts / seeks. None of 3,600 failed.

### A home line with peers that come and go

Three complete peers and eleven partial ones, some of which choke, arrive late or leave. 40 Mbit/s, see [below](#the-real-profile).

| Pieces | Engine | Start | Far seek | First seek after a start | n |
| ---: | --- | ---: | ---: | ---: | ---: |
| 256 KiB | TorrServer (default) | 0.50 / 0.62 | 1.01 / 1.44 | 1.41 | 10 / 50 |
| 256 KiB | spectre-lt 0.5.0, unverified | 0.34 / 0.36 | 0.50 / 0.58 | 0.49 | 10 / 50 |
| 256 KiB | TorrServer, verified | 0.69 / 1.02 | 1.21 / 2.11 | 2.07 | 10 / 50 |
| 256 KiB | spectre-lt 0.5.0 (default) | 0.40 / 0.54 | 0.60 / 0.70 | 0.60 | 10 / 50 |
| 256 KiB | spectre-lt 0.4.1, unverified | 0.81 / 0.83 | 0.78 / 1.10 | 0.68 | 10 / 50 |
| 256 KiB | spectre-lt 0.4.1 (default) | 0.83 / 0.90 | 0.98 / 1.25 | 0.82 | 10 / 50 |

### A home line with fourteen seeds

The [fourteen seeds](swarm/seeds.txt) behind 40 Mbit/s, so that the line is the limit.

| Pieces | Engine | Start | Far seek | First seek after a start | n |
| ---: | --- | ---: | ---: | ---: | ---: |
| 1 MiB | TorrServer (default) | 0.50 / 0.58 | 1.18 / 1.84 | 1.81 | 10 / 50 |
| 1 MiB | spectre-lt 0.5.0, unverified | 0.33 / 0.35 | 0.45 / 0.55 | 0.50 | 10 / 50 |
| 1 MiB | TorrServer, verified | 0.84 / 1.33 | 1.37 / 2.39 | 2.40 | 10 / 50 |
| 1 MiB | spectre-lt 0.5.0 (default) | 0.62 / 0.68 | 0.94 / 1.15 | 1.13 | 10 / 50 |
| 1 MiB | spectre-lt 0.4.1, unverified | 0.60 / 0.64 | 0.91 / 1.34 | 1.08 | 10 / 50 |
| 1 MiB | spectre-lt 0.4.1 (default) | 0.72 / 0.89 | 1.00 / 1.52 | 1.33 | 10 / 50 |
| 4 MiB | TorrServer (default) | 0.51 / 0.55 | 1.47 / 2.59 | 2.54 | 10 / 50 |
| 4 MiB | spectre-lt 0.5.0, unverified | 0.28 / 0.31 | 0.47 / 0.53 | 0.51 | 10 / 50 |
| 4 MiB | TorrServer, verified | 1.70 / 1.97 | 2.27 / 3.22 | 3.09 | 10 / 50 |
| 4 MiB | spectre-lt 0.5.0 (default) | 1.06 / 1.07 | 1.78 / 2.10 | 2.10 | 10 / 50 |
| 4 MiB | spectre-lt 0.4.1, unverified | 0.56 / 0.64 | 1.86 / 3.09 | 3.12 | 10 / 50 |
| 4 MiB | spectre-lt 0.4.1 (default) | 1.27 / 1.28 | 2.22 / 4.10 | 4.13 | 10 / 50 |
| 16 MiB | TorrServer (default) | 0.48 / 0.50 | 2.89 / 8.77 | 8.96 | 10 / 50 |
| 16 MiB | spectre-lt 0.5.0, unverified | 0.28 / 0.31 | 0.43 / 0.50 | 0.47 | 10 / 50 |
| 16 MiB | TorrServer, verified | 3.74 / 3.90 | 4.33 / 8.28 | 8.35 | 10 / 50 |
| 16 MiB | spectre-lt 0.5.0 (default) | 3.70 / 3.74 | 3.78 / 7.05 | 7.06 | 10 / 50 |
| 16 MiB | spectre-lt 0.4.1, unverified | 0.56 / 0.60 | 3.76 / 6.40 | 6.09 | 10 / 50 |
| 16 MiB | spectre-lt 0.4.1 (default) | 4.36 / 4.56 | 5.67 / 10.84 | 11.00 | 10 / 50 |

### Four seeds, one of them fast

[One 60 Mbit/s seed and three at 1 to 3 Mbit/s](swarm/thin.txt), 300 Mbit/s line.

| Pieces | Engine | Start | Far seek | First seek after a start | n |
| ---: | --- | ---: | ---: | ---: | ---: |
| 1 MiB | TorrServer (default) | 0.54 / 0.64 | 0.68 / 1.34 | 1.34 | 10 / 50 |
| 1 MiB | spectre-lt 0.5.0, unverified | 0.31 / 0.37 | 0.27 / 0.43 | 0.43 | 10 / 50 |
| 1 MiB | TorrServer, verified | 0.58 / 0.66 | 1.01 / 1.37 | 1.36 | 10 / 50 |
| 1 MiB | spectre-lt 0.5.0 (default) | 0.50 / 0.63 | 0.61 / 0.71 | 0.71 | 10 / 50 |
| 1 MiB | spectre-lt 0.4.1, unverified | 0.54 / 0.62 | 0.47 / 0.98 | 0.61 | 10 / 50 |
| 1 MiB | spectre-lt 0.4.1 (default) | 0.69 / 0.92 | 0.82 / 2.25 | 1.15 | 10 / 50 |
| 4 MiB | TorrServer (default) | 0.57 / 0.65 | 0.86 / 1.44 | 1.44 | 10 / 50 |
| 4 MiB | spectre-lt 0.5.0, unverified | 0.32 / 0.40 | 0.29 / 0.52 | 0.37 | 10 / 50 |
| 4 MiB | TorrServer, verified | 0.99 / 1.22 | 1.32 / 1.98 | 1.65 | 10 / 50 |
| 4 MiB | spectre-lt 0.5.0 (default) | 0.83 / 1.05 | 1.13 / 1.39 | 1.38 | 10 / 50 |
| 4 MiB | spectre-lt 0.4.1, unverified | 0.57 / 0.68 | 0.93 / 1.46 | 1.26 | 10 / 50 |
| 4 MiB | spectre-lt 0.4.1 (default) | 1.29 / 1.29 | 1.36 / 2.02 | 1.99 | 10 / 50 |
| 16 MiB | TorrServer (default) | 0.57 / 0.59 | 1.80 / 6.21 | 5.40 | 10 / 50 |
| 16 MiB | spectre-lt 0.5.0, unverified | 0.32 / 0.37 | 0.30 / 0.47 | 0.37 | 10 / 50 |
| 16 MiB | TorrServer, verified | 2.52 / 2.80 | 2.64 / 5.06 | 5.06 | 10 / 50 |
| 16 MiB | spectre-lt 0.5.0 (default) | 2.45 / 2.73 | 2.40 / 4.44 | 4.46 | 10 / 50 |
| 16 MiB | spectre-lt 0.4.1, unverified | 0.56 / 0.70 | 1.80 / 3.52 | 3.53 | 10 / 50 |
| 16 MiB | spectre-lt 0.4.1 (default) | 2.75 / 3.23 | 2.64 / 5.17 | 5.17 | 10 / 50 |

### Fourteen seeds on a fast line

[Uploads from 1 to 100 Mbit/s](swarm/seeds.txt), six of them at 3 Mbit/s or less, 300 Mbit/s line.

| Pieces | Engine | Start | Far seek | First seek after a start | n |
| ---: | --- | ---: | ---: | ---: | ---: |
| 1 MiB | TorrServer (default) | 0.41 / 0.43 | 0.46 / 0.64 | 0.63 | 10 / 50 |
| 1 MiB | spectre-lt 0.5.0, unverified | 0.25 / 0.28 | 0.16 / 0.18 | 0.16 | 10 / 50 |
| 1 MiB | TorrServer, verified | 0.42 / 0.59 | 0.58 / 0.86 | 0.87 | 10 / 50 |
| 1 MiB | spectre-lt 0.5.0 (default) | 0.43 / 0.43 | 0.22 / 0.26 | 0.24 | 10 / 50 |
| 1 MiB | spectre-lt 0.4.1, unverified | 0.37 / 0.42 | 0.47 / 0.74 | 0.57 | 10 / 50 |
| 1 MiB | spectre-lt 0.4.1 (default) | 0.68 / 0.75 | 0.58 / 1.08 | 0.74 | 10 / 50 |
| 4 MiB | TorrServer (default) | 0.44 / 0.45 | 0.60 / 0.91 | 0.87 | 10 / 50 |
| 4 MiB | spectre-lt 0.5.0, unverified | 0.26 / 0.27 | 0.19 / 0.29 | 0.22 | 10 / 50 |
| 4 MiB | TorrServer, verified | 0.69 / 0.81 | 0.68 / 1.14 | 1.14 | 10 / 50 |
| 4 MiB | spectre-lt 0.5.0 (default) | 0.53 / 0.53 | 0.47 / 0.58 | 0.57 | 10 / 50 |
| 4 MiB | spectre-lt 0.4.1, unverified | 0.42 / 0.56 | 0.63 / 0.86 | 0.75 | 10 / 50 |
| 4 MiB | spectre-lt 0.4.1 (default) | 0.65 / 0.78 | 0.87 / 1.57 | 1.57 | 10 / 50 |
| 16 MiB | TorrServer (default) | 0.40 / 0.42 | 0.87 / 1.88 | 1.88 | 10 / 50 |
| 16 MiB | spectre-lt 0.5.0, unverified | 0.25 / 0.27 | 0.17 / 0.24 | 0.18 | 10 / 50 |
| 16 MiB | TorrServer, verified | 1.20 / 1.23 | 1.01 / 1.84 | 1.82 | 10 / 50 |
| 16 MiB | spectre-lt 0.5.0 (default) | 0.82 / 0.89 | 0.79 / 1.36 | 1.37 | 10 / 50 |
| 16 MiB | spectre-lt 0.4.1, unverified | 0.40 / 0.46 | 0.82 / 1.77 | 1.55 | 10 / 50 |
| 16 MiB | spectre-lt 0.4.1 (default) | 1.39 / 1.40 | 1.09 / 2.91 | 2.96 | 10 / 50 |

### One 8 MiB/s seed and one at 150 KiB/s

A separate test on the loopback interface, not repeated since 0.3.1, without network delay: 2 MiB pieces, medians of the runs, jumps to 50 % and 75 % of a five-minute film.

| Engine | Start | Jump to 50 % | Jump to 75 % | Runs |
| --- | ---: | ---: | ---: | ---: |
| spectre-lt 0.3.1 (default) | 1.22 | 1.25 | 0.98 | 6 |
| spectre-lt 0.3.1, unverified | 0.53 | 0.98 | 0.98 | 6 |
| TorrServer (default) | 0.52 | 1.93 | 1.25 | 6 |
| TorrServer, verified | 0.29 | 2.47 | 1.74 | 6 |

## Five hours without a break

The same code ran for 5.2 hours on each of four GitHub machines. Beside 60 seeding torrents, two viewers went through films from restless local peers again and again, and a third watched free images from their public swarms. With the native scheduler that made 12,820 viewings on three machines. There was no crash and no wrong byte, and the scheduler never switched itself off.

| Ubuntu 26.04, medians | With the native scheduler | Without |
| --- | ---: | ---: |
| Real peers, start, 4 MiB | 0.56 s | 0.63 s |
| Real peers, jump, 4 MiB | 0.44 s | 0.55 s |
| Local peers, viewer 1, start, 4 MiB | 1.07 s | 0.99 s |
| Local peers, viewer 1, jump, 4 MiB | 1.51 s | 1.75 s |
| Local peers, viewer 2, start, 4 MiB | 1.27 s | 1.16 s |
| Local peers, viewer 2, jump, 4 MiB | 0.72 s | 0.60 s |
| Memory in use after 10 minutes / 5 hours | 21 / 20 MiB | 18 / 20 MiB |
| Memory held after 10 minutes / 5 hours | 54 / 101 MiB | 51 / 97 MiB |
| Processor time | 4,080 s | 5,713 s |

The native scheduler was slower in three of these rows, all with local peers. Only one machine had run without it, so we measured again: three machines, both ways in turns, four runs of 12 minutes on each. Seconds until 4 MiB are here, median / 90th percentile:

| Both on the same machines | With the native scheduler | Without | n |
| --- | ---: | ---: | ---: |
| Real peers, start | 0.85 / 1.59 | 2.78 / 4.86 | 54, 51 |
| Real peers, jump | 0.36 / 1.08 | 0.61 / 1.28 | 186, 181 |
| Local peers, viewer 1, start | 1.36 / 3.35 | 1.53 / 4.37 | 344, 340 |
| Local peers, viewer 1, jump | 1.73 / 3.07 | 1.98 / 4.00 | 924, 893 |
| Local peers, viewer 2, start | 1.39 / 2.55 | 1.42 / 3.03 | 466, 466 |
| Local peers, viewer 2, jump | 0.38 / 1.59 | 0.24 / 1.90 | 1,483, 1,476 |

The starts were not slower after all. The median of the last row says little: about half of those jumps land on data that is already there, so it falls between two groups and moved from 0.02 to 0.46 s between runs, with and without the scheduler.

One thing does take longer. With 16 MiB pieces and local peers, the first 64 KiB of an unverified start come after 0.13 s instead of 0.03 s, because the scheduler asks a peer that it does not know yet for one block at a time. The first MiB, which a picture needs, comes a little sooner: 0.55 / 1.70 s against 0.64 / 1.86 s (276 and 234 starts, again in turns on three machines).

On ARM the memory held rose to 193 MiB in the five hours, with 25 MiB in use: glibc keeps what was freed.

## libtorrent 2.1 beside 2.0

The same spectre-lt with its native scheduler, on libtorrent 2.0.16 and 2.1.3, both built from source in the same way, in turns on 20 machines for real peers and 6 for each other network (2026-12-24). Seconds until so much is here, **median / 90th percentile**. Each viewing is a start and five jumps. "Unverified" is `--unverified`.

| Network | libtorrent | Viewings | Start, 1 MiB | Start, 4 MiB | Jump, 1 MiB | Jump, 4 MiB |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Home line, 1 MiB pieces | 2.0 | 60 | 0.37 / 0.42 | 1.04 / 1.09 | 0.70 / 0.82 | 1.40 / 1.54 |
| Home line, 1 MiB pieces | 2.1 | 60 | 0.37 / 0.43 | 1.04 / 1.09 | 0.71 / 0.82 | 1.40 / 1.52 |
| Home line, 1 MiB pieces | 2.1 default writes | 60 | 0.37 / 0.43 | 1.05 / 1.10 | 0.71 / 0.83 | 1.40 / 1.52 |
| Home line, 1 MiB pieces | 2.0 unverified | 60 | 0.39 / 0.46 | 1.06 / 1.10 | 0.48 / 0.53 | 1.16 / 1.22 |
| Home line, 1 MiB pieces | 2.1 unverified | 60 | 0.39 / 0.45 | 1.06 / 1.09 | 0.48 / 0.52 | 1.15 / 1.21 |
| Home line, 16 MiB pieces | 2.0 | 60 | 3.69 / 3.73 | 3.69 / 3.73 | 3.59 / 3.63 | 3.60 / 7.12 |
| Home line, 16 MiB pieces | 2.1 | 60 | 3.68 / 3.72 | 3.69 / 3.72 | 3.59 / 3.62 | 3.60 / 7.12 |
| Home line, 16 MiB pieces | 2.1 default writes | 60 | 3.67 / 3.70 | 3.68 / 3.71 | 3.59 / 3.62 | 3.59 / 7.11 |
| Home line, 16 MiB pieces | 2.0 unverified | 60 | 0.39 / 0.47 | 1.05 / 1.10 | 0.44 / 0.49 | 1.12 / 1.18 |
| Home line, 16 MiB pieces | 2.1 unverified | 60 | 0.39 / 0.44 | 1.06 / 1.10 | 0.44 / 0.49 | 1.12 / 1.18 |
| Peers that come and go | 2.0 | 60 | 0.54 / 0.59 | 1.15 / 1.28 | 0.53 / 0.60 | 1.19 / 1.29 |
| Peers that come and go | 2.1 | 60 | 0.54 / 0.60 | 1.16 / 1.27 | 0.53 / 0.61 | 1.20 / 1.28 |
| Peers that come and go | 2.1 default writes | 60 | 0.53 / 0.58 | 1.16 / 1.23 | 0.53 / 0.60 | 1.19 / 1.26 |
| Peers that come and go | 2.0 unverified | 60 | 0.55 / 0.58 | 1.12 / 1.17 | 0.48 / 0.55 | 1.15 / 1.22 |
| Peers that come and go | 2.1 unverified | 60 | 0.53 / 0.57 | 1.12 / 1.21 | 0.48 / 0.55 | 1.15 / 1.22 |
| Real peers, Ubuntu image | 2.0 | 240 | 0.86 / 1.38 | 1.68 / 2.22 | 0.62 / 0.82 | 1.30 / 1.48 |
| Real peers, Ubuntu image | 2.1 | 240 | 0.82 / 1.34 | 1.65 / 2.21 | 0.60 / 0.80 | 1.29 / 1.47 |
| Real peers, Ubuntu image | 2.0 unverified | 240 | 0.84 / 1.32 | 1.69 / 2.23 | 0.57 / 0.80 | 1.27 / 1.44 |
| Real peers, Ubuntu image | 2.1 unverified | 240 | 0.81 / 1.33 | 1.66 / 2.18 | 0.56 / 0.78 | 1.25 / 1.44 |

**We measured no difference that a viewer would notice.** We compared the medians and the slowest tenths of starts and jumps for 64 KiB, 1 MiB and 4 MiB. In 95 of these 96 comparisons the range of the difference holds zero (95 % of the draws: first machines, then rounds). In the last one, 2.1 was 0.04 s slower. Among so many, about five would do that by chance. With real peers the ranges are wide at the start: the median of the first MiB came between 0.11 s sooner and 0.03 s later with 2.1, unverified between 0.14 s sooner and 0.05 s later, and its slowest tenth within 0.3 s either way. No read had a wrong byte, in 6,390 with 2.1 and 5,022 with 2.0. Of the starts with real peers, 3 of 480 with each version got no data within a minute. They count as 60 s.

The engine tells 2.1 to write each block at once, as 2.0 does. "Default writes" is the way that 2.1 has by default, which keeps a piece in memory until it is complete. For verified reads that made hardly any difference. Unverified ones waited for whole pieces: the first MiB after a jump took 1.74 s instead of 0.45 s with 1 MiB pieces and 3.73 s instead of 0.45 s with 16 MiB pieces (six viewings on one more machine each).

The raw data is in `others/runs-lt2.1`, from the run 51616419212 on GitHub (tag `benchmark-libtorrent-2.1`), and this prints all tables and ranges:

```bash
python3 benchmarks/others/versions.py benchmarks/others/runs-lt2.1/*/others.json    # needs numpy
```

## The native scheduler beside the deadlines of libtorrent

Without its native scheduler, spectre-lt asks for the urgent pieces with `set_piece_deadline()`, and libtorrent picks the peers. Here the same spectre-lt ran both ways in turns, on libtorrent 2.1.3, on 12 machines for real peers and 5 for each other network (2026-12-24). Seconds until so much is here, **median / 90th percentile**. Each viewing is a start and five jumps. "Unverified" is `--unverified`.

| Network | Urgent blocks by | Viewings | Start, 1 MiB | Start, 4 MiB | Jump, 1 MiB | Jump, 4 MiB |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Home line, 1 MiB pieces | plugin | 50 | 0.37 / 0.40 | 1.04 / 1.09 | 0.71 / 0.82 | 1.40 / 1.53 |
| Home line, 1 MiB pieces | deadlines | 50 | 0.57 / 0.59 | 1.51 / 1.65 | 0.72 / 0.96 | 1.63 / 2.23 |
| Home line, 1 MiB pieces | plugin, unverified | 50 | 0.39 / 0.46 | 1.06 / 1.09 | 0.48 / 0.53 | 1.15 / 1.22 |
| Home line, 1 MiB pieces | deadlines, unverified | 50 | 0.56 / 0.59 | 1.49 / 1.74 | 0.69 / 0.94 | 1.55 / 1.92 |
| Home line, 16 MiB pieces | plugin | 50 | 3.69 / 3.76 | 3.69 / 3.76 | 3.59 / 3.64 | 3.59 / 7.12 |
| Home line, 16 MiB pieces | deadlines | 50 | 4.48 / 5.13 | 4.48 / 5.14 | 5.12 / 7.49 | 5.30 / 8.61 |
| Home line, 16 MiB pieces | plugin, unverified | 50 | 0.39 / 0.46 | 1.05 / 1.08 | 0.45 / 0.50 | 1.12 / 1.18 |
| Home line, 16 MiB pieces | deadlines, unverified | 50 | 0.57 / 0.66 | 1.89 / 2.35 | 2.87 / 4.77 | 3.76 / 5.58 |
| Peers that come and go | plugin | 50 | 0.53 / 0.59 | 1.16 / 1.24 | 0.54 / 0.62 | 1.20 / 1.27 |
| Peers that come and go | deadlines | 50 | 0.80 / 0.84 | 1.91 / 2.45 | 0.70 / 0.95 | 1.86 / 2.32 |
| Peers that come and go | plugin, unverified | 50 | 0.53 / 0.57 | 1.11 / 1.16 | 0.49 / 0.54 | 1.15 / 1.22 |
| Peers that come and go | deadlines, unverified | 50 | 0.79 / 0.88 | 1.99 / 2.47 | 0.67 / 0.89 | 1.82 / 2.29 |
| Real peers, Ubuntu image | plugin | 120 | 0.80 / 1.30 | 1.61 / 2.08 | 0.59 / 0.80 | 1.30 / 1.46 |
| Real peers, Ubuntu image | deadlines | 120 | 1.85 / 3.37 | 3.54 / 6.12 | 0.74 / 1.18 | 2.38 / 3.63 |
| Real peers, Ubuntu image | plugin, unverified | 120 | 0.82 / 1.22 | 1.65 / 2.09 | 0.56 / 0.77 | 1.25 / 1.43 |
| Real peers, Ubuntu image | deadlines, unverified | 120 | 1.71 / 3.24 | 3.21 / 5.90 | 0.73 / 1.20 | 2.11 / 3.40 |

**The native scheduler was faster in 88 of 96 comparisons, level in 5 and slower in 3.** We compared the medians and the slowest tenths of starts and jumps for 64 KiB, 1 MiB and 4 MiB. Level means that the range of the difference holds zero (95 % of the draws: first machines, then rounds) or that the difference is under 0.03 s. The three are the first 64 KiB of an unverified start on the home line: 0.20 s instead of 0.12 s, because a peer that it does not know yet gets one block at a time. No read of 6,474 had a wrong byte. One start with real peers and the native scheduler got no data within a minute.

With real peers we cannot say how much of the gain at the start comes from the scheduling alone. Only with the native scheduler does the engine also dial up to 100 addresses at once, give up on a dead one after four seconds and ask more of the DHT at a time. The simulated networks have 14 peers, and the tracker names all of them at once. There this should matter little.

Both ways had the same settings for the rest, among them `request_queue_time` 1, `whole_pieces_threshold` 0, `strict_end_game_mode` off and `tick_interval` 25.

The native scheduler needs hardly more traffic, or less. For the 24 MiB of a viewing with verified reads and real peers, 35.4 MiB arrived instead of 34.9 with the deadlines. On the simulated networks it was 37 MiB instead of 43 with 1 MiB pieces, 117 instead of 166 with 16 MiB pieces, and 33 instead of 37 with peers that come and go (medians, with what is read ahead).

The raw data is in `others/runs-plugin`, from the run 51626585946 on GitHub (tag `benchmark-deadlines`), and this prints all tables and ranges:

```bash
python3 benchmarks/others/versions.py benchmarks/others/runs-plugin/*/others.json    # needs numpy
```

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

- One public swarm, on three machines on one day. Another torrent or another line can give another order.
- The larger tables use simulated swarms, and only the changing one has partial, choking and vanishing peers.
- FFmpeg is started afresh for every position. A player that stays open behaves differently, and so does a TV that wants several seconds of film before it starts.
- Stalls during playback are not measured.
- The samples are small. Differences below about 0.1 s changed sides from one series to the next.

Corrections are welcome, especially from people who know TorrServer better than we do.
