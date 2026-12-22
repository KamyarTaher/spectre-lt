# Security Policy

## Supported Versions

Security fixes are applied to the `main` branch.

| Branch | Supported |
| --- | --- |
| `main` | Yes |

## Reporting a Vulnerability

Do not open public GitHub issues for suspected security vulnerabilities.

Use **GitHub Private Vulnerability Reporting** on this repository:

1. Open the repository's **Security** tab on GitHub.
2. Select **Advisories** -> **Report a vulnerability**.
3. Include a clear description of the issue, reproduction steps or a minimal proof of concept, and the affected component (`torrent_id`, `engine`, `daemon`, `ledger`, `stream`, or `Dockerfile`).

Maintainers will acknowledge reports and coordinate a fix and disclosure timeline privately through the advisory thread.

## Threat Model and Security Controls

`spectre-lt` treats `.torrent` files, magnet metadata, fastresume payloads, peer data, and incoming HTTP requests to the optional bridge as untrusted inputs.

### Untrusted Torrent and Fastresume Inputs
- **Bounded bencode parsing:** `spectre_lt.torrent_id` enforces a 4 MiB metainfo cap, strict integer/dictionary canonical rules, and a maximum nesting depth of 50.
- **BEP 47 symlink blocking:** Torrents containing BEP 47 symlink metadata (`attr` containing `l`, `symlink path`, or libtorrent `file_storage.flag_symlink`) are rejected across `claim`, `add_manual`, `import_torrent`, and magnet metadata arrival.
- **Path containment:** Every file path in a torrent is validated against traversal (`..`), backslashes (`\`), NUL bytes, and leading `/`, and resolved paths are re-verified inside `save_path` (`resolve(strict=True)`) immediately before `os.open(..., os.O_NOFOLLOW)` in both `_verify_piece_disk` and `LtPieceFile`.
- **No fastresume path remapping:** `import_torrent` rejects caller-supplied `mapped_files` / `renamed_files` and enforces `private_only`, pure-v2 rejection, and tracker kill-switch checks uniformly.
- **Verified reads only:** Unverified sparse disk bytes and resume bitfields never authorize `os.pread`. Every served piece passes independent SHA-1 verification.
- **Opt-in exception:** a reader created with `verified=False` (`spectre-lt-http --unverified`) also receives blocks that are written but not hashed yet, so a malicious peer can choose those bytes. Treat them as untrusted input. Unwritten ranges, shared boundary pieces, pieces that failed a hash and pieces restored half done from fastresume are never served this way.

### Local Isolation and Credential Protection
- **State permissions:** `state_dir` and `fastresume/` are restricted to `0700`; `ledger.sqlite3` (plus WAL/SHM sidecars), atomic `.fastresume` files, and the Unix control socket are restricted to `0600` so stored `.torrent` tracker passkeys are never world-readable.
- **Bounded RPC framing:** Both `LtDaemon` and `RpcClient` enforce monotonic total deadlines, strict frame-size bounds before newline parsing, typed list validation, and bounded parameter caps (`metadata_timeout`, `extra_pieces`, `seek_cues`, `torrent_b64`, `fastresume_b64`).
- **Non-root container:** The `Dockerfile` runs the daemon as unprivileged user `spectre` (`UID 10001`).

### Optional Local HTTP Range Bridge (`spectre-lt-http`)
- **Loopback default and DNS rebinding protection:** `HttpRangeBridge` binds to `127.0.0.1` by default and rejects requests whose `Host` header hostname is not in `{"127.0.0.1", "localhost", "::1"}` (plus optional `SPECTRE_LT_ALLOWED_HOSTS`) with HTTP `403`.
- **XSS prevention:** `/stream/...` serves only `video/*` or `audio/*` MIME types and falls back to `application/octet-stream` for all other extensions (`.html`, `.svg`, `.xml`, etc.). Every response includes `X-Content-Type-Options: nosniff` and `Content-Security-Policy: default-src 'none'; sandbox`.
- **Resource bounds:** Handler sockets use a 30-second timeout, cancellation polling uses `selectors.DefaultSelector()` (avoiding `FD_SETSIZE=1024`), and concurrent connections are bounded by a semaphore (default 32).
- **No built-in authentication:** If `--host` is set to a non-loopback address, `spectre-lt-http` logs a warning to stderr. Always place non-loopback deployments behind an authenticated reverse proxy.
