# spectre-lt

A standalone BitTorrent daemon and Python library on `libtorrent` 2.0 or 2.1, built for instant-start, random-seek streaming. Feed it a `.torrent` file or magnet URI and read a SHA-1-verified seekable byte stream over a Unix domain socket or local `127.0.0.1` HTTP Range bridge.

**Requirements:** Python >= 3.10. Client modules (`spectre_lt.config`, `spectre_lt.ledger`, `spectre_lt.stream`, `spectre_lt.torrent_id`) use only the Python standard library; libtorrent 2.0 or 2.1 with its Python bindings is required only by the daemon process (`spectre-lt`).

`spectre-lt` contains no media catalog, no metadata scraper, and no indexer integration.

[Spectre TV](https://github.com/KamyarTaher/spectre-tv) is a television interface that uses it: one setting plays a video on an LG TV, a Mac or in a browser while it downloads.

## 0.6.6

**Verified pieces stay readable while the daemon restarts.** `LtPieceFile` no longer drops its open file descriptor or verified disk map on a transient RPC failure; once the daemon answers again, permissions and the file descriptor refresh cleanly.

- `add_manual` now adds torrents paused until the ledger row and handle map entry exist, matching `claim` and `import_torrent` so early tracker or completion alerts are never dropped; `import_torrent` also persists the requested pause flag to fastresume in both directions.
- Initial SQLite schema and WAL setup is serialized across processes with a `schema` file lock, preventing `database is locked` races when multiple processes start on a new database.
- `Config` adds `kill_switch` (`SPECTRE_LT_KILL_SWITCH`), `wifi_connections` (`SPECTRE_LT_WIFI_CONNECTIONS`), and `wifi_torrent_connections` (`SPECTRE_LT_WIFI_TORRENT_CONNECTIONS`), keeping the previous defaults (`true`, `180`, `40`).

## 0.6.5

**Two clients that add the same film at the same moment now share one torrent.** Whoever arrives second waits its turn and finds the entry the first one made, instead of creating a second object or deleting the ledger row of the other.

- An addition that fails after entering libtorrent leaves the session cleanly, together with its fastresume file, without touching a row that existed before.
- Hybrid v1+v2 torrents are recognised under each of their hashes, including once a magnet link receives its metadata; claiming a `.torrent` upgrades a waiting magnet in place while keeping its trackers and web seeds.
- Claims wait for a stopping torrent to finish leaving, wake promptly on shutdown, and refuse to overwrite or take over a replaced `CLAIMED` row.

## 0.6.4

**A torrent that is added while another client removes the same one is kept.** `add_manual` and `import_torrent` write its row first and start it after that. A removal in between deleted the row: the torrent ran on, and was gone after the next start.

- A removal looks for the torrent once more before it deletes the row. A film that is just being claimed could lose its row there too.
- A magnet link that is given up while it is being claimed no longer runs on without a row.

## 0.6.3

**A film whose peers only the DHT knows no longer hangs at the start.** The tracker of the Ubuntu image, for example, names a single peer, so all others have to come from the DHT. Now and then the engine knew only nodes of the DHT that lead nowhere, and asked those again and again. While a reader waits for data, it now asks the four public entry servers for nodes next to the film and goes on from there. On 40 machines, in turns with 0.6.2, 10 of 2,836 starts got nothing within two minutes before, and none of 2,836 with the repair. All other starts take as long as before. The code was reviewed and tightened after that. A shorter run with the final version, 348 starts of each on 12 machines, met no such start in either and was no slower.

The entry servers so learn the hash of a public film and your address when nothing has come within half a second. This is never done for a private torrent, with the DHT switched off, with a proxy, I2P or anonymous mode, or when the engine is told to use one network address or card only, such as that of a VPN.

- A magnet link that still waits for an answer is no longer lost when the daemon is killed. It could not be opened again after that.
- Two clients that remove the same film at the same moment no longer get in each other's way, nor in that of somebody who opens it again.
- A film that is removed while a reader waits no longer leaves an error in the log. A piece that fails its check leaves a line there, once.

## 0.6.2

**A tracker that works no longer counts as broken when you only want some files of a torrent.** That was so for each season of which you watch one episode. Only the state that `torrent_trackers` reports was wrong: the tracker was asked and answered as usual.

The second tracker of a torrent whose first one works is now "not contacted yet" and no longer "not working".

## 0.6.1

**Magnet links open that did not before.** The engine only asked the trackers of a link. When they were down or knew nobody, or when the link named none, it gave up after 30 seconds. Now it asks the DHT after three seconds, and at once without a tracker. On ten machines the links of the Ubuntu, Debian and Arch images failed 117 of 120 times with 0.6.0 and never with this version. A link whose tracker address holds a key [stays off the DHT](#2-stream-an-openly-licensed-torrent-via-the-local-http-range-bridge).

**Who names no file gets the film.** Before, it was the first file of the torrent, often a subtitle. An address or a reader without a file number opens the film that was claimed.

- After a restart, a film from a magnet link no longer brings the first file of its torrent along.
- An episode that is fetched ahead no longer takes the place of the one that is watched after a restart.
- A magnet link added by hand could stay without its metadata for good.

## 0.6.0

**The [native scheduler](#native-scheduler-recommended) works with libtorrent 2.1**, so also on Arch, Alpine 3.25 and with Homebrew on Linux. [Installation](#linux) names the packages for each system. Between 2.0 and 2.1 we [measured no difference](benchmarks/RESULTS.md#libtorrent-21-beside-20) that a viewer would notice.

**`pip install libtorrent` gives 2.1 by now**, and the engine did not get along with it before, with or without the scheduler. If you use that one, update:

- A film that was paused stayed paused when somebody opened it.
- A magnet link lost its trackers and web seeds, and did not find them again after a restart.
- [Unverified reads](#4-unverified-reads-opt-in-faster-seeks) waited for whole pieces.
- The state of the trackers and the seeding time were empty.

**Magnet links open where TCP does not get through**, as in Docker on a Mac. The engine did not try uTP while it waited for the metadata, and most links failed there after 30 seconds.

With 2.0 films otherwise play as with 0.5.3. With both, a tracker that answers at one of your addresses no longer counts as broken because another address cannot reach it. The daemon now says in its log when it cannot look after a torrent. Before, it kept that to itself.

After the update, run `python3 -m spectre_lt.build_native` again.

## 0.5.3

**If you followed the installation below with 0.5.0 to 0.5.2, `spectre-lt` probably runs without the [native scheduler](#native-scheduler-recommended).** `python3 -m spectre_lt.build_native` built it for the package in the folder of the source code, but the command `spectre-lt` starts the installed one. It now builds it for both. The Docker image was not affected.

Install the new version, run `python3 -m spectre_lt.build_native` again and restart the daemon. Its log then says `Native scheduler in use`. Nothing else has changed.

## 0.5.2

**A film with real peers starts sooner**, with the [native scheduler](#native-scheduler-recommended). In turns with 0.5.1 the first MiB of the Ubuntu image came after 0.90 s instead of 1.19 s, and in the slowest tenth of the starts after 1.30 s instead of 1.98 s (152 starts per version, with default settings). Jumps take about as long as before. On a simulated home line, where every peer is known from the beginning, nothing changed.

- Every address that a tracker or the DHT names is dialled at once. libtorrent stopped when one of them had refused, and went on up to a second later.
- The first messages to a new peer leave at once. Before, they waited twice for the next tick of the upload limit.
- A public torrent asks [all the trackers it names](#which-trackers-are-asked) at once, no longer one after the other. With seven trackers the first MiB came after 0.72 s instead of 1.26 s (88 starts each). Private torrents announce as before.
- In [unverified reads](#4-unverified-reads-opt-in-faster-seeks), a block of zeros no longer waits for its hash when a second peer sends the same. The Linux Mint image begins with such blocks: its first MiB came after 0.72 s instead of 1.49 s (72 starts each).
- Unverified reads no longer return a block that its peer has broken off in the middle. Before, about one read of 4 MiB in 1,700 did so with the Linux Mint image, now none of 8,775.

[All the figures](benchmarks/OTHER-TOOLS.md#052-and-051-with-more-starts), also beside seedpipe and TorrServer.

After the update, run `python3 -m spectre_lt.build_native` again. Until then the daemon works without the native scheduler, and says so in its log.

## 0.5.1

For [unverified reads](#4-unverified-reads-opt-in-faster-seeks) and the native scheduler:

- A block of 16 KiB that holds nothing but zeros waits for its hash. With 0.5.0, 31 of 8,304 unverified reads of a public swarm returned wrong bytes. Every wrong block was such a block, and on each machine they all came from one peer that sends zeros instead of the data. Verified reads, the default, wait for the hash anyway.
- A file that really holds such a block waits there too. The Ubuntu image begins with two of them, and its first 64 KiB came 0.1 s later than with 0.5.0. A film that begins with one waits for its whole first piece, as with verified reads. We found none in five films. Everything else we compared was as fast as before: the start from 1 MiB on, and all jumps, with real peers (225 viewings per version) and on a simulated home line (200).
- With the native scheduler, a block could pass for written that was not yet on the disk. On ext4, xfs, btrfs and tmpfs the engine noticed and waited for the hash.

After the update, run `python3 -m spectre_lt.build_native` again. Until then the daemon works without the native scheduler, and says so in its log.

## 0.5.0

**A picture sooner, at the start and after a jump.** An optional [native scheduler](#native-scheduler-recommended) asks for every block from the peer that delivers it first. With [unverified reads](#4-unverified-reads-opt-in-faster-seeks), a jump on a simulated home line takes about half a second, whatever the size of the pieces. 0.4.1 took 0.8 to 3.8 s. The [measurements](benchmarks/RESULTS.md) also show where another engine is faster, and there are [known limits](#known-limits-of-the-native-scheduler).

- A restart no longer reads and checks every finished film again.
- A tracker that refuses this client is named in `health` and gets another chance after a day.
- A file is found by its number where libtorrent has changed its name.
- The daemon gives back the memory that a burst has used.
- With `private_only`, the DHT stays off altogether.

`SPECTRE_LT_NATIVE_SCHEDULER=false` goes back to libtorrent's own picker.

## 0.4.1

A player that paces the session with `set_throttle` can give the limits back to the configuration with `"download_bps": null`.

## 0.4.0

Readers reconnect for up to 20 seconds after a socket failure. The daemon retries disk writes after 30 seconds and can rebuild a damaged resume file from stored torrent metadata. Subtitle reads leave the picture's cursor and deadlines alone. Reads are still verified by default.

## Why sequential download alone fails for random-seek playback

Enabling `sequential_download` in libtorrent gets linear playback from byte 0 working, but breaks down on real media containers and interactive seeking:

1. **EOF metadata starvation.** Matroska (`Cues`) and non-faststart MP4 (`moov`) put their seek index at the end of the file. Under `libtorrent 2.0` `sequential_download`, any piece with priority below `7` is still requested strictly in ascending piece-index order. Giving the last piece priority `5` or `6` leaves it queued behind every earlier piece in the file.
2. **Frontier stranding.** With libtorrent's default `whole_pieces_threshold`, peers prefer completing partial pieces elsewhere instead of finishing the single piece blocking the playback cursor.
3. **The `1 -> 4 -> 1 -> 4` seek flap.** Setting a deadline only on the single target piece at a seek offset gets that first piece quickly, then drops back to a wide 4-piece sequential window right when a VBR cluster spans into the next piece. The reader stalls again, re-triggers single-piece focus, and oscillates between 1-piece and 4-piece windows.
4. **Silent priority resets.** [Libtorrent's deadline implementation](https://github.com/arvidn/libtorrent/blob/RC_2_0/src/torrent.cpp#L4928-L5096) promotes deadline pieces to top priority and resets cancelled pieces to priority 1. The engine restores the intended lookahead priority after setting a deadline and reapplies priorities after a forced clear.
5. **Unverified sparse reads.** Reading the download file directly after a `piece_finished_alert` or partial write can return zero-filled sparse holes or stale bytes on multi-file boundary pieces shared between adjacent files.

## Real libtorrent engineering findings built into `spectre-lt`

### 1. Avoiding the `libtorrent 2.0` `mmap` RAM trap
`libtorrent 2.0` switched its default disk I/O backend to memory-mapped files (`mmap`). Streaming a 20 to 60 GiB file causes resident memory and OS page cache to balloon unboundedly on small Linux hosts, and prevents `posix_fadvise(POSIX_FADV_DONTNEED)` from reclaiming read pages.

`spectre-lt` configures:
- `mmap_file_size_cutoff = 4 * 1024 * 1024` (measured in 16 KiB blocks, i.e. 64 GiB) to disable `mmap` for ordinary media files.
- `disk_write_mode = 0` (`always_pwrite`) for predictable pwrite I/O.
- `POSIX_FADV_DONTNEED` immediately after SHA-1 disk verification when no active reader is attached, and on a rolling 32 MiB trailing window behind active `LtPieceFile` readers.

The daemon also fixes glibc's two limits for freed memory at 1 MiB, unless `MALLOC_TRIM_THRESHOLD_` or `MALLOC_MMAP_THRESHOLD_` is set. Left alone, glibc raises them with each larger block, up to 64 MiB, and what a burst has used stays with the process. After 160 viewings it held 34 MiB instead of 98.

### 2. Keeping block writes off the synchronous flush path on NVMe/SSD
Setting `disk_io_write_mode = enable_os_cache` keeps incoming block writes in the OS page cache instead of forcing synchronous flushes per piece. The independent SHA-1 verifier (`_verify_piece_disk`) then `pread`s the freshly written pages straight from hot cache before either the verifier (idle download) or the streaming reader (`LtPieceFile`) evicts them with `POSIX_FADV_DONTNEED`.

### 3. The native scheduler: every block from the peer that delivers it first
libtorrent's picker decides which peer is asked for which block, and Python has no say in it. Three of its habits cost a viewer time:
- It keeps a second or more of requests under way per peer. We found 1.5 to 8 MiB of them at the moment of a jump. They come first, and the last block a picture needs often waited a second in the queue of one peer.
- It gives a block to the first peer with room, however slow, and to peers it knows nothing of.
- It starts every piece at its first block. With 16 MiB pieces that is 8 MiB too much for an average jump, and nearly all of the last piece for an index of a few KiB.

`spectre_lt/_swarm.cpp` is an optional libtorrent plugin that sends the requests for a reader itself. The engine only tells it an order: what the reader is stopped at and what a picture needs after it, then the index of the file, the rest of the piece, and the pieces ahead. The plugin has one rule: **a block goes to the peer that would deliver it first.**
- It measures how long each peer takes per block, and asks it for a quarter of a second in advance, less when nobody waits, more when the peer is far away or sends in bursts. In the 50 ms after a reader has what it wanted it asks for nothing: many jump right then.
- A slow or far peer gets the first block that it delivers before the others would get to it, or none. A new peer first shows what it can do on a block nobody waits for.
- When everything a reader waits for is under way, a peer with nothing else to do takes over a block that it would have clearly sooner. That is not free: a cancel seldom reaches the other peer in time, and then the block comes twice. A peer that pauses for a moment is not late: that takes half a second of silence.
- A peer that refuses a request, chokes us, or answers later ones in its place, gets none for a second, then for 2, 4 and up to 16. The block goes to somebody else.
- A peer never has more requests in its queue than it takes. Those that were cancelled count until it has answered them, and for three seconds if it does not.
- After a jump it cancels what nobody wants any more and asks for the new position in the same moment. These messages leave at once. libtorrent's wait until the peer has confirmed the one before, up to a tenth of a second on a busy line, and for their share of the upload limit. What a new peer is told before the first request leaves at once too.
- An unverified reader starts in the middle of a piece. The part before it follows once the picture is there. Where it is stopped at a block that holds nothing but zeros, a second peer is asked, see [unverified reads](#4-unverified-reads-opt-in-faster-seeks).

Everything else stays with libtorrent: connections, choking, uploads, writing, hashing, and finding out who sent bad data. For that, a piece with a wrong hash is fetched again from one peer alone, while everything else goes on: from the fastest, where every failed attempt a peer had a part in counts as if it were four times slower. A peer that got blocks into two failed attempts without having been asked for them is disconnected when it sends the next one. The plugin also corrects two faults there. libtorrent counts up to 8 good pieces per peer in a field that ends at 7, and so banned its best peers after the next bad piece. And it dials the addresses it learns at once, up to an allowance, but as soon as one of them has refused, it wastes what is left of that: at a start hundreds of known addresses then waited up to a second. With the plugin each new address brings its own allowance while somebody reads. How many connections there may be stays the same, but while a film opens, other torrents may wait some seconds longer for new ones. A torrent that nobody reads behaves exactly as without it. When its last viewer leaves, libtorrent has each peer back as soon as nothing of ours is left in its queue. There are no deadlines, no landing windows and no recovery loop in this mode.

[Build it once](#native-scheduler-recommended). `health` says `"native_scheduler": true` when it is in use. Without it, everything in the next section applies.

### 3b. Focused seeks with libtorrent's picker, and verified reads
- **First-frame window and cruising pipeline.** During a cold open or while blocked on a missing seek piece `p`, `p` gets priority 7 and a zero deadline. The landing reservation covers `max(6 MiB, 8s * playback_bps)`, at most 16 MiB before piece rounding. Within that reservation, the scheduler requests at priority 2 the pieces covering 1 MiB from the read position or 200 ms of measured throughput, whichever is larger. This keeps peers busy on a fast line and limits queued data when a player jumps again. A piece large enough to hold the first frame gets a single successor, so fast peers can still rescue its last blocks from slow ones. Unrelated pieces are filtered to 0. Once cruising (`p` verified), the lookahead expands to 6 pieces ahead (`p+1` at priority 6, `p+2..p+6` at priority 2) for smooth continuous playback. Background torrents without active readers switch back to full-file priority 1 to complete to 100% seeding.
- **Media bitrate.** The initial window includes one second of media by default, subject to the reservation cap. A player that needs two 2-second segments can pass `first_cuts_seconds=4` to `LtPieceFile` or `attach`. The player's bytes-per-second hint takes precedence. For Matroska files without a hint, the scheduler can estimate the average from the verified Segment Info duration and file size.
- **Measuring the line.** The scheduler begins with the full landing reservation. It narrows the window only after 150 ms of measured traffic below 10 MiB/s. A faster burst can exhaust two minimum windows before the first verification, so it restores the full reservation immediately. Each peak expires after four seconds.
- **A second deadline and one spare piece:** libtorrent cancels the requests in flight when an urgent piece enters an empty deadline list, so the piece after `p` is always due 1.5 s later. One more missing piece stays wanted at priority 1: with nothing left to want, libtorrent tells every peer it is not interested, and some then choke for ten seconds.
- **Late blocks:** libtorrent hands out the blocks of an urgent piece in order, some to every peer, and asks for a late one again only after an average piece time. A 1 Mbit/s peer could so hold up a reader while the fast peers went on to the next piece. While a reader waits, the engine checks every 50 ms who holds its blocks. Once only slow peers do, and one three times faster has the piece and is serving us, for 40 ms on a fast line or while a film opens and for half a second on a slow line, it cancels the requests of that torrent and hands the blocks out again (`LT asked again` in the log). The wait on a slow line matters: what is already on its way arrives twice, and real peers are irregular. It then leaves the torrent alone for 0.1 s, twice as long each time the same piece stays held, up to a second.
- **Jumps:** a seek, or a read of the index at the end of the file, cancels the read-ahead of the position it leaves. Up to two seconds of it could be queued at the fastest peer.
- **Aimed seeks:** `aim` (RPC) or `LtPieceFile.aim()` fetches the position a viewer points at before the seek is confirmed. The reading position does not move, a reader that itself lacks a piece keeps priority, and an aim lapses after 2.5 s.
- **Finished torrents that want something again:** libtorrent strikes every seed off the list of a torrent with nothing left to fetch. When the next file of a finished pack, or the rest of a prebuffered one, is wanted, the engine makes it count those peers again instead of waiting for strangers.
- If the cursor has less than 256 KiB left in `p`, `p+1` joins `p` at priority 7 / deadline 0. The landing window reserves four pieces for VBR playback (two for 8 MiB+ pieces), or as many small ones as the first frame needs, and optional Cues hints can extend it up to 16 MiB.
- The engine stores monotonic due times, resets stale deadlines individually, and applies up to 64 priority changes incrementally. Cursor epochs retire old seeks. A Range request supplies its seek offset in the first `wait_piece` RPC.
- The alert pump uses adaptive 2 ms active / 25 ms idle waits for responsive streaming wakeups without busy-spinning while idle. Off-pump worker threads check exact piece length and SHA-1 before publishing verified RAM slices (up to 16 MiB per stream, 64 MiB global). Active responses pin their slices and stream them over `AF_UNIX` as raw length-prefixed binary frames (zero base64 overhead, with backward-compatible JSON fallback). Detach, completion, and shutdown retire cached bytes.
- Only an independent disk SHA-1 hash authorizes `pread`. Shared boundary pieces always use a slice from a verified whole piece.

### 4. Tail and Cues pre-warming
- Once the opening piece is verified, a bounded [Matroska SeekHead](https://www.rfc-editor.org/rfc/rfc9559.html#section-5.1.1) parser over the first 64 KiB of verified media redirects tail warming to the exact `Cues` offset and reads its element header to size additional pieces (up to 64). Other containers and missing indexes fall back to the final piece only.
- Each blocked EOF request promotes its exact piece and releases its own demand on exit. After verification, a 50 ms guard defers speculative expansion while the demuxer parses the index, ignoring already-verified header restores and cancelling immediately on a new seek or unverified forward read.
- Prebuffer intents split `cap_bytes` via `prebuffer_plan()` so head pieces never exhaust the budget reserved for EOF metadata.

### 5. Adaptive Wi-Fi / Ethernet anti-bufferbloat and background yield
- The session uses a 25 ms tick, three-second request and piece timeouts, and relaxed end-game scheduling for stragglers.
- **TCP first.** Finding out that a peer has no uTP costs 0.4 s, and a uTP peer slowed down by a throttled playback needs seconds to speed up again at the next seek. Outgoing uTP is enabled only while a file with a live reader has had no peer at all for two seconds, and for a magnet link that has led nowhere for as long (for a minute at most while somebody reads something else). Docker on a Mac, for example, lets hardly any outgoing connection by TCP through. Incoming uTP is always accepted.
- Wired playback keeps unlimited rates and receive autotuning. Wi-Fi uses 256 KiB receive and 128 KiB send buffers, and a bounded cold-open boost to 30 MiB/s. Callers that pace a playback themselves can use `spectre_lt.config.compute_stream_dl_limit()`: once 20 s are verified ahead of the reader, it settles at 5 MiB/s or 1.25x to 1.8x the media bitrate, whichever is higher, so that later seeks are local. Disabling IP overhead charging prevents small upload caps from choking ACKs.
- In `auto` mode, the supervisor checks the Linux default route and wireless interface at most once per second. It updates connection limits (180 Wi-Fi / 240 Ethernet), outgoing request queues (48 / 500) and idle limits. On Wi-Fi, 48 requests (768 KiB) per peer keep the last blocks of an urgent piece from waiting behind everything else its slowest peer was asked.
- While any incomplete file has a live reader, background torrents yield to 64 KiB/s and four connection slots. Seeding slots reserve download capacity first so large seed libraries cannot exhaust the session connection cap.
- The `LT landed` log records the wait after a seek, bytes received and peer count. `early=1` means a block arrived before verification.

### 6. Write-ahead SQLite ledger and parallel atomic fastresume
- Every torrent goes through a WAL-mode SQLite ownership state machine (`CLAIMED -> LT_ACTIVE -> LT_SEEDING`, with `ABANDONING` for prebuffers) before touching libtorrent.
- Startup recovery replays crash-interrupted `CLAIMED`, `ABANDONING`, and prebuffer rows while reloading permanent `LT_ACTIVE` and `LT_SEEDING` torrents from `.fastresume` without a full startup recheck. Reads still require independent verification.
- State directories are locked to `0700` and `ledger.sqlite3` and `.fastresume` files are written with `0600` permissions. Fastresume files are written atomically (`mkstemp`, `0600`, `fsync`, `os.replace`) with a custom `spectre-user-limit` bencode marker so temporary background yield caps are never persisted as explicit user rate limits.
- On `SIGTERM` / `SIGINT`, `shutdown()` pauses the session and triggers `save_resume_data(flush_disk_cache | save_info_dict)` across all torrents in parallel.

## Architecture

```
  .torrent / magnet URI
           |
           v
  +------------------+      AF_UNIX (NDJSON RPC, 0600)      +----------------------+
  |  Client / CLI    | <----------------------------------> |   spectre-lt daemon  |
  |  - LtPieceFile   |                                      |  (LtDaemon/LtEngine) |
  |  - HTTP Bridge   |                                      +----------+-----------+
  +--------+---------+                                                 |
           |                                      +--------------------+--------------------+
           | os.pread (verified non-shared)       |                    |                    |
           | + POSIX_FADV_DONTNEED                v                    v                    v
           | + RPC verified RAM           +---------------+    +---------------+    +--------------+
           v                              | libtorrent 2  |    | SHA-1 verify  |    | SQLite WAL   |
  +------------------+                    | session       |--->| PriorityQueue |    | ledger +     |
  | Sparse data file | <------------------| (pwrite, no   |    | (pread+SHA-1  |    | atomic       |
  | on disk          |                    |  mmap <64GiB) |    |  + FADV)      |    | .fastresume  |
  +------------------+                    +---------------+    +---------------+    +--------------+
           |
           v (optional)
  +--------------------------------------+
  | spectre-lt-http (127.0.0.1:8765)     | ---> mpv / VLC / ffmpeg (HTTP 206 Range)
  +--------------------------------------+
```

## Installation

`spectre-lt` requires **Python 3.10 or newer**.

### Linux

Install libtorrent 2.0 or 2.1 with its Python bindings, and what the [native scheduler](#native-scheduler-recommended) needs to be compiled:

| System | libtorrent in December 2026 | Packages |
| --- | --- | --- |
| Debian, Ubuntu | 2.0 | `sudo apt-get install -y git python3-libtorrent python3-venv g++ pkg-config python3-dev libtorrent-rasterbar-dev libboost-python-dev` |
| Arch | 2.1 | `sudo pacman -S git python gcc pkgconf boost libtorrent-rasterbar` |
| Fedora | 2.0 | `sudo dnf install git python3-pip gcc-c++ pkgconf python3-devel boost-devel rb_libtorrent-devel rb_libtorrent-python3` |
| Alpine 3.25 | 2.1 | `sudo apk add git python3 py3-pip g++ pkgconf python3-dev boost-dev py3-libtorrent-rasterbar libtorrent-rasterbar-dev` |
| Homebrew on Linux | 2.1 | `brew install libtorrent-rasterbar pkgconf`, and a C++ compiler |

Then install `spectre-lt` into a virtual environment that sees the libtorrent of the system. With Homebrew, make it with Homebrew's Python (`$(brew --prefix)/bin/python3`):

```bash
git clone https://github.com/KamyarTaher/spectre-lt && cd spectre-lt
python3 -m venv --system-site-packages .venv
. .venv/bin/activate
python -m pip install .
```

### Native scheduler (recommended)
Starts and jumps are [faster with it](benchmarks/RESULTS.md#the-native-scheduler-beside-the-deadlines-of-libtorrent), most of all with large pieces and on a line that the swarm can fill, and hardly anything arrives twice. Compile it in the same environment:

```bash
python -m spectre_lt.build_native
```

With Homebrew, first tell the compiler where to look:

```bash
export CPATH="$(brew --prefix)/include" LIBRARY_PATH="$(brew --prefix)/lib" PKG_CONFIG_PATH="$(brew --prefix)/lib/pkgconfig"
```

The log of the daemon then says `Native scheduler in use`. The Docker image has it built in. It works on Linux with libtorrent 2.0 and 2.1, and we [measured no difference](benchmarks/RESULTS.md#libtorrent-21-beside-20) between the two that a viewer would notice.

The plugin reaches into libtorrent's own objects, and where things are in them depends on how the library was built. So it only runs with the very library it was built for and tried with. Run the command again after an upgrade of libtorrent or Python: until then the daemon works without it, and says so in its log. The same if it should ever fail while in use.

**Without it**, `python -m pip install libtorrent .` in a virtual environment is enough on any system for which PyPI has a libtorrent. The scheduler cannot be compiled for that one: it has the library inside and brings no headers.

<details><summary>libtorrent 2.1 on Debian and Ubuntu, from source</summary>

Do this in place of the packages `python3-libtorrent` and `libtorrent-rasterbar-dev`, not beside them, and outside of a virtual environment. It takes a few minutes:

```bash
sudo apt-get install -y curl cmake ninja-build g++ pkg-config python3-dev python3-venv libboost-python-dev libssl-dev
curl -fL https://github.com/arvidn/libtorrent/releases/download/v2.1.3/libtorrent-rasterbar-2.1.3.tar.gz | tar xz
cd libtorrent-rasterbar-2.1.3
cmake -G Ninja -B build -DCMAKE_BUILD_TYPE=Release -Dwebtorrent=OFF -Dpython-bindings=ON -Dpython-install-system-dir=ON
cmake --build build && sudo cmake --install build && sudo ldconfig
```

Leave `deprecated-functions` and `mmap-disk-io` on, as they are by default. `spectre-lt` uses some of the first, and without the second [unverified reads](#4-unverified-reads-opt-in-faster-seeks) wait for whole pieces.

</details>

libtorrent 2.1 no longer reads web seeds of the old kind (`httpseeds`, BEP 17). Those of `url-list` (BEP 19) work with both.

### macOS
- **Client-only native install (no libtorrent needed):** `LtPieceFile`, `RpcClient`, `HttpRangeBridge`, `Ledger`, and `torrent_id` are 100% Python stdlib and install natively into any Python >= 3.10 venv (`python3 -m venv .venv && . .venv/bin/activate && python -m pip install .`).
- **Running the daemon (`spectre-lt`):** The native scheduler is for Linux only. To have it, run the provided `Dockerfile` (`docker build -t spectre-lt .`). Without it, `python -m pip install libtorrent .` in your virtual environment is enough, when PyPI has libtorrent for your Python.

Client-only environments on any POSIX host require no third-party packages.

## Quick start

### 1. Start the daemon

Passing `--state-dir` automatically places the Unix socket at `<state-dir>/ctl.sock` and temporary prebuffer storage at `<state-dir>/stream-tmp` unless overridden:

```bash
spectre-lt \
  --state-dir /tmp/spectre-state \
  --data-dir /tmp/spectre-data \
  --port 6881
```

### 2. Stream an openly licensed torrent via the local HTTP Range bridge

Using any openly licensed torrent that you have permission to share, such as Blender Open Movies (*Big Buck Bunny* or *Sintel*, Creative Commons Attribution 3.0) or a Linux distribution ISO:

```bash
# Claims the torrent and serves verified byte ranges strictly on 127.0.0.1:8765
spectre-lt-http \
  --sock /tmp/spectre-state/ctl.sock \
  --torrent ./BigBuckBunny_1080p.torrent
```

Copy the printed `Stream ready:` URL into `$STREAM_URL` and open it in a player or probe it with `ffprobe`:

```bash
export STREAM_URL="http://127.0.0.1:8765/stream/<infohash>/0"
mpv "$STREAM_URL"
vlc "$STREAM_URL"
ffprobe "$STREAM_URL"
```

You can also pass `--magnet "magnet:?xt=urn:btih:...&tr=..."` instead of `--torrent`. A link does not say whether its torrent is private, so it asks its trackers first. When they have led to nobody within three seconds, or when there is none, it asks the DHT. It does not when the address of a tracker holds a key: anything beside `/announce` or `/announce.php`, or a long random host name. A private tracker that knows you in another way, by your IP address for example, and does not answer in time cannot be told from a public one: use its `.torrent` file, or set `SPECTRE_LT_PRIVATE_ONLY=true`, with which no link asks the DHT. LSD and PEX always wait for the metadata. Claims check global and per-tracker rejection switches before adding a handle.

In a torrent with several files you get the film: the first video that is at least half as large as the largest. For another file, use `--file-name` or its number, `--file-index`. The name is looked up first. The number decides when two files have that name, or when libtorrent has changed it, as it does with characters that a file system may not take. A name that is not found is an error only without a number.

### 3. Stream directly from Python with `LtPieceFile`

```python
import base64
from pathlib import Path
from spectre_lt import LtPieceFile, RpcClient

sock = Path('/tmp/spectre-state/ctl.sock')
client = RpcClient(sock)

raw_torrent = Path('Sintel_2010_1080p.torrent').read_bytes()
meta = client.call(
    'claim',
    torrent_b64=base64.b64encode(raw_torrent).decode('ascii'),
    file_index=0,
    intent='play',
)

with LtPieceFile(meta['hash'], file_index=meta['file_index'], meta=meta, rpc_client=client) as stream:
    header = stream.read(0, 65536)

    mid = stream.size // 2
    stream.aim(mid)  # Optional: the viewer points at this position but has not confirmed it yet.

    # Random seek to the middle of the file; triggers landing_window focus automatically.
    stream.seek_hint(mid, playback_bps=1_500_000)
    sample = stream.read(mid, 1024 * 1024)
```

Use `stream.set_playback_hints(duration=seconds, seek_cues=pairs)` to supply a verified duration and index without seeking. Each pair holds a timestamp in seconds and a file byte offset. For subtitles or background work, pass `track_cursor=False` to `read()` or `chunks()`.

When embedding `LtEngine`, pass `metadata_loader(infohash, file_index, file_size, file_name, *, cues)` to look up the same hints. Return a dict with `duration`, `playback_bps` or `seek_cues`. The engine sets `cues=True` on a far seek or aim. The optional `on_complete(infohash, name, *, is_pack)` callback can refresh a library after a file in a pack finishes or a completed download moves to permanent storage. It may run more than once, and for a download that was complete at the last stop also before the constructor has returned.

### 4. Unverified reads (opt-in, faster seeks)

By default every byte you read has passed the SHA-1 check of its piece, so a seek waits for a whole piece. `verified=False` hands a reader the 16 KiB blocks of a piece as soon as they are written to disk, before the piece is complete:

```python
with LtPieceFile(meta['hash'], meta=meta, rpc_client=client, verified=False) as stream:
    sample = stream.read(stream.size // 2, 1024 * 1024)
```

The HTTP bridge takes `spectre-lt-http --unverified` (or `HttpRangeBridge(verified=False)`), and the `wait_piece` RPC takes `"verified": false`. Replies that hold such bytes are marked `"unverified": true` and may be shorter than `read_size`. The mode belongs to one reader: others on the same torrent keep their guarantee.

You can also pass `verified=False` for one `read()` or `chunks()` call. If playback fails after early blocks, call `stream.distrust()` before `begin_selection()`. A true result forces verified reads for that file in this process for ten minutes. `blocks_allowed()` reports whether early blocks are available again. `jumps()` changes when the cursor moves to a new selection or seek. `handed_bytes(offset)` counts contiguous bytes consumed by the picture reader, including early blocks.

**What you give up.** Any peer can put wrong bytes into what you read, and nothing tells you afterwards. In a video that is usually a glitch, but damage in the header or the index of a file can stop a player from opening it or seeking in it. Use it to watch, never to copy, hash, unpack or execute what you read.

**What still holds.**
- The file on disk ends up right: libtorrent rejects a piece that fails its hash and downloads it again, and the independent check runs as before.
- A block of 16 KiB that holds nothing but zeros is not returned on the word of a single peer. We met one that sends them instead of the data, and films have practically none. When a reader is stopped at such a block, the native scheduler asks two other peers for it at once, and the block is returned when one of them sends the same. It waits for its hash when that one sends something else, when nobody can be asked or answers within 1.5 seconds, and when its piece holds more than four such blocks or begins with one after a piece like that. (A read beside the picture, of subtitles for example, asks anew every half second until the hash is there.) Without the native scheduler it always does. A peer at the same address does not count, nor one by IPv6 when the first came by IPv4: that may be the same one.
- A block that its peer has broken off is not returned either. Some lose the rest of a block and go on with the next one, whose header then stands in the middle of it. Its piece waits for the hash.
- A piece that failed its hash once is only served verified afterwards. So are pieces left half done by an earlier run, whose blocks may never have reached the disk.
- Bytes that are not written yet are never returned: the engine reads only blocks whose write libtorrent reported as complete, and refuses a range where the file has a hole.
- Pieces shared with a neighbouring file always wait for their hash, because part of them may live in libtorrent's part file. `read_verified()` stays verified too.

**Limits.** Without the [native scheduler](#native-scheduler-recommended), libtorrent requests the blocks of a piece from the first one. A seek that lands in the middle of a 16 MiB piece then still waits for the half before it.

Block alerts are switched on only while an unverified reader waits, and for two seconds after.

### 5. Unix-socket RPC protocol

Every request and response is a single newline-delimited JSON object over `AF_UNIX`:

```json
{"cmd": "health"}
{"cmd": "claim", "torrent_b64": "...", "file_index": 0, "intent": "play"}
{"cmd": "claim", "magnet": "magnet:?xt=urn:btih:...", "metadata_timeout": 30}
{"cmd": "attach", "hash": "<40-hex>", "reader_id": "player-1", "file_index": 0}
{"cmd": "seek_hint", "hash": "<40-hex>", "reader_id": "player-1", "byte_offset": 52428800, "cursor_epoch": 2}
{"cmd": "aim", "hash": "<40-hex>", "reader_id": "player-1", "byte_offset": 73400320}
{"cmd": "need_tail", "hash": "<40-hex>", "reader_id": "player-1", "urgent": true}
{"cmd": "wait_piece", "hash": "<40-hex>", "reader_id": "player-1", "piece_index": 42, "wait_timeout": 0.4}
{"cmd": "wait_piece", "hash": "<40-hex>", "reader_id": "player-1", "piece_index": 42, "read_offset": 44040192, "read_size": 1048576, "accept_ram": true, "verified": false}
{"cmd": "status", "hash": "<40-hex>", "file_index": 0, "compact": true}
{"cmd": "detach", "hash": "<40-hex>", "reader_id": "player-1"}
{"cmd": "list_torrents"}
{"cmd": "remove_torrent", "hashes": ["<40-hex>"], "delete_files": false}
```

### Which trackers are asked

Of a public torrent, all the trackers it names are asked at once. Of a private one, the next is asked only when the one before has failed, and so it is with a magnet link until it is known what it leads to. libtorrent has one switch for all torrents: as long as there is a private torrent or such a magnet link with several trackers, public ones ask only one of theirs too. Those that came in that time ask the others once it is gone, those that were there before at their next announce. A public torrent that is removed in that time tells only one of its trackers, and the others keep it on their lists until its entry expires. No tracker is ever added.

### When a tracker refuses this client

Some trackers accept only certain BitTorrent clients. After such a refusal the daemon takes no new torrent of that tracker for a day, or until the tracker accepts another one, so that it does not ask again and again. The others go on. `health` shows the refusal under `kill_switch`, with the tracker and its reason, and `{"cmd": "clear_kill_switch", "host": "tracker.example.org"}` ends it at once.

A public torrent with other trackers, or with the DHT, simply goes on without the one that refuses. That is only written to the log, and the next torrent asks this tracker again. A magnet link is treated like a private torrent until it is known what it leads to.

Set `SPECTRE_LT_KILL_SWITCH=false` (or `Config(kill_switch=False)`) to log client refusals and fail only the affected torrent instead of blocking subsequent claims for that tracker.

## Configuration

| Environment variable | Default | Description |
| --- | --- | --- |
| `SPECTRE_LT_STATE_DIR` | `~/.local/state/spectre-lt` | SQLite ledger (`0600`), daemon lock, and atomic `.fastresume` files (`0700` dir) |
| `SPECTRE_LT_DATA_DIR` | `~/.local/share/spectre-lt/downloads` | Permanent download storage root |
| `SPECTRE_LT_STREAM_TMP_DIR` | `<state-dir>/stream-tmp` | Temporary storage root for `prebuffer` claims |
| `SPECTRE_LT_SOCK` | `<state-dir>/ctl.sock` | Unix domain socket path (`0600`) |
| `SPECTRE_LT_PORT` | `6881` | BitTorrent P2P TCP/UDP peer port (UPnP and NAT-PMP are disabled) |
| `SPECTRE_LT_LISTEN_INTERFACES` | `0.0.0.0:<port>` | Libtorrent P2P wire `listen_interfaces` (BitTorrent peer socket only, required for outbound/inbound peer connections; pin to `127.0.0.1:<port>` for offline or loopback-only testing). Control RPC (`0600` Unix socket) and the HTTP bridge (`127.0.0.1:8765`) never bind to `0.0.0.0` by default |
| `SPECTRE_LT_NETWORK_MODE` | `auto` | `auto` (Linux route probe), `wifi`, or `ethernet` |
| `SPECTRE_LT_ENABLE_DHT` | `true` | Enable session DHT for public torrents, entered through the public servers of BitTorrent, uTorrent, Transmission and libtorrent, which are also asked for a public film when nothing has come within half a second, and so learn its hash and your address; `private=1` torrents always disable DHT/LSD/PEX per BEP 27 |
| `SPECTRE_LT_ENABLE_LSD` | `false` | Enable Local Service Discovery for public torrents (ignored on `private=1` torrents per BEP 27) |
| `SPECTRE_LT_PRIVATE_ONLY` | `false` | When `true`, reject torrents without `private=1` |
| `SPECTRE_LT_IDLE_DL_LIMIT` | `6 MiB/s` (Wi-Fi) / `0` (Ethernet) | Idle download rate cap in bytes/s (`0` = unlimited) |
| `SPECTRE_LT_PLAY_UPLOAD_LIMIT` | `262144` (256 KiB/s) | Upload cap during Wi-Fi playback openings |
| `SPECTRE_LT_IDLE_UPLOAD_LIMIT` | `10485760` (10 MiB/s) | Default session upload rate cap in bytes/s |
| `SPECTRE_LT_NATIVE_SCHEDULER` | `true` | Use the [native scheduler](#native-scheduler-recommended) where it has been built. `false` goes back to libtorrent's own picker at the next start |
| `SPECTRE_LT_KILL_SWITCH` | `true` | When `false`, log client-fingerprint refusals and fail only the affected torrent instead of blocking future claims for that tracker |
| `SPECTRE_LT_WIFI_CONNECTIONS` | `180` | Total session connection budget on Wi-Fi (`>= 2`) |
| `SPECTRE_LT_WIFI_TORRENT_CONNECTIONS` | `40` | Per-torrent connection budget for active downloads on Wi-Fi (`>= 2`) |
| `SPECTRE_LT_ALLOWED_HOSTS` | *(empty)* | Optional comma-separated extra `Host` header hostnames allowed by loopback-bound `spectre-lt-http` in addition to `127.0.0.1`, `localhost`, and `::1` |

## Reproducible P2P random-seek benchmark

### With real peers

The Ubuntu desktop image from its public swarm, behind a line of 40 Mbit/s, on three machines. 30 starts and 150 jumps per engine, seconds until the data is here, **median / 90th percentile**:

| Engine | Start, first MiB | Start, 4 MiB | Seek, first MiB | Seek, 4 MiB | Received twice |
| --- | ---: | ---: | ---: | ---: | ---: |
| spectre-lt 0.5.0, unverified | 1.58 / 2.06 | 2.38 / 3.08 | 0.52 / 0.78 | 1.22 / 1.42 | 5 % |
| spectre-lt 0.5.0 (default) | 1.54 / 1.98 | 2.45 / 2.84 | 0.61 / 0.81 | 1.27 / 1.48 | 5 % |
| TorrServer MatriX.152 (default) | 2.00 / 3.81 | 3.13 / 6.94 | 0.83 / 1.48 | 1.64 / 2.23 | not measured |
| spectre-lt 0.4.1, unverified | 2.75 / 7.13 | 4.09 / 8.15 | 0.63 / 1.04 | 2.23 / 3.08 | 9 % |
| spectre-lt 0.4.1 (default) | 2.58 / 6.32 | 4.48 / 7.86 | 0.65 / 1.15 | 2.27 / 3.44 | 11 % |

### On simulated networks

Seconds until FFmpeg has decoded one picture, **median start / median far seek**, from 10 starts and 50 seeks per cell.

| Swarm, pieces | spectre-lt | spectre-lt unverified | TorrServer | TorrServer verified |
| --- | ---: | ---: | ---: | ---: |
| home line, changing peers, 256 KiB | 0.40 / 0.60 | 0.34 / 0.50 | 0.50 / 1.01 | 0.69 / 1.21 |
| home line, 14 seeds, 1 MiB | 0.62 / 0.94 | 0.33 / 0.45 | 0.50 / 1.18 | 0.84 / 1.37 |
| home line, 14 seeds, 4 MiB | 1.06 / 1.78 | 0.28 / 0.47 | 0.51 / 1.47 | 1.70 / 2.27 |
| home line, 14 seeds, 16 MiB | 3.70 / 3.78 | 0.28 / 0.43 | 0.48 / 2.89 | 3.74 / 4.33 |
| 4 seeds, 1 MiB | 0.50 / 0.61 | 0.31 / 0.27 | 0.54 / 0.68 | 0.58 / 1.01 |
| 4 seeds, 4 MiB | 0.83 / 1.13 | 0.32 / 0.29 | 0.57 / 0.86 | 0.99 / 1.32 |
| 4 seeds, 16 MiB | 2.45 / 2.40 | 0.32 / 0.30 | 0.57 / 1.80 | 2.52 / 2.64 |
| 14 seeds, 1 MiB | 0.43 / 0.22 | 0.25 / 0.16 | 0.41 / 0.46 | 0.42 / 0.58 |
| 14 seeds, 4 MiB | 0.53 / 0.47 | 0.26 / 0.19 | 0.44 / 0.60 | 0.69 / 0.68 |
| 14 seeds, 16 MiB | 0.82 / 0.79 | 0.25 / 0.17 | 0.40 / 0.87 | 1.20 / 1.01 |

`spectre-lt` checks every piece before it serves it, unless a reader asks for [unverified reads](#4-unverified-reads-opt-in-faster-seeks). TorrServer MatriX.152 serves data before the check by default, so compare the middle two columns with each other, and the outer two. With the native scheduler spectre-lt was ahead in 79 of 80 medians and 90th percentiles on these networks, and in 45 of 48 with real peers. See the [90th percentiles, raw data, limits and withdrawn results](benchmarks/RESULTS.md).

### Beside other programs that stream torrents

Fifteen of them in their newest release, measured on 24 December 2026 with real peers and on simulated home lines, among them TorrServer, Stremio, webtorrent-cli, peerflix and rqbit. [All tables, losses and failures](benchmarks/OTHER-TOOLS.md), with the raw data and the scripts.

- **Unverified**, spectre-lt was ahead in 995 of 1,008 comparisons, level in 13 and behind in none. These are not separate tests: the same starts and jumps are read six ways, and TorrServer and Stremio count twice, with two settings each.
- **With its default settings** it was ahead in 893, level in 45 and behind in 70. All 70 are against TorrServer and Stremio, nearly all with pieces of 4 MiB and more. Those two hand over data of such pieces before they check it, and the default waits for the whole piece. Against programs that check first it was ahead in 794 of 816, level in 22 and behind in none.

You can [repeat the comparison yourself](benchmarks/OTHER-TOOLS.md#how-to-repeat-it), in a fork on GitHub and without a machine of your own.

### Loopback benchmark

`benchmarks/bench_seek.py` benchmarks `spectre-lt` against a baseline `Sequential download` engine (and optionally a local TorrServer binary via `--torrserver-bin`) on an isolated `127.0.0.1` loopback swarm. For FFmpeg frame-decode mode (default), install FFmpeg first (e.g. `sudo apt-get install -y ffmpeg` on Ubuntu/Debian). Note that each engine begins fetching as soon as claimed/added, and the baseline sequential HTTP bridge polls `have_piece()` every 20 ms:

```bash
# Fast deterministic synthetic Matroska smoke run (no FFmpeg needed, requires python3-libtorrent)
python3 benchmarks/bench_seek.py \
  --no-ffmpeg \
  --size-mib 16 \
  --piece-kib 256 \
  --runs 1 \
  --slow-kibps 0

# Full 1080p FFmpeg frame-decode benchmark with fast (8 MiB/s) + slow (150 KiB/s) loopback seeders
python3 benchmarks/bench_seek.py \
  --runs 3 \
  --fast-mibps 8.0 \
  --slow-kibps 150.0 \
  --out-json bench_results.json

# Benchmark your own openly licensed MKV file or include TorrServer
python3 benchmarks/bench_seek.py \
  --media ./BigBuckBunny_1080p.mkv \
  --torrserver-bin /path/to/TorrServer \
  --runs 3
```

## Docker and testing with real `libtorrent 2.0`

The provided `Dockerfile` builds an Ubuntu 24.04 image with `python3-libtorrent` and runs as the unprivileged `spectre` user (`UID 10001`). Build and run the full unit + real `libtorrent 2.0` loopback integration test suite:

```bash
docker build -t spectre-lt .
docker run --rm spectre-lt python3 -m unittest discover -s tests -v
```

Running tests locally without `python3-libtorrent` executes all pure-Python unit tests (bencode/infohash, SQLite ledger, fastresume atomicity, window/deadline/landing-window scheduler, `LtPieceFile`, HTTP Range bridge security controls, and synthetic Matroska fixture generation) and skips only the live `libtorrent` integration test module:

```bash
python3 -m unittest discover -s tests -v
```

## Scope and limitations

- **v1 and hybrid v1+v2 torrents only.** Pure BitTorrent v2 torrents without v1 SHA-1 `pieces` hashes are explicitly rejected so piece-level verification stays uniform across the disk verifier and `LtPieceFile`.
- **No BEP 47 symlinks or path remapping.** Torrents containing BEP 47 symlink entries (`attr` containing `l`, `symlink path`, or `flag_symlink`) and fastresume imports containing `mapped_files` / `renamed_files` are rejected.
- **Linux-specific OS hints.** `POSIX_FADV_DONTNEED` page eviction and `/proc/net/route` wireless auto-detection are active on Linux; macOS and other POSIX hosts degrade cleanly to standard reads and explicit `SPECTRE_LT_NETWORK_MODE`.
- **Localhost HTTP bridge.** `spectre-lt-http` binds strictly to `127.0.0.1` by default, rejects non-loopback `Host` headers to prevent DNS rebinding, limits served MIME types to `video/*` and `audio/*` (`application/octet-stream` fallback), and sets `X-Content-Type-Options: nosniff` and `Content-Security-Policy: default-src 'none'; sandbox`. It performs no authentication; place it behind an authenticated reverse proxy if exposing it beyond loopback.
- **No media metadata or discovery.** `spectre-lt` does not fetch artwork, search indexers, or scrape tracker sites. Optional bitrate and Matroska Cues hints can be supplied by callers via `set_playback_hints` or `seek_hint`.

### Known limits of the native scheduler

They are rare. None of them shows a wrong picture or stops the engine.

- **A film that was already downloading when it is opened.** With pieces of 4 MiB or more, while its first piece is still on the way, reading at another place can begin 0.2 to 0.5 s later than without the native scheduler, and 1.6 s later with a single slow peer. A film that is opened right away is not affected.
- **A single peer on the same machine or local network without the fast extension** can take three seconds longer to send the first data to such a film. We did not see it with a network delay of 10 ms or more.
- **After a damaged piece** the first MiB can take up to 1.8 s. A peer that had a part in that piece can have more requests waiting than it accepts, up to 88 instead of 50. libtorrent's picker does that more often and goes further, up to 660 instead of 250. An honest peer that answers more than three seconds late, three times over two failed tries of the same piece, is disconnected. It may connect again.
- **Jumping away and straight back** while a block is arriving can fetch these 16 KiB twice.
- **When the process runs out of memory,** the native scheduler switches itself off until the next start. At that moment a peer may get more requests than it accepts.
- **A program that embeds the engine and calls `force_recheck()`** on a finished film: if a piece turns out damaged, the engine still takes the film for complete. Nothing in spectre-lt calls it.

## Contributing and security

- See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup, test commands, scope boundaries, and engineering invariants.
- See [SECURITY.md](SECURITY.md) for the threat model and how to report vulnerabilities privately via GitHub Security Advisories.

## License

MIT. See [LICENSE](LICENSE). The provided `Dockerfile` installs Ubuntu's `python3-libtorrent` package at image build time; review [libtorrent's BSD-3-Clause license](https://github.com/arvidn/libtorrent/blob/RC_2_0/LICENSE) before redistributing built container images.
