"""组织仓库清单枚举与补全同步（Issue #5231）。

问题（用户反馈 #21348，Issue #5231）：关联 GitCode 组织 ``AIDevSpace`` 后，
``grape_t_org_repo_map`` 里该组织只有 1 条映射，而组织命名空间下可见仓库达
248 个 —— 其余 247 个仓库在工作台不可见、无法关联。根因是平台从不枚举组织的
VCS 命名空间：地图行只在「已关联仓库被分析」时由 ``analyze_repo`` 写入。

本模块补齐这条链路：

1. **枚举**（``discover_org_repos``）：``RepoCapability.list_namespace_repos``
   按页拉到空页/短页为止（受 ``max_pages`` 上限保护），返回已拉取集合 + 是否截断 +
   结构化的失败原因（**绝不**用空列表冒充「组织下没有仓库」）；
2. **落库**（``org_repo_map.ensure_repo_entries``）：以 ``(org_id, repo_key)``
   幂等登记，重复同步不新增行、不清空已有分析结果；
3. **台账**（``grape_t_org_repo_sync``）：记录 status/reason/fetched/truncated/
   synced_at，供工作台区分「组织未同步」「组织下无可见仓库」「权限不足」；
4. **触发**：组织 provisioning ready 后触发一次；mgmt sweep 对存量组织补全；
   可关联清单接口在状态缺失/过期时懒触发（``?refresh=1`` 同步穿透）。

设计取向：同步是**只读上游 + 幂等本地写**，任何失败都退化为「带原因的降级」，
不阻断组织关联、不影响既有可关联清单口径（未托管仓只是多带 ``state`` 标注）。
"""
from __future__ import annotations

import math
import os
import threading
from datetime import datetime, timezone

from src.domains.mgmt.user.org_db import db as org_db
from src.domains.mgmt.user.org_db import db_lock as org_db_lock
from src.domains.mgmt.user.org_db import get_org, is_org_personal
from src.kernel.config import log
from src.kernel.repo_key import parse_repo_key, to_repo_key

SYNC_TABLE = "grape_t_org_repo_sync"

# ---- 同步状态（与 grape_t_org_repo_sync.status 同义词表）----
STATUS_NONE = "none"                      # 从未同步
STATUS_OK = "ok"                          # 全部取到
STATUS_PARTIAL = "partial"                # 部分页失败但已拿到一部分
STATUS_TRUNCATED = "truncated"            # 触到分页上限，清单可能不全
STATUS_EMPTY = "empty"                    # 同步成功，组织命名空间确实没有仓库
STATUS_PERMISSION_DENIED = "permission_denied"
STATUS_NAMESPACE_UNRESOLVED = "namespace_unresolved"
STATUS_UNSUPPORTED = "unsupported_provider"
STATUS_MISSING_CREDENTIAL = "missing_credential"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"                # 个人组织不参与

#: 「不需要再同步」的状态：成功类（含确实为空）在 TTL 内直接复用。
_FRESH_STATUSES = frozenset({STATUS_OK, STATUS_TRUNCATED, STATUS_EMPTY})

#: 非新鲜但「再试可能变好」的状态：这些状态下按 ``updated_at`` 做冷却退避，
#: 避免清单每被打开一次就新起后台线程打上游（Issue #5231 复审 Required）。
_BACKOFF_STATUSES = frozenset({
    STATUS_PARTIAL, STATUS_PERMISSION_DENIED, STATUS_FAILED,
    STATUS_MISSING_CREDENTIAL, STATUS_NAMESPACE_UNRESOLVED,
})

REASON_PAGE_LIMIT = "PAGE_LIMIT_TRUNCATED"
REASON_PAGE_SIZE_MISMATCH = "PAGE_SIZE_MISMATCH"
REASON_ORG_NAMESPACE_EMPTY = "ORG_NAMESPACE_EMPTY"
REASON_ORG_NAMESPACE_UNRESOLVED = "ORG_NAMESPACE_UNRESOLVED"
REASON_ORG_NAMESPACE_NOT_ORG = "ORG_NAMESPACE_NOT_ORG"
REASON_UPSTREAM_403 = "UPSTREAM_403"
REASON_UPSTREAM_404 = "UPSTREAM_404"
REASON_UPSTREAM_ERROR = "UPSTREAM_ERROR"
REASON_UNSUPPORTED_PROVIDER = "UNSUPPORTED_PROVIDER"
REASON_MISSING_CREDENTIAL = "MISSING_CREDENTIAL"
REASON_ORG_PERSONAL = "ORG_PERSONAL"
REASON_ORG_NOT_FOUND = "ORG_NOT_FOUND"

_DEFAULT_PAGE_SIZE = 100      # 上游 per_page 上限
_DEFAULT_MAX_PAGES = 40       # 100 × 40 = 4000 仓，足够覆盖当前最大组织
_DEFAULT_TTL_SECONDS = 6 * 3600
_DEFAULT_FAILURE_BACKOFF_SECONDS = 300  # 失败/部分成功后再次懒触发的冷却期

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()
_INFLIGHT: set[str] = set()
_INFLIGHT_GUARD = threading.Lock()
_ENSURED_DB_KEYS: set[tuple] = set()
_ENSURE_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# 配置（运行时读取，改环境变量即时生效；非法值回落默认）
# ---------------------------------------------------------------------------

def _env_int(name: str, default: int, *, low: int, high: int) -> int:
    raw = str(os.environ.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    if value < low:
        return low
    return min(value, high)


def page_size() -> int:
    """单页仓库数（``ORG_REPO_INVENTORY_PAGE_SIZE``，1..100）。"""
    return _env_int("ORG_REPO_INVENTORY_PAGE_SIZE", _DEFAULT_PAGE_SIZE, low=1, high=100)


def max_pages() -> int:
    """分页上限（``ORG_REPO_INVENTORY_MAX_PAGES``，1..200）；触顶即 truncated。"""
    return _env_int("ORG_REPO_INVENTORY_MAX_PAGES", _DEFAULT_MAX_PAGES, low=1, high=200)


def ttl_seconds() -> int:
    """同步结果新鲜期（``ORG_REPO_INVENTORY_TTL_SECONDS``），默认 6 小时。"""
    return _env_int("ORG_REPO_INVENTORY_TTL_SECONDS", _DEFAULT_TTL_SECONDS,
                    low=0, high=7 * 24 * 3600)


def failure_backoff_seconds() -> int:
    """失败/部分成功后的懒触发冷却期（``ORG_REPO_INVENTORY_FAILURE_BACKOFF_SECONDS``）。

    默认 300s：``partial``/``permission_denied``/``failed``/``missing_credential``
    在冷却期内不再排新的后台同步（``?refresh=1`` 仍同步穿透）。
    """
    return _env_int("ORG_REPO_INVENTORY_FAILURE_BACKOFF_SECONDS",
                    _DEFAULT_FAILURE_BACKOFF_SECONDS, low=0, high=7 * 24 * 3600)


def _env_float(name: str, default: float, *, low: float, high: float) -> float:
    """浮点版 ``_env_int``：非法值/空值回落默认，越界钳制——模块导入期绝不解析。"""
    raw = str(os.environ.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value):
        # nan / inf 同属非法响应：inf 会被钳制藏起来，nan 会让下游
        # `threading.Lock.acquire(timeout=nan)` 抛 ValueError（CS3-08）。
        return default
    if value < low:
        return low
    return min(value, high)


def lock_timeout_seconds() -> float:
    """同组织同步的进程内锁等待（``ORG_REPO_INVENTORY_LOCK_TIMEOUT_SECONDS``，0.1..60s）。

    正常路径先由 ``_INFLIGHT`` 短路，只有它与锁不同步的兜底才走到这里；
    等超过该值说明另一线程确实在跑，直接报 busy 比排队收益大。
    数值来源：待测量（undecided: 同步锁竞争/慢库压测）——当前为保守初值。
    """
    return _env_float("ORG_REPO_INVENTORY_LOCK_TIMEOUT_SECONDS", 1.0, low=0.1, high=60.0)


def backfill_limit() -> int:
    """存量补全每轮最多处理的组织数（``ORG_REPO_INVENTORY_BACKFILL_LIMIT``，1..50）。"""
    return _env_int("ORG_REPO_INVENTORY_BACKFILL_LIMIT", 3, low=1, high=50)


def backfill_min_age_seconds() -> int:
    """存量补全只挑超过该秒数未成功同步的组织（与 TTL/退避同量纲）。"""
    return _env_int("ORG_REPO_INVENTORY_BACKFILL_MIN_AGE_SECONDS", 600,
                    low=0, high=7 * 24 * 3600)


# ---------------------------------------------------------------------------
# 并发（进程内 per-org 互斥：懒触发/补全/供给钩子可能同时打过来）
# ---------------------------------------------------------------------------

def _org_lock(org_id: str) -> threading.Lock:
    key = str(org_id)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[key] = lock
        return lock


def _try_begin(org_id: str) -> bool:
    """标记该组织的同步在途；已有人在跑返回 False（调用方不放大上游调用）。"""
    key = str(org_id)
    with _INFLIGHT_GUARD:
        if key in _INFLIGHT:
            return False
        _INFLIGHT.add(key)
        return True


def _end(org_id: str) -> None:
    with _INFLIGHT_GUARD:
        _INFLIGHT.discard(str(org_id))


def is_syncing(org_id: str) -> bool:
    with _INFLIGHT_GUARD:
        return str(org_id) in _INFLIGHT


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 台账（grape_t_org_repo_sync）
# ---------------------------------------------------------------------------

def _db_identity() -> tuple:
    return (
        os.environ.get("DEVOPS_DB_PATH", ""),
        os.environ.get("GRAPE_DSN_MGMT", ""),
        os.environ.get("DEVOPS_DB_BACKEND", ""),
    )


def ensure_sync_table() -> None:
    """懒建表（幂等）：迁移 202612070002 已建则空转；单测/新库首次可用。"""
    key = _db_identity()
    if key in _ENSURED_DB_KEYS:
        return
    try:
        from src.kernel import table_ownership as _own

        if _own.should_skip(SYNC_TABLE):
            _ENSURED_DB_KEYS.add(key)
            return
    except Exception as exc:  # noqa: BLE001 - 归属守卫不可用不阻断
        log.debug(f"org_repo_inventory ownership guard unavailable: {exc}")
    from src.domains.mgmt.migrations.org_repo_sync_table import (
        ensure_org_repo_sync_table,
    )

    with _ENSURE_LOCK:
        if key in _ENSURED_DB_KEYS:
            return
        ensure_org_repo_sync_table()
        _ENSURED_DB_KEYS.add(key)


def _row_to_state(row, cols) -> dict:
    data = dict(zip(cols, row))
    return {
        "org_id": str(data.get("org_id") or ""),
        "provider": str(data.get("provider") or ""),
        "namespace_owner": str(data.get("namespace_owner") or ""),
        "status": str(data.get("status") or STATUS_NONE),
        "reason_code": str(data.get("reason_code") or ""),
        "reason": str(data.get("reason") or ""),
        "fetched": int(data.get("fetched") or 0),
        "merged": int(data.get("merged") or 0),
        "created": int(data.get("created") or 0),
        "pages": int(data.get("pages") or 0),
        "truncated": bool(int(data.get("truncated") or 0)),
        "synced_at": str(data.get("synced_at") or ""),
        "last_error": str(data.get("last_error") or ""),
        "updated_at": str(data.get("updated_at") or ""),
    }


def get_sync_state(org_id: str) -> dict:
    """读同步台账（无行返回 ``{}``，调用方按「从未同步」处理）。"""
    ensure_sync_table()
    with org_db_lock:
        c = org_db.cursor()
        c.execute(
            "SELECT org_id, provider, namespace_owner, status, reason_code, reason, "
            "fetched, merged, created, pages, truncated, synced_at, last_error, updated_at "
            f"FROM {SYNC_TABLE} WHERE org_id=?",
            (str(org_id),),
        )
        row = c.fetchone()
        if not row:
            return {}
        cols = [d[0] for d in c.description]
    return _row_to_state(row, cols)


def _write_sync_state(org_id: str, **fields) -> dict:
    """幂等写台账：UPDATE 命中则更新，否则 INSERT（同一事务）。"""
    ensure_sync_table()
    allowed = ("provider", "namespace_owner", "status", "reason_code", "reason",
               "fetched", "merged", "created", "pages", "truncated", "synced_at",
               "last_error")
    values = {k: v for k, v in fields.items() if k in allowed}
    with org_db_lock:
        c = org_db.cursor()
        row = c.execute(
            f"SELECT org_id FROM {SYNC_TABLE} WHERE org_id=?", (str(org_id),),
        ).fetchone()
        if row is None:
            cols = ["org_id"] + list(values.keys())
            placeholders = ", ".join("?" * len(cols))
            c.execute(
                f"INSERT INTO {SYNC_TABLE} ({', '.join(cols)}) VALUES ({placeholders})",
                (str(org_id), *values.values()),
            )
        else:
            if values:
                assignments = ", ".join(f"{k}=?" for k in values)
                c.execute(
                    f"UPDATE {SYNC_TABLE} SET {assignments}, updated_at=datetime('now') "
                    "WHERE org_id=?",
                    (*values.values(), str(org_id)),
                )
        org_db.commit()
    return get_sync_state(org_id)


def _is_fresh(state: dict, *, ttl: "int | None" = None) -> bool:
    """状态是否还新鲜（成功类且在 TTL 内）。"""
    if not state:
        return False
    status = str(state.get("status") or STATUS_NONE)
    if status == STATUS_EMPTY:
        # 「确实没有仓库」也算成功结果；但要让用户能通过 refresh 重查。
        status = STATUS_OK
    if status not in _FRESH_STATUSES:
        return False
    synced_at = str(state.get("synced_at") or "")
    if not synced_at:
        return False
    window = ttl_seconds() if ttl is None else max(0, int(ttl))
    if window <= 0:
        return False
    try:
        stamp = datetime.fromisoformat(synced_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - stamp).total_seconds()
    return age <= window


def _in_backoff(state: dict) -> bool:
    """非新鲜失败状态是否仍在冷却期（按台账 ``updated_at``）。

    只对 ``_BACKOFF_STATUSES`` 生效；``?refresh=1`` 由调用方直接穿透，不受
    本函数约束。原因是这些状态每次懒触发都会重新打上游（``partial`` 一次最多
    ``max_pages`` 页），多人/重复刷新会放大调用量并撞上游限速。
    """
    if not state or str(state.get("status") or "") not in _BACKOFF_STATUSES:
        return False
    updated_at = str(state.get("updated_at") or "")
    if not updated_at:
        return False
    window = failure_backoff_seconds()
    if window <= 0:
        return False
    try:
        stamp = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - stamp).total_seconds() < window


# ---------------------------------------------------------------------------
# 命名空间 / 凭据解析
# ---------------------------------------------------------------------------

def _owner_account(org: dict) -> tuple[str, str, str]:
    """组织 owner 身份 → (user_id, username, login_provider)。"""
    owner_id = str(org.get("owner_id") or "").strip()
    username = f"user-{owner_id}" if owner_id else ""
    login_provider = ""
    try:
        from src.domains.mgmt.auth.grape_account_db import get_grape_account_by_id

        account = get_grape_account_by_id(owner_id) or {}
        username = str(account.get("username") or username)
        login_provider = str(account.get("login_provider") or "")
    except Exception as exc:  # noqa: BLE001 - 账号域不可用不阻断（username 兜底）
        log.debug(f"org_repo_inventory account lookup failed org={org.get('id')}: {exc}")
    return owner_id, username, login_provider


def resolve_provider(org: dict) -> str:
    """组织应的仓库平台：显式配置 → 组织仓库 repo_key 前缀 → 空串（交由 token 探测）。"""
    configured = str(org.get("org_repo_provider") or "").strip().lower()
    if configured:
        return configured
    provider, _owner, _repo = parse_repo_key(str(org.get("org_repo_key") or ""))
    return str(provider or "").strip().lower()


def resolve_namespace(org: dict, provider: str, token: str) -> tuple[str, str, str]:
    """解析「该组织对应的 VCS 命名空间 login」→ ``(owner, reason_code, reason)``。

    顺序：
    1. ``organization.org_repo_owner``（建组织时显式选的载体空间，GitCode 组织 login）；
    2. 组织仓库 ``org_repo_key`` 的 owner 段；
    3. 该 token 的组织命名空间清单里与组织 ``slug`` 同名（忽略大小写）的那一个。

    都拿不到 → ``("", REASON_ORG_NAMESPACE_UNRESOLVED, 原因)`` —— 明确说
    「无法确定组织命名空间」，绝不用空列表冒充「组织下没有仓库」。
    """
    configured = str(org.get("org_repo_owner") or "").strip()
    if configured:
        return configured, "", ""
    _provider, owner, _repo = parse_repo_key(str(org.get("org_repo_key") or ""))
    owner = str(owner or "").strip()
    if owner:
        return owner, "", ""
    slug = str(org.get("slug") or "").strip().lower()
    if slug and token and provider:
        try:
            from src.domains.mgmt.user.namespaces import list_org_namespaces

            for ref in list_org_namespaces(provider, token) or []:
                path = str(getattr(ref, "path", "") or "").strip()
                name = str(getattr(ref, "name", "") or "").strip()
                if path and (path.lower() == slug or name.lower() == slug):
                    return path, "", ""
        except Exception as exc:  # noqa: BLE001 - 命名空间清单失败按未解析处理
            log.warning(
                f"org_repo_inventory namespace lookup failed org={org.get('id')}: {exc}")
    return "", REASON_ORG_NAMESPACE_UNRESOLVED, (
        "无法确定该组织对应的 VCS 组织命名空间：请先在组织设置里绑定一个组织仓库"
        "（或指定组织空间），再重新同步组织仓库清单。"
    )


def _resolve_token(org: dict, provider: str) -> tuple[str, str, str]:
    """取组织 owner 在该平台的 token → ``(token, reason_code, reason)``。"""
    if not provider:
        return "", REASON_MISSING_CREDENTIAL, (
            "无法确定组织所用的代码平台：请在组织设置里指定组织仓库平台后重试。")
    _uid, username, _login_provider = _owner_account(org)
    try:
        from src.api.deps import get_user_token_for

        token = get_user_token_for(username, user_id=_uid, provider=provider) or ""
    except Exception as exc:  # noqa: BLE001 - 凭据域不可用按缺凭据处理
        log.warning(f"org_repo_inventory token lookup failed org={org.get('id')}: {exc}")
        token = ""
    if token:
        return token, "", ""
    return "", REASON_MISSING_CREDENTIAL, (
        f"组织 {provider} 凭据不可用（组织所有者未绑定或凭据已过期）："
        "请让组织所有者重新绑定代码平台账号后重试，否则无法枚举组织下全部仓库。")


# ---------------------------------------------------------------------------
# 枚举
# ---------------------------------------------------------------------------

def _reason_for_upstream(exc: Exception) -> tuple[str, str, str]:
    """上游异常 → ``(status, reason_code, reason)``。"""
    code = 0
    try:
        code = int(getattr(exc, "status_code", 0) or 0)
    except (TypeError, ValueError):
        code = 0
    if code == 403:
        return (STATUS_PERMISSION_DENIED, REASON_UPSTREAM_403,
                "代码平台拒绝访问该组织仓库列表（403）：当前凭据在组织中权限不足"
                "（需要组织成员/管理员）。请在平台上确认权限后重新同步。")
    if code == 404:
        return (STATUS_NAMESPACE_UNRESOLVED, REASON_UPSTREAM_404,
                "代码平台返回 404：该组织命名空间不存在或当前凭据不可见。"
                "请确认组织名称/载体空间配置后重新同步。")
    if code == 401:
        return (STATUS_MISSING_CREDENTIAL, REASON_MISSING_CREDENTIAL,
                "代码平台凭据已失效（401）：请让组织所有者重新绑定账号后重新同步。")
    text = str(exc)[:300]
    return (STATUS_FAILED, REASON_UPSTREAM_ERROR,
            f"拉取组织仓库列表失败：{text or '上游异常'}")


def discover_org_repos(provider: str, owner: str, token: str, *,
                       page_size_override: "int | None" = None,
                       max_pages_override: "int | None" = None) -> dict:
    """按页枚举组织命名空间下全部仓库。

    返回 ``{"status", "reason_code", "reason", "repos", "pages", "fetched",
    "truncated", "error"}``；``repos`` 已按 ``repo_key`` 去重并保序。
    """
    from src.domains.mgmt.vcs import create_provider

    size = max(1, min(int(page_size_override or page_size()), 100))
    pages_limit = max(1, int(max_pages_override or max_pages()))
    result = {"status": STATUS_FAILED, "reason_code": "", "reason": "",
              "repos": [], "pages": 0, "fetched": 0, "truncated": False, "error": ""}
    try:
        port = create_provider(provider)
    except Exception as exc:  # noqa: BLE001 - 未登记平台按不支持处理
        result.update(status=STATUS_UNSUPPORTED, reason_code=REASON_UNSUPPORTED_PROVIDER,
                      reason=f"暂不支持枚举 {provider or '未知'} 平台的组织仓库：{exc}",
                      error=str(exc))
        return result

    repos: list[dict] = []
    seen: set[str] = set()
    truncated = False
    pages = 0
    total_reported = 0
    failed: "tuple[str, str, str] | None" = None
    for page in range(1, pages_limit + 1):
        try:
            payload = port.list_namespace_repos(token, owner, page=page, per_page=size)
        except Exception as exc:  # noqa: BLE001 - 分类为用户可执行原因
            failed = _reason_for_upstream(exc)
            break
        if isinstance(payload, dict) and payload.get("error"):
            code = str(payload.get("error") or "")
            if code == "unsupported_provider":
                result.update(
                    status=STATUS_UNSUPPORTED,
                    reason_code=REASON_UNSUPPORTED_PROVIDER,
                    reason=f"暂不支持枚举 {provider} 平台的组织仓库（该平台未提供命名空间"
                           "仓库清单端口）。",
                    error=code, pages=pages, fetched=len(repos))
                return result
            failed = (STATUS_FAILED, REASON_UPSTREAM_ERROR,
                      f"拉取组织仓库列表失败：{code}")
            break
        items = list((payload or {}).get("items") or [])
        pages = page
        try:
            payload_total = int((payload or {}).get("total") or 0)
        except (TypeError, ValueError):
            payload_total = 0
        if payload_total > total_reported:
            total_reported = payload_total
        new_count = 0
        for item in items:
            full_name = str((item or {}).get("full_name") or "").strip()
            if not full_name or "/" not in full_name:
                path = str((item or {}).get("path") or (item or {}).get("name") or "").strip()
                if not path:
                    continue
                full_name = f"{owner}/{path}"
            repo_key = str((item or {}).get("repo_key") or "").strip() or to_repo_key(
                full_name, provider=provider)
            if not repo_key or repo_key in seen:
                continue
            seen.add(repo_key)
            new_count += 1
            repos.append({
                "repo_key": repo_key,
                "full_name": full_name,
                "name": full_name.split("/", 1)[1] if "/" in full_name else full_name,
                "private": bool((item or {}).get("private"))
                or str((item or {}).get("visibility") or "").strip().lower() == "private",
            })
        # Issue #5231 复审 Required：完成判定必须用上游 total 交叉校验。
        # 「短页即止」在上游钳制 per_page（返回页大小 < 请求值）时会静默只取
        # 首页并报 status=ok——正是本单要消除的「静默不全」。
        if total_reported and len(repos) >= total_reported:
            break
        if not items:
            break
        if len(items) < size:
            if total_reported and len(repos) < total_reported and new_count:
                # 短页但总数没取满：上游按自己的页大小切片，继续翻页而不是收工
                continue
            break
        if page == pages_limit:
            truncated = True
    total = {"status": STATUS_OK, "reason_code": "", "reason": "",
             "repos": repos, "pages": pages, "fetched": len(repos),
             "truncated": truncated, "error": ""}
    if failed is not None:
        status, reason_code, reason = failed
        if repos:
            total.update(status=STATUS_PARTIAL, reason_code=reason_code,
                         reason=f"已同步 {len(repos)} 个仓库，但拉取未完成：{reason}",
                         error=reason)
        else:
            total.update(status=status, reason_code=reason_code, reason=reason,
                         error=reason)
        return total
    if truncated:
        total.update(
            status=STATUS_TRUNCATED,
            reason_code=REASON_PAGE_LIMIT,
            reason=f"组织仓库数超过分页上限（{pages_limit} 页 × {size} 条），"
                   "清单可能不完整：请提高 ORG_REPO_INVENTORY_MAX_PAGES 后重新同步。")
    elif total_reported and len(repos) < total_reported:
        # 上游报告的总数没取满：上游钳制了 per_page、分页提前结束或凭据只
        # 能看到部分仓库。绝不用 status=ok 收尾（Issue #5231 复审 Required）。
        total.update(
            status=STATUS_PARTIAL,
            reason_code=REASON_PAGE_SIZE_MISMATCH,
            truncated=True,
            reason=(f"上游报告共 {total_reported} 个仓库，本次仅取到 {len(repos)} 个："
                    "上游可能钳制了页大小或分页提前结束，清单不完整。"
                    "请稍后重新同步；必要时调小 ORG_REPO_INVENTORY_PAGE_SIZE。"))
    elif not repos:
        total.update(status=STATUS_EMPTY, reason_code=REASON_ORG_NAMESPACE_EMPTY,
                     reason="同步成功，但该组织命名空间下没有当前凭据可见的仓库"
                            "（若确认平台上有仓库，请检查凭据权限后重新同步）。")
    return total


# ---------------------------------------------------------------------------
# 同步（枚举 → 落库 → 台账）
# ---------------------------------------------------------------------------

def _empty_state(org_id: str) -> dict:
    return {
        "org_id": str(org_id), "provider": "", "namespace_owner": "",
        "status": STATUS_NONE, "reason_code": "", "reason": "",
        "fetched": 0, "merged": 0, "created": 0, "pages": 0, "truncated": False,
        "synced_at": "", "last_error": "", "updated_at": "",
    }


def sync_org_inventory(org_id: str, *, actor_id: str = "", trigger: str = "manual",
                       force: bool = False) -> dict:
    """同步一个组织的仓库清单（幂等；失败退化为带原因的降级）。

    ``force=False`` 且台账状态仍在 TTL 内 → 直接复用（``cached``）。
    返回 ``{"org_id", "status", "reason_code", "reason", "fetched", "merged",
    "created", "pages", "truncated", "synced_at", "cached", "busy", "synced"}``。
    """
    org = get_org(org_id)
    if not org:
        state = _write_sync_state(
            org_id, status=STATUS_FAILED, reason_code=REASON_ORG_NOT_FOUND,
            reason="组织不存在")
        return {**state, "cached": False, "busy": False, "synced": False}
    if is_org_personal(org_id):
        state = _write_sync_state(
            org_id, status=STATUS_SKIPPED, reason_code=REASON_ORG_PERSONAL,
            reason="个人空间不做组织仓库枚举")
        return {**state, "cached": False, "busy": False, "synced": False}

    current = get_sync_state(org_id)
    if not force and _is_fresh(current):
        return {**current, "cached": True, "busy": False, "synced": False}
    if not force and _in_backoff(current):
        # 失败/部分成功后的冷却期：非 refresh 的调用方直接复用台账，不再打上游
        # （Issue #5231 复审 Required：不放大上游调用）。
        return {**current, "cached": True, "busy": False, "synced": False,
                "backoff": True}

    if not _try_begin(org_id):
        return {**(current or _empty_state(org_id)), "cached": bool(current),
                "busy": True, "synced": False}
    lock = _org_lock(org_id)
    acquired = lock.acquire(timeout=lock_timeout_seconds())
    if not acquired:
        # 同进程另一个线程正持锁跑该组织（_INFLIGHT 与锁不同步时的兜底）：
        # 直接报忙，不并发打上游、不双写台账。
        _end(org_id)
        return {**(current or _empty_state(org_id)), "cached": bool(current),
                "busy": True, "synced": False}
    try:
        provider = resolve_provider(org)
        token, reason_code, reason = _resolve_token(org, provider)
        if not token:
            owner = str(org.get("org_repo_owner") or "").strip()
            state = _write_sync_state(
                org_id, provider=provider, namespace_owner=owner,
                status=STATUS_MISSING_CREDENTIAL, reason_code=reason_code,
                reason=reason, last_error=reason)
            log.warning(f"org_repo_inventory sync skipped org={org_id}: {reason_code}")
            return {**state, "cached": False, "busy": False, "synced": False}

        namespace, ns_code, ns_reason = resolve_namespace(org, provider, token)
        if not namespace:
            state = _write_sync_state(
                org_id, provider=provider, status=STATUS_NAMESPACE_UNRESOLVED,
                reason_code=ns_code, reason=ns_reason, last_error=ns_reason)
            log.warning(f"org_repo_inventory namespace unresolved org={org_id}: {ns_code}")
            return {**state, "cached": False, "busy": False, "synced": False}

        discovery = discover_org_repos(provider, namespace, token)
        merged = {"created": 0, "existing": 0, "total": 0}
        if discovery.get("repos"):
            from src.domains.mgmt.org_repo_map import ensure_repo_entries

            merged = ensure_repo_entries(org_id, discovery.get("repos") or [])
        status = str(discovery.get("status") or STATUS_FAILED)
        success = status in (STATUS_OK, STATUS_TRUNCATED, STATUS_EMPTY, STATUS_PARTIAL)
        fields: dict = {
            "provider": provider,
            "namespace_owner": namespace,
            "status": status,
            "reason_code": str(discovery.get("reason_code") or ""),
            "reason": str(discovery.get("reason") or ""),
            "last_error": str(discovery.get("error") or ""),
        }
        if success:
            # 只有真正拉取过的状态才更新计数与同步时间：失败（403/401/5xx）
            # 不能把上次成功的 fetched/merged/created/pages/synced_at 清零
            # （Issue #5231 复审 Optional——一次瞬时 5xx 不该抹掉上次成功记录）。
            fields.update(
                fetched=int(discovery.get("fetched") or 0),
                merged=int(merged.get("total") or 0),
                created=int(merged.get("created") or 0),
                pages=int(discovery.get("pages") or 0),
                truncated=1 if discovery.get("truncated") else 0,
                synced_at=_utc_now(),
            )
        state = _write_sync_state(org_id, **fields)
        log.info(
            f"org_repo_inventory synced org={org_id} trigger={trigger} actor={actor_id} "
            f"status={status} fetched={discovery.get('fetched')} "
            f"merged={merged.get('total')} created={merged.get('created')} "
            f"truncated={discovery.get('truncated')}")
        return {**state, "cached": False, "busy": False, "synced": True}
    except Exception as exc:  # noqa: BLE001 - 同步失败不影响组织关联/清单可用性
        message = str(exc)[:500]
        log.warning(f"org_repo_inventory sync failed org={org_id}: {message}")
        try:
            state = _write_sync_state(
                org_id, status=STATUS_FAILED, reason_code=REASON_UPSTREAM_ERROR,
                reason=f"同步组织仓库清单失败：{message}", last_error=message)
        except Exception:  # noqa: BLE001 - 台账写失败仍要返回可读结果
            state = _empty_state(org_id)
            state.update(status=STATUS_FAILED, reason_code=REASON_UPSTREAM_ERROR,
                         reason=f"同步组织仓库清单失败：{message}")
        return {**state, "cached": False, "busy": False, "synced": False}
    finally:
        if acquired:
            lock.release()
        _end(org_id)


def schedule_inventory_sync(org_id: str, *, actor_id: str = "",
                            trigger: str = "auto", delay: float = 0.0) -> None:
    """后台触发一次同步（best-effort，永不抛给调用方）。"""
    def _run():
        if delay:
            import time as _time

            _time.sleep(max(0.0, float(delay)))
        try:
            sync_org_inventory(org_id, actor_id=actor_id, trigger=trigger, force=True)
        except Exception as exc:  # noqa: BLE001
            log.warning(f"org_repo_inventory background sync failed org={org_id}: {exc}")

    threading.Thread(target=_run, name=f"org-repo-inventory-{org_id}",
                     daemon=True).start()


def maybe_sync_inventory(org_id: str, *, refresh: bool = False) -> dict:
    """清单接口用：状态新鲜/失败冷却中则零上游调用；否则触发后台同步。

    ``refresh=True``（``?refresh=1``）同步穿透 TTL 与失败冷却。返回
    ``{"state": {...}, "pending": bool}``；冷却中额外带 ``"backoff": True``。
    """
    state = get_sync_state(org_id)
    if refresh:
        state = sync_org_inventory(org_id, trigger="refresh", force=True)
        return {"state": state, "pending": False}
    if _is_fresh(state):
        return {"state": state, "pending": False}
    if is_syncing(org_id):
        return {"state": state, "pending": True}
    if _in_backoff(state):
        # Issue #5231 复审 Required：partial/403/401/failed 状态下清单每次被
        # 打开都新起后台线程打上游（partial 最多 max_pages 页）会放大调用量，
        # 冷却期内直接复用台账，等退避窗口结束或用户显式 refresh。
        return {"state": state, "pending": False, "backoff": True}
    schedule_inventory_sync(org_id, trigger="lazy")
    return {"state": state, "pending": True}


def backfill_org_inventories(
    limit: int | None = None,
    min_age_seconds: int | None = None,
) -> int:
    """存量补全：为「已关联但清单缺失/过期」的团队组织各做一次同步。

    只在 mgmt 的 org sweep 循环里调用；有界（``limit``）+ 进程内 in-flight 互斥，
    并发/重复调用不会放大上游调用量。默认值在调用时读环境变量（非法值回落）。
    """
    limit = max(1, min(int(limit if limit is not None else backfill_limit()), 50))
    min_age_seconds = int(
        min_age_seconds if min_age_seconds is not None else backfill_min_age_seconds())
    try:
        with org_db_lock:
            rows = org_db.cursor().execute(
                "SELECT id FROM organization "
                "WHERE COALESCE(is_personal,0)=0 AND provision_status='ready' "
                "ORDER BY updated_at ASC LIMIT ?",
                (limit * 10,),
            ).fetchall()
    except Exception as exc:  # noqa: BLE001
        log.warning(f"backfill_org_inventories query failed: {exc}")
        return 0
    picked: list[str] = []
    now = datetime.now(timezone.utc)
    for row in rows:
        org_id = str(row[0] or "")
        if not org_id:
            continue
        if is_syncing(org_id):
            continue
        state = get_sync_state(org_id)
        if _is_fresh(state):
            continue
        updated = str(state.get("updated_at") or "")
        if updated:
            try:
                stamp = datetime.fromisoformat(updated.replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                if (now - stamp).total_seconds() < max(0, int(min_age_seconds)):
                    continue
            except ValueError:
                pass
        picked.append(org_id)
        if len(picked) >= limit:
            break
    for org_id in picked:
        schedule_inventory_sync(org_id, trigger="backfill")
    if picked:
        log.info(f"org_repo_inventory backfill scheduled: {len(picked)} org(s)")
    return len(picked)


# ---------------------------------------------------------------------------
# 展示侧辅助
# ---------------------------------------------------------------------------

def list_inventory_repos(org_id: str) -> list[dict]:
    """组织仓库清单（地图行身份字段；含「已枚举未关联」）。

    走 ``list_map_identities`` 的轻量投影，不读 ``summary_md`` 等大字段
    （Issue #5231 复审 Optional）。
    """
    from src.domains.mgmt.org_repo_map import list_map_identities

    out = []
    for row in list_map_identities(org_id) or []:
        key = str(row.get("repo_key") or "")
        if not key:
            continue
        out.append({
            "repo_key": key,
            "full_name": str(row.get("full_name") or key.split(":", 1)[-1]),
            "status": str(row.get("status") or STATUS_NONE),
            "is_org_repo": bool(row.get("is_org_repo")),
        })
    out.sort(key=lambda x: (x.get("full_name") or x.get("repo_key") or ""))
    return out


def inventory_summary(org_id: str, *, state: "dict | None" = None) -> dict:
    """给接口用的同步摘要（不含逐仓明细）。"""
    state = get_sync_state(org_id) if state is None else state
    if not state:
        state = _empty_state(org_id)
    return {
        "status": state.get("status") or STATUS_NONE,
        "reason_code": state.get("reason_code") or "",
        "reason": state.get("reason") or "",
        "fetched": int(state.get("fetched") or 0),
        "merged": int(state.get("merged") or 0),
        "created": int(state.get("created") or 0),
        "pages": int(state.get("pages") or 0),
        "truncated": bool(state.get("truncated")),
        "synced_at": state.get("synced_at") or "",
        "provider": state.get("provider") or "",
        "namespace": state.get("namespace_owner") or "",
        "syncing": is_syncing(org_id),
    }
