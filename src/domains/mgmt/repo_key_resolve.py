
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


def detect_provider(owner: str, repo: str) -> str:
    """判断 owner/repo 属于哪个平台：managed_repos 事实源 → user_repos 无歧义命中。

    平台集合唯一权威 = 仓库平台卡目录（list_vcs_platforms），不再按
    gitcode/github 双前缀硬编码（gitee/gitlab 仓同样可判定）。

    两轮干净结构（2026-10-24 修复，生产 github 同名碰撞事故）：
    - 第一轮**只查 managed_repos**（平台托管事实源），全部在册平台都查，命中即返回；
    - 第二轮才查 user_repos，且**同名冲突（多平台都有用户绑定记录）时不返回、
      回退卡目录首个平台**——用户绑定记录没有资格裁决平台归属的歧义。

    旧实现按 provider 外层循环、managed/user 内层交错，导致"user_repos 里 github: 同名
    记录"压过"managed_repos 里 gitcode: 记录"：GitHub 上存在别人建的同名仓（只有一个
    main 分支）时，分支下拉只显示 main。实测（生产 grape-dev/grape，2026-10-24）：
    GitCode 侧 133 个分支被误判成 GitHub 仓库后只剩 main。
    """
    from src.domains.mgmt.user.db import db_lock, db
    from src.kernel.repo_key import to_repo_key
    from src.domains.runtime.public import list_vcs_platforms

    try:
        _provs = list(list_vcs_platforms())
    except Exception:
        _provs = []

    def _hit(table: str, rk: str) -> bool:
        try:
            with db_lock:
                c = db.cursor()
                c.execute(f"SELECT 1 FROM {table} WHERE repo_key=? LIMIT 1", (rk,))
                return bool(c.fetchone())
        except Exception:
            return False

    if not _provs:
        return ""

    # 第一轮：managed_repos（托管事实源，查到即返回）
    for prov in _provs:
        rk = to_repo_key(f"{owner}/{repo}", provider=prov)
        if _hit("managed_repos", rk):
            return prov

    # 第二轮：user_repos（仅无歧义时采用；同名冲突回退卡目录首个平台）
    _hits = [prov for prov in _provs
             if _hit("user_repos", to_repo_key(f"{owner}/{repo}", provider=prov))]
    if len(_hits) == 1:
        return _hits[0]
    return _provs[0]