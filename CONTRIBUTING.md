# Contributing to spectre-lt

Thank you for your interest in contributing to `spectre-lt`.

## Scope and Non-Goals

`spectre-lt` is a **content-neutral BitTorrent streaming daemon and Python library** focused on low-latency random-seek piece scheduling, SHA-1-verified reads, and durable fastresume management on top of `libtorrent 2.0`.

Pull requests and feature requests must stay within this scope:

- **In scope:** piece scheduling, deadline and seek-window improvements, Matroska/container header parsing, SHA-1 verification and RAM/disk eviction, SQLite ledger reliability, Unix-socket RPC hardening, HTTP Range bridge stability and security, Docker packaging, benchmarks, and tests.
- **Out of scope (will be declined):** media catalogs, web UIs, metadata scrapers, subtitle downloaders, torrent indexers, search aggregators, private tracker client integrations, or any copyrighted test fixtures.

## Non-Negotiable Engineering Invariants

1. **Stdlib-only client modules.** `spectre_lt/config.py`, `spectre_lt/ledger.py`, `spectre_lt/stream.py`, and `spectre_lt/torrent_id.py` must import **only** the Python standard library (zero top-level `libtorrent` or third-party imports).
2. **Mandatory SHA-1 verification before disk reads.** Neither `LtEngine` nor `LtPieceFile` may authorize `os.pread` based solely on libtorrent progress events, sparse file existence, or fastresume bitfields. Every disk piece must pass independent SHA-1 verification, and shared multi-file boundary pieces must always be served from verified in-memory slices. The only exception is a reader that asked for `verified=False`: it may get blocks whose write libtorrent reported as complete, never a hole, and never from a piece that failed its hash. The default must stay verified.
3. **Loopback-only HTTP bridge default.** `spectre-lt-http` must default to `127.0.0.1`, enforce loopback `Host` header validation (DNS rebinding protection), restrict `/stream/...` `Content-Type` to `video/*` or `audio/*` (falling back to `application/octet-stream`), and send `X-Content-Type-Options: nosniff` and `Content-Security-Policy: default-src 'none'; sandbox` on all responses.
4. **No BEP 47 symlinks or path traversal.** Untrusted torrent metadata and fastresume files must never escape configured `data_dir` / `stream_tmp_dir` roots.
5. **Clean test fixtures only.** Use deterministically generated synthetic blobs or openly licensed Creative Commons samples (such as Blender Open Movies names in synthetic unit fixtures). Never commit copyrighted media, real `.torrent` files with passkeys, or personal data.

## Development Setup

Requires Python >= 3.10.

### Pure-Python development (Linux / macOS)

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip "setuptools>=68.0"
python -m pip install --no-build-isolation -e ".[dev]"
```

### Ubuntu / Debian with real `python3-libtorrent` (PEP 668 compliant)

```bash
sudo apt-get update
sudo apt-get install -y python3-libtorrent python3-venv

python3 -m venv --system-site-packages .venv
. .venv/bin/activate
python -m pip install --upgrade pip "setuptools>=68.0"
python -m pip install --no-build-isolation -e ".[dev]"
```

## Running Checks and Tests

Run linting and the unit test suite before opening a pull request:

```bash
ruff check spectre_lt tests benchmarks
python -m unittest discover -s tests -v
```

To verify real `libtorrent 2.0` loopback integration tests and the non-root container build:

```bash
docker build -t spectre-lt:dev .
docker run --rm spectre-lt:dev python3 -m unittest discover -s tests -v
docker run --rm spectre-lt:dev python3 benchmarks/bench_seek.py \
  --no-ffmpeg --size-mib 16 --piece-kib 256 --runs 1 --slow-kibps 0
```

The scheduler has two forms, with and without the native scheduler. Run the suite in both: `python3 -m spectre_lt.build_native` switches to the first one, and removing `spectre_lt/_swarm*.so` goes back. The live tests of the native scheduler (`tests/test_native*.py`) always build their own copy, and are skipped without a compiler and the headers.

## Pull Request Process

1. Keep changes focused and include regression tests for every bug fix or hardening change.
2. Ensure all CI checks (`unit`, `libtorrent-integration`, and `docker`) pass with zero skipped integration tests.
3. Update `README.md` or `SECURITY.md` whenever configuration flags, RPC commands, or security invariants change.
