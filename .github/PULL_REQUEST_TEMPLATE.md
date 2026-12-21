## Summary

<!-- Describe what this pull request changes and why. -->

## Testing

<!-- List the exact commands you ran and their outcomes. -->

- [ ] `ruff check spectre_lt tests benchmarks`
- [ ] `python -m unittest discover -s tests -v`
- [ ] Docker / `python3-libtorrent` integration tests (if daemon or engine code changed)

## Invariants Checklist

- [ ] Scope stays strictly within content-neutral BitTorrent streaming (no catalogs, scrapers, indexers, or private tracker clients)
- [ ] Client modules (`config.py`, `ledger.py`, `stream.py`, `torrent_id.py`) remain 100% Python stdlib-only (zero top-level `libtorrent` import)
- [ ] Independent SHA-1 verification remains mandatory before disk `os.pread`
- [ ] No personal data, tracker passkeys, or copyrighted fixtures added
- [ ] Regression tests added for bug fixes or security hardening
