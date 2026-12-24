"""in_use.py: does the engine use the native scheduler here? Ends with an error if not. For CI, where a module that is built but refused would go unnoticed."""
import logging
from pathlib import Path
import tempfile

from spectre_lt.config import Config
from spectre_lt.engine import LtEngine

logging.basicConfig(level=logging.INFO)
with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    engine = LtEngine(Config(root / 'state', root / 'data', root / 'tmp', root / 'ctl.sock', port=0, listen_interfaces='127.0.0.1:0',
                             network_mode='ethernet', enable_dht=False))
    in_use = engine.direct
    engine.shutdown()
if not in_use:
    raise SystemExit('The native scheduler is not in use')
