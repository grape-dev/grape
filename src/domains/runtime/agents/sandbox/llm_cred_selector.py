from src.kernel.crypto import decrypt


def select_llm_cred(cursor, user_id: int, engine_type: str = "",
                    mode: str = "user", repo_key: str = "") -> tuple | None:
    if mode == "repo":
        if not repo_key:
            return None
        from src.domains.mgmt import public as _mg_llm
        if engine_type:
            row = _mg_llm.repo_llm_credential_row(repo_key, engine_type) or None
            if row:
                return (row[0] or "", decrypt(row[1]) if row[1] else "", row[2] or "", row[3] or "")
        # repo 版通用兜底（common）
        row = _mg_llm.repo_llm_credential_row(repo_key, "common") or None
        if row:
            return (row[0] or "", decrypt(row[1]) if row[1] else "", row[2] or "", row[3] or "")
        return None

    from src.domains.mgmt import public as _mg_ull
    if engine_type:
        row = _mg_ull.user_llm_credential_row(user_id, engine_type) or None
        if row:
            return (row[0] or "", decrypt(row[1]) if row[1] else "", row[2] or "", row[3] or "")

    # ② 通用兜底
    row = _mg_ull.user_llm_credential_row(user_id, "common") or None
    if row:
        return (row[0] or "", decrypt(row[1]) if row[1] else "", row[2] or "", row[3] or "")

    # [沙箱迁移] ③ 系统级兜底：用户无凭据（user_id=0 的 A2A/事件任务，或用户
    # 未配置 LLM 凭据）时查任意启用的 common 凭据（系统凭据语义）。
    # 本地引擎（opencode/hermes 直跑）直接用服务器侧凭据不查此表——云沙箱
    # 必须拿到 LLM 配置否则引擎装了没模型可用（event#29 实锤：用户 1 无凭据
    # → "No LLM provider configured"）。对齐本地引擎能力，两级查不到即兜底。
    row = _mg_ull.user_llm_credential_row(user_id, "common", any_user=True) or None
    if row:
        return (row[0] or "", decrypt(row[1]) if row[1] else "", row[2] or "", row[3] or "")

    return None
