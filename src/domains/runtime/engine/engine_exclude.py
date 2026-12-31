import os

ENV_VAR = "RUNTIME_EXCLUDE_ENGINES"


def _norm_token(token: str) -> str:
    raw = (token or "").strip().lower()
    if not raw:
        return ""
    try:
        from src.domains.runtime.engine.instances import canonical_engine_exact
        canonical = canonical_engine_exact(raw)
    except Exception:
        canonical = ""
    return canonical or raw


def excluded_engines() -> frozenset[str]:
    raw = (os.environ.get(ENV_VAR) or "").strip()
    if not raw:
        return frozenset()
    out = set()
    for token in raw.split(","):
        norm = _norm_token(token)
        if norm:
            out.add(norm)
    return frozenset(out)


def is_engine_excluded(engine_name: str | None) -> bool:
    name = (engine_name or "").strip().lower()
    if not name:
        return False
    excluded = excluded_engines()
    if not excluded:
        return False
    if name in excluded:
        return True
    if _norm_token(name) in excluded:
        return True
    if ":" in name:
        slot = name.split(":", 1)[0].strip()
        if slot and (slot in excluded or _norm_token(slot) in excluded):
            return True
    return False
