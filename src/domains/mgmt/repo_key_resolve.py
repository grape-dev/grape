
from __future__ import annotations

from src.kernel.config import log


def pick_requested_repo_key(requested: str, owned: list[str]) -> tuple[str, list[str]]:
    from src.kernel.repo_key import from_repo_key, to_repo_key

    raw = (requested or "").strip()
    if not raw:
        return "", []
    _owned = [k for k in (owned or []) if k]
    if ":" in raw:
        prov, base = raw.split(":", 1)
        prov, base = prov.strip(), base.strip()
        if not prov or not base:
            return "", []
        key = f"{prov}:{base}"
        return key, [key]
    base = raw
    cands = [k for k in _owned if from_repo_key(k) == base]
    if len(cands) == 1:
        return cands[0], cands
    if len(cands) > 1:
        log.warning(f"pick_requested_repo_key({raw}) 同名仓多平台并存且未指明平台，拒绝猜测: {cands}")
        return "", sorted(cands)
    return to_repo_key(base), []


def resolve_repo_key(owner_repo: str, provider: str = "") -> tuple[str, list[str]]:
    from src.kernel.repo_key import parse_repo_key, repo_key_candidates, to_repo_key

    raw = (owner_repo or "").strip()
    if not raw:
        return "", []
    if ":" in raw:
        _p, _o, _r = parse_repo_key(raw)
        if _p and _o and _r:
            return raw, [raw]
    _prov = (provider or "").strip()
    if _prov:
        return to_repo_key(raw, provider=_prov), [to_repo_key(raw, provider=_prov)]
    cands = [c for c in repo_key_candidates(raw) if ":" in c]
    if not cands:
        return to_repo_key(raw), []
    if len(cands) == 1:
        return cands[0], cands
    try:
        from src.kernel.session_manager import db, db_lock

        ph = ",".join("?" * len(cands))
        with db_lock:
            rows = db.cursor().execute(
                f"SELECT repo_key FROM managed_repos WHERE repo_key IN ({ph})", tuple(cands)
            ).fetchall()
        existing = [r[0] for r in rows if r and r[0]]
    except Exception as e:
        log.warning(f"resolve_repo_key({raw}) 查询失败（非致命）: {e}")
        return to_repo_key(raw), cands
    if len(existing) == 1:
        return existing[0], existing
    if not existing:
        return to_repo_key(raw), []
    log.warning(
        f"resolve_repo_key({raw}) 同名仓多平台并存且无平台线索，拒绝猜测: {existing}"
    )
    return "", existing
