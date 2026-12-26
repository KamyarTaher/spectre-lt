"""Unit tests for spectre_lt.config and spectre_lt.ledger."""
import json
import os
from pathlib import Path
import socket
import stat
import tempfile
import threading
import unittest

from spectre_lt.config import (
    PLAY_BUFFER_DL_LIMIT,
    PLAY_CONCURRENT_BUFFER_DL_LIMIT,
    PLAY_DL_LIMIT,
    WIFI_IDLE_DL_LIMIT,
    Config,
    compute_stream_dl_limit,
)
from spectre_lt.ledger import Ledger, LtUnavailable, RpcClient
from tests.test_torrent_id import make_v1_single_torrent


class ConfigTests(unittest.TestCase):
    def test_config_from_env_and_validation(self):
        with tempfile.TemporaryDirectory() as td:
            env = {
                'SPECTRE_LT_STATE_DIR': f'{td}/state',
                'SPECTRE_LT_DATA_DIR': f'{td}/data',
                'SPECTRE_LT_STREAM_TMP_DIR': f'{td}/tmp',
                'SPECTRE_LT_SOCK': f'{td}/run/ctl.sock',
                'SPECTRE_LT_PORT': '7001',
                'SPECTRE_LT_NETWORK_MODE': 'wifi',
                'SPECTRE_LT_ENABLE_DHT': 'false',
                'SPECTRE_LT_ENABLE_LSD': 'true',
                'SPECTRE_LT_PRIVATE_ONLY': 'true',
            }
            cfg = Config.from_env(env)
            self.assertEqual(cfg.state_dir, Path(td) / 'state')
            self.assertEqual(cfg.data_dir, Path(td) / 'data')
            self.assertEqual(cfg.stream_tmp_dir, Path(td) / 'tmp')
            self.assertEqual(cfg.sock_path, Path(td) / 'run' / 'ctl.sock')
            self.assertEqual(cfg.port, 7001)
            self.assertEqual(cfg.network_mode, 'wifi')
            self.assertTrue(cfg.is_wireless())
            self.assertFalse(cfg.enable_dht)
            self.assertTrue(cfg.enable_lsd)
            self.assertTrue(cfg.private_only)
            self.assertEqual(cfg.effective_idle_dl_limit(), WIFI_IDLE_DL_LIMIT)
            self.assertTrue(cfg.native_scheduler)
            self.assertFalse(Config.from_env({**env, 'SPECTRE_LT_NATIVE_SCHEDULER': 'off'}).native_scheduler)

            with self.assertRaises(ValueError):
                Config.from_env({'SPECTRE_LT_NETWORK_MODE': 'cellular'})

    def test_compute_stream_dl_limit(self):
        self.assertEqual(compute_stream_dl_limit(wireless=True, streaming=False), WIFI_IDLE_DL_LIMIT)
        self.assertEqual(compute_stream_dl_limit(wireless=False, streaming=False), 0)
        self.assertEqual(
            compute_stream_dl_limit(wireless=True, streaming=True, opening=True, bps=1_000_000),
            PLAY_BUFFER_DL_LIMIT,
        )
        self.assertEqual(
            compute_stream_dl_limit(wireless=True, streaming=True, tail_pending=True, bps=1_000_000),
            PLAY_CONCURRENT_BUFFER_DL_LIMIT,
        )
        # Once there is a runway the rest of the file keeps coming at a steady pace, so that later seeks
        # are local, and never slower than the media itself.
        for lead, bps, limit in ((60, 1_000_000, PLAY_DL_LIMIT), (200, 2_000_000, PLAY_DL_LIMIT),
                                 (60, 4_000_000, 7_200_000), (200, 8_000_000, 10_000_000)):
            self.assertEqual(
                compute_stream_dl_limit(wireless=True, streaming=True, lead_seconds=lead, bps=bps), limit)
        # Recovering from a stall ends at one minute of runway.
        for lead, limit in ((30, PLAY_CONCURRENT_BUFFER_DL_LIMIT), (60, PLAY_DL_LIMIT)):
            self.assertEqual(
                compute_stream_dl_limit(streaming=True, buffering=True, lead_seconds=lead, bps=1_000_000), limit)
        # Tight runway keeps buffer headroom high.
        self.assertGreaterEqual(
            compute_stream_dl_limit(wireless=True, streaming=True, lead_seconds=5, bps=1_000_000),
            8 * 1024**2,
        )


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.cfg = Config(
            state_dir=root / 'state',
            data_dir=root / 'data',
            stream_tmp_dir=root / 'stream-tmp',
            sock_path=root / 'ctl.sock',
            network_mode='ethernet',
        )
        self.cfg.ensure_dirs()
        self.ledger = Ledger(self.cfg)

    def tearDown(self):
        self._tmp.cleanup()

    def test_state_machine_transitions_and_guards(self):
        raw, h = make_v1_single_torrent(name=b'BigBuckBunny_1080p.mkv', length=4 * 1024**2)
        alias = 'f' * 40
        row = self.ledger.claim(h, [h, alias], raw, intent='play', file_index=0, file_size=4 * 1024**2)
        self.assertEqual(row['state'], 'CLAIMED')
        self.assertEqual(row['selected_files'], [0])
        self.assertEqual(row['selected_sizes'], {0: 4 * 1024**2})

        # Duplicate claim via alias hash must be rejected.
        with self.assertRaises(ValueError):
            self.ledger.claim(alias, [alias], raw, intent='play')

        # Lookup works by primary hash and alias hash.
        self.assertEqual(self.ledger.get_owner(alias)['hash'], h)
        self.assertEqual(self.ledger.owned_any([alias])['hash'], h)
        self.assertEqual(self.ledger.get_torrent_blob(h), raw)

        # Valid transitions: CLAIMED -> LT_ACTIVE -> LT_SEEDING -> LT_ACTIVE.
        row = self.ledger.transition(h, ('CLAIMED',), 'LT_ACTIVE')
        self.assertEqual(row['state'], 'LT_ACTIVE')

        # Play rows cannot enter ABANDONING once LT_ACTIVE.
        with self.assertRaises(ValueError):
            self.ledger.transition(h, ('LT_ACTIVE',), 'ABANDONING')

        row = self.ledger.transition(h, ('LT_ACTIVE',), 'LT_SEEDING')
        self.assertEqual(row['state'], 'LT_SEEDING')
        self.assertEqual(self.ledger.pending_bytes(), 0)

        # Illegal transition: LT_SEEDING -> ABANDONING.
        with self.assertRaises(ValueError):
            self.ledger.transition(h, ('LT_SEEDING',), 'ABANDONING')

        row = self.ledger.transition(h, ('LT_SEEDING',), 'LT_ACTIVE')
        self.assertEqual(row['state'], 'LT_ACTIVE')
        self.assertEqual(self.ledger.pending_bytes(), 4 * 1024**2)
        self.assertEqual(self.ledger.pending_bytes(exclude_hashes=[alias]), 0)

    def test_prebuffer_promote_and_pack_file_selection(self):
        raw, h = make_v1_single_torrent(name=b'Sintel_2010.mkv', length=50 * 1024**2)
        row = self.ledger.claim(h, [h], raw, intent='prebuffer', file_index=0, cap_bytes=8 * 1024**2, file_size=50 * 1024**2)
        self.assertEqual(Path(row['save_path']).parent, self.cfg.stream_tmp_dir.resolve())
        self.assertEqual(self.ledger.pending_bytes(), 8 * 1024**2)

        self.ledger.transition(h, ('CLAIMED',), 'LT_ACTIVE')
        promoted = self.ledger.promote_to_play(h, file_index=2, file_size=60 * 1024**2, replace_prebuffer=True)
        self.assertEqual(promoted['intent'], 'play')
        self.assertEqual(promoted['cap_bytes'], 0)
        self.assertEqual(promoted['selected_files'], [2])
        self.assertEqual(promoted['selected_sizes'], {2: 60 * 1024**2})

        updated = self.ledger.record_selected_file(h, 3, intent='play', file_size=40 * 1024**2)
        self.assertEqual(updated['selected_files'], [2, 3])
        self.assertEqual(self.ledger.pending_bytes(), 100 * 1024**2)

        trimmed = self.ledger.set_selected_files(h, [3])
        self.assertEqual(trimmed['selected_files'], [3])
        self.assertEqual(trimmed['file_index'], 3)

    def test_what_is_fetched_ahead_is_not_what_is_watched(self):
        raw, h = make_v1_single_torrent(name=b'Sintel_2010.mkv', length=50 * 1024**2)
        self.ledger.claim(h, [h], raw, intent='play', file_index=4)
        self.ledger.transition(h, ('CLAIMED',), 'LT_ACTIVE')
        row = self.ledger.record_selected_file(h, 5, intent='prebuffer', file_size=9)
        self.assertEqual((row['file_index'], row['selected_files']), (4, [4, 5]))
        row = self.ledger.record_selected_file(h, 5, intent='play', file_size=9)
        self.assertEqual((row['file_index'], row['selected_files']), (5, [4, 5]))

    def test_what_a_magnet_link_has_led_to(self):
        raw, h = make_v1_single_torrent(name=b'Sintel_2010.mkv', length=50 * 1024**2)
        self.ledger.claim(h, [h], b'', intent='play')
        self.ledger.transition(h, ('CLAIMED',), 'LT_ACTIVE')
        self.ledger.update_torrent_blob(h, raw, file_index=2, selected_sizes={2: 7})
        row = self.ledger.get_owner(h, include_torrent=True)
        self.assertEqual((bytes(row['torrent']), row['file_index'], row['selected_files'], row['selected_sizes'], row['file_size'], row['is_pack']),
                         (raw, 2, [2], {2: 7}, 7, False))

    def test_atomic_fastresume_roundtrip_and_permissions(self):
        h = '1' * 40
        payload = b'd11:file-format22:libtorrent resume filee'
        p = self.ledger.write_resume_atomic(h, payload)
        self.assertEqual(self.ledger.read_resume(h), payload)
        mode = stat.S_IMODE(os.stat(p).st_mode)
        self.assertEqual(mode, 0o600)
        # Atomic overwrite leaves no stray temp files.
        self.ledger.write_resume_atomic(h, b'updated-resume')
        self.assertEqual(self.ledger.read_resume(h), b'updated-resume')
        self.assertEqual(list(self.cfg.resume_dir.iterdir()), [p])

        self.ledger.delete_resume(h)
        self.assertIsNone(self.ledger.read_resume(h))

        with self.assertRaises(ValueError):
            self.ledger.write_resume_atomic('../evil', b'data')

    def test_path_containment_rejects_escape_and_symlinks(self):
        h = '2' * 40
        valid_dl = self.ledger.safe_download_path(h)
        valid_tmp = self.ledger.safe_tmp_path(h)
        self.assertEqual(self.ledger.validate_save_path(valid_dl), valid_dl)
        self.assertEqual(self.ledger.validate_save_path(valid_tmp), valid_tmp)

        with self.assertRaises(ValueError):
            self.ledger.validate_save_path(self.cfg.state_dir)
        with self.assertRaises(ValueError):
            self.ledger.validate_save_path(self.cfg.data_dir / '..' / 'outside')

        outside = Path(self._tmp.name) / 'outside_dir'
        outside.mkdir()
        link = self.cfg.data_dir / 'escape_link'
        link.symlink_to(outside)
        with self.assertRaises(ValueError):
            self.ledger.validate_save_path(link)

    def test_recover_ledger_cleans_transient_and_keeps_permanent(self):
        raw1, h1 = make_v1_single_torrent(name=b'BigBuckBunny.mkv', length=2 * 1024**2)
        raw2, h2 = make_v1_single_torrent(name=b'Sintel.mkv', length=3 * 1024**2)
        raw3, h3 = make_v1_single_torrent(name=b'TearsOfSteel.mkv', length=4 * 1024**2)

        # h1: unstarted CLAIMED (must be abandoned)
        self.ledger.claim(h1, [h1], raw1, intent='play')
        # h2: LT_ACTIVE prebuffer with temp file on disk (must be abandoned + files deleted)
        r2 = self.ledger.claim(h2, [h2], raw2, intent='prebuffer', cap_bytes=1024**2)
        self.ledger.transition(h2, ('CLAIMED',), 'LT_ACTIVE')
        tmp_dir = Path(r2['save_path'])
        tmp_dir.mkdir(parents=True, exist_ok=True)
        (tmp_dir / 'partial.bin').write_bytes(b'partial')
        # h3: permanent LT_SEEDING (must be preserved)
        self.ledger.register_permanent(h3, [h3], raw3, save_path=self.ledger.safe_download_path(h3), state='LT_SEEDING')
        # Empty orphan dir in stream-tmp (must be pruned)
        orphan = self.cfg.stream_tmp_dir / ('9' * 40)
        orphan.mkdir()

        report = self.ledger.recover_ledger(engine_dead_lock=True)
        self.assertEqual(report['recovered'], 2)
        self.assertEqual(report['errors'], 0)
        self.assertIsNone(self.ledger.get_owner(h1))
        self.assertIsNone(self.ledger.get_owner(h2))
        self.assertFalse(tmp_dir.exists())
        self.assertFalse(orphan.exists())
        self.assertIsNotNone(self.ledger.get_owner(h3))

    def test_unix_socket_rpc_client_roundtrip(self):
        client = RpcClient(self.cfg.sock_path)
        self.assertFalse(client.healthy(timeout=0.1))
        with self.assertRaises(LtUnavailable):
            client.call('health', timeout=0.1)

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.cfg.sock_path))
        srv.listen(2)

        def serve_one():
            conn, _ = srv.accept()
            with conn:
                data = conn.recv(4096)
                req = json.loads(data.decode())
                reply = {'ok': True, 'echo': req['cmd'], 'val': req.get('x')}
                conn.sendall(json.dumps(reply).encode() + b'\n')

        t = threading.Thread(target=serve_one, daemon=True)
        t.start()
        try:
            res = client.call('health', timeout=2.0, x=42)
            self.assertEqual(res, {'ok': True, 'echo': 'health', 'val': 42})
        finally:
            t.join(timeout=2.0)
            srv.close()

    def test_config_kill_switch_and_wifi_limits(self):
        with tempfile.TemporaryDirectory() as td:
            env = {
                'SPECTRE_LT_STATE_DIR': f'{td}/state',
                'SPECTRE_LT_DATA_DIR': f'{td}/data',
                'SPECTRE_LT_STREAM_TMP_DIR': f'{td}/tmp',
                'SPECTRE_LT_SOCK': f'{td}/run/ctl.sock',
                'SPECTRE_LT_KILL_SWITCH': 'false',
                'SPECTRE_LT_WIFI_CONNECTIONS': '96',
                'SPECTRE_LT_WIFI_TORRENT_CONNECTIONS': '24',
            }
            cfg = Config.from_env(env)
            self.assertFalse(cfg.kill_switch)
            self.assertEqual((cfg.wifi_connections, cfg.wifi_torrent_connections), (96, 24))
            for bad_key in ('SPECTRE_LT_WIFI_CONNECTIONS', 'SPECTRE_LT_WIFI_TORRENT_CONNECTIONS'):
                with self.assertRaises(ValueError):
                    Config.from_env({**env, bad_key: '1'})
            direct = Config(
                state_dir=Path(td) / 's2', data_dir=Path(td) / 'd2',
                stream_tmp_dir=Path(td) / 't2', sock_path=Path(td) / 'c2.sock',
                kill_switch='false', wifi_connections='96', wifi_torrent_connections='24',
            )
            self.assertFalse(direct.kill_switch)
            self.assertEqual((direct.wifi_connections, direct.wifi_torrent_connections), (96, 24))
            for bad in (None, True, 1, 'bad'):
                with self.assertRaises(ValueError):
                    Config(Path(td) / 's3', Path(td) / 'd3', Path(td) / 't3', Path(td) / 'c3.sock',
                           wifi_connections=bad)

            cfg.ensure_dirs()
            ledger = Ledger(cfg)
            with ledger.db() as conn:
                conn.execute("INSERT INTO lt_meta VALUES ('kill_switch', '{}', 0), ('kill_switch:t.example', '{}', 0)")
            with self.assertLogs('spectre_lt.ledger', 'ERROR'):
                ledger.set_kill_switch('banned', host='t.example')
            self.assertEqual(ledger.kill_switches(), [])
            self.assertIsNone(ledger.kill_switch())
            self.assertIsNone(ledger.kill_switch(host='t.example'))

    def test_ensure_schema_uses_file_lock_and_allows_subclass_schema_lock(self):
        import subprocess
        import sys
        import time
        from unittest.mock import patch
        from spectre_lt import ledger as ledger_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = Config(
                state_dir=root / 'state',
                data_dir=root / 'data',
                stream_tmp_dir=root / 'tmp',
                sock_path=root / 'ctl.sock',
            )
            ledger = Ledger(cfg)
            locks = []
            real_lock = ledger.lock

            def spy_lock(name='submit', *, blocking=True):
                locks.append(name)
                return real_lock(name, blocking=blocking)

            with patch.object(ledger, 'lock', side_effect=spy_lock):
                with ledger.db():
                    pass
            self.assertIn('schema', locks)

            # A subclass wrapping super()._ensure_schema inside super().lock('schema') must not deadlock.
            class SubLedger(Ledger):
                def _ensure_schema(self, conn, identity):
                    with super().lock('schema'):
                        super()._ensure_schema(conn, identity)

            sub_cfg = Config(
                state_dir=root / 'sub-state',
                data_dir=root / 'data',
                stream_tmp_dir=root / 'tmp',
                sock_path=root / 'sub.sock',
            )
            sub = SubLedger(sub_cfg)
            with sub.db() as conn:
                self.assertIsNotNone(conn.execute("SELECT name FROM sqlite_master WHERE name='lt_owner'").fetchone())

            # Six fresh processes opening a brand-new DB at once must never hit "database is locked".
            conc_state = root / 'concurrent-state'
            ready = root / 'ready'
            go = root / 'go'
            ready.mkdir()
            worker = (
                'import sys, time\n'
                'from pathlib import Path\n'
                'from spectre_lt.config import Config\n'
                'from spectre_lt.ledger import Ledger\n'
                'root = Path(sys.argv[1])\n'
                'idx = sys.argv[2]\n'
                'cfg = Config(root / "concurrent-state", root / "data", root / "tmp", root / "ctl.sock")\n'
                '(root / "ready" / idx).touch()\n'
                'while not (root / "go").exists():\n'
                '    time.sleep(0.005)\n'
                'with Ledger(cfg).db() as c:\n'
                '    c.execute("SELECT COUNT(*) FROM lt_owner").fetchone()\n'
            )
            env = {**os.environ, 'PYTHONPATH': str(Path(ledger_mod.__file__).resolve().parents[1])}
            procs = [subprocess.Popen([sys.executable, '-c', worker, str(root), str(i)], env=env,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for i in range(6)]
            deadline = time.monotonic() + 10
            while len(list(ready.iterdir())) < 6 and time.monotonic() < deadline:
                time.sleep(0.01)
            go.touch()
            for p in procs:
                out, err = p.communicate(timeout=15)
                self.assertEqual(p.returncode, 0, err or out)
            self.assertTrue((conc_state / 'schema.lock').exists())


if __name__ == '__main__':
    unittest.main()
