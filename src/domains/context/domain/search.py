from __future__ import annotations

import re
from typing import Iterator


_TOKEN_RE = re.compile(r"[0-9a-z_]+|[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
TERM_MAX_CHARS = 64


def _raw_terms(text: str) -> Iterator[str]:
    raw = str(text or "").lower()
    for match in _TOKEN_RE.finditer(raw):
        token = match.group(0)
        if _CJK_RE.match(token[0]):
            if len(token) == 1:
                yield token
            else:
                for i in range(len(token) - 1):
                    yield token[i:i + 2]
            continue
        if len(token) < 2:
            continue
        yield token[:TERM_MAX_CHARS]


def search_terms(text: str, *, limit: int) -> list[str]:
    limit = max(1, int(limit))
    seen: set[str] = set()
    out: list[str] = []
    for term in _raw_terms(text):
        if term in seen:
            continue
        seen.add(term)
        out.append(term)
        if len(out) >= limit:
            break
    return out


def term_counts(text: str, *, limit: int) -> dict[str, int]:
    limit = max(1, int(limit))
    counts: dict[str, int] = {}
    for term in _raw_terms(text):
        if term in counts:
            counts[term] += 1
            continue
        if len(counts) >= limit:
            continue
        counts[term] = 1
    return counts


def document_length(text: str) -> int:
    return sum(1 for _ in _raw_terms(text))
