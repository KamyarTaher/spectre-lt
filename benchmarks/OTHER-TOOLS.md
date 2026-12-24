# spectre-lt beside the other programs that stream torrents

Measured on 2026-12-23 with spectre-lt v0.5.0 and the newest release of every other program. Two scripts count every figure in the tables from the raw data, see [the end](#how-to-repeat-it).

**In short**, with real peers and on four simulated home lines, against the 17 other rows (15 programs, two of them also with their streaming settings):

- **spectre-lt unverified** is ahead in 978 of 1,008 comparisons, level in 30 and never behind.
- **spectre-lt with its default settings** is ahead in 893, level in 46 and behind in 69. It checks every piece before it hands over any of it.
  - 68 of the 69 are against TorrServer and Stremio, which hand over data before they check it. They are ahead with pieces of 4 MiB and more, and at the first 64 KiB of a start with 1 MiB pieces. With 16 MiB pieces the first MiB after a jump takes spectre-lt 3.59 s, TorrServer 2.40 s and Stremio 1.43 s.
  - The last one is against seedpipe, which checks first as well: with real peers its first 64 KiB after the start came after 0.85 s, ours after 1.41 s. After a jump spectre-lt was ahead of it everywhere.
  - Against the 13 programs that check first it is ahead in 750 of 768, level in 17 and behind in that one.
- **Wrong bytes:** in 1 of the 192 unverified reads of spectre-lt with real peers, and in none of the 7,713 other reads of all programs. The likely cause is a peer that sends zeros, see [below](#wrong-bytes).

**0.5.1** came out right after this. In turns with 0.5.0 it was as fast, with real peers (225 viewings per version) and on a simulated home line (200). One figure differs: the Ubuntu image begins with two blocks of zeros, which 0.5.1 holds back until their hash is checked. Its first 64 KiB so came after 1.21 s instead of 1.11 s, unverified.

**0.5.2** starts sooner with real peers. Measured with many more starts, beside seedpipe and TorrServer: [see below](#052-and-051-with-more-starts).

## One table per scene

Seconds from adding the torrent, or from the jump, until the first 64 KiB, 1 MiB and 4 MiB have arrived. **Median / slowest tenth.** A read that did not get there within 60 seconds counts as failed and stays in the median and in the slowest tenth.

**Bold** marks a smaller figure than that of spectre-lt with its default settings (first row), also when the difference is within the noise.

"Checks first" says whether a program compares a piece with its hash before it hands over any of it. With large pieces that costs seconds, because the whole piece has to be there.

### Real peers: the Ubuntu 26.04 desktop image, 256 KiB pieces, a line of 40 Mbit/s

4 machines, 16 viewings with each program, five jumps in each.

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 1.41 / 2.22 | 1.42 / 2.22 | 2.21 / 3.17 | 0.41 / 0.66 | 0.64 / 0.82 | 1.34 / 1.49 | 0 of 16 | 0 of 80 |
| spectre-lt unverified | no | **1.04** / **2.04** | 1.43 / **2.14** | 2.32 / 3.20 | **0.29** / **0.47** | **0.60** / 0.82 | **1.30** / 1.54 | 0 of 16 | 0 of 80 |
| TorrServer | no | **1.10** / 5.39 | 1.73 / 7.11 | 2.93 / 9.69 | **0.37** / **0.63** | 0.83 / 1.31 | 1.68 / 2.07 | 0 of 16 | 0 of 80 |
| TorrServer streaming | no | **0.95** / 2.42 | 1.72 / 3.59 | 2.52 / 4.93 | **0.39** / 0.67 | 0.89 / 1.45 | 1.77 / 2.20 | 0 of 16 | 0 of 80 |
| Stremio | no | 5.25 / 6.80 | 5.68 / 6.98 | 7.09 / 8.85 | 0.77 / 1.69 | 1.18 / 2.54 | 2.32 / 3.30 | 0 of 16 | 0 of 80 |
| Stremio ultra fast | no | 4.91 / 6.59 | 7.94 / 9.93 | 10.5 / 14.2 | 1.78 / 2.85 | 2.33 / 3.65 | 5.14 / 8.10 | 0 of 16 | 0 of 80 |
| stream-server | yes | 17.0 / 29.4 | 23.5 / 39.3 | 37.7 / 57.0 | 11.9 / 23.3 | 14.9 / 25.4 | 19.1 / 35.2 | 1 of 16 | 1 of 80 |
| rivulet-engine | yes | 4.32 / 9.16 | 5.78 / 9.17 | 7.34 / 33.8 | 2.52 / 4.63 | 4.33 / 12.6 | 9.84 / 22.9 | 0 of 16 | 0 of 80 |
| seedpipe | yes | **0.85** / **1.50** | **1.11** / **1.63** | **1.94** / **2.59** | 1.40 / 3.94 | 3.43 / 5.07 | 5.33 / 6.72 | 0 of 16 | 0 of 80 |
| webtorrent-cli | yes | 3.54 / 6.34 | 4.54 / 7.11 | 7.73 / 11.7 | 0.93 / 2.13 | 1.61 / 6.80 | 3.14 / 8.31 | 0 of 16 | 0 of 80 |
| peerflix | yes | 1.70 / 2.58 | 2.61 / 3.71 | 3.79 / 5.71 | 1.40 / 3.50 | 2.35 / 4.39 | 5.72 / 15.1 | 0 of 16 | 0 of 80 |
| rqbit | yes | **0.82** / 2.38 | 1.76 / 41.2 | 32.9 / failed | 31.1 / failed | failed / failed | failed / failed | 5 of 16 | 64 of 80 |
| confluence | yes | 2.76 / 4.47 | 4.53 / 7.28 | 6.24 / 9.07 | 0.47 / 0.77 | 1.56 / 2.29 | 2.73 / 3.79 | 0 of 16 | 0 of 80 |
| distribyted | yes | 4.35 / 6.92 | 5.28 / 8.51 | 6.70 / 11.5 | 0.85 / failed | 2.25 / failed | 3.86 / failed | 0 of 16 | 36 of 80 |
| BitPlay | yes | 5.19 / 7.88 | 6.03 / 8.71 | 7.22 / 10.6 | 0.54 / 1.04 | 1.70 / 2.47 | 3.00 / 4.07 | 0 of 16 | 0 of 80 |
| Torrest | yes | 6.32 / 7.34 | 10.9 / 12.0 | 23.9 / 25.2 | 10.9 / 15.2 | 16.4 / 18.8 | 24.1 / 26.2 | 0 of 16 | 0 of 80 |
| Elementum | yes | 11.8 / 15.2 | 11.8 / 15.2 | 11.8 / 15.2 | 1.42 / 1.77 | 2.82 / 3.18 | 5.66 / 7.04 | 0 of 16 | 0 of 80 |
| webtor | yes | 5.33 / 7.84 | 6.25 / 8.33 | 7.02 / 10.0 | 0.92 / 1.86 | 1.73 / 3.28 | 2.91 / 5.21 | 0 of 16 | 0 of 80 |

### Simulated home line, peers that come and go, 256 KiB pieces

3 machines, 12 viewings with each program, five jumps in each.

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 0.26 / 0.26 | 0.54 / 0.58 | 1.13 / 1.20 | 0.37 / 0.50 | 0.52 / 0.59 | 1.20 / 1.29 | 0 of 12 | 0 of 60 |
| spectre-lt unverified | no | **0.23** / **0.24** | 0.55 / 0.58 | **1.11** / **1.16** | **0.24** / **0.31** | **0.49** / **0.54** | **1.16** / **1.24** | 0 of 12 | 0 of 60 |
| TorrServer | no | **0.24** / 0.39 | 0.69 / 0.85 | 1.38 / 1.63 | 0.46 / 0.63 | 0.81 / 1.26 | 1.74 / 2.20 | 0 of 12 | 0 of 60 |
| TorrServer streaming | no | **0.24** / 0.42 | 0.75 / 1.00 | 1.36 / 1.73 | 0.46 / 0.66 | 0.86 / 1.25 | 1.80 / 2.32 | 0 of 12 | 0 of 60 |
| Stremio | no | 0.54 / 0.58 | 1.23 / 1.28 | 1.85 / 2.14 | 1.46 / 1.94 | 2.00 / 2.64 | 3.03 / 3.87 | 0 of 12 | 0 of 60 |
| Stremio ultra fast | no | 0.54 / 0.56 | 1.23 / 1.29 | 1.85 / 2.05 | 1.42 / 2.02 | 2.05 / 2.32 | 2.89 / 3.30 | 0 of 12 | 0 of 60 |
| stream-server | yes | 3.42 / 7.50 | 6.14 / 11.0 | 10.1 / 20.0 | 6.00 / 11.4 | 8.46 / 16.3 | 9.44 / 19.3 | 0 of 12 | 0 of 60 |
| rivulet-engine | yes | 1.12 / 1.45 | 1.46 / 1.70 | 3.21 / 16.3 | 1.90 / 4.02 | 7.18 / 11.3 | 9.72 / 16.4 | 0 of 12 | 0 of 60 |
| seedpipe | yes | 0.72 / 0.76 | 0.93 / 1.22 | 2.05 / 2.25 | 0.59 / 0.94 | 1.03 / 1.67 | 2.21 / 2.55 | 0 of 12 | 0 of 60 |
| webtorrent-cli | yes | 1.09 / 1.11 | 1.35 / 1.39 | 8.39 / 9.12 | 1.05 / 1.57 | 1.62 / 1.98 | 2.73 / 3.12 | 0 of 12 | 0 of 60 |
| peerflix | yes | 0.65 / 0.68 | 1.02 / 1.04 | 1.94 / 2.38 | 0.70 / 0.85 | 0.97 / 1.09 | 1.77 / 1.92 | 0 of 12 | 0 of 60 |
| rqbit | yes | 0.26 / 0.34 | 0.82 / 1.53 | 2.96 / 9.33 | 3.37 / 21.7 | 15.6 / 30.0 | 20.6 / 54.9 | 1 of 12 | 3 of 60 |
| confluence | yes | 0.31 / 0.34 | 0.83 / 0.95 | 1.96 / 2.10 | 0.39 / 0.65 | 1.04 / 1.25 | 2.06 / 2.56 | 0 of 12 | 0 of 60 |
| distribyted | yes | 0.50 / 0.55 | 1.05 / 1.12 | 2.34 / 2.80 | failed / failed | failed / failed | failed / failed | 0 of 12 | 31 of 60 |
| BitPlay | yes | 0.51 / 0.53 | 1.04 / 1.11 | 2.25 / 2.43 | **0.32** / 0.57 | 1.02 / 1.22 | 2.25 / 2.58 | 0 of 12 | 0 of 60 |
| Torrest | yes | 4.59 / 4.60 | 6.29 / 6.83 | 9.35 / 9.65 | 2.80 / 4.56 | 4.30 / 5.41 | 6.45 / 7.49 | 0 of 12 | 0 of 60 |
| Elementum | yes | 9.22 / 11.3 | 9.22 / 11.3 | 9.23 / 11.3 | 1.07 / 1.42 | 2.13 / 2.82 | 5.99 / 7.18 | 0 of 12 | 0 of 60 |
| Tribler | yes | 8.58 / 40.1 | 8.64 / 40.1 | 8.87 / 40.2 | 7.07 / 26.1 | 10.1 / 27.2 | 12.4 / 35.4 | 1 of 12 | 5 of 60 |
| webtor | yes | 0.41 / 0.45 | 1.07 / 1.22 | 4.01 / 4.60 | 0.93 / 1.62 | 3.89 / 5.61 | 5.98 / 7.22 | 0 of 12 | 0 of 60 |

### Simulated home line, fourteen seeds, 1 MiB pieces

3 machines, 12 viewings with each program, five jumps in each.

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 0.37 / 0.43 | 0.37 / 0.43 | 1.04 / 1.08 | 0.58 / 0.71 | 0.69 / 0.81 | 1.42 / 1.52 | 0 of 12 | 0 of 60 |
| spectre-lt unverified | no | **0.20** / **0.21** | 0.39 / 0.43 | 1.07 / 1.11 | **0.26** / **0.35** | **0.48** / **0.52** | **1.17** / **1.23** | 0 of 12 | 0 of 60 |
| TorrServer | no | **0.27** / **0.35** | 0.46 / 0.56 | 1.36 / 1.71 | **0.56** / 0.73 | 0.89 / 1.13 | 1.62 / 2.04 | 0 of 12 | 0 of 60 |
| TorrServer streaming | no | **0.16** / **0.38** | 0.47 / 0.66 | 1.41 / 1.98 | **0.57** / 0.80 | 0.89 / 1.14 | 1.64 / 1.95 | 0 of 12 | 0 of 60 |
| Stremio | no | 0.45 / 0.49 | 0.73 / 0.81 | 2.22 / 2.33 | 1.32 / 1.72 | 1.52 / 2.10 | 2.27 / 2.69 | 0 of 12 | 0 of 60 |
| Stremio ultra fast | no | 0.44 / 0.45 | 0.71 / 0.73 | 2.20 / 2.22 | 1.33 / 1.37 | 1.50 / 1.53 | 2.19 / 2.23 | 0 of 12 | 0 of 60 |
| stream-server | yes | 2.08 / 9.26 | 2.08 / 9.26 | 6.58 / 9.40 | 10.3 / 18.4 | 11.1 / 21.6 | 14.2 / 25.6 | 0 of 12 | 0 of 60 |
| rivulet-engine | yes | 2.11 / 3.59 | 2.11 / 3.59 | 3.57 / 3.90 | 4.36 / 8.83 | 6.74 / 9.60 | 13.6 / 22.5 | 0 of 12 | 0 of 60 |
| seedpipe | yes | 0.76 / 0.78 | 0.77 / 0.78 | 1.30 / 1.40 | 1.13 / 1.57 | 1.22 / 1.59 | 2.09 / 2.34 | 0 of 12 | 0 of 60 |
| webtorrent-cli | yes | 1.23 / 1.30 | 1.23 / 1.31 | 2.04 / 2.67 | 1.37 / 1.69 | 1.59 / 1.74 | 2.26 / 2.42 | 0 of 12 | 0 of 60 |
| peerflix | yes | 0.79 / 0.82 | 0.79 / 0.82 | 1.74 / 1.77 | 0.86 / 1.09 | 1.10 / 1.13 | 1.78 / 1.79 | 0 of 12 | 0 of 60 |
| rqbit | yes | 1.62 / 2.14 | 1.62 / 2.14 | 4.72 / 7.22 | 10.5 / 26.4 | 13.2 / 26.5 | 17.7 / 27.5 | 0 of 12 | 0 of 60 |
| confluence | yes | 0.48 / 0.51 | 0.49 / 0.51 | 1.51 / 1.62 | 0.59 / 0.95 | 0.95 / 1.06 | 2.00 / 2.20 | 0 of 12 | 0 of 60 |
| distribyted | yes | 0.52 / 0.53 | 0.52 / 0.53 | 1.54 / 1.66 | 0.85 / failed | 1.00 / failed | 2.05 / failed | 0 of 12 | 20 of 60 |
| BitPlay | yes | 0.53 / 0.58 | 0.53 / 0.58 | 1.56 / 1.76 | **0.56** / 0.91 | 0.94 / 1.13 | 2.00 / 2.29 | 0 of 12 | 0 of 60 |
| Torrest | yes | 6.03 / 6.04 | 6.34 / 6.45 | 9.07 / 9.76 | 3.77 / 5.02 | 4.25 / 5.30 | 4.94 / 6.13 | 0 of 12 | 0 of 60 |
| Elementum | yes | 8.22 / 9.19 | 8.22 / 9.19 | 8.23 / 9.20 | 1.75 / 2.11 | 1.76 / 2.11 | 3.52 / 3.87 | 0 of 12 | 0 of 60 |
| Tribler | yes | 8.03 / 10.0 | 8.03 / 10.0 | 8.04 / 10.0 | 8.52 / 23.0 | 8.52 / 23.0 | 10.0 / 23.0 | 0 of 12 | 1 of 60 |
| webtor | yes | 0.57 / 0.58 | 0.57 / 0.59 | 1.65 / 1.88 | 0.99 / 2.18 | 1.67 / 2.28 | 3.12 / 4.81 | 0 of 12 | 0 of 60 |

### Simulated home line, fourteen seeds, 4 MiB pieces

3 machines, 12 viewings with each program, five jumps in each.

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 1.02 / 1.04 | 1.02 / 1.04 | 1.02 / 1.04 | 1.01 / 1.17 | 1.03 / 1.82 | 1.92 / 2.12 | 0 of 12 | 0 of 60 |
| spectre-lt unverified | no | **0.20** / **0.22** | **0.41** / **0.47** | 1.06 / 1.10 | **0.24** / **0.28** | **0.46** / **0.52** | **1.17** / **1.23** | 0 of 12 | 0 of 60 |
| TorrServer | no | **0.31** / **0.36** | **0.48** / **0.82** | 1.54 / 2.01 | **0.93** / 1.21 | 1.28 / **1.61** | 1.92 / 2.24 | 0 of 12 | 0 of 60 |
| TorrServer streaming | no | **0.16** / **0.35** | **0.51** / **0.84** | 1.62 / 1.85 | **0.89** / 1.23 | 1.28 / **1.64** | **1.91** / 2.61 | 0 of 12 | 0 of 60 |
| Stremio | no | **0.42** / **0.46** | **0.65** / **0.69** | 2.13 / 2.16 | 1.28 / 1.48 | 1.46 / 1.83 | 2.31 / 2.69 | 0 of 12 | 0 of 60 |
| Stremio ultra fast | no | **0.40** / **0.41** | **0.63** / **0.70** | 2.13 / 2.13 | 1.32 / 1.39 | 1.51 / **1.54** | 2.20 / 2.22 | 0 of 12 | 0 of 60 |
| stream-server | yes | 6.62 / 8.20 | 6.62 / 8.20 | 6.62 / 8.20 | 32.2 / failed | 32.2 / failed | 35.2 / failed | 0 of 12 | 13 of 60 |
| rivulet-engine | yes | 2.72 / 3.78 | 2.72 / 3.78 | 2.72 / 3.78 | 9.65 / 12.6 | 10.1 / 13.5 | 13.4 / 19.3 | 0 of 12 | 0 of 60 |
| seedpipe | yes | 1.91 / 2.11 | 1.91 / 2.11 | 1.91 / 2.11 | 2.11 / 2.66 | 2.31 / 2.70 | 2.55 / 2.88 | 0 of 12 | 0 of 60 |
| webtorrent-cli | yes | 2.01 / 2.78 | 2.01 / 2.78 | 2.02 / 2.78 | 2.03 / 2.20 | 2.06 / 2.86 | 2.86 / 3.16 | 0 of 12 | 0 of 60 |
| peerflix | yes | 1.73 / 1.75 | 1.74 / 1.75 | 1.74 / 1.75 | 1.51 / 1.56 | 1.52 / 2.43 | 2.41 / 2.46 | 0 of 12 | 0 of 60 |
| rqbit | yes | 7.89 / 10.4 | 7.89 / 10.4 | 7.90 / 10.4 | 16.3 / 34.1 | 16.8 / 36.0 | 18.9 / 38.1 | 0 of 12 | 0 of 60 |
| confluence | yes | 1.18 / 1.21 | 1.18 / 1.21 | 1.18 / 1.21 | 1.14 / 1.22 | 1.15 / 2.25 | 2.26 / 2.39 | 0 of 12 | 0 of 60 |
| distribyted | yes | 1.23 / 1.27 | 1.23 / 1.27 | 1.23 / 1.27 | 1.19 / failed | 1.22 / failed | 2.36 / failed | 0 of 12 | 7 of 60 |
| BitPlay | yes | 1.20 / 1.22 | 1.20 / 1.23 | 1.20 / 1.23 | 1.15 / 2.10 | 1.21 / 2.24 | 2.27 / 3.26 | 0 of 12 | 0 of 60 |
| Torrest | yes | 8.52 / 8.52 | 8.64 / 8.65 | 9.00 / 9.06 | 5.01 / 7.01 | 5.41 / 7.13 | 5.99 / 7.89 | 0 of 12 | 0 of 60 |
| Elementum | yes | 8.19 / 9.21 | 8.19 / 9.21 | 8.20 / 9.22 | 3.15 / 3.85 | 3.16 / 3.86 | 3.52 / 4.57 | 0 of 12 | 0 of 60 |
| Tribler | yes | 11.0 / 17.0 | 11.0 / 17.0 | 11.0 / 17.0 | 18.0 / 28.0 | 18.0 / 28.0 | 18.0 / 28.0 | 0 of 12 | 1 of 60 |
| webtor | yes | 1.38 / 1.62 | 1.38 / 1.62 | 1.39 / 1.63 | 3.15 / 5.21 | 3.42 / 5.97 | 5.22 / 7.40 | 0 of 12 | 0 of 60 |

### Simulated home line, fourteen seeds, 16 MiB pieces

3 machines, 12 viewings with each program, five jumps in each.

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 3.70 / 3.72 | 3.70 / 3.72 | 3.70 / 3.72 | 3.59 / 3.62 | 3.59 / 3.62 | 3.59 / 7.12 | 0 of 12 | 0 of 60 |
| spectre-lt unverified | no | **0.20** / **0.21** | **0.40** / **0.47** | **1.05** / **1.08** | **0.21** / **0.28** | **0.46** / **0.49** | **1.12** / **1.17** | 0 of 12 | 0 of 60 |
| TorrServer | no | **0.31** / **0.35** | **0.63** / **0.82** | **1.51** / **1.97** | **1.92** / **3.34** | **2.40** / 3.69 | **3.24** / **4.52** | 0 of 12 | 0 of 60 |
| TorrServer streaming | no | **0.32** / **0.35** | **0.60** / **0.69** | **1.29** / **1.87** | **1.96** / **3.35** | **2.26** / 3.79 | **2.99** / **4.66** | 0 of 12 | 0 of 60 |
| Stremio | no | **0.45** / **0.51** | **0.65** / **0.73** | **2.08** / **2.09** | **1.21** / **1.47** | **1.43** / **1.62** | **2.34** / **2.57** | 0 of 12 | 0 of 60 |
| Stremio ultra fast | no | **0.44** / **0.51** | **0.64** / **0.68** | **2.08** / **2.09** | **1.26** / **1.37** | **1.52** / **1.53** | **2.20** / **2.22** | 0 of 12 | 0 of 60 |
| stream-server | yes | 31.0 / 43.1 | 31.0 / 43.1 | 31.1 / 43.1 | 17.8 / failed | 17.8 / failed | 49.1 / failed | 1 of 12 | 29 of 60 |
| rivulet-engine | yes | 9.63 / 12.2 | 9.64 / 12.2 | 9.64 / 12.2 | 14.4 / 18.0 | 14.4 / 18.0 | 15.4 / 21.6 | 0 of 12 | 0 of 60 |
| seedpipe | yes | 5.29 / 5.74 | 5.29 / 5.74 | 5.30 / 5.74 | 4.57 / 5.39 | 4.57 / 5.39 | 4.60 / 8.08 | 0 of 12 | 0 of 60 |
| webtorrent-cli | yes | 4.79 / 5.18 | 4.79 / 5.18 | 4.80 / 5.18 | 4.74 / 4.93 | 4.74 / 4.93 | 4.78 / 8.22 | 0 of 12 | 0 of 60 |
| peerflix | yes | 4.31 / 4.34 | 4.31 / 4.34 | 4.31 / 4.34 | 4.14 / 4.22 | 4.14 / 4.22 | 4.15 / 7.71 | 0 of 12 | 0 of 60 |
| rqbit | yes | 37.2 / 51.9 | 37.2 / 51.9 | 37.2 / 51.9 | 43.4 / failed | 43.4 / failed | 45.4 / failed | 0 of 12 | 16 of 60 |
| confluence | yes | 4.08 / 4.15 | 4.08 / 4.15 | 4.08 / 4.16 | 3.96 / 4.03 | 3.96 / 4.03 | 3.98 / 7.96 | 0 of 12 | 0 of 60 |
| distribyted | yes | 4.24 / 4.32 | 4.25 / 4.32 | 4.25 / 4.32 | 4.18 / 4.27 | 4.18 / 4.27 | 4.21 / 8.35 | 0 of 12 | 0 of 60 |
| BitPlay | yes | 4.08 / 4.13 | 4.08 / 4.14 | 4.08 / 4.14 | 3.96 / 4.05 | 3.96 / 4.05 | 3.98 / 7.94 | 0 of 12 | 0 of 60 |
| Torrest | yes | 15.5 / 15.5 | 15.6 / 15.6 | 15.7 / 15.8 | 8.01 / 10.0 | 8.04 / 10.0 | 8.17 / 10.6 | 0 of 12 | 0 of 60 |
| Elementum | yes | 16.2 / 17.2 | 16.2 / 17.2 | 16.2 / 17.2 | 11.2 / 11.9 | 11.2 / 11.9 | 11.2 / 12.3 | 0 of 12 | 0 of 60 |
| Tribler | yes | 50.6 / 56.1 | 50.6 / 56.1 | 50.6 / 56.1 | 24.0 / 28.0 | 24.0 / 28.0 | 24.0 / 28.0 | 1 of 12 | 5 of 60 |
| webtor | yes | 5.06 / 6.14 | 5.06 / 6.14 | 5.06 / 6.15 | 7.95 / 11.8 | 7.95 / 11.8 | 8.41 / 14.3 | 0 of 12 | 0 of 60 |

### With a second between hanging up and jumping

For distribyted, which often gives nothing when the next request comes at once. The second is not counted. It makes the jump easier for every program, so spectre-lt gets it here too.

Real peers: the Ubuntu 26.04 desktop image, 256 KiB pieces, a line of 40 Mbit/s, 16 viewings with each:

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 1.22 / 2.03 | 1.45 / 2.03 | 2.29 / 3.18 | 0.31 / 0.53 | 0.62 / 0.82 | 1.29 / 1.51 | 0 of 16 | 0 of 80 |
| spectre-lt unverified | no | **1.02** / **1.57** | **1.11** / **1.79** | **2.02** / **2.90** | **0.15** / **0.36** | **0.58** / **0.78** | **1.22** / **1.50** | 0 of 16 | 0 of 80 |
| distribyted | yes | 4.83 / 5.59 | 5.85 / 7.46 | 7.35 / 9.62 | 0.48 / 0.87 | 1.86 / 2.29 | 3.54 / 4.54 | 0 of 16 | 0 of 80 |

Simulated home line, peers that come and go, 256 KiB pieces, 12 viewings with each:

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 0.29 / 0.66 | 0.62 / 0.98 | 1.19 / 1.52 | 0.26 / 0.44 | 0.47 / 0.56 | 1.13 / 1.23 | 0 of 12 | 0 of 60 |
| spectre-lt unverified | no | 0.30 / **0.51** | **0.61** / **0.86** | 1.19 / **1.41** | **0.17** / **0.30** | **0.44** / **0.51** | **1.12** / **1.22** | 0 of 12 | 0 of 60 |
| distribyted | yes | 0.50 / **0.53** | 1.07 / 1.13 | 2.28 / 2.54 | **0.21** / **0.42** | 0.84 / 1.01 | 2.01 / 2.40 | 0 of 12 | 0 of 60 |

Simulated home line, fourteen seeds, 1 MiB pieces, 12 viewings with each:

| Program | checks first | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | failed jumps |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt | yes | 0.37 / 0.43 | 0.37 / 0.43 | 1.05 / 1.07 | 0.50 / 0.70 | 0.67 / 0.78 | 1.40 / 1.46 | 0 of 12 | 0 of 60 |
| spectre-lt unverified | no | **0.20** / **0.21** | 0.38 / 0.48 | **1.04** / **1.06** | **0.18** / **0.22** | **0.42** / **0.46** | **1.14** / **1.20** | 0 of 12 | 0 of 60 |
| distribyted | yes | 0.53 / 0.56 | 0.53 / 0.56 | 1.62 / 1.69 | **0.34** / **0.68** | 0.69 / **0.71** | 1.78 / 1.86 | 0 of 12 | 0 of 60 |

### Wrong bytes

- spectre-lt unverified, real peers: 1 of 96 reads

With the 96 unverified reads of the table with a pause, that is 1 of 192 with real peers. It is what reading before the check can bring. To find the cause we repeated this viewing 1,384 times on twelve machines and noted the sender of every block. 31 of 8,304 unverified reads were wrong, with the native scheduler and without it. Each wrong block was a whole one of 16 KiB, all zeros, and its piece failed its hash right afterwards. On each machine one single peer had sent all of them. A small client without libtorrent and without our code then asked that peer again: it sent zeros for all 95 wrong blocks and for 93 others of the same pieces, while other peers sent the right data for them. So that peer offers data which its file does not hold. The read in this table itself can no longer be examined, because only "wrong" had been noted for it. In a later run of 0.5.0 three more reads were wrong, all at the very same place of the image, so it probably came from the same peer.

Verified reads, the default of spectre-lt, never hand over such a block. Since 0.5.1 a block of zeros waits for its hash in unverified reads too. The other programs with "no" under "checks first" had no wrong read here, but they take the same risk.

## Ahead, level or behind

One comparison is one scene, start or jump, one of the three amounts, median or slowest tenth. "Level" means that the difference is within the noise (95 % of 20,000 random draws of whole viewings) or smaller than 0.03 s.

| Program | checks before it hands over | against spectre-lt (default): ahead, level, behind | against spectre-lt --unverified: ahead, level, behind |
| --- | --- | ---: | ---: |
| TorrServer | no | 30, 12, 18 | 51, 9, 0 |
| TorrServer streaming | no | 28, 15, 17 | 50, 10, 0 |
| Stremio | no | 42, 2, 16 | 60, 0, 0 |
| Stremio ultra fast | no | 42, 1, 17 | 60, 0, 0 |
| stream-server | yes | 60, 0, 0 | 60, 0, 0 |
| rivulet-engine | yes | 60, 0, 0 | 60, 0, 0 |
| seedpipe | yes | 54, 5, 1 | 54, 6, 0 |
| webtorrent-cli | yes | 60, 0, 0 | 60, 0, 0 |
| peerflix | yes | 58, 2, 0 | 60, 0, 0 |
| rqbit | yes | 56, 4, 0 | 56, 4, 0 |
| confluence | yes | 56, 4, 0 | 60, 0, 0 |
| distribyted | yes | 60, 0, 0 | 60, 0, 0 |
| BitPlay | yes | 58, 2, 0 | 59, 1, 0 |
| Torrest | yes | 60, 0, 0 | 60, 0, 0 |
| Elementum | yes | 60, 0, 0 | 60, 0, 0 |
| Tribler | yes | 48, 0, 0 | 48, 0, 0 |
| webtor | yes | 60, 0, 0 | 60, 0, 0 |
| distribyted, 1 s pause | yes | 29, 4, 3 | 35, 1, 0 |

### Where spectre-lt is behind: 72

**spectre-lt against TorrServer** (18)

- home line, 1 MiB pieces, start, first 64 KiB, median: 0.37 against 0.27 s
- home line, 1 MiB pieces, start, first 64 KiB, slowest tenth: 0.43 against 0.35 s
- home line, 4 MiB pieces, start, first 64 KiB, median: 1.02 against 0.31 s
- home line, 4 MiB pieces, start, first 64 KiB, slowest tenth: 1.04 against 0.36 s
- home line, 4 MiB pieces, start, first 1 MiB, median: 1.02 against 0.48 s
- home line, 4 MiB pieces, start, first 1 MiB, slowest tenth: 1.04 against 0.82 s
- home line, 4 MiB pieces, jump, first 64 KiB, median: 1.01 against 0.93 s
- home line, 16 MiB pieces, start, first 64 KiB, median: 3.70 against 0.31 s
- home line, 16 MiB pieces, start, first 64 KiB, slowest tenth: 3.72 against 0.35 s
- home line, 16 MiB pieces, start, first 1 MiB, median: 3.70 against 0.63 s
- home line, 16 MiB pieces, start, first 1 MiB, slowest tenth: 3.72 against 0.82 s
- home line, 16 MiB pieces, start, first 4 MiB, median: 3.70 against 1.51 s
- home line, 16 MiB pieces, start, first 4 MiB, slowest tenth: 3.72 against 1.97 s
- home line, 16 MiB pieces, jump, first 64 KiB, median: 3.59 against 1.92 s
- home line, 16 MiB pieces, jump, first 64 KiB, slowest tenth: 3.62 against 3.34 s
- home line, 16 MiB pieces, jump, first 1 MiB, median: 3.59 against 2.40 s
- home line, 16 MiB pieces, jump, first 4 MiB, median: 3.59 against 3.24 s
- home line, 16 MiB pieces, jump, first 4 MiB, slowest tenth: 7.12 against 4.52 s

**spectre-lt against TorrServer streaming** (17)

- home line, 1 MiB pieces, start, first 64 KiB, median: 0.37 against 0.16 s
- home line, 4 MiB pieces, start, first 64 KiB, median: 1.02 against 0.16 s
- home line, 4 MiB pieces, start, first 64 KiB, slowest tenth: 1.04 against 0.35 s
- home line, 4 MiB pieces, start, first 1 MiB, median: 1.02 against 0.51 s
- home line, 4 MiB pieces, start, first 1 MiB, slowest tenth: 1.04 against 0.84 s
- home line, 4 MiB pieces, jump, first 64 KiB, median: 1.01 against 0.89 s
- home line, 16 MiB pieces, start, first 64 KiB, median: 3.70 against 0.32 s
- home line, 16 MiB pieces, start, first 64 KiB, slowest tenth: 3.72 against 0.35 s
- home line, 16 MiB pieces, start, first 1 MiB, median: 3.70 against 0.60 s
- home line, 16 MiB pieces, start, first 1 MiB, slowest tenth: 3.72 against 0.69 s
- home line, 16 MiB pieces, start, first 4 MiB, median: 3.70 against 1.29 s
- home line, 16 MiB pieces, start, first 4 MiB, slowest tenth: 3.72 against 1.87 s
- home line, 16 MiB pieces, jump, first 64 KiB, median: 3.59 against 1.96 s
- home line, 16 MiB pieces, jump, first 64 KiB, slowest tenth: 3.62 against 3.35 s
- home line, 16 MiB pieces, jump, first 1 MiB, median: 3.59 against 2.26 s
- home line, 16 MiB pieces, jump, first 4 MiB, median: 3.59 against 2.99 s
- home line, 16 MiB pieces, jump, first 4 MiB, slowest tenth: 7.12 against 4.66 s

**spectre-lt against Stremio** (16)

- home line, 4 MiB pieces, start, first 64 KiB, median: 1.02 against 0.42 s
- home line, 4 MiB pieces, start, first 64 KiB, slowest tenth: 1.04 against 0.46 s
- home line, 4 MiB pieces, start, first 1 MiB, median: 1.02 against 0.65 s
- home line, 4 MiB pieces, start, first 1 MiB, slowest tenth: 1.04 against 0.69 s
- home line, 16 MiB pieces, start, first 64 KiB, median: 3.70 against 0.45 s
- home line, 16 MiB pieces, start, first 64 KiB, slowest tenth: 3.72 against 0.51 s
- home line, 16 MiB pieces, start, first 1 MiB, median: 3.70 against 0.65 s
- home line, 16 MiB pieces, start, first 1 MiB, slowest tenth: 3.72 against 0.73 s
- home line, 16 MiB pieces, start, first 4 MiB, median: 3.70 against 2.08 s
- home line, 16 MiB pieces, start, first 4 MiB, slowest tenth: 3.72 against 2.09 s
- home line, 16 MiB pieces, jump, first 64 KiB, median: 3.59 against 1.21 s
- home line, 16 MiB pieces, jump, first 64 KiB, slowest tenth: 3.62 against 1.47 s
- home line, 16 MiB pieces, jump, first 1 MiB, median: 3.59 against 1.43 s
- home line, 16 MiB pieces, jump, first 1 MiB, slowest tenth: 3.62 against 1.62 s
- home line, 16 MiB pieces, jump, first 4 MiB, median: 3.59 against 2.34 s
- home line, 16 MiB pieces, jump, first 4 MiB, slowest tenth: 7.12 against 2.57 s

**spectre-lt against Stremio ultra fast** (17)

- home line, 4 MiB pieces, start, first 64 KiB, median: 1.02 against 0.40 s
- home line, 4 MiB pieces, start, first 64 KiB, slowest tenth: 1.04 against 0.41 s
- home line, 4 MiB pieces, start, first 1 MiB, median: 1.02 against 0.63 s
- home line, 4 MiB pieces, start, first 1 MiB, slowest tenth: 1.04 against 0.70 s
- home line, 4 MiB pieces, jump, first 1 MiB, slowest tenth: 1.82 against 1.54 s
- home line, 16 MiB pieces, start, first 64 KiB, median: 3.70 against 0.44 s
- home line, 16 MiB pieces, start, first 64 KiB, slowest tenth: 3.72 against 0.51 s
- home line, 16 MiB pieces, start, first 1 MiB, median: 3.70 against 0.64 s
- home line, 16 MiB pieces, start, first 1 MiB, slowest tenth: 3.72 against 0.68 s
- home line, 16 MiB pieces, start, first 4 MiB, median: 3.70 against 2.08 s
- home line, 16 MiB pieces, start, first 4 MiB, slowest tenth: 3.72 against 2.09 s
- home line, 16 MiB pieces, jump, first 64 KiB, median: 3.59 against 1.26 s
- home line, 16 MiB pieces, jump, first 64 KiB, slowest tenth: 3.62 against 1.37 s
- home line, 16 MiB pieces, jump, first 1 MiB, median: 3.59 against 1.52 s
- home line, 16 MiB pieces, jump, first 1 MiB, slowest tenth: 3.62 against 1.53 s
- home line, 16 MiB pieces, jump, first 4 MiB, median: 3.59 against 2.20 s
- home line, 16 MiB pieces, jump, first 4 MiB, slowest tenth: 7.12 against 2.22 s

**spectre-lt against seedpipe** (1)

- real peers, start, first 64 KiB, median: 1.41 against 0.85 s

**spectre-lt against distribyted, 1 s pause** (3)

- peers that come and go, jump, first 64 KiB, median: 0.26 against 0.21 s
- home line, 1 MiB pieces, jump, first 64 KiB, median: 0.50 against 0.34 s
- home line, 1 MiB pieces, jump, first 1 MiB, slowest tenth: 0.78 against 0.71 s

<details><summary>Where spectre-lt is level: 82</summary>

**spectre-lt against TorrServer** (12)

- real peers, start, first 64 KiB, median: 1.41 against 1.10 s
- real peers, start, first 64 KiB, slowest tenth: 2.22 against 5.39 s
- real peers, start, first 1 MiB, median: 1.42 against 1.73 s
- real peers, start, first 4 MiB, median: 2.21 against 2.93 s
- real peers, jump, first 64 KiB, median: 0.41 against 0.37 s
- real peers, jump, first 64 KiB, slowest tenth: 0.66 against 0.63 s
- peers that come and go, start, first 64 KiB, median: 0.26 against 0.24 s
- peers that come and go, start, first 64 KiB, slowest tenth: 0.26 against 0.39 s
- home line, 1 MiB pieces, jump, first 64 KiB, median: 0.58 against 0.56 s
- home line, 1 MiB pieces, jump, first 64 KiB, slowest tenth: 0.71 against 0.73 s
- home line, 4 MiB pieces, jump, first 1 MiB, slowest tenth: 1.82 against 1.61 s
- home line, 4 MiB pieces, jump, first 4 MiB, median: 1.92 against 1.92 s

**spectre-lt against TorrServer streaming** (15)

- real peers, start, first 64 KiB, median: 1.41 against 0.95 s
- real peers, start, first 64 KiB, slowest tenth: 2.22 against 2.42 s
- real peers, start, first 1 MiB, median: 1.42 against 1.72 s
- real peers, start, first 1 MiB, slowest tenth: 2.22 against 3.59 s
- real peers, start, first 4 MiB, median: 2.21 against 2.52 s
- real peers, start, first 4 MiB, slowest tenth: 3.17 against 4.93 s
- real peers, jump, first 64 KiB, median: 0.41 against 0.39 s
- real peers, jump, first 64 KiB, slowest tenth: 0.66 against 0.67 s
- peers that come and go, start, first 64 KiB, median: 0.26 against 0.24 s
- peers that come and go, start, first 64 KiB, slowest tenth: 0.26 against 0.42 s
- home line, 1 MiB pieces, start, first 64 KiB, slowest tenth: 0.43 against 0.38 s
- home line, 1 MiB pieces, jump, first 64 KiB, median: 0.58 against 0.57 s
- home line, 4 MiB pieces, jump, first 64 KiB, slowest tenth: 1.17 against 1.23 s
- home line, 4 MiB pieces, jump, first 1 MiB, slowest tenth: 1.82 against 1.64 s
- home line, 4 MiB pieces, jump, first 4 MiB, median: 1.92 against 1.91 s

**spectre-lt against Stremio** (2)

- home line, 1 MiB pieces, start, first 64 KiB, slowest tenth: 0.43 against 0.49 s
- home line, 4 MiB pieces, jump, first 1 MiB, slowest tenth: 1.82 against 1.83 s

**spectre-lt against Stremio ultra fast** (1)

- home line, 1 MiB pieces, start, first 64 KiB, slowest tenth: 0.43 against 0.45 s

**spectre-lt against seedpipe** (5)

- real peers, start, first 64 KiB, slowest tenth: 2.22 against 1.50 s
- real peers, start, first 1 MiB, median: 1.42 against 1.11 s
- real peers, start, first 1 MiB, slowest tenth: 2.22 against 1.63 s
- real peers, start, first 4 MiB, median: 2.21 against 1.94 s
- real peers, start, first 4 MiB, slowest tenth: 3.17 against 2.59 s

**spectre-lt against peerflix** (2)

- real peers, start, first 64 KiB, median: 1.41 against 1.70 s
- real peers, start, first 64 KiB, slowest tenth: 2.22 against 2.58 s

**spectre-lt against rqbit** (4)

- real peers, start, first 64 KiB, median: 1.41 against 0.82 s
- real peers, start, first 64 KiB, slowest tenth: 2.22 against 2.38 s
- real peers, start, first 1 MiB, median: 1.42 against 1.76 s
- peers that come and go, start, first 64 KiB, median: 0.26 against 0.26 s

**spectre-lt against confluence** (4)

- real peers, jump, first 64 KiB, median: 0.41 against 0.47 s
- real peers, jump, first 64 KiB, slowest tenth: 0.66 against 0.77 s
- peers that come and go, jump, first 64 KiB, median: 0.37 against 0.39 s
- home line, 1 MiB pieces, jump, first 64 KiB, median: 0.58 against 0.59 s

**spectre-lt against BitPlay** (2)

- peers that come and go, jump, first 64 KiB, median: 0.37 against 0.32 s
- home line, 1 MiB pieces, jump, first 64 KiB, median: 0.58 against 0.56 s

**spectre-lt against distribyted, 1 s pause** (4)

- peers that come and go, start, first 64 KiB, slowest tenth: 0.66 against 0.53 s
- peers that come and go, jump, first 64 KiB, slowest tenth: 0.44 against 0.42 s
- home line, 1 MiB pieces, jump, first 64 KiB, slowest tenth: 0.70 against 0.68 s
- home line, 1 MiB pieces, jump, first 1 MiB, median: 0.67 against 0.69 s

**spectre-lt unverified against TorrServer** (9)

- real peers, start, first 64 KiB, median: 1.04 against 1.10 s
- real peers, start, first 64 KiB, slowest tenth: 2.04 against 5.39 s
- real peers, start, first 1 MiB, median: 1.43 against 1.73 s
- real peers, start, first 4 MiB, median: 2.32 against 2.93 s
- real peers, jump, first 64 KiB, median: 0.29 against 0.37 s
- peers that come and go, start, first 64 KiB, median: 0.23 against 0.24 s
- peers that come and go, start, first 64 KiB, slowest tenth: 0.24 against 0.39 s
- home line, 1 MiB pieces, start, first 64 KiB, median: 0.20 against 0.27 s
- home line, 4 MiB pieces, start, first 64 KiB, median: 0.20 against 0.31 s

**spectre-lt unverified against TorrServer streaming** (10)

- real peers, start, first 64 KiB, median: 1.04 against 0.95 s
- real peers, start, first 64 KiB, slowest tenth: 2.04 against 2.42 s
- real peers, start, first 1 MiB, median: 1.43 against 1.72 s
- real peers, start, first 4 MiB, median: 2.32 against 2.52 s
- real peers, start, first 4 MiB, slowest tenth: 3.20 against 4.93 s
- peers that come and go, start, first 64 KiB, median: 0.23 against 0.24 s
- peers that come and go, start, first 64 KiB, slowest tenth: 0.24 against 0.42 s
- home line, 1 MiB pieces, start, first 64 KiB, median: 0.20 against 0.16 s
- home line, 4 MiB pieces, start, first 64 KiB, median: 0.20 against 0.16 s
- home line, 16 MiB pieces, start, first 64 KiB, median: 0.20 against 0.32 s

**spectre-lt unverified against seedpipe** (6)

- real peers, start, first 64 KiB, median: 1.04 against 0.85 s
- real peers, start, first 64 KiB, slowest tenth: 2.04 against 1.50 s
- real peers, start, first 1 MiB, median: 1.43 against 1.11 s
- real peers, start, first 1 MiB, slowest tenth: 2.14 against 1.63 s
- real peers, start, first 4 MiB, median: 2.32 against 1.94 s
- real peers, start, first 4 MiB, slowest tenth: 3.20 against 2.59 s

**spectre-lt unverified against rqbit** (4)

- real peers, start, first 64 KiB, median: 1.04 against 0.82 s
- real peers, start, first 64 KiB, slowest tenth: 2.04 against 2.38 s
- real peers, start, first 1 MiB, median: 1.43 against 1.76 s
- peers that come and go, start, first 64 KiB, median: 0.23 against 0.26 s

**spectre-lt unverified against BitPlay** (1)

- peers that come and go, jump, first 64 KiB, median: 0.24 against 0.32 s

**spectre-lt unverified against distribyted, 1 s pause** (1)

- peers that come and go, start, first 64 KiB, slowest tenth: 0.51 against 0.53 s

</details>

## Failures

Reads that did not get their 4 MiB within 60 seconds. After a start without any data no jump was tried, and its five jumps count as failed in the tables.

- stream-server, real peers: 1 start with the first MiB but not all four, 1 jump with the first MiB but not all four
- rqbit, real peers: 28 jumps with no data at all, 32 jumps with 64 KiB but not the first MiB, 4 starts with the first MiB but not all four, 4 jumps with the first MiB but not all four, 1 start with 64 KiB but not the first MiB
- distribyted, real peers: 36 jumps with no data at all
- rqbit, peers that come and go: 1 start with the first MiB but not all four, 2 jumps with the first MiB but not all four, 1 jump with 64 KiB but not the first MiB
- distribyted, peers that come and go: 31 jumps with no data at all
- Tribler, peers that come and go: 1 start with no data at all
- distribyted, home line, 1 MiB pieces: 20 jumps with no data at all
- Tribler, home line, 1 MiB pieces: 1 jump with no data at all
- stream-server, home line, 4 MiB pieces: 12 jumps with no data at all, 1 jump with the first MiB but not all four
- distribyted, home line, 4 MiB pieces: 7 jumps with no data at all
- Tribler, home line, 4 MiB pieces: 1 jump with no data at all
- stream-server, home line, 16 MiB pieces: 20 jumps with no data at all, 4 jumps with the first MiB but not all four, 1 start with no data at all
- rqbit, home line, 16 MiB pieces: 12 jumps with no data at all, 4 jumps with the first MiB but not all four
- Tribler, home line, 16 MiB pieces: 1 start with no data at all

## The programs

| Program | Version | Released | Licence | Checks a piece before it hands it over | Note |
| --- | --- | --- | --- | --- | --- |
| spectre-lt | 0.5.0 | 2026-12-23 | MIT | yes | default settings |
| spectre-lt unverified | 0.5.0 | 2026-12-23 | MIT | no | `--unverified` |
| TorrServer | MatriX.152 | 2026-11-27 | GPL-3.0 | no |  |
| TorrServer streaming | MatriX.152 | 2026-11-27 | GPL-3.0 | no | the preset "streaming" of its makers |
| Stremio | server 4.24.0 | 2026-12-17 | closed | no | the server of the desktop app and of the Docker image, with the Node.js of that image |
| Stremio ultra fast | server 4.24.0 | 2026-12-17 | closed | no | the profile "ultra fast" from the settings of the app |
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
| Elementum | 0.1.120 | 2026-12-13 | MIT | yes | gives out the address only after it has buffered |
| Tribler | 8.4.3 | 2026-06-18 | GPL-3.0 | yes | without its anonymous network, which it uses by default |
| webtor | self-hosted 2.2.3 | 2026-11-26 | MIT | yes | the address that its add-on for Stremio gives to the player |

### How each one was started, and what was changed

| Program | How it was started | How the film was added and read | Changed from the defaults, and why | Not measured in |
| --- | --- | --- | --- | --- |
| spectre-lt | `python3 -m spectre_lt.daemon` and `python3 -m spectre_lt.stream --port 8765` | `claim` with the .torrent, `/stream/<hash>/0` | nothing | |
| spectre-lt unverified | the same with `--unverified` | the same | `--unverified`, its option to hand over data before the check | |
| TorrServer | `TorrServer --ip 127.0.0.1 --port 8090 --path <folder>` | `POST /torrent/upload`, `/stream/<name>?link=<hash>&index=1&play` | nothing | |
| TorrServer streaming | the same | the same | its own preset "streaming" (`server/tgbot/admin_preset.go`): `CacheSize` 256 MiB, `PreloadCache` 75, `ReaderReadAHead` 95, `ConnectionsLimit` 50, `ResponsiveMode` on | |
| Stremio | `node server.js` with `NO_CORS=1 CASTING_DISABLED=1`, as its Docker image starts it | `POST /create` with the .torrent, `/<hash>/0` | nothing | |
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
| webtor | its image `ghcr.io/webtor-io/self-hosted:2.2.3` with podman | `POST /api/v1/resource` with the .torrent, then the address of the export "download", which its Stremio add-on uses as well | in the lab `ALLOW_LOCAL_NETWORKS=true`, because the tracker is in a local network | |

"Nothing" means the defaults. Addresses, ports and folders were set where a program needs them, so that it listens on the local address only and writes into a folder of its own. We looked for settings that the makers offer for streaming and found one for TorrServer and one for Stremio. Both are measured as rows of their own.

## How it is measured

- **The same for every program.** Its daemon is started, if it has one, and runs for 10 seconds in the lab and 30 seconds with real peers. Then the clock starts, the torrent is added, and the film is read from the program's own HTTP address like a player does: ask for everything from one place on, take 4 MiB, hang up. Then five jumps to places that are not there yet, one right after the other. For a program without a daemon the same time passes before its command is started, and starting it is part of its start.
- An address that is not there yet, or an error, is asked again 20 times a second. A connection that ends early is taken up again where it ended.
- All programs run in turn on the same machine and line, in a new random order each round. Each one starts in an empty folder.
- Between two programs every peer in the lab drops the connections of the last one. Before we did that, WebTorrent sometimes started half a minute late, but only after two programs that had left connections open.
- The bytes that arrived are compared with the film, up to the 4 MiB.
- **Simulated home line:** the lab of `benchmarks/swarm`, 40 Mbit/s with 100 ms of buffer and fourteen peers. The torrent is a public one here, because some programs take magnet links only, and peers give no metadata for private torrents. There is no internet and so no DHT.
- **Real peers:** the Ubuntu 26.04 desktop image, behind a line of 40 Mbit/s with 100 ms of buffer.
- Only legal files, only GitHub's machines (Ubuntu 26.04, 4 threads).

What the figures do not show:

- A start includes all that a program needs to begin: starting a command (webtorrent-cli, peerflix), fetching the metadata for a magnet link (distribyted, BitPlay), buffering first (Elementum).
- The time to the picture is a little longer, because a player reads the index of the film as well.
- It is one public torrent on one day. Another one or another line can give another order.

## Why some are slow

We looked at the log and at the code of each program with a surprisingly bad result. This is how they work:

- **rqbit** gives a whole piece to one peer. Another one takes it over only after ten times as long as that peer usually needs, or three times when there is nothing else to do. A slow peer can so hold the piece that the viewer is waiting for.
- **Torrest** asks for the next 1 % of the film at once, 17 MiB in the lab and 62 MiB of the Ubuntu image. The first part arrives together with the rest.
- **stream-server** asks for up to 32 pieces at once after a jump and downloads the rest of the film beside them.
- **rivulet-engine** loads the end of the film at the same time as the start, and the rest of the film beside the reader.
- **Tribler** loads the first 5 MiB and the last MiB before it gives out anything, and looks once a second whether data is there.
- **Elementum** buffers before it gives out the address.
- **distribyted** has one reader for all requests of a film. When a player hangs up and asks for another place at once, closing the old request can close the new one too, and that one never gets an answer. With a second in between it always worked. A small table of its own shows that, and spectre-lt gets the same second there.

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

The start is where the page above says least: 16 viewings with each program, and one torrent. So on 2026-12-24 we measured more of them, with the code that became 0.5.2. All rows of a table took turns on the same machines, with real peers and a line of 40 Mbit/s. **Median / slowest tenth**, in seconds. The tables above are not repeated with 0.5.2.

### Ubuntu 26.04 desktop image, 256 KiB pieces, 16 machines

| Program | starts | Start, 64 KiB | Start, 1 MiB | Start, 4 MiB | Jump, 64 KiB | Jump, 1 MiB | Jump, 4 MiB | failed starts | wrong reads |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| spectre-lt 0.5.2 | 80 | 0.73 / 1.14 | 0.89 / 1.24 | 1.66 / 2.09 | 0.38 / 0.59 | 0.60 / 0.81 | 1.30 / 1.50 | 0 | 0 |
| spectre-lt 0.5.2 unverified | 80 | 0.73 / 1.27 | 0.98 / 1.50 | 1.78 / 2.38 | 0.29 / 0.45 | 0.58 / 0.78 | 1.26 / 1.47 | 0 | 0 |
| spectre-lt 0.5.1 | 80 | 1.02 / 1.69 | 1.26 / 1.92 | 2.04 / 3.05 | 0.40 / 0.62 | 0.59 / 0.83 | 1.31 / 1.50 | 1 | 0 |
| spectre-lt 0.5.1 unverified | 80 | 0.99 / 1.83 | 1.18 / 1.99 | 2.03 / 2.86 | 0.28 / 0.45 | 0.57 / 0.79 | 1.27 / 1.45 | 0 | 0 |
| seedpipe | 80 | 0.82 / 1.56 | 1.21 / 2.55 | 1.80 / 3.74 | 1.59 / 4.07 | 3.82 / 5.10 | 5.34 / 6.73 | 0 | 0 |

- **Start.** Seedpipe also checks first. In the slowest tenth 0.5.2 with its default settings has the first MiB well before it, after 1.24 s against 2.55 s (0.69 to 1.57 s apart). In the median it is 0.89 s against 1.21 s, at the edge of the noise. The first 64 KiB are level in the median. In the tables above seedpipe was ahead of 0.5.0 there.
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

The raw data is in `others/runs`, one folder for each machine with `others.json` and the versions with their checksums. These two commands print the tables and the list above from it:

```bash
python3 benchmarks/others/tables.py benchmarks/others/runs/*/others.json
python3 benchmarks/others/compare.py benchmarks/others/runs/*/others.json    # needs numpy
```

The scripts are in `others`. To measure again, on a GitHub machine or on your own Ubuntu with what RESULTS.md asks for, and Go, Node.js and podman for all of the programs:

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

The runs on GitHub, all of them on v0.5.0 (be3436b):

| Scene | Machines | Rounds on each | Run |
| --- | ---: | ---: | --- |
| Real peers | 4 | 4 | 51416025536 |
| Home line, peers that come and go | 3 | 4 | 51415944107 |
| Home line, 1 MiB pieces | 3 | 4 | 51415944107 |
| Home line, 4 MiB pieces | 3 | 4 | 51415944107 |
| Home line, 16 MiB pieces | 3 | 4 | 51416134805 |
| With a pause, in the lab | 1 for each of two scenes | 12 | 51427092831 |
| With a pause, real peers | 2 | 8 | 51431366713 |

In the run with a pause and peers that come and go, the machine had a slow disk: adding the film to spectre-lt took up to 0.45 s there instead of 0.01 s. That makes only spectre-lt look worse, and the figures are left as they are.

An earlier series on the same day is not used. In it some connections were left over from the program before, Elementum's session was not kept alive, and one of our scripts ran out of memory over a log file of distribyted, which writes gigabytes when a request gets stuck.
