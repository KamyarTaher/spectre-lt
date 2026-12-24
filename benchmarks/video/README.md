# The video: one jump in three programs

It shows the same jump to a scene that is not downloaded yet, in spectre-lt 0.5.2 (`--unverified`), Stremio (server 4.24.0) and TorrServer (MatriX.152), each with a clock until its picture appears. Measured on 2026-12-24. The figures of all programs on five networks are in [OTHER-TOOLS.md](../OTHER-TOOLS.md).

| 16 MiB pieces, the scene shown | jumps | median | slowest tenth | checks first |
| --- | ---: | ---: | ---: | --- |
| spectre-lt unverified | 45 | 0.59 s | 0.67 s | no |
| Stremio, default settings | 45 | 1.71 s | 1.96 s | no |
| TorrServer, default settings | 45 | 2.64 s | 7.94 s | no |
| spectre-lt, default settings | 45 | 3.73 s | 3.78 s | yes |

With pieces of 1 MiB (25 jumps each): 0.62 s, Stremio 1.83 s ("ultra fast"), TorrServer 1.04 s, spectre-lt with its default settings 0.75 s. All scenes and settings: [medians.md](medians.md).

## How it was made

- **A run.** One program alone on a GitHub machine, behind the simulated home line of `benchmarks/swarm`: 40 Mbit/s, fourteen complete peers, all of them libtorrent. A player ([jump.py](jump.py), on ffmpeg's libraries) opens the film over the program's own address, plays 8 seconds in real time and jumps once. It notes for every picture which one it is, when it was decoded and when it was shown. 1,092 runs on 14 machines, the programs in a new random order each round. No run failed, and every picture was the one of the film.
- **The film.** Sintel, 1080p, 1.17 GB. It was packed into pieces of 16 MiB and of 1 MiB for this test.
- **The runs shown.** For each program the one in the middle of its 45, by a rule that was written down before the first measurement ([SELECTION.md](SELECTION.md)). For TorrServer and Stremio we took the better one of two settings.
- **The video** ([build.py](build.py)) is not a screen recording. Its pictures are taken from the film file and stand there for as long as the log says. The waiting picture, the clocks and the bars are drawn. Nothing is cut or sped up from 2 seconds before the jump to 8 seconds after it.

## What one should know

- **One thing was changed after measuring.** At the jump our player waits for a read that is under way, where a real player breaks it off. That cost Stremio 0.09 s in the median and up to 0.32 s, spectre-lt 0.002 s. The time had been noted for each run, and [analyze.py](analyze.py) takes it off for every program. Without that Stremio's median would be 1.83 s. The others change by less than 0.01 s with pieces of 16 MiB.
- **The scene matters.** Where it lies in its piece decides how long TorrServer needs: between 1.28 and 3.87 s in the median. The scene shown is near the middle. In one of the four others TorrServer was before Stremio. spectre-lt unverified was first in all five.
- **Large pieces make the largest difference to TorrServer.** With real peers and pieces of 256 KiB the first MiB after a jump takes it 0.85 s, spectre-lt 0.53 s unverified and 0.59 s with its default settings.
- After its first picture Stremio often stands still for a moment, 0.32 s in the median of the longest stops. The clock does not count that.
- The preset "performance" of TorrServer and the profile "fast" of Stremio were not measured here. In [OTHER-TOOLS.md](../OTHER-TOOLS.md#two-more-settings-on-machines-of-their-own) they change little.

## The data

`runs.tar.xz` holds the logs of all runs. This prints the medians and picks the runs that are shown:

```bash
tar -xJf runs.tar.xz && python3 analyze.py run
```

The run on GitHub is 51577444244. The film is on [durian.blender.org](https://durian.blender.org/download/).

Sintel, © copyright Blender Foundation | durian.blender.org, [CC BY 3.0](https://creativecommons.org/licenses/by/3.0/).
