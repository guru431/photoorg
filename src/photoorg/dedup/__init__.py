"""Точные и близкие дубликаты (этап 2б)."""

from .groups import (CLASS_COPY, CLASS_DIFFERENT, CLASS_ORDER, CLASS_SERIES,
                     CLASS_TITLES, CLASS_UNDATED, DEFAULT_NEAR_DISTANCE,
                     KIND_EXACT, KIND_NEAR)
from .runner import (DUPLICATES_MARKER, DedupResult, export_csv, list_groups,
                     scan, write_report)

__all__ = ["CLASS_COPY", "CLASS_DIFFERENT", "CLASS_ORDER", "CLASS_SERIES",
           "CLASS_TITLES", "CLASS_UNDATED", "DEFAULT_NEAR_DISTANCE",
           "DUPLICATES_MARKER", "KIND_EXACT", "KIND_NEAR", "DedupResult",
           "export_csv", "list_groups", "scan", "write_report"]
