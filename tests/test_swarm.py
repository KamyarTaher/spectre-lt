"""The raw swarm report can be checked without libtorrent or namespaces."""
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import ANY, Mock, call, patch

from benchmarks.swarm import frames, preflight, pressure, run, trial


class SwarmTests(unittest.TestCase):
    def test_tracker_addresses_remain_distinct_after_bep40_mask(self):
        # A wildcard listener in an isolated namespace can be outside the seeds' /16.
        # tsynik/torrent v1.2.34 keys pending peers solely by their BEP 40 priority.
        for profile in ('thin', 'seeds'):
            lines = Path(run.__file__).with_name(profile + '.txt').read_text().splitlines()
            addresses = [line.split()[1] for line in lines]
            self.assertEqual(len({int(ip.rsplit('.', 1)[1]) & 0x55 for ip in addresses}), len(lines))
            self.assertFalse({'10.99.0.1', '10.99.0.2'}.intersection(addresses))

    def test_failures_keep_their_ranks(self):
        def stats(times):
            return run.stats([{'seconds': x} for x in times]).split()

        self.assertEqual(stats([1, 2, 3, None]), ['2.500', 'FAIL', '4', '1'])
        self.assertEqual(stats([*range(1, 19), None, None]), ['10.500', '18.000', '20', '2'])
        self.assertEqual(stats([None] * 20), ['FAIL', 'FAIL', '20', '20'])

    def test_hub_counters_exclude_the_client_and_use_rx(self):
        hub = {'pid': 123, 'links': {'ps1': '10.99.0.4'}}
        with tempfile.TemporaryDirectory() as tmp, patch.object(run, 'Path') as proc:
            root = Path(tmp)
            (root / '1').mkdir()
            (root / '1' / 'hub.json').write_text(json.dumps(hub))
            proc.return_value.read_text.return_value = 'a\nb\n ps1: 103 2 3\n pclient: 999 2 3\n'
            self.assertEqual(run.seed_rx(root, '1'), {'10.99.0.4': 103})
            proc.assert_called_once_with('/proc/123/net/dev')

    def test_requires_matching_http_range_and_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'src'
            src.write_bytes(b'abcdefgh')
            for status, header, body in [
                (206, 'bytes 2-5/8', b'cdef'),
                (200, 'bytes 2-5/8', b'cdef'),
                (206, 'bytes 0-3/8', b'cdef'),
                (206, 'bytes 2-5/8', b'cde'),
                (206, 'bytes 2-5/8', b'cdex'),
            ]:
                response = io.BytesIO(body)
                response.status = status
                response.headers = {'Content-Range': header}
                with self.subTest(status=status, header=header, body=body), src.open('rb') as f, \
                        patch.object(trial, 'urlopen', return_value=response):
                    args = ('http://127.0.0.1/', f, 2, 4, time.monotonic())
                    if (status, header, body) == (206, 'bytes 2-5/8', b'cdef'):
                        self.assertGreaterEqual(trial.read(*args), 0)
                    else:
                        with self.assertRaises(OSError):
                            trial.read(*args)


class FrameTests(unittest.TestCase):
    def test_partial_landing_counts_even_when_it_has_not_hashed(self):
        handle, engine = Mock(), Mock()
        handle.have_piece.return_value = False
        for state in (0, 1, 2, 3):
            engine._partial_pieces.return_value = [dict(piece_index=9, blocks=[dict(state=state)])]
            self.assertEqual(trial.buffered(handle, 9, engine), state >= 2)
            self.assertFalse(trial.buffered(handle, 8, engine))
        handle.get_download_queue.assert_not_called()
        handle.have_piece.return_value = True
        self.assertTrue(trial.buffered(handle, 8, engine))

    def test_seek_checks_keyframe_before_target(self):
        packets = [
            dict(flags='K__', pts_time='2.021', pos='100'),
            dict(flags='___', pts_time='2.460', pos='200'),
            dict(flags='K__', pts_time='4.021', pos='300'),
        ]
        with patch.object(frames, 'TARGETS', (2.5,)):
            self.assertEqual(frames.targets(packets), [dict(seek_s=2.5, keyframe_s=2.021, offset=100)])
        with patch.object(frames, 'TARGETS', (7.5,)), self.assertRaises(ValueError):
            frames.targets(packets)

    def test_start_includes_add_and_cached_seek_is_never_timed(self):
        targets = [dict(seek_s=2.5, offset=100), dict(seek_s=4.5, offset=300)]
        cached = Mock(side_effect=[False, True])
        decode = Mock(side_effect=[(1, True, ''), (20, False, 'timeout')])
        counter = Mock()
        counter.read_text.side_effect = ['0', '100', '300']
        with patch.object(frames.time, 'monotonic', side_effect=[0, 3, 4, 5, 5, 25]):
            result = frames.measure(lambda: ('url', cached), targets, decode, counter)
        self.assertEqual([s['seconds'] for s in result], [4, None])
        self.assertEqual(result[1]['error'], 'timeout>20s')
        self.assertEqual(cached.call_args_list, [call(100), call(300)])
        self.assertEqual(decode.call_args_list, [
            call('ffmpeg', 'url', seek_s=None, timeout_s=17),
            call('ffmpeg', 'url', seek_s=2.5, timeout_s=20),
        ])

    def test_first_target_rotates_in_step_for_every_engine(self):
        seen = []

        def viewing(root, size, engine, binary, first):
            order = json.loads((root / f'order-{size}.json').read_text())
            seen.append((engine, order[0]))
            return [{'seconds': 1}] * 6

        with tempfile.TemporaryDirectory() as tmp, patch.object(run, 'viewing', viewing), patch('builtins.print'):
            root = Path(tmp)
            (root / 'frames.json').write_text(json.dumps({'targets': [1, 2, 3, 4, 5]}))
            with patch.object(run, 'pressure') as metrics, patch.object(run, 'seed_rx', create=True, return_value={}):
                metrics.interval.return_value = {}
                run.run(root, '16', 0, 5, '', 'verified', 'unverified')
        for mode in ('verified', 'unverified'):
            self.assertEqual([target for engine, target in seen if engine == mode], [1, 2, 3, 4, 5])

    def test_resumes_at_first_cached_target_and_keeps_both_starts(self):
        def viewing(root, size, engine, binary, first):
            return [{'seconds': 1, 'seek_s': None}] + [
                {'seconds': 2, 'seek_s': s} for s in ((1, 2) if first == 0 else (3, 4, 5))
            ]

        with tempfile.TemporaryDirectory() as tmp, patch.object(run, 'viewing', viewing), patch('builtins.print'):
            root = Path(tmp)
            (root / 'frames.json').write_text(json.dumps({'targets': [1, 2, 3, 4, 5]}))
            with patch.object(run, 'pressure') as metrics, patch.object(run, 'seed_rx', return_value={}), \
                    patch.dict('os.environ', STREAM_ONLY='0'):
                metrics.interval.return_value = {}
                run.run(root, '4', 0, 1, '', '0.2.0', 'sequential')
            rows = json.loads((root / '4.json').read_text())['trials']
            for engine in ('0.2.0', 'sequential'):
                times = [s['seek_s'] for r in rows if r['engine'] == engine for s in r['samples']]
                self.assertEqual(times, [None, 1, 2, None, 3, 4, 5])


class PressureTests(unittest.TestCase):
    @staticmethod
    def path(name):
        # /proc/stat does not exist on macOS.
        return Mock(read_text=Mock(return_value='cpu  1 2 3 4 5 6 7 8 0 0\n'))

    def test_cpu_stall_is_the_difference_of_totals(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(pressure.os, 'getloadavg', return_value=(8, 5, 3)), \
                patch.object(pressure.time, 'monotonic_ns', side_effect=[0, 2_000_000_000, 0]), \
                patch.object(pressure, 'Path', self.path):
            group = Path(tmp)
            (group / 'cpu.stat').write_text('throttled_usec 500\n')
            (group / 'memory.current').write_text('128000000\n')
            path = group / 'cpu.pressure'
            path.write_text('some avg10=4.35 avg60=4.02 avg300=1.20 total=100000\nfull avg10=1.25 total=12500\n')
            before = pressure.snapshot(group)
            path.write_text('some avg10=6.60 avg60=4.52 avg300=1.30 total=500000\nfull avg10=2.25 total=32500\n')
            after = pressure.snapshot(group)
            path.unlink()
            without = pressure.snapshot(group)
        self.assertEqual(pressure.interval(without, dict(without, time_us=1, total_ticks=without['total_ticks'] + 200,
                                                         steal_ticks=without['steal_ticks'] + 5)),
                         dict(before=without, after=ANY, stall_pct={}, steal_pct=2.5))
        self.assertEqual(before['loadavg'], [8, 5, 3])
        self.assertEqual(after['cpu_pressure']['some']['avg60'], 4.52)
        self.assertEqual(pressure.interval(before, after)['stall_pct'], {'some': 20.0, 'full': 1.0})


class PreflightTests(unittest.TestCase):
    def test_exact_minimum_and_full_load_are_allowed(self):
        preflight.check('MemAvailable: 8388608 kB', 16, 16)

    def test_rejects_low_memory_or_excess_load(self):
        with self.assertRaisesRegex(SystemExit, '8 GiB'):
            preflight.check('MemTotal: 33554432 kB\nMemAvailable: 8388607 kB', 0, 16)
        with self.assertRaisesRegex(SystemExit, 'load'):
            preflight.check('MemAvailable: 16777216 kB', 16.01, 16)
        with self.assertRaisesRegex(SystemExit, 'MemAvailable'):
            preflight.check('MemFree: 16777216 kB', 0, 16)


class ComparisonPlanTests(unittest.TestCase):
    def plan(self, *args):
        script = Path(__file__).parents[1] / 'benchmarks/others/plan.py'
        return subprocess.run([sys.executable, '-B', script, *args], capture_output=True, text=True, timeout=30)

    def test_five_scenes_and_spectre_lt_always_takes_part(self):
        rows = json.loads(self.plan('TorrServer_streaming', '2', '3').stdout)['include']
        self.assertEqual({(r['profile'], r['pieces']) for r in rows}, {('public', .25), ('real', .25), ('home', 1), ('home', 4), ('home', 16)})
        self.assertEqual({(r['part'], r['rounds'], r['tools'], r['install']) for r in rows}, {(n, 3, 'spectre-lt TorrServer_streaming', 'torrserver') for n in (1, 2)})

    def test_tribler_never_meets_real_peers_and_distribyted_gets_its_pause(self):
        rows = json.loads(self.plan('all', '1', '4').stdout)['include']
        self.assertEqual({r['profile'] for r in rows if 'Tribler' in r['tools']}, {'real', 'home'})
        self.assertEqual([r['part'] for r in rows if 'pause' in r['tools']], [81, 81, 81])

    def test_unknown_programs_and_sizes_are_refused(self):
        for args in (('TorrServer;id', '2', '2'), ('all', '0', '4'), ('all', '1', '99'), ('Stremio', '1', '3'), ('all', '4', '12')):
            self.assertNotEqual(self.plan(*args).returncode, 0, args)


class ComparisonDataTests(unittest.TestCase):
    """What tables.py and compare.py leave out before they count."""
    def load(self, **files):
        sys.path.insert(0, str(Path(__file__).parents[1] / 'benchmarks/others'))
        self.addCleanup(sys.path.pop, 0)
        import raw
        with tempfile.TemporaryDirectory() as folder:
            paths = []
            for name, rows in files.items():
                path = Path(folder, 'others-' + name.replace('_', '-'), 'others.json')
                path.parent.mkdir()
                path.write_text(rows if isinstance(rows, str) else json.dumps(rows))
                paths.append(path)
            return raw.load(paths)

    @staticmethod
    def row(tool, number=1, right=True, **more):
        return dict(tool=tool, round=number, reads=[dict(times=[.1, .2, .3], right=right)] * 6, **more)

    def test_a_round_counts_only_when_every_program_had_its_turn(self):
        whole, half = [self.row('spectre-lt'), self.row('TorrServer')], [self.row('spectre-lt'), self.row('TorrServer'), self.row('TorrServer', 2)]
        data, left_out = self.load(public_1=whole, public_2=half, public_3='[{"tool"')
        self.assertEqual({name: len(rows) for name, rows in data['public', ''].items()}, {'spectre-lt': 2, 'TorrServer': 2})
        self.assertEqual(len(left_out), 2, left_out)

    def test_a_failed_measurement_is_nobodys_win_and_wrong_bytes_are_a_failure(self):
        failed = [self.row('spectre-lt'), dict(tool='TorrServer', round=1, reads=[], error='the measuring itself failed: IndexError')]
        data, left_out = self.load(public_1=failed, public_2=[self.row('spectre-lt', right=False), self.row('TorrServer')])
        self.assertEqual({name: len(rows) for name, rows in data['public', ''].items()}, {'spectre-lt': 1, 'TorrServer': 1})
        self.assertEqual(data['public', '']['spectre-lt'][0]['reads'][0]['times'], [None] * 3)
        self.assertIn('TorrServer', left_out[0])

    def test_webtor_counts_in_the_large_series_unless_it_has_one_of_its_own(self):
        rows = [self.row('spectre-lt'), self.row('spectre-lt unverified'), self.row('webtor')]
        self.assertIn('webtor', self.load(home_1_1=rows)[0]['home-1', ''])
        data, _ = self.load(home_1_1=rows, home_1_71=rows)
        self.assertNotIn('webtor', data['home-1', ''])
        self.assertIn('webtor', data['home-1', 'webtor'])
