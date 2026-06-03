"""Make top-level modules (config, ingest, ...) importable from tests/.

Its presence at the project root puts the root on sys.path for pytest.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
