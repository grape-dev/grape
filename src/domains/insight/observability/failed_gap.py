from __future__ import annotations

from typing import Any, Dict

from src.kernel.config import log

LEGACY_PREFIX = "[legacy]"

_EMPTY = {
    "total_failed": 0, "empty_result": 0, "legacy": 0, "with_diag": 0,
    "empty_ratio": 0.0, "legacy_ratio": 0.0, "diagnosed_ratio": 0.0,
    "samples": [],
}


def failed_result_gap(user: Dict[str, Any], limit: int = 20) -> Dict[str, Any]:
    from src.domains.insight.observability.overview import visible_repo_keys
    from src.domains.runtime.public import (
        failed_event_gap_counts_any,
        failed_event_gap_samples_any,
    )

    repos = visible_repo_keys(user)
    if not repos:
        return dict(_EMPTY)

    try:
        counts = failed_event_gap_counts_any(repos, LEGACY_PREFIX)
        total_failed = int(counts.get("total_failed") or 0)
        empty_result = int(counts.get("empty_result") or 0)
        legacy = int(counts.get("legacy") or 0)
        with_diag = max(0, total_failed - empty_result - legacy)

        _rows_fg = failed_event_gap_samples_any(repos, LEGACY_PREFIX, int(limit))
        samples = [
            {
                "seq": r[0], "repo_key": r[1], "event_type": r[2] or "",
                "agent_type": r[3] or "", "issue_id": r[4] or "",
                "result": (r[5] or "")[:200],
                "created_at": r[6] or "",
                "legacy": bool(r[5] and str(r[5]).startswith(LEGACY_PREFIX)),
            }
            for r in _rows_fg
        ]
    except Exception as e:
        log.warning(f"failed_result_gap query failed: {e}")
        return dict(_EMPTY)

    def _ratio(n: int) -> float:
        return round(n / total_failed, 4) if total_failed else 0.0

    return {
        "total_failed": total_failed,
        "empty_result": empty_result,
        "legacy": legacy,
        "with_diag": with_diag,
        "empty_ratio": _ratio(empty_result),
        "legacy_ratio": _ratio(legacy),
        "diagnosed_ratio": _ratio(with_diag),
        "samples": samples,
    }
