"""Shared environment-overridable limits for inter-round QA PR delta computation and rendering.

Kept in ``src/kernel`` so both ``src/domains/runtime/engine/pr_patch_equivalence.py``
and ``src/kernel/prompt_builder.py`` read one neutral source without cross-layer coupling.
All defaults are settled from repository baselines, published standards, and reproducible
measurements recorded in ``docs/pr-4343/pending-values.md``.
"""
from __future__ import annotations

import math

from src.kernel.env_values import env_positive_float, env_positive_int

GRAPE_QA_DELTA_GIT_TIMEOUT_ENV = "GRAPE_QA_DELTA_GIT_TIMEOUT_S"
# Five-source rationale: matches _BUSINESS_PROBE_DEFAULT_TIMEOUT = 3.0 (src/kernel/prompt_builder.py,
# 1/10 of _DEFAULT_DISPATCH_TIMEOUT_SECONDS = 30.0); cold-cache POSIX_FADV_DONTNEED measured P50=25.77ms P95=37.51ms max=48.73ms (n=30).
DEFAULT_QA_DELTA_GIT_TIMEOUT_S = 3.0

# Five-source rationale: measured P95=20 inter-round changed files across 3952 PR steps (600 PRs,
# 94.16% of 3303 changed rounds) and P95=16 in git log --numstat (n=84); ~1.2KB at P95 path length stays within _COMMENT_BODY_CHAR_LIMIT=4000.
DEFAULT_QA_DELTA_LIST_MAX_ITEMS = 20

# Five-source rationale: IEEE Std 1003.1 _POSIX_PATH_MAX=256 standard minimum pathname buffer;
# validated against git ls-files -z across 7952 tracked files in grape-dev/grape (measured P50=39 P95=60 P99=83 max=110).
DEFAULT_QA_DELTA_PATH_MAX_CHARS = 256

# Five-source rationale: ISO/IEC 9899 (C99) INT32_MAX signed 32-bit integer upper bound aligned with
# SQLite/MySQL INT; guards untrusted JSON deserialization while exceeding grape-dev/grape tracked file count (7952) by >1e5x.
DEFAULT_QA_DELTA_INT_MAX = 2_147_483_647

QA_DELTA_INT_LIMITS: dict[str, tuple[str, int]] = {
    "list_max_items": ("GRAPE_QA_DELTA_LIST_MAX_ITEMS", DEFAULT_QA_DELTA_LIST_MAX_ITEMS),
    "path_max_chars": ("GRAPE_QA_DELTA_PATH_MAX_CHARS", DEFAULT_QA_DELTA_PATH_MAX_CHARS),
    "int_max": ("GRAPE_QA_DELTA_INT_MAX", DEFAULT_QA_DELTA_INT_MAX),
}


def qa_delta_git_timeout_s() -> float:
    """Return total read-only Git budget (seconds) for inter-round PR delta evaluation."""
    val = env_positive_float(GRAPE_QA_DELTA_GIT_TIMEOUT_ENV, DEFAULT_QA_DELTA_GIT_TIMEOUT_S)
    return val if math.isfinite(val) and val > 0 else DEFAULT_QA_DELTA_GIT_TIMEOUT_S


def qa_delta_int_limit(name: str) -> int:
    """Return a positive env-overridable integer limit by key in ``QA_DELTA_INT_LIMITS``."""
    env_name, default = QA_DELTA_INT_LIMITS[name]
    return env_positive_int(env_name, default)
