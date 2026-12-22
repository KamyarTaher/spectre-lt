"""The raw swarm report can be checked without libtorrent or namespaces."""
import io
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from benchmarks.swarm import run, trial


class SwarmTests(unittest.TestCase):
    def test_failures_keep_their_ranks(self):
        def stats(times):
            return run.stats([{'seconds': x} for x in times]).split()

        self.assertEqual(stats([1, 2, 3, None]), ['2.500', 'FAIL', '4', '1'])
        self.assertEqual(stats([*range(1, 19), None, None]), ['10.500', '18.000', '20', '2'])
        self.assertEqual(stats([None] * 20), ['FAIL', 'FAIL', '20', '20'])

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
