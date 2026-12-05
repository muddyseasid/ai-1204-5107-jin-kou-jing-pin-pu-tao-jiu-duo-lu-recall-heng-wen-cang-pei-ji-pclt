"""Pytest bootstrap for the src/ layout.

The runtime is pure-stdlib and is documented to run with ``PYTHONPATH=src``.
This conftest additionally makes ``python -m pytest`` work from the repository
root without an editable install, so both invocation styles collect the suite.
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
