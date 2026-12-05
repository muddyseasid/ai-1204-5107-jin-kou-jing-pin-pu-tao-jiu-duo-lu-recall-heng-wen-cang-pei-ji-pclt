"""Compatibility entry point for backfill / 扩大召回补位.

Canonical implementation: :mod:`wine_cellar_recall.gap_fill_recall`.
"""

from __future__ import annotations

from wine_cellar_recall.gap_fill_recall import *  # noqa: F401,F403
from wine_cellar_recall.gap_fill_recall import (  # noqa: F401
    GapFillPolicy as BackfillPolicy,
    GapFillRecallService as BackfillService,
    GapFillReport as BackfillReport,
)
