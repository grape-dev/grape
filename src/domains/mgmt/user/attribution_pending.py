"""待认领归属台账的读写实现（Issue #6125）。

背景
----
`_get_user_id_by_gitcode`（`src/domains/runtime/issues_center.py`）的两跳解析
（身份域 `external_identities` → `unified_user_mapping` provider 列）全 miss 时只打
WARNING 返回 None，调用方把 `issue.user_id` 永久写成 0：个人看板（`mine` 查询
`user_id=? OR user_id=0`）出现归属空洞，`scope=user` 引擎派发也拿不到责任人。

本模块是 miss 归属的「台账侧」：miss → 累计一行；该登录名后续解析成功 → 认领该行并把
历史 `issue` 行的归属回填成权威 user_id。**不建占位账号、不引入 NULL、不改 `user_id=0`
的兼容语义**（Spec 决策 B）。

三个对外动作（export 在 `src/domains/mgmt/public/__init__.py`）：
- `upsert_attribution_pending(provider, login, repo_key)`：miss 累计（唯一键 UPSERT）；
- `claim_pending_by_login(provider, login, user_id)`：解析成功后认领（标记 claimed_*）；
- `backfill_from_pending(user_id, provider, login, limit=100)`：认领 + 按仓分页回填历史
  归属（每仓每批 ≤100 行），返回回填的需求行数。

状态机
------
``claimed_user_id`` 的语义是「这一轮 miss 是否已被认领」：
- 新 miss UPSERT 时清空 claimed_*（内容变了，需要重新认领/回填）；
- 认领/回填后置为权威 user_id，后续解析不再重复扫（行仍在，`miss_count` 累计保留）。

跨域写边界
----------
台账表归 mgmt；历史归属在 `issue`（runtime）。回填的历史行由 runtime public 原语
`backfill_issue_user_id_by_login` 写 —— 本模块只决定「回填哪些仓、回填多少」，不直接
碰 runtime 表（owner 域收敛，三库拓扑下才不会 1146）。
"""
from __future__ import annotations

from typing import Any

from src.kernel.config import log
from src.kernel.db_errors import DB_ERRORS

#: 每批回填上限（Spec：分页 ≤100/批，锁内只做短 UPDATE）
#: 数值来源见 docs/issue-6125/pending-values.md（<undecided>：缺积压规模 × 单批持锁时长实测）。
BATCH_LIMIT = 100
#: 单次回填最多扫多少个仓（防御：极端场景同一登录名在几百个仓 miss）
#: 数值来源见 docs/issue-6125/pending-values.md（<undecided>：缺跨仓 miss 数分布实测）。
MAX_REPOS_PER_CALL = 100
#: 台账可见面单次最多返回多少行（运营列表分页上限，独立于回填批量）。
LIST_LIMIT_MAX = 500


def _pub() -> Any:
    """mgmt 本域 public 原语（函数内 import：public 也在本包内惰性反向引用本模块）。"""
    from src.domains.mgmt import public as _p

    return _p


def _norm_provider(provider: Any) -> str:
    """provider 归一（与表列 VARCHAR(32) 同口径）。

    空 provider 保留空串（无仓库上下文的 miss，回填时按空仓跳过）；非 ASCII/超长折到
    ``unknown``（异常形态不该在台账里伪造出平台名）。
    """
    p = str(provider or "").strip().lower()
    if not p:
        return ""
    if len(p) > 32 or not p.isascii():
        return "unknown"
    return p


def _norm_login(platform_login: Any) -> str:
    return str(platform_login or "").strip()


def _norm_repo_key(repo_key: Any) -> str:
    """repo_key 归一为 `provider:owner/name` 形态（台账按仓回填的唯一键）。"""
    raw = str(repo_key or "").strip()
    if not raw:
        return ""
    try:
        from src.kernel.repo_key import to_repo_key

        return to_repo_key(raw) or raw
    except (ImportError, AttributeError, ValueError):  # pragma: no cover - repo_key 解析失败不阻断归属
        return raw


def _norm_user_id(user_id: Any) -> str:
    uid = str(user_id or "").strip()
    return "" if uid in ("", "0", "None") else uid


def _row_to_dict(row: Any) -> dict:
    keys = ("provider", "platform_login", "repo_key", "miss_count",
            "first_seen_at", "last_seen_at", "claimed_user_id", "claimed_at",
            "backfilled_count")
    values = tuple(row or ())
    out: dict[str, Any] = {k: (values[i] if i < len(values) else "") for i, k in enumerate(keys)}
    out["miss_count"] = int(out.get("miss_count") or 0)
    out["backfilled_count"] = int(out.get("backfilled_count") or 0)
    return out


# --------------------------------------------------------------------------- 写：miss


def upsert_pending(provider: Any, platform_login: Any, repo_key: Any = "") -> None:
    """记一次归属 miss（唯一键累计；新 miss 重新武装认领状态）。

    失败一律吞成日志级降级：台账不可用绝不能把「归属解析」本身拖成异常 —— 调用点在
    webhook 热路径上，抛错会让整条事件丢弃。
    """
    login = _norm_login(platform_login)
    if not login:
        return
    try:
        _pub().exec_any("attribution_pending_upsert",
                        (_norm_provider(provider), login, _norm_repo_key(repo_key)))
    except DB_ERRORS + (ImportError, AttributeError) as exc:  # 台账写失败不阻断事件处理

        log.warning(f"attribution_pending upsert failed (provider={provider!r}, login={login!r}): {exc}")


# --------------------------------------------------------------------------- 读


def has_pending(provider: Any, platform_login: Any) -> bool:
    """该登录名是否还有未认领的 miss 行（解析成功后的回填开关）。"""
    login = _norm_login(platform_login)
    if not login:
        return False
    try:
        row = _pub().read_one_any("attribution_pending_exists",
                                  (_norm_provider(provider), login))
    except DB_ERRORS + (ImportError, AttributeError) as exc:

        log.warning(f"attribution_pending exists probe failed (login={login!r}): {exc}")
        return False
    return row is not None


def unclaimed_rows(provider: Any, platform_login: Any, limit: int = BATCH_LIMIT) -> list[dict]:
    """按登录名取「待认领」的台账行（每行一个仓），按 repo_key 升序。"""
    login = _norm_login(platform_login)
    if not login:
        return []
    size = max(1, min(int(limit or BATCH_LIMIT), BATCH_LIMIT))
    try:
        rows = _pub().read_all_any("attribution_pending_rows_by_login",
                                   (_norm_provider(provider), login, size))
    except DB_ERRORS + (ImportError, AttributeError) as exc:

        log.warning(f"attribution_pending read failed (login={login!r}): {exc}")
        return []
    return [_row_to_dict(r) for r in rows]


def list_pending(provider: Any = "", limit: int = BATCH_LIMIT) -> list[dict]:
    """台账可见面：按最后 miss 时间倒序列出（provider 为空 = 全量）。"""
    size = max(1, min(int(limit or BATCH_LIMIT), LIST_LIMIT_MAX))
    prov = _norm_provider(provider) if provider else ""
    try:
        if prov:
            rows = _pub().read_all_any("attribution_pending_list", (prov, size))
        else:
            rows = _pub().read_all_any("attribution_pending_list_all", (size,))
    except DB_ERRORS + (ImportError, AttributeError) as exc:

        log.warning(f"attribution_pending list failed: {exc}")
        return []
    return [_row_to_dict(r) for r in rows]


# --------------------------------------------------------------------------- 认领 / 回填


def claim_by_login(provider: Any, platform_login: Any, user_id: Any) -> int:
    """把该登录名所有未认领的 miss 行标记为已认领，返回影响行数。

    只写台账（mgmt 本域），不做历史回填 —— 回填由 `backfill_from_pending` 驱动。
    """
    login, uid = _norm_login(platform_login), _norm_user_id(user_id)
    if not login or not uid:
        return 0
    try:
        return int(_pub().exec_any("attribution_pending_claim",
                                   (uid, _norm_provider(provider), login)) or 0)
    except DB_ERRORS + (ImportError, AttributeError) as exc:

        log.warning(f"attribution_pending claim failed (login={login!r}): {exc}")
        return 0


def _mark_backfilled(provider: str, login: str, repo_key: str, user_id: str, count: int) -> None:
    try:
        _pub().exec_any("attribution_pending_mark_backfilled",
                        (int(count or 0), user_id, provider, login, repo_key))
    except DB_ERRORS + (ImportError, AttributeError) as exc:

        log.warning(f"attribution_pending mark failed (login={login!r}, repo={repo_key!r}): {exc}")


def backfill_from_pending(user_id: Any, provider: Any, platform_login: Any,
                          limit: int = BATCH_LIMIT) -> int:
    """认领该登录名并回填历史归属，返回回填的 issue 行数。

    Issue #6126 范围标注：**历史数据回填属另立单**（#6126 明确不做回填）——本函数为
    #6125 既有承载，#6126 验收不覆盖回填行为；保留实现供回填专项单复用。

    - 只处理「未认领」的台账行（已认领的说明上一轮已回填过，除非又来了新 miss）；
    - 每仓每批 ≤ `limit`（默认 100）行，循环分页直到该仓 0 行或达 `MAX_REPOS_PER_CALL`；
    - 历史行的写由 runtime public 原语执行（跨域写走 owner 域）。
    """
    login, uid = _norm_login(platform_login), _norm_user_id(user_id)
    if not login or not uid:
        return 0
    prov = _norm_provider(provider)
    rows = unclaimed_rows(prov, login, limit)
    if not rows:
        return 0
    try:
        from src.domains.runtime import public as _rt
    except ImportError as exc:  # 无 runtime 域（worker 精简包）时静默降级

        log.warning(f"attribution backfill skipped (runtime public unavailable): {exc}")
        return 0

    total = 0
    for row in rows[:MAX_REPOS_PER_CALL]:
        repo_key = str(row.get("repo_key") or "")
        if not repo_key:
            _mark_backfilled(prov, login, repo_key, uid, 0)
            continue
        filled = 0
        try:
            filled = int(_rt.backfill_issue_user_id_by_login(repo_key, login, uid, limit) or 0)
        except DB_ERRORS + (ImportError, AttributeError, ValueError) as exc:  # 单仓失败不影响其它仓

            log.warning(f"attribution backfill failed (repo={repo_key!r}, login={login!r}): {exc}")
        total += filled
        _mark_backfilled(prov, login, repo_key, uid, filled)
    # 未处理到的行（超出本批 limit / 单次仓数上限）保持「未认领」，下一次解析成功再扫——
    # 不能在这里无差别 claim：那会把还没回填的仓永久标成已认领（历史归属再也回填不了）。
    if total:
        try:
            from src.domains.mgmt.public import log_audit as _log_audit
            _log_audit(
                "issue_user_id_backfill",
                user_id=uid,
                detail={
                    "provider": prov,
                    "login": login,
                    "user_id": str(uid),
                    "repos": [str(r.get("repo_key") or "") for r in rows[:MAX_REPOS_PER_CALL]],
                    "updated": int(total),
                    "batch_limit": int(limit),
                    "source": "mgmt_backfill_from_pending",
                },
            )
        except Exception as _au:  # noqa: BLE001 - 审计失败必须可见（不再吞成 warning）
            log.error(f"attribution backfill audit failed (login={login!r}): {_au}")
    return total
