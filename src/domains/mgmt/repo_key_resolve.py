"""同名仓跨平台解析（platform-strict repo_key resolution）。

背景：同一个 ``owner/repo`` 可能同时托管在 GitHub 与 GitCode（各一行 managed_repos）。
历史实现有多处解析器走 ``repo_key_candidates(base)`` → 一次查出全部平台候选 →
``LIMIT 1`` 取第一行：库里先返回哪一行，操作就落到哪个平台。症状是所有写操作
（建自动化任务、写仓库级 bot token、解除托管、修复托管）静默打到另一个平台的同名仓，
而读操作也会混进另一个平台的数据。

本模块的唯一口径：

1. 调用方显式给平台（``provider='github'`` 或带前缀的 ``repo_key``）→ 直接用它；
2. 请求上下文已指定平台（``X-Repo-Key`` 头，见 ``kernel.repo_key.current_request_provider``）
   → ``repo_key_candidates`` 已收敛成单键，走候选集即可；
3. 库里同 base 只登记了一行 → 用那一行（裸 owner/repo 的老入口兼容）；
4. 多行且没有任何平台线索 → **返回空串，不猜**。

写操作拿到空串必须显式报错（409/400），绝不静默改平台；读操作可退化为默认前缀展示。
"""

from __future__ import annotations

from src.kernel.config import log


def pick_requested_repo_key(requested: str, owned: list[str]) -> tuple[str, list[str]]:
    """在「该用户在管的仓库」范围内，决定这次写操作该落到哪个 repo_key。

    返回 ``(repo_key, candidates)``；``repo_key`` 为空 + ``candidates`` 非空 表示
    同名仓在多个平台都有、且请求没指明平台 —— 调用方必须报错（409），不许猜。

    口径（与 :func:`resolve_repo_key` 一致，区别是只在 owned 集合里挑，避免越权探测）：
    1. 请求带平台前缀且确实在 owned 里 → 用请求的键；
    2. 请求带平台前缀但不在 owned → 保留请求的平台（权限由 check_repo_access 判 403，
       绝不偷偷换成另一个平台的同名仓）；
    3. 裸 owner/repo：owned 里同 base 只有一行 → 用它；多行 → 不猜；
    4. 裸 owner/repo 且 owned 里没有 → 空候选，交调用方按默认前缀处理。
    """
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
    """把 ``owner/repo``（可带平台前缀）解析成唯一 repo_key。

    返回 ``(repo_key, candidates)``：
    - 解析出唯一结果 → ``(key, [key...])``
    - 存在多个平台的同名仓且无法判定 → ``("", [全部候选...])``（调用方报错并带上候选）
    """
    from src.kernel.repo_key import parse_repo_key, repo_key_candidates, to_repo_key

    raw = (owner_repo or "").strip()
    if not raw:
        return "", []
    # ① 带前缀的输入直接认前缀（前端/CLI 明确表达意图）
    if ":" in raw:
        _p, _o, _r = parse_repo_key(raw)
        if _p and _o and _r:
            return raw, [raw]
    # ② 显式 provider 参数
    _prov = (provider or "").strip()
    if _prov:
        return to_repo_key(raw, provider=_prov), [to_repo_key(raw, provider=_prov)]
    # ③/④ 候选集：请求上下文存在时 repo_key_candidates 已收敛为单键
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
    except Exception as e:  # noqa: BLE001 - fail-open by design: a DB hiccup must not block resolution
        log.warning(f"resolve_repo_key({raw}) 查询失败（非致命）: {e}")
        return to_repo_key(raw), cands
    if len(existing) == 1:
        return existing[0], existing
    if not existing:
        # 一行都没登记：交给调用方按默认前缀处理（例如托管前的探测路径）
        return to_repo_key(raw), []
    # 多平台同名仓并存且无线索 —— 不猜。
    log.warning(
        f"resolve_repo_key({raw}) 同名仓多平台并存且无平台线索，拒绝猜测: {existing}"
    )
    return "", existing