# spectre-lt beside the other programs that stream torrents

Measured on 2026-12-24 with spectre-lt v0.5.2 and the newest release of every other program. Two scripts count every figure in the tables from the raw data, see [the end](#how-to-repeat-it).

**In short**, with real peers and on four simulated home lines, against the 17 other rows (15 programs, two of them also with their streaming settings):

- **spectre-lt unverified** is ahead in 995 of 1,008 comparisons, level in 13 and never behind.
- **spectre-lt with its default settings** is ahead in 893, level in 45 and behind in 70. It checks every piece before it hands over any of it.
  - All 70 are against programs that hand over data before they check it: TorrServer, and Stremio with pieces larger than 512 KiB. They are ahead with pieces of 4 MiB and more, and TorrServer also at the first 64 KiB with 1 MiB pieces. With 16 MiB pieces the first MiB after a jump takes spectre-lt 3.59 s, TorrServer 2.27 s and Stremio 1.46 s.
  - Against programs that check first as well it is ahead in 794 of 816, level in 22 and never behind. One of them, distribyted, often gives nothing when a jump comes at once. With a second of silence before each jump it works, and then it was ahead of our default settings in 5 of 36 comparisons, all of them jumps on a simulated line: [see below](#with-a-second-between-hanging-up-and-jumping).
- **The 1,008 are not 1,008 separate tests.** The same starts and jumps are read six ways: 64 KiB, 1 MiB and 4 MiB, each by the median and the slowest tenth. TorrServer and Stremio count twice, with two settings each. And several programs are slow, so they are easy to be ahead of. The tables below say more than the count.
- **Two more settings**, measured afterwards: the preset "performance" of TorrServer and the profile "fast" of Stremio. They change little. After a jump with real peers the first MiB came after 0.88 s with "performance", 0.91 s with the default beside it. With "fast" it came after 2.22 s, 1.38 s with the default. spectre-lt unverified is ahead of the two in 118 of 120 comparisons, level in 2 and never behind. [See below](#two-more-settings-on-machines-of-their-own).
- **Wrong bytes:** none in the 8,862 reads of these series. Whoever hands over data before the check can still get some, as one read of TorrServer in a later series shows: [see below](#wrong-bytes).
- **Real peers are not the same everywhere.** In the large series 15 starts of other programs with real peers got no data at all, all of them on seven of the twenty machines (6, 8, 12, 13, 14, 16 and 18). We have not looked into those programs. In spectre-lt itself we found the cause of such starts later, and [0.6.3](../README.md#063) repairs it. In this series it started on all twenty. Without those seven machines it is, unverified, ahead in 980 of 1,008, level in 28 and still never behind.
- **One start of spectre-lt failed as well**, with default settings and real peers, in the series beside webtor: 1 of its 56 such starts in these series, none of the 56 unverified ones.

**Corrected on 2026-12-24:** this page first said that Stremio hands over data before the check in all scenes. It does so only with pieces larger than 512 KiB, which it cuts into parts of that size. Smaller ones, as in the Ubuntu image, it checks first. The figures are the same, only the grouping has changed. The two settings above and the notes on what the count means were added the same day, after two reviews.

The day before we had measured the same with 0.5.0: [that page](https://github.com/KamyarTaher/spectre-lt/blob/v0.5.2/benchmarks/OTHER-TOOLS.md), with its raw data. More starts of 0.5.2 beside seedpipe and TorrServer are [further down](#052-and-051-with-more-starts).

A [video](video/README.md) shows one jump in spectre-lt, Stremio and TorrServer side by side, with its own measurements until the picture appears.

## One table per scene

Seconds from adding the torrent, or from the jump, until the first 64 KiB, 1 MiB and 4 MiB have arrived. **Median / slowest tenth.** A read that did not get there within 60 seconds counts as failed and stays in the median and in the slowest tenth.

**Bold** marks a smaller figure than that of spectre-lt with its default settings (first row), also when the difference is within the noise.

"Checks first" says whether a program compares a piece with its hash before it hands over any of it. With large pieces that costs seconds, because the whole piece has to be there.

### Real peers: the Ubuntu 26.04 desktop image, 256 KiB pieces, a line of 40 Mbit/s

20 machines, 20 viewings with each program, five jumps in each.

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 1.01 / 1.61 | 1.05 / 1.97 | 1.95 / 2.70 | 0.42 / 0.63 | 0.59 / 0.85 | 1.31 / 1.55 | 0 of 20 | 0 of 100 |
| spectre-lt unverified | no | **0.67** / **1.23** | **0.86** / **1.56** | **1.79** / **2.36** | **0.25** / **0.52** | **0.53** / **0.78** | **1.29** / **1.50** | 0 of 20 | 0 of 100 |
| TorrServer | no | 1.13 / 5.51 | 1.96 / 11.1 | 2.84 / 13.1 | **0.38** / 0.67 | 0.85 / 1.48 | 1.58 / 2.34 | 0 of 20 | 0 of 100 |
| TorrServer streaming | no | 1.50 / 5.76 | 1.51 / 7.39 | 2.58 / 9.78 | 0.42 / 0.85 | 1.00 / 1.88 | 1.95 / 3.28 | 0 of 20 | 0 of 100 |
| Stremio | yes | 5.71 / 12.0 | 6.07 / 12.9 | 7.43 / 14.3 | 0.85 / 4.48 | 1.33 / 4.48 | 2.51 / 5.24 | 2 of 20 | 10 of 100 |
| Stremio ultra fast | yes | 5.96 / 8.32 | 8.40 / 10.6 | 10.5 / 13.2 | 1.59 / 2.39 | 2.04 / 3.10 | 4.10 / 5.99 | 0 of 20 | 0 of 100 |
| stream-server | yes | 3.42 / 13.0 | 13.8 / 23.3 | 29.6 / 38.5 | 11.5 / 17.8 | 14.3 / 22.8 | 18.0 / 27.1 | 0 of 20 | 0 of 100 |
| rivulet-engine | yes | 4.45 / 7.31 | 5.12 / 7.31 | 7.24 / 37.6 | 2.48 / 6.21 | 4.73 / 10.4 | 11.5 / 21.5 | 1 of 20 | 0 of 100 |
| seedpipe | yes | **0.87** / 1.87 | 1.55 / 2.44 | 2.31 / 4.01 | 1.82 / 4.37 | 3.89 / 5.49 | 5.43 / 7.22 | 0 of 20 | 0 of 100 |
| webtorrent-cli | yes | 4.34 / 10.4 | 6.63 / 10.7 | 10.3 / 19.8 | 1.08 / 5.32 | 1.86 / 7.54 | 3.47 / 10.2 | 1 of 20 | 5 of 100 |
| peerflix | yes | 1.66 / 4.69 | 2.25 / 6.20 | 3.60 / 33.5 | 1.34 / 3.57 | 2.09 / 5.24 | 5.04 / 12.9 | 1 of 20 | 5 of 100 |
| rqbit | yes | **0.98** / 24.4 | 1.77 / failed | 24.1 / failed | 29.7 / failed | failed / failed | failed / failed | 8 of 20 | 83 of 100 |
| confluence | yes | 4.95 / failed | 6.16 / failed | 7.67 / failed | 0.50 / failed | 1.60 / failed | 2.80 / failed | 3 of 20 | 15 of 100 |
| distribyted | yes | 5.77 / 23.1 | 6.40 / 24.6 | 8.11 / 26.8 | failed / failed | failed / failed | failed / failed | 1 of 20 | 51 of 100 |
| BitPlay | yes | 7.01 / failed | 8.39 / failed | 9.76 / failed | 0.62 / failed | 1.78 / failed | 3.11 / failed | 5 of 20 | 25 of 100 |
| Torrest | yes | 6.29 / 7.34 | 10.8 / 12.2 | 22.0 / 25.8 | 10.7 / 16.3 | 15.9 / 19.2 | 24.0 / 27.3 | 0 of 20 | 0 of 100 |
| Elementum | yes | 10.8 / 14.4 | 10.8 / 14.4 | 10.8 / 14.4 | 1.42 / 1.77 | 2.47 / 3.17 | 5.30 / 7.39 | 0 of 20 | 1 of 100 |

### Simulated home line, peers that come and go, 256 KiB pieces

6 machines, 12 viewings with each program, five jumps in each.

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 0.26 / 0.29 | 0.54 / 0.58 | 1.19 / 1.28 | 0.32 / 0.51 | 0.54 / 0.61 | 1.20 / 1.28 | 0 of 12 | 0 of 60 |
| spectre-lt unverified | no | **0.23** / **0.24** | 0.54 / **0.56** | **1.12** / **1.13** | **0.25** / **0.34** | **0.48** / **0.54** | **1.16** / **1.22** | 0 of 12 | 0 of 60 |
| TorrServer | no | 0.27 / 0.43 | 0.71 / 0.81 | 1.31 / 1.48 | 0.47 / 0.63 | 0.83 / 1.22 | 1.61 / 2.02 | 0 of 12 | 0 of 60 |
| TorrServer streaming | no | **0.23** / 0.40 | 0.60 / 0.86 | 1.40 / 1.82 | 0.47 / 0.58 | 0.87 / 1.45 | 1.76 / 2.36 | 0 of 12 | 0 of 60 |
| Stremio | yes | 0.52 / 0.56 | 1.20 / 1.36 | 1.78 / 1.95 | 1.48 / 1.98 | 2.06 / 2.53 | 2.97 / 3.68 | 0 of 12 | 0 of 60 |
| Stremio ultra fast | yes | 0.52 / 0.58 | 1.20 / 1.30 | 1.77 / 2.02 | 1.43 / 2.06 | 2.03 / 2.33 | 2.98 / 3.61 | 0 of 12 | 0 of 60 |
| stream-server | yes | 2.44 / 7.47 | 6.15 / 12.2 | 9.90 / 33.3 | 5.49 / 11.1 | 6.83 / 14.7 | 8.11 / 24.6 | 0 of 12 | 0 of 60 |
| rivulet-engine | yes | 1.29 / 1.88 | 1.41 / 2.04 | 3.13 / 3.51 | 1.97 / 4.24 | 6.82 / 11.2 | 9.08 / 16.3 | 0 of 12 | 0 of 60 |
| seedpipe | yes | 0.70 / 0.76 | 0.84 / 0.96 | 2.02 / 2.19 | 0.55 / 0.90 | 0.93 / 1.55 | 2.13 / 2.58 | 0 of 12 | 0 of 60 |
| webtorrent-cli | yes | 0.89 / 1.10 | 1.19 / 1.41 | 8.10 / 8.63 | 1.07 / 1.61 | 1.52 / 1.90 | 2.74 / 3.18 | 0 of 12 | 0 of 60 |
| peerflix | yes | 0.57 / 0.65 | 0.93 / 1.04 | 1.83 / 2.38 | 0.71 / 0.86 | 0.98 / 1.10 | 1.75 / 1.93 | 0 of 12 | 0 of 60 |
| rqbit | yes | 0.26 / 0.33 | 0.84 / 1.51 | 3.92 / 30.5 | 3.50 / 18.3 | 13.2 / 31.4 | 25.4 / 55.1 | 1 of 12 | 4 of 60 |
| confluence | yes | 0.30 / 0.33 | 0.87 / 0.91 | 1.97 / 2.19 | 0.35 / 0.60 | 1.00 / 1.22 | 2.01 / 2.45 | 0 of 12 | 0 of 60 |
| distribyted | yes | 0.50 / 0.52 | 1.03 / 1.07 | 2.27 / 2.77 | 0.79 / failed | 1.46 / failed | 2.63 / failed | 0 of 12 | 29 of 60 |
| BitPlay | yes | 0.49 / 0.54 | 0.99 / 1.10 | 2.24 / 2.85 | **0.31** / 0.55 | 1.00 / 1.27 | 2.15 / 2.56 | 0 of 12 | 0 of 60 |
| Torrest | yes | 4.57 / 5.08 | 6.31 / 6.56 | 8.70 / 9.88 | 3.07 / 5.01 | 4.37 / 5.68 | 6.32 / 7.29 | 0 of 12 | 0 of 60 |
| Elementum | yes | 10.2 / 11.2 | 10.2 / 11.2 | 10.2 / 11.2 | 1.06 / 1.41 | 2.11 / 2.47 | 5.63 / 7.04 | 0 of 12 | 0 of 60 |
| Tribler | yes | 10.0 / 15.1 | 10.1 / 15.1 | 10.2 / 15.3 | 7.06 / 17.1 | 9.62 / 17.2 | 11.3 / 19.3 | 0 of 12 | 0 of 60 |

### Simulated home line, fourteen seeds, 1 MiB pieces

6 machines, 12 viewings with each program, five jumps in each.

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 0.37 / 0.42 | 0.37 / 0.42 | 1.05 / 1.09 | 0.58 / 0.74 | 0.72 / 0.82 | 1.41 / 1.57 | 0 of 12 | 0 of 60 |
| spectre-lt unverified | no | **0.20** / **0.22** | 0.40 / 0.48 | **1.04** / 1.12 | **0.26** / **0.31** | **0.49** / **0.56** | **1.16** / **1.22** | 0 of 12 | 0 of 60 |
| TorrServer | no | **0.25** / **0.35** | 0.46 / 0.65 | 1.33 / 1.90 | **0.53** / **0.66** | 0.87 / 1.10 | 1.58 / 1.87 | 0 of 12 | 0 of 60 |
| TorrServer streaming | no | **0.32** / **0.37** | 0.49 / 0.74 | 1.48 / 1.96 | **0.56** / 0.74 | 0.89 / 1.55 | 1.59 / 1.99 | 0 of 12 | 0 of 60 |
| Stremio | no | 0.42 / 0.45 | 0.71 / 0.73 | 2.20 / 2.24 | 1.31 / 1.68 | 1.52 / 1.92 | 2.35 / 2.78 | 0 of 12 | 0 of 60 |
| Stremio ultra fast | no | 0.43 / 0.47 | 0.71 / 0.79 | 2.19 / 2.24 | 1.28 / 1.39 | 1.51 / 1.66 | 2.20 / 2.33 | 0 of 12 | 0 of 60 |
| stream-server | yes | 5.90 / 9.87 | 5.90 / 9.87 | 8.05 / 11.1 | 10.4 / 15.4 | 12.4 / 17.4 | 14.0 / 20.2 | 0 of 12 | 0 of 60 |
| rivulet-engine | yes | 1.69 / 3.43 | 1.69 / 3.43 | 3.11 / 4.30 | 3.90 / 7.49 | 6.70 / 9.06 | 13.3 / 19.2 | 0 of 12 | 0 of 60 |
| seedpipe | yes | 0.77 / 0.78 | 0.77 / 0.78 | 1.32 / 1.47 | 1.15 / 1.65 | 1.31 / 1.65 | 2.07 / 2.35 | 0 of 12 | 0 of 60 |
| webtorrent-cli | yes | 1.14 / 1.27 | 1.14 / 1.27 | 1.97 / 2.85 | 1.32 / 1.64 | 1.56 / 1.81 | 2.23 / 2.56 | 0 of 12 | 0 of 60 |
| peerflix | yes | 0.75 / 0.95 | 0.75 / 0.95 | 1.70 / 1.75 | 0.83 / 1.10 | 1.10 / 1.13 | 1.78 / 1.80 | 0 of 12 | 0 of 60 |
| rqbit | yes | 1.23 / 2.49 | 1.23 / 2.49 | 4.53 / 5.80 | 9.84 / 18.3 | 12.9 / 26.5 | 14.7 / 27.2 | 0 of 12 | 0 of 60 |
| confluence | yes | 0.49 / 0.51 | 0.49 / 0.51 | 1.53 / 1.63 | 0.60 / 0.95 | 0.95 / 1.07 | 1.99 / 2.16 | 0 of 12 | 0 of 60 |
| distribyted | yes | 0.52 / 0.57 | 0.52 / 0.57 | 1.57 / 1.69 | 0.67 / failed | 0.93 / failed | 2.01 / failed | 0 of 12 | 17 of 60 |
| BitPlay | yes | 0.53 / 0.54 | 0.53 / 0.55 | 1.59 / 1.71 | 0.58 / 0.88 | 0.95 / 1.10 | 2.01 / 2.25 | 0 of 12 | 0 of 60 |
| Torrest | yes | 6.02 / 6.03 | 6.27 / 6.46 | 9.38 / 9.56 | 3.52 / 5.02 | 3.78 / 5.25 | 4.82 / 6.10 | 0 of 12 | 0 of 60 |
| Elementum | yes | 8.19 / 9.18 | 8.19 / 9.18 | 8.20 / 9.19 | 1.41 / 2.10 | 1.76 / 2.11 | 3.17 / 3.87 | 0 of 12 | 0 of 60 |
| Tribler | yes | 8.03 / 9.02 | 8.03 / 9.02 | 8.04 / 9.03 | 8.01 / 23.0 | 8.01 / 23.0 | 10.0 / 23.0 | 0 of 12 | 0 of 60 |

### Simulated home line, fourteen seeds, 4 MiB pieces

6 machines, 12 viewings with each program, five jumps in each.

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 1.02 / 1.06 | 1.02 / 1.06 | 1.03 / 1.06 | 1.05 / 1.18 | 1.05 / 1.83 | 1.94 / 2.14 | 0 of 12 | 0 of 60 |
| spectre-lt unverified | no | **0.20** / **0.21** | **0.40** / **0.47** | 1.06 / 1.09 | **0.24** / **0.32** | **0.46** / **0.50** | **1.15** / **1.21** | 0 of 12 | 0 of 60 |
| TorrServer | no | **0.32** / **0.39** | **0.56** / **0.69** | 1.81 / 2.00 | **0.89** / 1.21 | 1.24 / **1.58** | 1.98 / 2.41 | 0 of 12 | 0 of 60 |
| TorrServer streaming | no | **0.32** / **0.36** | **0.50** / **0.61** | 1.56 / 2.03 | **0.83** / 1.19 | 1.20 / **1.60** | 2.02 / 2.46 | 0 of 12 | 0 of 60 |
| Stremio | no | **0.41** / **0.42** | **0.63** / **0.68** | 2.13 / 2.15 | 1.25 / 1.41 | 1.41 / **1.63** | 2.29 / 2.63 | 0 of 12 | 0 of 60 |
| Stremio ultra fast | no | **0.40** / **0.43** | **0.66** / **0.70** | 2.12 / 2.15 | 1.31 / 1.39 | 1.51 / **1.56** | 2.19 / 2.24 | 0 of 12 | 0 of 60 |
| stream-server | yes | 6.52 / 7.79 | 6.52 / 7.80 | 6.52 / 7.80 | 30.1 / failed | 30.1 / failed | 39.6 / failed | 0 of 12 | 16 of 60 |
| rivulet-engine | yes | 2.92 / 5.09 | 2.92 / 5.09 | 2.92 / 5.09 | 9.49 / 13.0 | 9.77 / 14.5 | 13.5 / 20.0 | 0 of 12 | 0 of 60 |
| seedpipe | yes | 1.94 / 2.04 | 1.94 / 2.04 | 1.94 / 2.04 | 2.00 / 2.54 | 2.33 / 2.62 | 2.52 / 2.88 | 0 of 12 | 0 of 60 |
| webtorrent-cli | yes | 1.99 / 2.40 | 1.99 / 2.41 | 1.99 / 2.41 | 2.03 / 2.18 | 2.05 / 2.95 | 2.89 / 3.16 | 0 of 12 | 0 of 60 |
| peerflix | yes | 1.69 / 1.76 | 1.69 / 1.76 | 1.69 / 1.76 | 1.51 / 1.56 | 1.52 / 2.36 | 2.39 / 2.45 | 0 of 12 | 0 of 60 |
| rqbit | yes | 8.22 / 11.0 | 8.23 / 11.0 | 8.23 / 11.0 | 15.6 / 35.2 | 16.3 / 35.2 | 19.5 / 36.3 | 0 of 12 | 1 of 60 |
| confluence | yes | 1.19 / 1.28 | 1.19 / 1.28 | 1.19 / 1.28 | 1.14 / 1.21 | 1.16 / 2.29 | 2.28 / 2.36 | 0 of 12 | 0 of 60 |
| distribyted | yes | 1.23 / 1.28 | 1.23 / 1.28 | 1.23 / 1.28 | 1.19 / failed | 1.25 / failed | 2.34 / failed | 0 of 12 | 7 of 60 |
| BitPlay | yes | 1.20 / 1.24 | 1.20 / 1.24 | 1.20 / 1.24 | 1.17 / 2.00 | 1.18 / 2.32 | 2.30 / 3.19 | 0 of 12 | 0 of 60 |
| Torrest | yes | 8.51 / 8.52 | 8.63 / 8.69 | 8.98 / 9.17 | 5.51 / 7.01 | 5.63 / 7.09 | 6.23 / 7.88 | 0 of 12 | 0 of 60 |
| Elementum | yes | 8.22 / 9.21 | 8.22 / 9.21 | 8.22 / 9.22 | 3.15 / 3.85 | 3.15 / 4.21 | 3.86 / 4.57 | 0 of 12 | 0 of 60 |
| Tribler | yes | 11.0 / 19.0 | 11.0 / 19.0 | 11.0 / 19.0 | 12.5 / 26.0 | 12.5 / 26.0 | 12.5 / 26.0 | 0 of 12 | 3 of 60 |

### Simulated home line, fourteen seeds, 16 MiB pieces

6 machines, 12 viewings with each program, five jumps in each.

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 3.68 / 3.71 | 3.68 / 3.71 | 3.69 / 3.71 | 3.59 / 3.62 | 3.59 / 3.62 | 3.60 / 7.13 | 0 of 12 | 0 of 60 |
| spectre-lt unverified | no | **0.20** / **0.21** | **0.40** / **0.48** | **1.06** / **1.08** | **0.23** / **0.28** | **0.43** / **0.49** | **1.12** / **1.18** | 0 of 12 | 0 of 60 |
| TorrServer | no | **0.34** / **0.39** | **0.50** / **0.85** | **1.41** / **2.03** | **1.98** / **3.43** | **2.27** / 3.80 | **3.00** / **4.50** | 0 of 12 | 0 of 60 |
| TorrServer streaming | no | **0.33** / **0.35** | **0.47** / **0.77** | **1.51** / **2.10** | **1.93** / **3.37** | **2.24** / 3.79 | **2.93** / **4.53** | 0 of 12 | 0 of 60 |
| Stremio | no | **0.46** / **0.47** | **0.63** / **0.69** | **2.08** / **2.19** | **1.24** / **1.45** | **1.46** / **1.68** | **2.29** / **2.72** | 0 of 12 | 0 of 60 |
| Stremio ultra fast | no | **0.44** / **0.48** | **0.65** / **0.68** | **2.07** / **2.09** | **1.27** / **1.37** | **1.51** / **1.53** | **2.20** / **2.22** | 0 of 12 | 0 of 60 |
| stream-server | yes | 22.9 / failed | 22.9 / failed | 22.9 / failed | 50.9 / failed | 50.9 / failed | 53.9 / failed | 2 of 12 | 27 of 60 |
| rivulet-engine | yes | 9.41 / 13.7 | 9.41 / 13.7 | 9.42 / 13.7 | 13.8 / 17.8 | 13.8 / 17.8 | 14.1 / 21.2 | 0 of 12 | 0 of 60 |
| seedpipe | yes | 5.54 / 5.92 | 5.54 / 5.92 | 5.54 / 5.92 | 4.47 / 5.36 | 4.47 / 5.36 | 4.47 / 8.06 | 0 of 12 | 0 of 60 |
| webtorrent-cli | yes | 4.83 / 5.36 | 4.83 / 5.36 | 4.84 / 5.36 | 4.74 / 4.91 | 4.74 / 4.91 | 4.79 / 8.32 | 0 of 12 | 0 of 60 |
| peerflix | yes | 4.30 / 4.38 | 4.30 / 4.38 | 4.30 / 4.38 | 4.15 / 4.22 | 4.15 / 4.22 | 4.18 / 7.71 | 0 of 12 | 0 of 60 |
| rqbit | yes | 34.9 / 44.4 | 34.9 / 44.4 | 34.9 / 44.4 | 46.9 / failed | 46.9 / failed | 48.8 / failed | 0 of 12 | 16 of 60 |
| confluence | yes | 4.07 / 4.15 | 4.07 / 4.15 | 4.07 / 4.15 | 3.94 / 4.03 | 3.94 / 4.03 | 3.96 / 7.93 | 0 of 12 | 0 of 60 |
| distribyted | yes | 4.25 / 4.35 | 4.25 / 4.35 | 4.25 / 4.36 | 4.20 / 4.39 | 4.20 / 4.39 | 4.22 / 8.38 | 0 of 12 | 0 of 60 |
| BitPlay | yes | 4.11 / 4.16 | 4.11 / 4.16 | 4.11 / 4.16 | 3.92 / 4.00 | 3.93 / 4.00 | 3.95 / 7.84 | 0 of 12 | 0 of 60 |
| Torrest | yes | 15.5 / 15.5 | 15.6 / 15.6 | 15.7 / 15.8 | 7.51 / 9.01 | 7.56 / 9.05 | 7.78 / 10.3 | 0 of 12 | 0 of 60 |
| Elementum | yes | 16.2 / 17.2 | 16.2 / 17.2 | 16.2 / 17.2 | 11.2 / 13.3 | 11.2 / 13.3 | 11.2 / 14.4 | 0 of 12 | 0 of 60 |
| Tribler | yes | 49.6 / 59.1 | 49.6 / 59.1 | 49.6 / 59.1 | 25.0 / 28.0 | 25.0 / 28.0 | 25.0 / 28.0 | 1 of 12 | 5 of 60 |

### Two more settings, on machines of their own

TorrServer has a third preset for this, "performance", with 100 connections. The Stremio app has a profile "fast" between its default and "ultra fast": 200 connections, a higher limit of speed, and no longer patience with a slow peer. We had left both out. So they were measured on the same day, in turns with spectre-lt and with the defaults of the two on 34 other machines. They are compared only with the spectre-lt of those machines and are not part of the 1,008.

Real peers: the Ubuntu 26.04 desktop image, 256 KiB pieces, a line of 40 Mbit/s, 20 viewings with each:

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 0.59 / 1.09 | 0.83 / 1.24 | 1.61 / 2.38 | 0.38 / 0.59 | 0.63 / 0.81 | 1.31 / 1.51 | 0 of 20 | 0 of 100 |
| spectre-lt unverified | no | 0.60 / **0.84** | 0.84 / **1.10** | 1.74 / **1.86** | **0.30** / **0.44** | **0.62** / 0.82 | **1.28** / 1.58 | 0 of 20 | 0 of 100 |
| TorrServer | no | 0.91 / 2.56 | 1.65 / 4.38 | 3.16 / 6.31 | 0.40 / 0.64 | 0.91 / 1.45 | 1.79 / 2.27 | 0 of 20 | 0 of 100 |
| TorrServer performance | no | 1.06 / 2.60 | 1.62 / 3.07 | 2.56 / 4.33 | 0.41 / 0.95 | 0.88 / 1.61 | 1.85 / 2.53 | 0 of 20 | 1 of 100 |
| Stremio | yes | 5.91 / failed | 6.15 / failed | 7.67 / failed | 0.85 / failed | 1.38 / failed | 2.60 / failed | 3 of 20 | 15 of 100 |
| Stremio fast | yes | 5.98 / 8.11 | 7.36 / 10.3 | 10.1 / 12.1 | 1.63 / 2.49 | 2.22 / 3.41 | 4.47 / 5.73 | 1 of 20 | 5 of 100 |

Simulated home line, peers that come and go, 256 KiB pieces, 12 viewings with each:

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 0.26 / 0.27 | 0.52 / 0.59 | 1.12 / 1.25 | 0.34 / 0.49 | 0.52 / 0.63 | 1.21 / 1.31 | 0 of 12 | 0 of 60 |
| spectre-lt unverified | no | **0.23** / **0.24** | 0.54 / **0.57** | 1.13 / 1.25 | **0.23** / **0.31** | **0.47** / **0.53** | **1.16** / **1.24** | 0 of 12 | 0 of 60 |
| TorrServer | no | 0.33 / 0.43 | 0.70 / 0.80 | 1.36 / 1.60 | 0.45 / 0.61 | 0.84 / 1.12 | 1.68 / 2.13 | 0 of 12 | 0 of 60 |
| TorrServer performance | no | 0.37 / 0.44 | 0.72 / 0.95 | 1.26 / 1.52 | 0.47 / 0.61 | 0.84 / 1.07 | 1.64 / 2.04 | 0 of 12 | 0 of 60 |
| Stremio | yes | 0.52 / 0.55 | 1.20 / 1.27 | 1.79 / 1.89 | 1.55 / 2.01 | 2.15 / 2.58 | 2.95 / 3.47 | 0 of 12 | 0 of 60 |
| Stremio fast | yes | 0.51 / 0.55 | 1.19 / 1.24 | 1.81 / 1.87 | 1.41 / 2.07 | 2.02 / 2.40 | 3.01 / 3.52 | 0 of 12 | 0 of 60 |

Simulated home line, fourteen seeds, 1 MiB pieces, 12 viewings with each:

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 0.37 / 0.42 | 0.37 / 0.42 | 1.03 / 1.06 | 0.58 / 0.73 | 0.71 / 0.81 | 1.39 / 1.52 | 0 of 12 | 0 of 60 |
| spectre-lt unverified | no | **0.21** / **0.22** | 0.40 / 0.47 | 1.06 / 1.09 | **0.25** / **0.30** | **0.47** / **0.53** | **1.16** / **1.21** | 0 of 12 | 0 of 60 |
| TorrServer | no | **0.33** / **0.36** | 0.62 / 0.83 | 1.60 / 1.94 | **0.55** / **0.71** | 0.88 / 1.21 | 1.69 / 2.15 | 0 of 12 | 0 of 60 |
| TorrServer performance | no | **0.23** / **0.34** | 0.54 / 0.81 | 1.58 / 1.93 | **0.57** / **0.71** | 0.87 / 1.42 | 1.63 / 1.98 | 0 of 12 | 0 of 60 |
| Stremio | no | 0.43 / 0.46 | 0.71 / 0.74 | 2.21 / 2.23 | 1.32 / 1.74 | 1.56 / 2.15 | 2.32 / 2.69 | 0 of 12 | 0 of 60 |
| Stremio fast | no | 0.43 / 0.50 | 0.71 / 0.72 | 2.21 / 2.23 | 1.27 / 1.39 | 1.50 / 1.62 | 2.19 / 2.23 | 0 of 12 | 0 of 60 |

Simulated home line, fourteen seeds, 4 MiB pieces, 12 viewings with each:

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 1.02 / 1.03 | 1.02 / 1.03 | 1.02 / 1.03 | 1.02 / 1.17 | 1.09 / 1.83 | 1.93 / 2.13 | 0 of 12 | 0 of 60 |
| spectre-lt unverified | no | **0.20** / **0.21** | **0.40** / **0.48** | 1.06 / 1.09 | **0.24** / **0.29** | **0.46** / **0.50** | **1.14** / **1.21** | 0 of 12 | 0 of 60 |
| TorrServer | no | **0.27** / **0.37** | **0.46** / **0.64** | 1.37 / 2.12 | **0.92** / 1.17 | 1.27 / **1.74** | 2.03 / 2.54 | 0 of 12 | 0 of 60 |
| TorrServer performance | no | **0.32** / **0.39** | **0.57** / **0.85** | 1.50 / 1.77 | **0.89** / 1.20 | 1.22 / **1.50** | 2.04 / 2.67 | 0 of 12 | 0 of 60 |
| Stremio | no | **0.42** / **0.49** | **0.66** / **0.69** | 2.13 / 2.18 | 1.28 / 1.47 | 1.43 / 1.85 | 2.30 / 2.71 | 0 of 12 | 0 of 60 |
| Stremio fast | no | **0.41** / **0.43** | **0.68** / **0.77** | 2.13 / 2.37 | 1.15 / 1.37 | 1.50 / **1.53** | 2.19 / 2.22 | 0 of 12 | 0 of 60 |

Simulated home line, fourteen seeds, 16 MiB pieces, 12 viewings with each:

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 3.68 / 3.77 | 3.68 / 3.77 | 3.69 / 3.77 | 3.59 / 3.62 | 3.59 / 3.62 | 3.59 / 7.13 | 0 of 12 | 0 of 60 |
| spectre-lt unverified | no | **0.20** / **0.20** | **0.40** / **0.46** | **1.06** / **1.10** | **0.24** / **0.29** | **0.46** / **0.50** | **1.12** / **1.18** | 0 of 12 | 0 of 60 |
| TorrServer | no | **0.27** / **0.34** | **0.55** / **0.81** | **1.44** / **1.97** | **1.93** / **3.44** | **2.42** / 3.71 | **3.31** / **4.79** | 0 of 12 | 0 of 60 |
| TorrServer performance | no | **0.19** / **0.37** | **0.48** / **0.84** | **1.40** / **1.77** | **1.89** / **3.37** | **2.21** / 3.68 | **3.12** / **4.72** | 0 of 12 | 0 of 60 |
| Stremio | no | **0.46** / **0.49** | **0.64** / **0.68** | **2.08** / **2.10** | **1.18** / **1.47** | **1.42** / **1.61** | **2.32** / **2.71** | 0 of 12 | 0 of 60 |
| Stremio fast | no | **0.45** / **0.50** | **0.65** / **0.73** | **2.08** / **2.12** | **1.26** / **1.37** | **1.51** / **1.53** | **2.19** / **2.21** | 0 of 12 | 0 of 60 |

### webtor, on machines of its own

In the large series webtor did not start, because our script still asked for the image of its last release. So it was measured again a little later on the same day, in turns with spectre-lt on 22 other machines. It is compared only with the spectre-lt of those machines, and that spectre-lt counts nowhere else.

Real peers: the Ubuntu 26.04 desktop image, 256 KiB pieces, a line of 40 Mbit/s, 20 viewings with each:

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 0.76 / 1.14 | 0.91 / 1.33 | 1.72 / 2.20 | 0.41 / 0.70 | 0.61 / 0.85 | 1.31 / 1.54 | 1 of 20 | 5 of 100 |
| spectre-lt unverified | no | 0.79 / 1.16 | 0.92 / **1.17** | **1.70** / **2.00** | **0.27** / **0.48** | **0.56** / **0.78** | **1.27** / **1.41** | 0 of 20 | 0 of 100 |
| webtor | yes | 6.03 / failed | 7.15 / failed | 8.17 / failed | 1.13 / failed | 2.13 / failed | 3.91 / failed | 3 of 20 | 15 of 100 |

Simulated home line, peers that come and go, 256 KiB pieces, 12 viewings with each:

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 0.26 / 0.30 | 0.54 / 0.58 | 1.13 / 1.27 | 0.34 / 0.53 | 0.54 / 0.61 | 1.21 / 1.27 | 0 of 12 | 0 of 60 |
| spectre-lt unverified | no | **0.23** / **0.24** | **0.53** / **0.57** | **1.12** / **1.23** | **0.25** / **0.31** | **0.48** / **0.54** | **1.17** / **1.22** | 0 of 12 | 0 of 60 |
| webtor | yes | 0.39 / 0.46 | 1.06 / 1.26 | 4.37 / 4.86 | 1.01 / 1.67 | 4.10 / 5.67 | 5.70 / 7.39 | 0 of 12 | 0 of 60 |

Simulated home line, fourteen seeds, 1 MiB pieces, 12 viewings with each:

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 0.37 / 0.47 | 0.38 / 0.47 | 1.05 / 1.13 | 0.56 / 0.70 | 0.69 / 0.80 | 1.40 / 1.52 | 0 of 12 | 0 of 60 |
| spectre-lt unverified | no | **0.20** / **0.21** | 0.39 / **0.46** | **1.04** / **1.09** | **0.25** / **0.31** | **0.48** / **0.53** | **1.16** / **1.21** | 0 of 12 | 0 of 60 |
| webtor | yes | 0.57 / 0.63 | 0.57 / 0.63 | 1.64 / 1.80 | 1.10 / 2.31 | 1.79 / 2.40 | 3.49 / 4.79 | 0 of 12 | 0 of 60 |

Simulated home line, fourteen seeds, 4 MiB pieces, 12 viewings with each:

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 1.02 / 1.04 | 1.02 / 1.04 | 1.02 / 1.04 | 1.02 / 1.19 | 1.02 / 1.83 | 1.92 / 2.14 | 0 of 12 | 0 of 60 |
| spectre-lt unverified | no | **0.20** / **0.21** | **0.39** / **0.48** | 1.06 / 1.10 | **0.25** / **0.30** | **0.46** / **0.52** | **1.15** / **1.22** | 0 of 12 | 0 of 60 |
| webtor | yes | 1.31 / 1.58 | 1.31 / 1.58 | 1.31 / 1.58 | 2.85 / 4.68 | 3.36 / 5.10 | 4.50 / 7.22 | 0 of 12 | 0 of 60 |

Simulated home line, fourteen seeds, 16 MiB pieces, 12 viewings with each:

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 3.68 / 3.72 | 3.68 / 3.72 | 3.68 / 3.73 | 3.59 / 3.64 | 3.59 / 3.64 | 3.60 / 7.11 | 0 of 12 | 0 of 60 |
| spectre-lt unverified | no | **0.19** / **0.21** | **0.40** / **0.46** | **1.06** / **1.07** | **0.23** / **0.28** | **0.44** / **0.49** | **1.13** / **1.20** | 0 of 12 | 0 of 60 |
| webtor | yes | 5.44 / 6.85 | 5.44 / 6.86 | 5.45 / 6.86 | 8.01 / 12.1 | 8.01 / 12.1 | 8.24 / 15.1 | 0 of 12 | 0 of 60 |

### With a second between hanging up and jumping

For distribyted, which often gives nothing when the next request comes at once. The second is not counted. It makes the jump easier for every program, so spectre-lt gets it here too.

Real peers: the Ubuntu 26.04 desktop image, 256 KiB pieces, a line of 40 Mbit/s, 16 viewings with each:

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 0.84 / 1.55 | 0.96 / 1.65 | 1.76 / 2.66 | 0.28 / 0.53 | 0.58 / 0.70 | 1.25 / 1.45 | 0 of 16 | 0 of 80 |
| spectre-lt unverified | no | 0.85 / **1.48** | **0.90** / 1.77 | **1.75** / 2.84 | **0.12** / **0.28** | **0.53** / **0.66** | **1.15** / **1.27** | 0 of 16 | 0 of 80 |
| distribyted | yes | 5.34 / 6.84 | 6.50 / 7.79 | 8.03 / 10.2 | 0.42 / 0.81 | 1.57 / 2.22 | 2.83 / 4.04 | 0 of 16 | 0 of 80 |

Simulated home line, peers that come and go, 256 KiB pieces, 12 viewings with each:

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 0.25 / 0.29 | 0.51 / 0.58 | 1.14 / 1.27 | 0.27 / 0.47 | 0.47 / 0.56 | 1.14 / 1.20 | 0 of 12 | 0 of 60 |
| spectre-lt unverified | no | **0.23** / **0.24** | **0.49** / **0.56** | **1.10** / **1.15** | **0.15** / **0.27** | **0.42** / **0.48** | **1.10** / **1.16** | 0 of 12 | 0 of 60 |
| distribyted | yes | 0.50 / 0.57 | 1.04 / 1.13 | 2.34 / 2.41 | **0.21** / **0.41** | 0.84 / 1.00 | 2.05 / 2.41 | 0 of 12 | 0 of 60 |

Simulated home line, fourteen seeds, 1 MiB pieces, 12 viewings with each:

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 0.37 / 0.44 | 0.37 / 0.44 | 1.05 / 1.10 | 0.51 / 0.75 | 0.65 / 0.78 | 1.39 / 1.48 | 0 of 12 | 0 of 60 |
| spectre-lt unverified | no | **0.20** / **0.21** | 0.37 / **0.43** | 1.05 / 1.10 | **0.18** / **0.21** | **0.44** / **0.49** | **1.13** / **1.18** | 0 of 12 | 0 of 60 |
| distribyted | yes | 0.51 / 0.52 | 0.51 / 0.52 | 1.60 / 1.67 | **0.33** / **0.68** | 0.68 / **0.70** | 1.76 / 1.86 | 0 of 12 | 0 of 60 |

### Wrong bytes

In the series above none in any of the 8,862 reads that brought data, 1,056 of them unverified ones of spectre-lt, 336 with real peers. In the series of the two more settings one of 2,424 was wrong, an unverified read of TorrServer with real peers.

Reading before the check can bring them all the same. In the series with 0.5.0 it was 1 of 192 unverified reads with real peers. To find the cause we repeated this viewing 1,384 times on twelve machines and noted the sender of every block. 31 of 8,304 unverified reads were wrong, with the native scheduler and without it. Each wrong block was a whole one of 16 KiB, all zeros, and its piece failed its hash right afterwards. On each machine one single peer had sent all of them. A small client without libtorrent and without our code then asked that peer again: it sent zeros for all 95 wrong blocks and for 93 others of the same pieces, while other peers sent the right data for them. So that peer offers data which its file does not hold.

Verified reads, the default of spectre-lt, never hand over such a block. In unverified reads a block of zeros now waits for its hash, or for a second peer that sends the same. A block that its peer has broken off in the middle waits too, [see below](#broken-blocks). A peer that sends other wrong data can still reach an unverified reader. The other programs with "no" under "checks first" take the same risk.

## Ahead, level or behind

One comparison is one scene, start or jump, one of the three amounts, median or slowest tenth. "Level" means that the difference is within the noise (95 % of 20,000 random draws of whole viewings) or smaller than 0.03 s. The viewings of one machine are alike, so the table at the end of this section also gives the count when machines are drawn first and then rounds on them.

| Program | checks before it hands over | against spectre-lt (default): ahead, level, behind | against spectre-lt --unverified: ahead, level, behind |
| --- | --- | ---: | ---: |
| TorrServer | no | 32, 8, 20 | 56, 4, 0 |
| TorrServer streaming | no | 29, 14, 17 | 56, 4, 0 |
| TorrServer performance | no | 35, 6, 19 | 58, 2, 0 |
| Stremio | up to 512 KiB | 43, 1, 16 | 60, 0, 0 |
| Stremio fast | up to 512 KiB | 42, 1, 17 | 60, 0, 0 |
| Stremio ultra fast | up to 512 KiB | 43, 0, 17 | 60, 0, 0 |
| stream-server | yes | 60, 0, 0 | 60, 0, 0 |
| rivulet-engine | yes | 60, 0, 0 | 60, 0, 0 |
| seedpipe | yes | 56, 4, 0 | 58, 2, 0 |
| webtorrent-cli | yes | 60, 0, 0 | 60, 0, 0 |
| peerflix | yes | 60, 0, 0 | 60, 0, 0 |
| rqbit | yes | 56, 4, 0 | 58, 2, 0 |
| confluence | yes | 55, 5, 0 | 59, 1, 0 |
| distribyted | yes | 60, 0, 0 | 60, 0, 0 |
| BitPlay | yes | 57, 3, 0 | 60, 0, 0 |
| Torrest | yes | 60, 0, 0 | 60, 0, 0 |
| Elementum | yes | 60, 0, 0 | 60, 0, 0 |
| Tribler | yes | 48, 0, 0 | 48, 0, 0 |
| webtor | yes | 54, 6, 0 | 60, 0, 0 |
| distribyted, 1 s pause | yes | 30, 1, 5 | 36, 0, 0 |

### Where spectre-lt is behind: 111

**spectre-lt against TorrServer** (20)

- home line, 1 MiB pieces, start, first 64 KiB, median: 0.37 against 0.25 s
- home line, 1 MiB pieces, jump, first 64 KiB, median: 0.58 against 0.53 s
- home line, 1 MiB pieces, jump, first 64 KiB, slowest tenth: 0.74 against 0.66 s
- home line, 4 MiB pieces, start, first 64 KiB, median: 1.02 against 0.32 s
- home line, 4 MiB pieces, start, first 64 KiB, slowest tenth: 1.06 against 0.39 s
- home line, 4 MiB pieces, start, first 1 MiB, median: 1.02 against 0.56 s
- home line, 4 MiB pieces, start, first 1 MiB, slowest tenth: 1.06 against 0.69 s
- home line, 4 MiB pieces, jump, first 64 KiB, median: 1.05 against 0.89 s
- home line, 4 MiB pieces, jump, first 1 MiB, slowest tenth: 1.83 against 1.58 s
- home line, 16 MiB pieces, start, first 64 KiB, median: 3.68 against 0.34 s
- home line, 16 MiB pieces, start, first 64 KiB, slowest tenth: 3.71 against 0.39 s
- home line, 16 MiB pieces, start, first 1 MiB, median: 3.68 against 0.50 s
- home line, 16 MiB pieces, start, first 1 MiB, slowest tenth: 3.71 against 0.85 s
- home line, 16 MiB pieces, start, first 4 MiB, median: 3.69 against 1.41 s
- home line, 16 MiB pieces, start, first 4 MiB, slowest tenth: 3.71 against 2.03 s
- home line, 16 MiB pieces, jump, first 64 KiB, median: 3.59 against 1.98 s
- home line, 16 MiB pieces, jump, first 64 KiB, slowest tenth: 3.62 against 3.43 s
- home line, 16 MiB pieces, jump, first 1 MiB, median: 3.59 against 2.27 s
- home line, 16 MiB pieces, jump, first 4 MiB, median: 3.60 against 3.00 s
- home line, 16 MiB pieces, jump, first 4 MiB, slowest tenth: 7.13 against 4.50 s

**spectre-lt against TorrServer streaming** (17)

- home line, 1 MiB pieces, start, first 64 KiB, median: 0.37 against 0.32 s
- home line, 4 MiB pieces, start, first 64 KiB, median: 1.02 against 0.32 s
- home line, 4 MiB pieces, start, first 64 KiB, slowest tenth: 1.06 against 0.36 s
- home line, 4 MiB pieces, start, first 1 MiB, median: 1.02 against 0.50 s
- home line, 4 MiB pieces, start, first 1 MiB, slowest tenth: 1.06 against 0.61 s
- home line, 4 MiB pieces, jump, first 64 KiB, median: 1.05 against 0.83 s
- home line, 16 MiB pieces, start, first 64 KiB, median: 3.68 against 0.33 s
- home line, 16 MiB pieces, start, first 64 KiB, slowest tenth: 3.71 against 0.35 s
- home line, 16 MiB pieces, start, first 1 MiB, median: 3.68 against 0.47 s
- home line, 16 MiB pieces, start, first 1 MiB, slowest tenth: 3.71 against 0.77 s
- home line, 16 MiB pieces, start, first 4 MiB, median: 3.69 against 1.51 s
- home line, 16 MiB pieces, start, first 4 MiB, slowest tenth: 3.71 against 2.10 s
- home line, 16 MiB pieces, jump, first 64 KiB, median: 3.59 against 1.93 s
- home line, 16 MiB pieces, jump, first 64 KiB, slowest tenth: 3.62 against 3.37 s
- home line, 16 MiB pieces, jump, first 1 MiB, median: 3.59 against 2.24 s
- home line, 16 MiB pieces, jump, first 4 MiB, median: 3.60 against 2.93 s
- home line, 16 MiB pieces, jump, first 4 MiB, slowest tenth: 7.13 against 4.53 s

**spectre-lt against TorrServer performance** (19)

- home line, 1 MiB pieces, start, first 64 KiB, median: 0.37 against 0.23 s
- home line, 1 MiB pieces, start, first 64 KiB, slowest tenth: 0.42 against 0.34 s
- home line, 4 MiB pieces, start, first 64 KiB, median: 1.02 against 0.32 s
- home line, 4 MiB pieces, start, first 64 KiB, slowest tenth: 1.03 against 0.39 s
- home line, 4 MiB pieces, start, first 1 MiB, median: 1.02 against 0.57 s
- home line, 4 MiB pieces, start, first 1 MiB, slowest tenth: 1.03 against 0.85 s
- home line, 4 MiB pieces, jump, first 64 KiB, median: 1.02 against 0.89 s
- home line, 4 MiB pieces, jump, first 1 MiB, slowest tenth: 1.83 against 1.50 s
- home line, 16 MiB pieces, start, first 64 KiB, median: 3.68 against 0.19 s
- home line, 16 MiB pieces, start, first 64 KiB, slowest tenth: 3.77 against 0.37 s
- home line, 16 MiB pieces, start, first 1 MiB, median: 3.68 against 0.48 s
- home line, 16 MiB pieces, start, first 1 MiB, slowest tenth: 3.77 against 0.84 s
- home line, 16 MiB pieces, start, first 4 MiB, median: 3.69 against 1.40 s
- home line, 16 MiB pieces, start, first 4 MiB, slowest tenth: 3.77 against 1.77 s
- home line, 16 MiB pieces, jump, first 64 KiB, median: 3.59 against 1.89 s
- home line, 16 MiB pieces, jump, first 64 KiB, slowest tenth: 3.62 against 3.37 s
- home line, 16 MiB pieces, jump, first 1 MiB, median: 3.59 against 2.21 s
- home line, 16 MiB pieces, jump, first 4 MiB, median: 3.59 against 3.12 s
- home line, 16 MiB pieces, jump, first 4 MiB, slowest tenth: 7.13 against 4.72 s

**spectre-lt against Stremio** (16)

- home line, 4 MiB pieces, start, first 64 KiB, median: 1.02 against 0.41 s
- home line, 4 MiB pieces, start, first 64 KiB, slowest tenth: 1.06 against 0.42 s
- home line, 4 MiB pieces, start, first 1 MiB, median: 1.02 against 0.63 s
- home line, 4 MiB pieces, start, first 1 MiB, slowest tenth: 1.06 against 0.68 s
- home line, 16 MiB pieces, start, first 64 KiB, median: 3.68 against 0.46 s
- home line, 16 MiB pieces, start, first 64 KiB, slowest tenth: 3.71 against 0.47 s
- home line, 16 MiB pieces, start, first 1 MiB, median: 3.68 against 0.63 s
- home line, 16 MiB pieces, start, first 1 MiB, slowest tenth: 3.71 against 0.69 s
- home line, 16 MiB pieces, start, first 4 MiB, median: 3.69 against 2.08 s
- home line, 16 MiB pieces, start, first 4 MiB, slowest tenth: 3.71 against 2.19 s
- home line, 16 MiB pieces, jump, first 64 KiB, median: 3.59 against 1.24 s
- home line, 16 MiB pieces, jump, first 64 KiB, slowest tenth: 3.62 against 1.45 s
- home line, 16 MiB pieces, jump, first 1 MiB, median: 3.59 against 1.46 s
- home line, 16 MiB pieces, jump, first 1 MiB, slowest tenth: 3.62 against 1.68 s
- home line, 16 MiB pieces, jump, first 4 MiB, median: 3.60 against 2.29 s
- home line, 16 MiB pieces, jump, first 4 MiB, slowest tenth: 7.13 against 2.72 s

**spectre-lt against Stremio fast** (17)

- home line, 4 MiB pieces, start, first 64 KiB, median: 1.02 against 0.41 s
- home line, 4 MiB pieces, start, first 64 KiB, slowest tenth: 1.03 against 0.43 s
- home line, 4 MiB pieces, start, first 1 MiB, median: 1.02 against 0.68 s
- home line, 4 MiB pieces, start, first 1 MiB, slowest tenth: 1.03 against 0.77 s
- home line, 4 MiB pieces, jump, first 1 MiB, slowest tenth: 1.83 against 1.53 s
- home line, 16 MiB pieces, start, first 64 KiB, median: 3.68 against 0.45 s
- home line, 16 MiB pieces, start, first 64 KiB, slowest tenth: 3.77 against 0.50 s
- home line, 16 MiB pieces, start, first 1 MiB, median: 3.68 against 0.65 s
- home line, 16 MiB pieces, start, first 1 MiB, slowest tenth: 3.77 against 0.73 s
- home line, 16 MiB pieces, start, first 4 MiB, median: 3.69 against 2.08 s
- home line, 16 MiB pieces, start, first 4 MiB, slowest tenth: 3.77 against 2.12 s
- home line, 16 MiB pieces, jump, first 64 KiB, median: 3.59 against 1.26 s
- home line, 16 MiB pieces, jump, first 64 KiB, slowest tenth: 3.62 against 1.37 s
- home line, 16 MiB pieces, jump, first 1 MiB, median: 3.59 against 1.51 s
- home line, 16 MiB pieces, jump, first 1 MiB, slowest tenth: 3.62 against 1.53 s
- home line, 16 MiB pieces, jump, first 4 MiB, median: 3.59 against 2.19 s
- home line, 16 MiB pieces, jump, first 4 MiB, slowest tenth: 7.13 against 2.21 s

**spectre-lt against Stremio ultra fast** (17)

- home line, 4 MiB pieces, start, first 64 KiB, median: 1.02 against 0.40 s
- home line, 4 MiB pieces, start, first 64 KiB, slowest tenth: 1.06 against 0.43 s
- home line, 4 MiB pieces, start, first 1 MiB, median: 1.02 against 0.66 s
- home line, 4 MiB pieces, start, first 1 MiB, slowest tenth: 1.06 against 0.70 s
- home line, 4 MiB pieces, jump, first 1 MiB, slowest tenth: 1.83 against 1.56 s
- home line, 16 MiB pieces, start, first 64 KiB, median: 3.68 against 0.44 s
- home line, 16 MiB pieces, start, first 64 KiB, slowest tenth: 3.71 against 0.48 s
- home line, 16 MiB pieces, start, first 1 MiB, median: 3.68 against 0.65 s
- home line, 16 MiB pieces, start, first 1 MiB, slowest tenth: 3.71 against 0.68 s
- home line, 16 MiB pieces, start, first 4 MiB, median: 3.69 against 2.07 s
- home line, 16 MiB pieces, start, first 4 MiB, slowest tenth: 3.71 against 2.09 s
- home line, 16 MiB pieces, jump, first 64 KiB, median: 3.59 against 1.27 s
- home line, 16 MiB pieces, jump, first 64 KiB, slowest tenth: 3.62 against 1.37 s
- home line, 16 MiB pieces, jump, first 1 MiB, median: 3.59 against 1.51 s
- home line, 16 MiB pieces, jump, first 1 MiB, slowest tenth: 3.62 against 1.53 s
- home line, 16 MiB pieces, jump, first 4 MiB, median: 3.60 against 2.20 s
- home line, 16 MiB pieces, jump, first 4 MiB, slowest tenth: 7.13 against 2.22 s

**spectre-lt against distribyted, 1 s pause** (5)

- peers that come and go, jump, first 64 KiB, median: 0.27 against 0.21 s
- peers that come and go, jump, first 64 KiB, slowest tenth: 0.47 against 0.41 s
- home line, 1 MiB pieces, jump, first 64 KiB, median: 0.51 against 0.33 s
- home line, 1 MiB pieces, jump, first 64 KiB, slowest tenth: 0.75 against 0.68 s
- home line, 1 MiB pieces, jump, first 1 MiB, slowest tenth: 0.78 against 0.70 s

<details><summary>Where spectre-lt is level: 68</summary>

**spectre-lt against TorrServer** (8)

- real peers, start, first 64 KiB, median: 1.01 against 1.13 s
- real peers, jump, first 64 KiB, median: 0.42 against 0.38 s
- real peers, jump, first 64 KiB, slowest tenth: 0.63 against 0.67 s
- peers that come and go, start, first 64 KiB, median: 0.26 against 0.27 s
- peers that come and go, start, first 4 MiB, median: 1.19 against 1.31 s
- home line, 1 MiB pieces, start, first 64 KiB, slowest tenth: 0.42 against 0.35 s
- home line, 4 MiB pieces, jump, first 64 KiB, slowest tenth: 1.18 against 1.21 s
- home line, 4 MiB pieces, jump, first 4 MiB, median: 1.94 against 1.98 s

**spectre-lt against TorrServer streaming** (14)

- real peers, start, first 64 KiB, median: 1.01 against 1.50 s
- real peers, start, first 1 MiB, median: 1.05 against 1.51 s
- real peers, start, first 4 MiB, median: 1.95 against 2.58 s
- real peers, jump, first 64 KiB, median: 0.42 against 0.42 s
- real peers, jump, first 64 KiB, slowest tenth: 0.63 against 0.85 s
- peers that come and go, start, first 64 KiB, median: 0.26 against 0.23 s
- peers that come and go, start, first 64 KiB, slowest tenth: 0.29 against 0.40 s
- peers that come and go, start, first 1 MiB, median: 0.54 against 0.60 s
- home line, 1 MiB pieces, start, first 64 KiB, slowest tenth: 0.42 against 0.37 s
- home line, 1 MiB pieces, jump, first 64 KiB, median: 0.58 against 0.56 s
- home line, 1 MiB pieces, jump, first 64 KiB, slowest tenth: 0.74 against 0.74 s
- home line, 4 MiB pieces, jump, first 64 KiB, slowest tenth: 1.18 against 1.19 s
- home line, 4 MiB pieces, jump, first 1 MiB, slowest tenth: 1.83 against 1.60 s
- home line, 4 MiB pieces, jump, first 4 MiB, median: 1.94 against 2.02 s

**spectre-lt against TorrServer performance** (6)

- real peers, jump, first 64 KiB, median: 0.38 against 0.41 s
- peers that come and go, start, first 64 KiB, median: 0.26 against 0.37 s
- home line, 1 MiB pieces, jump, first 64 KiB, median: 0.58 against 0.57 s
- home line, 1 MiB pieces, jump, first 64 KiB, slowest tenth: 0.73 against 0.71 s
- home line, 4 MiB pieces, jump, first 64 KiB, slowest tenth: 1.17 against 1.20 s
- home line, 4 MiB pieces, jump, first 4 MiB, median: 1.93 against 2.04 s

**spectre-lt against Stremio** (1)

- home line, 4 MiB pieces, jump, first 1 MiB, slowest tenth: 1.83 against 1.63 s

**spectre-lt against Stremio fast** (1)

- home line, 4 MiB pieces, jump, first 4 MiB, slowest tenth: 2.13 against 2.22 s

**spectre-lt against seedpipe** (4)

- real peers, start, first 64 KiB, median: 1.01 against 0.87 s
- real peers, start, first 64 KiB, slowest tenth: 1.61 against 1.87 s
- real peers, start, first 4 MiB, median: 1.95 against 2.31 s
- real peers, start, first 4 MiB, slowest tenth: 2.70 against 4.01 s

**spectre-lt against rqbit** (4)

- real peers, start, first 64 KiB, median: 1.01 against 0.98 s
- real peers, start, first 1 MiB, median: 1.05 against 1.77 s
- peers that come and go, start, first 64 KiB, median: 0.26 against 0.26 s
- peers that come and go, start, first 64 KiB, slowest tenth: 0.29 against 0.33 s

**spectre-lt against confluence** (5)

- real peers, jump, first 64 KiB, median: 0.42 against 0.50 s
- peers that come and go, jump, first 64 KiB, median: 0.32 against 0.35 s
- peers that come and go, jump, first 64 KiB, slowest tenth: 0.51 against 0.60 s
- home line, 1 MiB pieces, jump, first 64 KiB, median: 0.58 against 0.60 s
- home line, 4 MiB pieces, jump, first 64 KiB, slowest tenth: 1.18 against 1.21 s

**spectre-lt against BitPlay** (3)

- peers that come and go, jump, first 64 KiB, median: 0.32 against 0.31 s
- peers that come and go, jump, first 64 KiB, slowest tenth: 0.51 against 0.55 s
- home line, 1 MiB pieces, jump, first 64 KiB, median: 0.58 against 0.58 s

**spectre-lt against webtor** (6)

- real peers, start, first 64 KiB, slowest tenth: 1.14 against 60.00 s
- real peers, start, first 1 MiB, slowest tenth: 1.33 against 60.00 s
- real peers, start, first 4 MiB, slowest tenth: 2.20 against 60.00 s
- real peers, jump, first 64 KiB, slowest tenth: 0.70 against 60.00 s
- real peers, jump, first 1 MiB, slowest tenth: 0.85 against 60.00 s
- real peers, jump, first 4 MiB, slowest tenth: 1.54 against 60.00 s

**spectre-lt against distribyted, 1 s pause** (1)

- home line, 1 MiB pieces, jump, first 1 MiB, median: 0.65 against 0.68 s

**spectre-lt unverified against TorrServer** (4)

- real peers, start, first 64 KiB, median: 0.67 against 1.13 s
- home line, 1 MiB pieces, start, first 64 KiB, median: 0.20 against 0.25 s
- home line, 1 MiB pieces, start, first 1 MiB, slowest tenth: 0.48 against 0.65 s
- home line, 16 MiB pieces, start, first 64 KiB, median: 0.20 against 0.34 s

**spectre-lt unverified against TorrServer streaming** (4)

- peers that come and go, start, first 64 KiB, median: 0.23 against 0.23 s
- peers that come and go, start, first 64 KiB, slowest tenth: 0.24 against 0.40 s
- peers that come and go, start, first 1 MiB, median: 0.54 against 0.60 s
- home line, 1 MiB pieces, start, first 64 KiB, median: 0.20 against 0.32 s

**spectre-lt unverified against TorrServer performance** (2)

- home line, 1 MiB pieces, start, first 64 KiB, median: 0.21 against 0.23 s
- home line, 16 MiB pieces, start, first 64 KiB, median: 0.20 against 0.19 s

**spectre-lt unverified against seedpipe** (2)

- real peers, start, first 64 KiB, median: 0.67 against 0.87 s
- real peers, start, first 64 KiB, slowest tenth: 1.23 against 1.87 s

**spectre-lt unverified against rqbit** (2)

- real peers, start, first 64 KiB, median: 0.67 against 0.98 s
- peers that come and go, start, first 64 KiB, median: 0.23 against 0.26 s

**spectre-lt unverified against confluence** (1)

- home line, 1 MiB pieces, start, first 1 MiB, slowest tenth: 0.48 against 0.51 s

</details>

**All programs together**, without the series with a pause and the two more settings (ahead, level, behind):

| Against | Draws | spectre-lt (default) | spectre-lt --unverified |
| --- | --- | ---: | ---: |
| all | whole viewings, as above | 893, 45, 70 | 995, 13, 0 |
| all | machines first, then rounds on them | 892, 47, 69 | 989, 19, 0 |
| those that check first | whole viewings, as above | 794, 22, 0 | 811, 5, 0 |
| those that check first | machines first, then rounds on them | 794, 22, 0 | 810, 6, 0 |
| those that do not | whole viewings, as above | 99, 23, 70 | 184, 8, 0 |
| those that do not | machines first, then rounds on them | 98, 25, 69 | 179, 13, 0 |

## Failures

Reads that did not get their 4 MiB within 60 seconds. After a start without any data no jump was tried, and its five jumps count as failed in the tables.

- Stremio, real peers: 2 starts with no data at all
- rivulet-engine, real peers: 1 start with the first MiB but not all four
- webtorrent-cli, real peers: 1 start with no data at all
- peerflix, real peers: 1 start with no data at all
- rqbit, real peers: 28 jumps with no data at all, 36 jumps with 64 KiB but not the first MiB, 9 jumps with the first MiB but not all four, 5 starts with the first MiB but not all four, 2 starts with no data at all, 1 start with 64 KiB but not the first MiB
- confluence, real peers: 3 starts with no data at all
- distribyted, real peers: 46 jumps with no data at all, 1 start without the metadata
- BitPlay, real peers: 5 starts without the metadata
- Elementum, real peers: 1 jump with 64 KiB but not the first MiB
- TorrServer performance (beside the two more settings), real peers: 1 jump with wrong bytes
- Stremio (beside the two more settings), real peers: 3 starts with no data at all
- Stremio fast (beside the two more settings), real peers: 1 start with no data at all
- spectre-lt (beside webtor), real peers: 1 start with no data at all
- webtor, real peers: 3 starts with no data at all
- rqbit, peers that come and go: 1 jump with 64 KiB but not the first MiB, 3 jumps with the first MiB but not all four, 1 start with the first MiB but not all four
- distribyted, peers that come and go: 29 jumps with no data at all
- distribyted, home line, 1 MiB pieces: 17 jumps with no data at all
- stream-server, home line, 4 MiB pieces: 2 jumps with the first MiB but not all four, 14 jumps with no data at all
- rqbit, home line, 4 MiB pieces: 1 jump with no data at all
- distribyted, home line, 4 MiB pieces: 7 jumps with no data at all
- Tribler, home line, 4 MiB pieces: 3 jumps with no data at all
- stream-server, home line, 16 MiB pieces: 15 jumps with no data at all, 2 jumps with the first MiB but not all four, 2 starts with no data at all
- rqbit, home line, 16 MiB pieces: 14 jumps with no data at all, 2 jumps with the first MiB but not all four
- Tribler, home line, 16 MiB pieces: 1 start with no data at all

## The programs

| Program | Version | Released | Licence | Checks a piece before it hands it over | Note |
| --- | --- | --- | --- | --- | --- |
| spectre-lt | 0.5.2 | 2026-12-24 | MIT | yes | default settings |
| spectre-lt unverified | 0.5.2 | 2026-12-24 | MIT | no | `--unverified` |
| TorrServer | MatriX.152 | 2026-11-27 | GPL-3.0 | no |  |
| TorrServer streaming | MatriX.152 | 2026-11-27 | GPL-3.0 | no | the preset "streaming" of its makers |
| TorrServer performance | MatriX.152 | 2026-11-27 | GPL-3.0 | no | the preset "performance" of its makers |
| Stremio | server 4.24.0 | 2026-12-17 | closed | up to 512 KiB | the server of the desktop app and of the Docker image, with the Node.js of that image |
| Stremio fast | server 4.24.0 | 2026-12-17 | closed | up to 512 KiB | the profile "fast" from the settings of the app |
| Stremio ultra fast | server 4.24.0 | 2026-12-17 | closed | up to 512 KiB | the profile "ultra fast" from the settings of the app |
| stream-server | 0.1.8 | 2026-06-28 | MIT | yes | a free server for the Stremio apps |
| rivulet-engine | 0.37.0 | 2026-12-21 | MIT | yes | the server of a Kodi add-on |
| seedpipe | 1.5.1 | 2026-12-22 | Apache-2.0 | yes |  |
| webtorrent-cli | 6.0.1 | 2026-08-19 | MIT | yes | one command for each film, so its start includes starting the program |
| peerflix | 0.39.0 | 2018-06-09 | MIT | yes | the same |
| rqbit | 9.1.0 | 2026-10-29 | Apache-2.0 | yes |  |
| confluence | 1.18.0 | 2026-12-11 | MPL-2.0 | yes |  |
| distribyted | 0.15.0 | 2026-01-17 | GPL-3.0 | yes | takes magnet links only while it runs, so it first asks the peers for the metadata |
| BitPlay | 1.1.0 | 2026-08-14 | MIT | yes | takes magnet links only, as above |
| Torrest | 0.0.8 | 2025-05-07 | MIT | yes | read at once. Its Kodi add-on waits for 20 MiB first |
| Elementum | 0.1.121 | 2026-12-23 | MIT | yes | gives out the address only after it has buffered |
| Tribler | 8.4.3 | 2026-06-18 | GPL-3.0 | yes | without its anonymous network, which it uses by default |
| webtor | self-hosted 2.2.4 | 2026-12-23 | MIT | yes | the address that its add-on for Stremio gives to the player |

### How each one was started, and what was changed

| Program | How it was started | How the film was added and read | Changed from the defaults, and why | Not measured in |
| --- | --- | --- | --- | --- |
| spectre-lt | `python3 -m spectre_lt.daemon` and `python3 -m spectre_lt.stream --port 8765` | `claim` with the .torrent, `/stream/<hash>/0` | nothing | |
| spectre-lt unverified | the same with `--unverified` | the same | `--unverified`, its option to hand over data before the check | |
| TorrServer | `TorrServer --ip 127.0.0.1 --port 8090 --path <folder>` | `POST /torrent/upload`, `/stream/<name>?link=<hash>&index=1&play` | nothing | |
| TorrServer streaming | the same | the same | its own preset "streaming" (`server/tgbot/admin_preset.go`): `CacheSize` 256 MiB, `PreloadCache` 75, `ReaderReadAHead` 95, `ConnectionsLimit` 50, `ResponsiveMode` on | |
| TorrServer performance | the same | the same | its own preset "performance" from the same file: `CacheSize` 512 MiB, `PreloadCache` 95, `ReaderReadAHead` 100, `ConnectionsLimit` 100, `TorrentDisconnectTimeout` 60, `ResponsiveMode` on | |
| Stremio | `node server.js` with `NO_CORS=1 CASTING_DISABLED=1`, as its Docker image starts it | `POST /create` with the .torrent, `/<hash>/0` | nothing | |
| Stremio fast | the same | the same | the profile "fast" of the app: `btMaxConnections` 200, `btDownloadSpeedSoftLimit` 4 MiB/s, `btDownloadSpeedHardLimit` 37.5 MiB/s, `btHandshakeTimeout` 20 s, `btRequestTimeout` 4 s, `btMinPeersForStable` 10 | |
| Stremio ultra fast | the same | the same | the profile "ultra fast" of the app: `btMaxConnections` 400, `btDownloadSpeedSoftLimit` 8 MiB/s, `btDownloadSpeedHardLimit` 75 MiB/s, `btHandshakeTimeout` 25 s, `btRequestTimeout` 6 s, `btMinPeersForStable` 10 | |
| stream-server | `stream-server --no-tray` | `POST /create` with the .torrent, `/<hash>/0` | `--no-tray`, there is no desktop | |
| rivulet-engine | `rivulet-engine` with `BIND_ADDRESS=127.0.0.1` | `POST /create` with the .torrent, `/<hash>/0` | nothing | |
| seedpipe | `seedpipe serve --listen 127.0.0.1:7373` | `POST /api/v1/torrents` with the .torrent, `/stream/<hash>/0` | nothing | |
| webtorrent-cli | `webtorrent download <file> --port 8000 --out <folder> --quiet`, once for each film | `/webtorrent/<hash>/<name>` | nothing | |
| peerflix | `peerflix <file> --port 8888 --path <folder> --quiet`, once for each film | `/` | nothing | |
| rqbit | `rqbit --http-api-listen-addr 127.0.0.1:3030 server start <folder>` | `POST /torrents` with the .torrent, `/torrents/<id>/stream/0` | nothing | |
| confluence | `confluence -addr=127.0.0.1:8080` | `POST /metainfo` with the .torrent, `/data?ih=<hash>&path=<name>` | nothing | |
| distribyted | `distribyted --config <file>` with one route, HTTP folders on | `POST /api/routes/films/torrent` with a magnet link, `/fs/films/<name>` | `httpfs: true`, which is its HTTP address for films. The route holds an unused torrent, because an empty one takes no films | |
| BitPlay | `bitplay` | `POST /api/v1/torrent/add` with a magnet link, `/api/v1/torrent/<session>/stream/0` | nothing | |
| Torrest | `torrest --port 8080 --settings <file>` | `POST /add/torrent`, `PUT .../files/0/download`, `/torrents/<hash>/files/0/serve` | nothing | |
| Elementum | `elementum -localHost=127.0.0.1 -localPort=65220 -disableParentProcessWatcher` and its folders | `POST /api/playback` with the .torrent, then the address it gives out | `-disableParentProcessWatcher`, because no Kodi is running. Its session is asked for its state every 10 s, as its clients do, or it closes after a minute | |
| Tribler | `run_tribler.py -s` from its sources, with Python 3.13 | `PUT /api/downloads?anon_hops=0` with the .torrent, `/api/downloads/<hash>/stream/0` | `anon_hops=0`, without its anonymous network, which is slower by design. In the lab `dht_readiness_timeout` 0, or it would wait 30 s for a DHT that is not there | real peers: there it looks up other people's torrents by itself |
| webtor | its image `ghcr.io/webtor-io/self-hosted:2.2.4` with podman | `POST /api/v1/resource` with the .torrent, then the address of the export "download", which its Stremio add-on uses as well | in the lab `ALLOW_LOCAL_NETWORKS=true`, because the tracker is in a local network | |

"Nothing" means the defaults. Addresses, ports and folders were set where a program needs them, so that it listens on the local address only and writes into a folder of its own. We looked for settings that the makers offer for streaming. TorrServer has two and Stremio two. All four are measured as rows of their own.

## How it is measured

- **The same for every program.** Its daemon is started, if it has one, and runs for 10 seconds in the lab and 30 seconds with real peers. Then the clock starts, the torrent is added, and the film is read from the program's own HTTP address like a player does: ask for everything from one place on, take 4 MiB, hang up. Then five jumps to places that are not there yet, one right after the other. For a program without a daemon the same time passes before its command is started, and starting it is part of its start.
- An address that is not there yet, or an error, is asked again 20 times a second. A connection that ends early is taken up again where it ended.
- All programs run in turn on the same machine and line, in a new random order each round. Each one starts in an empty folder.
- Between two programs every peer in the lab drops the connections of the last one. Before we did that, WebTorrent sometimes started half a minute late, but only after two programs that had left connections open.
- **Jumps follow each other at once.** A program that loads the rest of the film beside the reader can already have the next place. That was so in 47 jumps, all of rqbit or stream-server. They count as they are.
- A read is given 60 seconds. What comes later does not count. One that hangs can take a little longer to be given up.
- The bytes that arrived are compared with the film, up to the 4 MiB. A read with wrong bytes counts as failed.
- **Simulated home line:** the lab of `benchmarks/swarm`, 40 Mbit/s with 100 ms of buffer and fourteen peers. The torrent is a public one here, because some programs take magnet links only, and peers give no metadata for private torrents. There is no internet and so no DHT.
- **Real peers:** the Ubuntu 26.04 desktop image, behind a line of 40 Mbit/s with 100 ms of buffer. Twenty machines with one viewing of each program, because each machine is another place on the internet.
- Only legal files, only GitHub's machines (Ubuntu 26.04, 4 threads).

What the figures do not show:

- A start includes all that a program needs to begin: starting a command (webtorrent-cli, peerflix), fetching the metadata for a magnet link (distribyted, BitPlay), buffering first (Elementum).
- The time to the picture is a little longer, because a player reads the index of the film as well.
- It is one public torrent on one day. Another one or another line can give another order.

## Why some are slow

We looked at the log and at the code of each program with a surprisingly bad result. This is how they work:

- **rqbit** downloads the whole file and streams beside that, it has no mode for streaming alone. In a viewing with real peers it loaded 1.6 GiB, spectre-lt 36 MiB. It gives a whole piece to one peer. Another one takes it over only after ten times as long as that peer usually needs, or three times when there is nothing else to do. A slow peer can so hold the piece that the viewer is waiting for.
- **Torrest** asks for the next 1 % of the film at once, 17 MiB in the lab and 62 MiB of the Ubuntu image. The first part arrives together with the rest.
- **stream-server** asks for up to 32 pieces at once after a jump and downloads the rest of the film beside them.
- **rivulet-engine** loads the end of the film at the same time as the start, and the rest of the film beside the reader.
- **Tribler** loads the first 5 MiB and the last MiB before it gives out anything, and looks once a second whether data is there.
- **Elementum** buffers before it gives out the address.
- **distribyted** has one reader for all requests of a film. When a player hangs up and asks for another place at once, closing the old request can close the new one too, and that one never gets an answer. With a second in between it always worked. A small table of its own shows that, and spectre-lt gets the same second there. In the lab, which has no internet, it also writes a log of up to 4 GB in one viewing. That costs time which it would not lose at home.

## Left out, and why

| Program | Why |
| --- | --- |
| Ace Stream | its [licence](https://www.acestream.org/license) forbids everything it does not expressly allow |
| TorrentPlayer, Popcorn Time, WebTorrent Desktop and similar | need a screen |
| seanime | streams only what is in its own anime library |
| rapidbay | downloads and converts the film first |
| peerflix-server, torrent-stream-server | the same engine as peerflix (torrent-stream 1.2.1), last released in 2021 |
| exatorrent, simple-torrent | archived |
| cloud-torrent | no licence |
| deluge-streaming | not maintained |
| btfs and similar | hand over files, not HTTP |
| TorrServer-LT, FluxTorrent, autolycus | hardly used, or made for downloading |

TorrentPlayer advertises 0.3 to 0.7 s per jump. It is not measured here, so "the fastest" can only mean the fastest of the programs in these tables.

## 0.5.2 and 0.5.1 with more starts

The start with real peers is where the tables above say least: 20 viewings with each program, and one torrent. So we measured more of them, also on 2026-12-24, with the code that became 0.5.2. All rows of a table took turns on the same machines, with real peers and a line of 40 Mbit/s. **Median / slowest tenth**, in seconds.

### Ubuntu 26.04 desktop image, 256 KiB pieces, 16 machines

| Program | starts | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | wrong reads |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt 0.5.2 | 80 | 0.73 / 1.14 | 0.89 / 1.24 | 1.66 / 2.09 | 0.38 / 0.59 | 0.60 / 0.81 | 1.30 / 1.50 | 0 | 0 |
| spectre-lt 0.5.2 unverified | 80 | 0.73 / 1.27 | 0.98 / 1.50 | 1.78 / 2.38 | 0.29 / 0.45 | 0.58 / 0.78 | 1.26 / 1.47 | 0 | 0 |
| spectre-lt 0.5.1 | 80 | 1.02 / 1.69 | 1.26 / 1.92 | 2.04 / 3.05 | 0.40 / 0.62 | 0.59 / 0.83 | 1.31 / 1.50 | 1 | 0 |
| spectre-lt 0.5.1 unverified | 80 | 0.99 / 1.83 | 1.18 / 1.99 | 2.03 / 2.86 | 0.28 / 0.45 | 0.57 / 0.79 | 1.27 / 1.45 | 0 | 0 |
| seedpipe | 80 | 0.82 / 1.56 | 1.21 / 2.55 | 1.80 / 3.74 | 1.59 / 4.07 | 3.82 / 5.10 | 5.34 / 6.73 | 0 | 0 |

- **Start.** Seedpipe also checks first. In the slowest tenth 0.5.2 with its default settings has the first MiB well before it, after 1.24 s against 2.55 s (0.69 to 1.57 s apart). In the median it is 0.89 s against 1.21 s, at the edge of the noise. The first 64 KiB are level in the median. In the series with 0.5.0 seedpipe was ahead there.
- **0.5.1 was level with seedpipe** at the start.
- **Unverified** is level with the default at the start. After a jump its first 64 KiB come 0.1 s earlier.

### The same without seedpipe, 12 machines

| Program | starts | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | wrong reads |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt 0.5.2 | 72 | 0.82 / 1.20 | 0.95 / 1.37 | 1.73 / 2.19 | 0.36 / 0.60 | 0.60 / 0.81 | 1.28 / 1.46 | 0 | 0 |
| spectre-lt 0.5.2 unverified | 72 | 0.79 / 1.23 | 0.95 / 1.70 | 1.81 / 2.72 | 0.30 / 0.48 | 0.57 / 0.83 | 1.27 / 1.49 | 0 | 0 |
| spectre-lt 0.5.1 | 72 | 0.91 / 1.82 | 1.14 / 2.00 | 2.17 / 3.08 | 0.39 / 0.60 | 0.60 / 0.81 | 1.32 / 1.48 | 0 | 0 |
| spectre-lt 0.5.1 unverified | 72 | 1.28 / 2.02 | 1.50 / 2.16 | 2.24 / 3.16 | 0.30 / 0.43 | 0.57 / 0.81 | 1.28 / 1.50 | 0 | 0 |

Together with the table above that makes 152 starts with default settings: the first MiB after 0.90 / 1.30 s, with 0.5.1 after 1.19 / 1.98 s.

### Linux Mint image, 4 MiB pieces, 10 machines

| Program | starts | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | wrong reads |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt 0.5.2 unverified | 72 | 0.57 / 0.91 | 0.72 / 1.06 | 1.57 / 1.92 | 0.26 / 0.45 | 0.59 / 0.84 | 1.29 / 1.59 | 0 | 0 |
| spectre-lt 0.5.1 unverified | 72 | 1.49 / 1.92 | 1.49 / 1.92 | 1.49 / 1.93 | 0.26 / 0.45 | 0.56 / 0.80 | 1.32 / 1.66 | 0 | 0 |
| TorrServer | 72 | 0.69 / 4.81 | 1.12 / 6.14 | 2.38 / 7.02 | 0.51 / 1.29 | 0.90 / 1.81 | 1.75 / 2.58 | 0 | 0 |

- **0.5.1 was slow here.** The image begins with blocks of zeros, and 0.5.1 waited for the hash of the whole piece. In a series of 102 starts each on six machines (run 51459422876) TorrServer was clearly ahead of it: the first MiB came after 0.70 / 1.10 s, with 0.5.1 after 1.44 / 1.78 s. 0.5.2 asks a second peer for such a block.
- **0.5.2 is ahead of TorrServer** at the first MiB: 0.72 s against 1.12 s after the start (0.14 to 3.50 s) and 0.59 s against 0.90 s after a jump (0.21 to 0.45 s). The first 64 KiB of the start are level in the median, 0.57 s against 0.69 s.
- **Jumps right behind the start got slower.** In all 180 viewings of each during the work on 0.5.2, the first MiB after the first jump came after 0.62 s instead of 0.51 s, and after the second one 0.65 s instead of 0.57 s. From the third jump on it is level. 0.5.1 was still waiting for the whole first piece, so probably nothing was under way when the first jump came. Beside TorrServer the first jump is within the noise, 0.62 s against 0.68 s, and from the second on 0.5.2 is ahead.

### The same Ubuntu image with seven trackers, 8 machines

| Program | starts | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | wrong reads |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt 0.5.2 unverified | 88 | 0.56 / 0.89 | 0.72 / 1.02 | 1.57 / 1.88 | 0.26 / 0.42 | 0.52 / 0.71 | 1.23 / 1.39 | 0 | 0 |
| spectre-lt 0.5.1 unverified | 88 | 1.07 / 1.77 | 1.26 / 1.96 | 2.10 / 2.93 | 0.30 / 0.48 | 0.57 / 0.81 | 1.27 / 1.48 | 1 | 0 |

0.5.2 asks all the trackers of a public torrent at once.

### Broken blocks

In 14,950 unverified reads of the Mint image with 0.5.1 and early versions of 0.5.2, 9 had wrong bytes. Four of them were followed: the peer had lost the rest of a block and gone on with the next one, whose header stood in the middle. All four came from peers that gave the same program and version, perhaps from a single one. 0.5.2 recognises that header and waits for the hash. In 8,775 reads with the final code it found five such blocks, all of them really broken, and no read had a wrong byte.

The raw data is in `others/runs-0.5.2`, and this prints the tables and the ranges:

```bash
python3 benchmarks/others/starts.py benchmarks/others/runs-0.5.2/*/others.json    # needs numpy
```

The runs on GitHub are 51498150073 and 51506262549 (Ubuntu), 51501249000 (without seedpipe), 51498156270 and 51506268639 (Mint), 51498162919 and 51506282984 (seven trackers), 51493937510, 51498431113 and 51510864136 (broken blocks).

## How to repeat it

**On GitHub, without a machine of your own.** It costs nothing in a public fork:

1. Fork this repository.
2. Open **Actions** in your fork and switch the workflows on.
3. Choose **Compare with other programs**, then **Run workflow**.

It starts with TorrServer and Stremio, two viewings of each program and setting on four machines for each of the five scenes. That took us 15 minutes. You can name other programs, or `all`, and ask for more machines and rounds. They are the same for every scene, unlike ours below. Tribler is left out with real peers, and distribyted gets the series with a pause as well. The tables and the list of who is ahead then stand on the page of the run, and the raw data can be downloaded there. More viewings give a clearer answer: with few of them much counts as level. Please tell us in an [issue](https://github.com/KamyarTaher/spectre-lt/issues) when your figures differ from ours.

**From our raw data, or on a machine of your own:**

The raw data is in `others/runs`, one folder for each machine with `others.json` and the versions with their checksums. These two commands print the tables and the list above from it:

```bash
python3 benchmarks/others/tables.py benchmarks/others/runs/*/others.json
python3 benchmarks/others/compare.py benchmarks/others/runs/*/others.json    # needs numpy
```

The scripts are in `others`. To measure again, on a GitHub machine or on an Ubuntu of your own that you can throw away afterwards (`line.sh` leaves a network behind, and Tribler needs the Python of GitHub's machines) with what RESULTS.md asks for, and Go, Node.js and podman for all of the programs:

```bash
bash benchmarks/others/install.sh            # all programs in the versions of the table, or name some: torrserver stremio ...
python3 -m spectre_lt.build_native

# The lab: home with 1, 4 or 16 MiB pieces, or real. It refuses to start on a busy machine, so wait a minute after installing
SIZES=1 ROUNDS=4 PART=1 OUT=others OTHERS='spectre-lt spectre-lt_unverified TorrServer Stremio' \
  bash benchmarks/swarm/run.sh home

# Real peers: a torrent you may share, and the first 4 MiB of the film at 0 and at each place, one file for each
export OFFSETS='3241204736 1620602368 4861807104 648240947 5834168524'
mkdir -p others/others-public-1
bash benchmarks/others/line.sh env IFACE=eth0 WARM=30 OFFSETS="$OFFSETS" python3 benchmarks/others/rounds.py public \
  image.torrent reference others/others-public-1/others.json 4 1 spectre-lt spectre-lt_unverified TorrServer Stremio
```

Do not run Tribler with real peers unless you want it to look up other people's torrents.

The runs on GitHub, all of them on v0.5.2 (f4edab0):

| Scene | Machines | Rounds on each | Run |
| --- | ---: | ---: | --- |
| Real peers | 20 | 1 | 51543451770 |
| Home line, peers that come and go | 6 | 2 | 51543451770 |
| Home line, 1, 4 and 16 MiB pieces | 6 for each | 2 | 51543451770 |
| With a pause, in the lab | 1 for each of two scenes | 12 | 51543451770 |
| With a pause, real peers | 2 | 8 | 51543451770 |
| Two more settings, in the lab | 6 for each of four scenes | 2 | 51580797606 |
| Two more settings, real peers | 10 | 2 | 51580797606 |
| webtor, in the lab | 3 for each of four scenes | 4 | 51561764703 |
| webtor, real peers | 10 | 2 | 51561764703 |

The rows of webtor in the first run are its failed starts, and three viewings with its last release. The scripts leave them out. The machines of the two more settings have the numbers 61 to 70, those of webtor 71 to 80, and those with a pause 81 and 82.
