# Which run the video shows

Written down and pushed before the first measurement. Nothing here is changed afterwards.

**Film.** Sintel (Blender Foundation, CC BY 3.0), the 1080p Matroska file of download.blender.org, 1,172,428,172 bytes, 10.6 Mbit/s.

**Line.** The lab of `benchmarks/swarm`, profile `home`: 40 Mbit/s with 100 ms of buffer, fourteen seeds.

**A run.** One program alone on the machine, in an empty folder. Its daemon runs for 10 s, then a player opens the film over the program's own HTTP address, reads the index, plays the first 8 s of the film in real time and jumps to one scene. It plays 9 s there. One jump for each run.

**Scenes.** The place of a scene within its piece decides how long some programs need, so five scenes are measured, spread over the piece (16 MiB pieces): 382.917 s at 0.12 of its piece, 339.333 s at 0.33, 322.208 s at 0.51, 698.375 s at 0.69, 380.542 s at 0.86. Each is a key frame, so no player has to decode its way to it.

**The scene that is shown** is 322.208 s, because it is the bright one that is nearest to the middle of its piece. It gets 5 runs of each program on each machine, the others 2 each. If the medians of the other scenes tell another story, the video or its text has to say so.

**Programs.** spectre-lt with --unverified ("fast mode"), spectre-lt with its default settings, TorrServer and Stremio with their default settings and with the settings for streaming that their makers offer. For TorrServer and for Stremio the video uses the setting with the smaller median for the shown scene and the 16 MiB pieces, so the better one for them.

**The figure** is the time from the jump until the first picture of the new scene is decoded.

**The run that is shown** is the median one of its program: all runs of the shown scene with 16 MiB pieces are sorted by the figure, a failed one counts as endless, and the one in the middle is taken. With an even number of runs it is the slower one of the two in the middle for spectre-lt and the faster one for the others. Runs with equal figures: the one from the lower machine number, then the lower round. No run is left out for any reason except that the measuring itself broke, and then the whole machine is left out and named.

**The trial run** on one machine that shows whether the scripts work is not counted.

**If the difference is too small to see** (less than 0.3 s between the medians of the shown programs), no video is made of it and that is reported instead.
