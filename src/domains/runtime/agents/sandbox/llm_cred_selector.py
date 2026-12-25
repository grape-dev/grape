"""LLM 凭据选择器。

安全边界（2026-12-16 调整）：

- mode="global"：全局场景只能使用系统 LLM 凭据（system table），
  禁止读取 user / repo LLM 凭据；缺失即失败，不回退用户 appkey。
- mode="repo"：仓库场景严格使用仓库 LLM 凭据，不跨级。
- mode="user"：用户场景优先用户凭据，缺失时回退系统 common/engine 凭据。

返回 (row, source)，source 为 system / repo / user / ""。
"""
from src.kernel.crypto import decrypt


def cred_tag(meta: dict | None) -> str:
    """凭据归属的日志标签：``<source>:<owner>/<tier>``（不含 key 明文）。

    source=repo/user/system，owner=repo_key 或 user_id（system 为 ``any``），
    tier=引擎专属 ``engine:<engine_type>`` 或 ``common``。无 meta 回 unknown。
    """
    m = meta or {}
    src = str(m.get("cred_source") or "unknown")
    owner = str(m.get("cred_owner") or "")
    tier = str(m.get("cred_tier") or "")
    tag = f"{src}:{owner}" if owner else src
    if tier:
        tag = f"{tag}/{tier}"
    return tag


def _set_meta(meta: dict | None, source: str, owner, tier: str) -> None:
    if meta is not None:
        meta["cred_source"] = source
        meta["cred_owner"] = str(owner if owner is not None else "")
        meta["cred_tier"] = tier


def _row_tuple(row) -> tuple | None:
    if not row:
        return None
    return (row[0] or "", decrypt(row[1]) if row[1] else "", row[2] or "", row[3] or "")


def _cursor_llm_row(cursor, kind: str, owner, engine_type: str, any_user: bool = False):
    """Read user/repo LLM row through mgmt public (split-DB / A11 safe).

    The user/repo LLM tables are owned by mgmt (A11: runtime must not read
    mgmt tables directly). The local `cursor` argument is kept only for
    backward compatibility with existing call sites/tests; all reads go
    through mgmt.public. Callers must not rely on the runtime connection.

    No row -> None (mgmt primitives return () when absent).
    """
    from src.domains.mgmt import public as _mg_llm
    if kind == "repo":
        row = _mg_llm.repo_llm_credential_row(owner, engine_type)
    else:
        row = _mg_llm.user_llm_credential_row(owner, engine_type, any_user=any_user)
    return _row_tuple(row) if row else None


def _system_row(engine_type: str, meta: dict | None = None) -> tuple | None:
    from src.domains.mgmt import public as _mg_sys
    if engine_type:
        row = _mg_sys.system_llm_credential_row(engine_type)
        if row:
            _set_meta(meta, "system", "any", f"engine:{engine_type}")
            return _row_tuple(row)
    row = _mg_sys.system_llm_credential_row("common")
    if row:
        _set_meta(meta, "system", "any", "common")
        return _row_tuple(row)
    return None


# ── 存在性判断（claim 资格闸用，2026-12-22）──────────────────────────────────
# 与 select_llm_cred_ex 同一分支顺序，但**不解密** api_key：claim 热路径不做 KMS
# 解密；密文损坏属于 env 组装的 ENV_ASSEMBLY_* 通道，不能误报成「没配置」。
# 放在本模块是为了让「LLM 凭据表的唯一读取口」只有一处（runtime.agents.
# llm_availability 不再直接 import mgmt.public）。
def system_credential_exists(engine_type: str = "") -> bool:
    """系统凭据是否存在（engine 专属优先，其次 common）——与 ``_system_row`` 同序。"""
    from src.domains.mgmt import public as _mg_sys
    et = str(engine_type or "").strip()
    if et and _mg_sys.system_llm_credential_row(et):
        return True
    return bool(_mg_sys.system_llm_credential_row("common"))


def user_credential_exists(user_id, engine_type: str = "common",
                           any_user: bool = False) -> bool:
    """用户行是否存在（``any_user=True`` = 旧跨用户兜底，见 selector 语义）。"""
    from src.domains.mgmt import public as _mg_user
    return bool(_mg_user.user_llm_credential_row(
        user_id or 0, str(engine_type or "common"), any_user=any_user))


def repo_credential_exists(repo_key: str, engine_type: str = "common") -> bool:
    """仓库行是否存在。"""
    if not repo_key:
        return False
    from src.domains.mgmt import public as _mg_repo
    return bool(_mg_repo.repo_llm_credential_row(
        str(repo_key), str(engine_type or "common")))


def select_llm_cred_ex(cursor, user_id: int, engine_type: str = "",
                       mode: str = "user", repo_key: str = "",
                       meta: dict | None = None) -> tuple:
    """返回 (row, source)。row 为 (provider, api_key, base_url, model)。"""
    # 日志归因只留 user_id 前 16 位（足够唯一定位用户，少暴露完整 uuid）
    _uid_tag = str(user_id if user_id is not None else "")[:16]

    # 全局场景：系统凭据独占，绝不查 user/repo 表。
    if mode == "global":
        row = _system_row(engine_type, meta)
        return (row, "system") if row else (None, "")

    # 仓库场景：严格仓库级，缺了不跨级。
    if mode == "repo":
        if repo_key:
            if engine_type:
                row = _cursor_llm_row(cursor, "repo", repo_key, engine_type)
                if row:
                    _set_meta(meta, "repo", repo_key, f"engine:{engine_type}")
                    return row, "repo"
            row = _cursor_llm_row(cursor, "repo", repo_key, "common")
            if row:
                _set_meta(meta, "repo", repo_key, "common")
                return row, "repo"
        return None, ""

    # 用户场景：用户凭据优先。
    if engine_type:
        row = _cursor_llm_row(cursor, "user", user_id, engine_type)
        if row:
            _set_meta(meta, "user", _uid_tag, f"engine:{engine_type}")
            return row, "user"
    row = _cursor_llm_row(cursor, "user", user_id, "common")
    if row:
        _set_meta(meta, "user", _uid_tag, "common")
        return row, "user"

    # 用户没有个人凭据时，优先系统凭据；再保留旧 any_user 兜底，
    # 避免用户侧“无个人 key”能力因本次 global 改造被削掉。
    row = _system_row(engine_type, meta)
    if row:
        return row, "system"
    if engine_type:
        row = _cursor_llm_row(cursor, "user", 0, engine_type, any_user=True)
        if row:
            _set_meta(meta, "system", "any", f"engine:{engine_type}")
            return row, "user"
    row = _cursor_llm_row(cursor, "user", 0, "common", any_user=True)
    if row:
        _set_meta(meta, "system", "any", "common")
        return row, "user"
    return None, ""


def select_llm_cred(cursor, user_id: int, engine_type: str = "",
                    mode: str = "user", repo_key: str = "",
                    meta: dict | None = None) -> tuple | None:
    """兼容旧调用点：只返回 row。新代码用 select_llm_cred_ex 获取来源。"""
    row, _source = select_llm_cred_ex(
        cursor, user_id, engine_type, mode=mode, repo_key=repo_key, meta=meta)
    return row