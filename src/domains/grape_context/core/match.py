from __future__ import annotations


def _norm(line: str) -> str:
    return " ".join(str(line or "").strip().split())


def match_quote(quote_text: str, target_text: str) -> dict:
    quote_lines = [_norm(l) for l in str(quote_text or "").splitlines() if _norm(l)]
    target_lines = [str(l) for l in str(target_text or "").splitlines()]
    if not quote_lines or not target_lines:
        return {"matched": False, "ranges": [], "partial": False}
    norm_target = [_norm(l) for l in target_lines]
    first = quote_lines[0]
    for start in range(len(norm_target)):
        if norm_target[start] == first:
            ok = True
            for offset, qline in enumerate(quote_lines):
                idx = start + offset
                if idx >= len(norm_target) or norm_target[idx] != qline:
                    ok = False
                    break
            if ok:
                end = start + len(quote_lines) - 1
                return {"matched": True, "ranges": [(start + 1, end + 1)], "partial": False}
    needle = " ".join(quote_lines)
    for idx, line in enumerate(norm_target):
        if line and (needle in line or line in needle):
            return {"matched": True, "ranges": [(idx + 1, idx + 1)], "partial": True}
    return {"matched": False, "ranges": [], "partial": False}
