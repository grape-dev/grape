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
        row = _mg_llm.repo_llm_credential_row(repo_key, "common") or None
        if row:
            return (row[0] or "", decrypt(row[1]) if row[1] else "", row[2] or "", row[3] or "")
        return None

    from src.domains.mgmt import public as _mg_ull
    if engine_type:
        row = _mg_ull.user_llm_credential_row(user_id, engine_type) or None
        if row:
            return (row[0] or "", decrypt(row[1]) if row[1] else "", row[2] or "", row[3] or "")

    row = _mg_ull.user_llm_credential_row(user_id, "common") or None
    if row:
        return (row[0] or "", decrypt(row[1]) if row[1] else "", row[2] or "", row[3] or "")

    row = _mg_ull.user_llm_credential_row(user_id, "common", any_user=True) or None
    if row:
        return (row[0] or "", decrypt(row[1]) if row[1] else "", row[2] or "", row[3] or "")

    return None
