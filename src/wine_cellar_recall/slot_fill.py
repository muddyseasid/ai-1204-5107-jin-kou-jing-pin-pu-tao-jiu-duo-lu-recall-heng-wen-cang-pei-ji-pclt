"""Compatibility entry point for slot-fill / 终排补位 recall.

Canonical implementation: :mod:`wine_cellar_recall.gap_fill_recall`.
"""

from __future__ import annotations

from wine_cellar_recall.gap_fill_recall import *  # noqa: F401,F403
from wine_cellar_recall.gap_fill_recall import (  # noqa: F401
    GapFillPolicy as SlotFillPolicy,
    GapFillRecallService as SlotFillService,
    GapFillReport as SlotFillReport,
)
